import asyncio
from collections import OrderedDict
import logging
import time

from pyrogram import Client, filters
from pyrogram.errors import FloodWait, MessageNotModified
from pyrogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

import config
from database import delete_file, get_file_by_id, get_file_by_message, queries_col
from delivery import deliver_file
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

    if data == "fsubchk" or data.startswith("fsubchk#"):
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
