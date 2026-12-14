import asyncio
from collections import OrderedDict
import json
import logging
import time
import urllib.error
import urllib.request

from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.errors import (
    BadRequest,
    ChannelInvalid,
    FloodWait,
    InputUserDeactivated,
    MessageNotModified,
    PeerIdInvalid,
    UserIsBlocked,
)
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

import config
from database import delete_file, get_file_by_id, get_file_by_message, queries_col
from fsub import recheck_subscription, require_subscription
from search import (
    SearchBusyError,
    SearchTimeoutError,
    build_search_view,
    cache_query_session,
    get_cached_query_session,
    schedule_panel_cleanup,
    search_query_items,
    slice_page,
)

log = logging.getLogger(__name__)

_CLICK_COOLDOWN = 0.8
_MAX_TRACKED = 10000
_user_last_click: OrderedDict[int, float] = OrderedDict()
_active_deliveries: set[tuple[int, str]] = set()

# Bounded adaptive routing hints for channels on Heroku / multi-bot DBs
_prefer_copy_channels: OrderedDict[int, None] = OrderedDict()
_bot_api_copy_channels: OrderedDict[int, None] = OrderedDict()


def _remember_channel(store: OrderedDict[int, None], chat_id: int) -> None:
    store[chat_id] = None
    store.move_to_end(chat_id)
    if len(store) > 500:
        store.popitem(last=False)


def _to_markup(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=cb) for label, cb in row] for row in rows]
    )


async def _reply_user(client: Client, query: CallbackQuery, text: str) -> None:
    try:
        if query.message:
            await query.message.reply(text)
        else:
            await client.send_message(query.from_user.id, text)
    except Exception:
        pass


async def _safe_answer(query: CallbackQuery, text: str = "", show_alert: bool = False) -> None:
    try:
        await query.answer(text, show_alert=show_alert)
    except FloodWait as exc:
        if exc.value <= 5:
            await asyncio.sleep(exc.value + 0.2)
            try:
                await query.answer(text, show_alert=show_alert)
            except Exception:
                pass
    except Exception:
        pass


def _allow_click(user_id: int) -> bool:
    if user_id == config.ADMIN_ID:
        return True
    now = time.monotonic()
    last = _user_last_click.get(user_id)
    if last is not None and (now - last) < _CLICK_COOLDOWN:
        return False
    _user_last_click[user_id] = now
    _user_last_click.move_to_end(user_id)
    if len(_user_last_click) > _MAX_TRACKED:
        _user_last_click.popitem(last=False)
    return True


