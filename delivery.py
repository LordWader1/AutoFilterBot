import asyncio
from collections import OrderedDict
import json
import logging
import urllib.error
import urllib.request

from pyrogram import Client
from pyrogram.enums import ParseMode
from pyrogram.errors import (
    BadRequest,
    ChannelInvalid,
    FloodWait,
    InputUserDeactivated,
    PeerIdInvalid,
    UserIsBlocked,
)

import config

log = logging.getLogger(__name__)

# Bounded adaptive routing hints for channels on Heroku / multi-bot DBs
_prefer_copy_channels: OrderedDict[int, None] = OrderedDict()
_bot_api_copy_channels: OrderedDict[int, None] = OrderedDict()


def _remember_channel(store: OrderedDict[int, None], chat_id: int) -> None:
    store[chat_id] = None
    store.move_to_end(chat_id)
    if len(store) > 500:
        store.popitem(last=False)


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
        for src_chat_id in channels_to_try:
            status = await _copy_from_channel(client, user_id, src_chat_id, int(message_id))
            if status == "sent":
                if cached_attempted and doc_cid:
                    _remember_channel(_prefer_copy_channels, int(doc_cid))
                return "sent"
            if status in ("user_blocked", "flood_wait"):
                return status
            if status == "missing" and (
                (doc_cid and src_chat_id == int(doc_cid))
                or (not doc_cid and src_chat_id == config.CHANNEL_ID)
            ):
                authoritative_missing = True

    if file_id and skip_cached:
        status = await _send_cached_media(client, user_id, file_id, caption, file_type)
        if status in ("sent", "user_blocked", "flood_wait"):
            return status

    if authoritative_missing and (not file_id or cached_attempted or skip_cached):
        return "deleted"
    return "failed"