def _bot_api_copy_message_sync(chat_id: int, from_chat_id: int, message_id: int) -> tuple[bool, int, str, int]:
    """Call Telegram Bot API copyMessage directly (avoids Pyrogram peer cache loss on Heroku)."""
    if not config.BOT_TOKEN:
        return False, 0, "BOT_TOKEN missing", 0

    url = f"https://api.telegram.org/bot{config.BOT_TOKEN}/copyMessage"
    payload = json.dumps(
        {
            "chat_id": chat_id,
            "from_chat_id": from_chat_id,
            "message_id": message_id,
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
            if body.get("ok"):
                return True, 200, "", 0
            retry_after = int(body.get("parameters", {}).get("retry_after", 0) or 0)
            return False, int(body.get("error_code", 400) or 400), str(body.get("description", "")), retry_after
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except Exception:
            return False, exc.code, raw, 0
        retry_after = int(body.get("parameters", {}).get("retry_after", 0) or 0)
        return False, int(body.get("error_code", exc.code) or exc.code), str(body.get("description", raw)), retry_after
    except Exception as exc:
        return False, 0, str(exc), 0


async def _send_cached_media(client: Client, user_id: int, file_id: str, caption: str, file_type: str) -> str:
    safe_caption = ""
    if caption and file_type not in ("sticker", "video_note"):
        safe_caption = caption[:1021] + "..." if len(caption) > 1024 else caption

    kwargs = {"chat_id": user_id, "file_id": file_id}
    if safe_caption:
        kwargs["caption"] = safe_caption
        kwargs["parse_mode"] = ParseMode.DISABLED

    for attempt in range(2):
        try:
            await client.send_cached_media(**kwargs)
            return "sent"
        except FloodWait as exc:
            if attempt == 0 and exc.value <= 15:
                await asyncio.sleep(exc.value + 0.5)
                continue
            return "flood_wait"
        except (UserIsBlocked, InputUserDeactivated):
            return "user_blocked"
        except Exception as exc:
            log.warning("send_cached_media failed for file_id=%s: %s", file_id[:20], exc)
            return "invalid"
    return "invalid"


async def _copy_via_bot_api(user_id: int, src_chat_id: int, message_id: int) -> str:
    for attempt in range(2):
        ok, code, desc, retry_after = await asyncio.to_thread(
            _bot_api_copy_message_sync, user_id, src_chat_id, message_id
        )
        if ok:
            return "sent"
        if code == 429:
            if attempt == 0 and 0 < retry_after <= 15:
                await asyncio.sleep(retry_after + 0.5)
                continue
            return "flood_wait"
        lowered = desc.lower()
        if code == 403 or "blocked" in lowered or "deactivated" in lowered:
            return "user_blocked"
        if "message to copy not found" in lowered or "message_id_invalid" in lowered:
            return "missing"
        log.warning("Bot API copyMessage failed (chat=%s, msg=%s, code=%s): %s", src_chat_id, message_id, code, desc)
        return "failed"
    return "failed"


async def _copy_from_channel(client: Client, user_id: int, src_chat_id: int, message_id: int) -> str:
    if src_chat_id in _bot_api_copy_channels:
        return await _copy_via_bot_api(user_id, src_chat_id, message_id)

    for attempt in range(2):
        try:
            await client.copy_message(
                chat_id=user_id,
                from_chat_id=src_chat_id,
                message_id=message_id,
            )
            return "sent"
        except FloodWait as exc:
            if attempt == 0 and exc.value <= 15:
                await asyncio.sleep(exc.value + 0.5)
                continue
            return "flood_wait"
        except (UserIsBlocked, InputUserDeactivated):
            return "user_blocked"
        except (PeerIdInvalid, ChannelInvalid, KeyError) as exc:
            log.info("Pyrogram peer missing for chat=%s (%s); switching to Bot API copyMessage.", src_chat_id, exc)
            _remember_channel(_bot_api_copy_channels, src_chat_id)
            return await _copy_via_bot_api(user_id, src_chat_id, message_id)
        except BadRequest as exc:
            err = str(exc)
            if "MESSAGE_ID_INVALID" in err or "MESSAGE_DELETED" in err:
                return "missing"
            if "PEER_ID_INVALID" in err or "CHANNEL_INVALID" in err:
                _remember_channel(_bot_api_copy_channels, src_chat_id)
                return await _copy_via_bot_api(user_id, src_chat_id, message_id)
            log.warning("copy_message BadRequest (chat=%s, msg=%s): %s", src_chat_id, message_id, exc)
            return "failed"
        except Exception:
            log.exception("copy_message unexpected error (chat=%s, msg=%s)", src_chat_id, message_id)
            return "failed"
    return "failed"


async def deliver_file(
    client: Client,
    user_id: int,
    file_doc: dict | None,
    fallback_mid: int | None = None,
    fallback_cid: int | None = None,
) -> str:
    """Deliver a file using cached file_id first, then Pyrogram/Bot-API copy_message."""
    file_id = file_doc.get("file_id") if file_doc else None
    file_type = (file_doc.get("file_type") or "").lower() if file_doc else ""
    caption = (file_doc.get("caption") or "") if file_doc else ""
    doc_cid = file_doc.get("channel_id") if file_doc else fallback_cid
    message_id = (file_doc.get("message_id") if file_doc else None) or fallback_mid

    channels_to_try: list[int] = []
    for cid in (doc_cid, fallback_cid, config.CHANNEL_ID):
        if cid and cid not in channels_to_try:
            channels_to_try.append(int(cid))

    skip_cached = bool(doc_cid and int(doc_cid) in _prefer_copy_channels)
    cached_attempted = False

    if file_id and not skip_cached:
        cached_attempted = True
        status = await _send_cached_media(client, user_id, file_id, caption, file_type)
        if status in ("sent", "user_blocked", "flood_wait"):
            return status

    authoritative_missing = False
    if message_id:
        for idx, src_chat_id in enumerate(channels_to_try):
            status = await _copy_from_channel(client, user_id, src_chat_id, int(message_id))
            if status == "sent":
                if cached_attempted and doc_cid:
                    _remember_channel(_prefer_copy_channels, int(doc_cid))
                return "sent"
            if status in ("user_blocked", "flood_wait"):
                return status
            if status == "missing" and ((doc_cid and src_chat_id == int(doc_cid)) or (not doc_cid and src_chat_id == config.CHANNEL_ID)):
                authoritative_missing = True

    if file_id and skip_cached:
        status = await _send_cached_media(client, user_id, file_id, caption, file_type)
        if status in ("sent", "user_blocked", "flood_wait"):
            return status

    if authoritative_missing and (not file_id or cached_attempted or skip_cached):
        return "deleted"
    return "failed"


async def _resolve_requested_file(data: str) -> tuple[dict | None, int | None, int | None]:
    parts = data.split("#")
    if len(parts) == 3 and parts[1] in ("id", "i", "s"):
        doc = await get_file_by_id(parts[2], id_kind=parts[1])
        return doc, (doc.get("message_id") if doc else None), (doc.get("channel_id") if doc else None)

    if len(parts) == 3:
        try:
            cid = int(parts[1])
            mid = int(parts[2])
        except ValueError:
            return None, None, None
        doc = await get_file_by_message(mid, channel_id=cid)
        return doc, mid, cid

    if len(parts) == 2:
        try:
            mid = int(parts[1])
        except ValueError:
            return None, None, None
        doc = await get_file_by_message(mid)
        return doc, mid, (doc.get("channel_id") if doc else None)

    return None, None, None


# Admin panel callbacks ("adm#...") are handled in handlers/panel.py
@Client.on_callback_query(~filters.regex(r"^adm#"))
async def callback_handlers(client: Client, query: CallbackQuery):
    if not query.from_user or not query.data:
        return

    data = query.data
    user_id = query.from_user.id

    if data == "fsubchk":
        return await recheck_subscription(client, query)

    # Force subscribe also applies to file requests and pagination
    if data.startswith(("get#", "next#", "prev#")):
        if not await require_subscription(client, user_id):
            return await _safe_answer(query, "🔒 Join the required channel(s) first.", show_alert=True)

    if data.startswith("get#"):
        delivery_key = (user_id, data)
        if delivery_key in _active_deliveries:
            return await _safe_answer(query, "⏳ Please wait, already sending this file.")

        if not _allow_click(user_id):
            return await _safe_answer(query, "⏳ Slow down! Try again in a moment.", show_alert=False)

        _active_deliveries.add(delivery_key)
        try:
            await _safe_answer(query, "⏳ Preparing your file...", show_alert=False)
            file_doc, fallback_mid, fallback_cid = await _resolve_requested_file(data)
            if file_doc is None and fallback_mid is None:
                return await _reply_user(client, query, "❌ This file record is no longer available.")

            status = await deliver_file(client, user_id, file_doc, fallback_mid, fallback_cid)

            if status == "deleted":
                doc_id = file_doc.get("_id") if file_doc else None
                del_cid = file_doc.get("channel_id") if file_doc else fallback_cid
                del_mid = (file_doc.get("message_id") if file_doc else None) or fallback_mid
                if del_mid or doc_id is not None:
                    await delete_file(del_mid or 0, doc_id=doc_id, channel_id=del_cid)
                await _reply_user(client, query, "❌ This file has been removed from the database.")
            elif status == "flood_wait":
                await _reply_user(client, query, "⏳ High traffic right now. Please tap the file again in a few seconds.")
            elif status == "failed":
                await _reply_user(client, query, "❌ Failed to send file. Please contact admin.")
        except Exception:
            log.exception("Unhandled error delivering callback data=%r to user=%s", data, user_id)
            await _reply_user(client, query, "❌ Failed to send file. Please contact admin.")
        finally:
            _active_deliveries.discard(delivery_key)

    elif data.startswith(("next#", "prev#")):
        parts = data.split("#", 2)
        if len(parts) != 3:
            return await _safe_answer(query, "❌ Invalid page button.", show_alert=True)

        _, query_id, page_str = parts
        try:
            page = int(page_str)
        except ValueError:
            return await _safe_answer(query, "❌ Invalid page number.", show_alert=True)

        cached = get_cached_query_session(query_id)
        if cached is not None:
            search_str, items, has_more = cached
        else:
            try:
                query_doc = await queries_col.find_one({"_id": query_id})
            except Exception:
                log.exception("Failed to read query session %s", query_id)
                return await _safe_answer(query, "❌ Database busy. Please try again.", show_alert=True)
            if not query_doc or not query_doc.get("query"):
                return await _safe_answer(query, "❌ Search session expired. Please search again.", show_alert=True)
            search_str = query_doc["query"]
            try:
                items, has_more = await search_query_items(search_str)
            except (SearchBusyError, SearchTimeoutError):
                return await _safe_answer(query, "⏳ Server is busy right now. Please try again in a moment.", show_alert=True)
            except Exception:
                log.exception("Pagination search failed for query_id=%s", query_id)
                return await _safe_answer(query, "❌ Search failed. Please try again.", show_alert=True)
            cache_query_session(query_id, search_str, items, has_more)

        if not items:
            return await _safe_answer(query, "❌ No matching files found anymore.", show_alert=True)

        await _safe_answer(query)

        page_items, safe_page, total_pages = slice_page(items, page, config.RESULTS_PER_PAGE)
        text, rows = build_search_view(
            query_text=search_str,
            query_id=query_id,
            page_items=page_items,
            page=safe_page,
            total_pages=total_pages,
            total_count=len(items),
            has_more=has_more,
        )

        edited = False
        try:
            await query.message.edit_text(text, reply_markup=_to_markup(rows))
            edited = True
        except MessageNotModified:
            edited = True
        except FloodWait as exc:
            if exc.value <= 10:
                await asyncio.sleep(exc.value + 0.5)
                try:
                    await query.message.edit_text(text, reply_markup=_to_markup(rows))
                    edited = True
                except MessageNotModified:
                    edited = True
                except Exception:
                    pass
        except Exception as exc:
            log.warning("Failed to edit search pagination message: %s", exc)

        if edited and getattr(query.message, "chat", None) and getattr(query.message, "id", None):
            cache_query_session(query_id, search_str, items, has_more)
            schedule_panel_cleanup(client, query.message.chat.id, query.message.id, query_id)
