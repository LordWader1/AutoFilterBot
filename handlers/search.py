import asyncio
from collections import OrderedDict
import logging
import time
import uuid

from pyrogram import Client, filters
from pyrogram.errors import FloodWait
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
from database import add_user, queries_col, save_file
from fsub import handle_channel_input, is_awaiting_channel, require_subscription
from search import (
    SearchBusyError,
    SearchTimeoutError,
    build_search_view,
    cache_query_session,
    normalize_words,
    schedule_panel_cleanup,
    search_query_items,
    search_session_expire_at,
    slice_page,
)

log = logging.getLogger(__name__)

BOT_COMMANDS = [
    "start", "help", "stats", "users", "index", "reindex", "clearcache",
    "link", "genlink", "dellink", "broadcast", "panel", "admin",
    "fsub", "addfsub", "delfsub", "cancel",
]

_SEARCH_COOLDOWN = 1.5
_MAX_TRACKED_USERS = 10000
_user_last_search: OrderedDict[int, float] = OrderedDict()
_active_search_users: set[int] = set()


def _to_markup(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=cb) for label, cb in row] for row in rows]
    )


def _check_rate_limit(user_id: int) -> bool:
    """Return True if the user may run a search now; False if rate-limited."""
    if user_id in _active_search_users:
        return False
    now = time.monotonic()
    last = _user_last_search.get(user_id)
    if last is not None and (now - last) < _SEARCH_COOLDOWN:
        return False
    _user_last_search[user_id] = now
    _user_last_search.move_to_end(user_id)
    if len(_user_last_search) > _MAX_TRACKED_USERS:
        _user_last_search.popitem(last=False)
    return True


@Client.on_message(
    filters.private
    & filters.text
    & ~filters.command(BOT_COMMANDS)
    & ~filters.regex(r"^/")
)
async def handle_search(client: Client, message: Message):
    if not message.from_user or not message.text:
        return

    user_id = message.from_user.id

    # Admin is typing a channel while using the panel
    if is_awaiting_channel(user_id):
        return await handle_channel_input(client, message)

    query = message.text.strip()
    if len(query) < 2 or not normalize_words(query) or not any(ch.isalnum() for ch in query):
        return await message.reply("❌ Search query must contain at least 2 characters with letters or numbers.")

    if user_id != config.ADMIN_ID and not _check_rate_limit(user_id):
        return await message.reply("⏳ Please wait a moment before sending another search.", quote=True)

    _active_search_users.add(user_id)
    try:
        try:
            await add_user(user_id)
        except Exception as exc:
            log.warning("add_user(%s) failed: %s", user_id, exc)

        # Force subscribe: users must join the configured channel(s) before searching
        if not await require_subscription(client, user_id):
            return

        try:
            items, has_more = await search_query_items(query)
        except SearchBusyError:
            return await message.reply(
                "⏳ High traffic right now. Please try your search again in a few seconds.",
                quote=True,
            )
        except SearchTimeoutError:
            return await message.reply(
                "⏳ Search took too long. Please try more specific keywords (e.g. movie name + year).",
                quote=True,
            )
        except Exception:
            log.exception("Unexpected search failure for query=%r", query)
            return await message.reply(
                "❌ Search failed temporarily. Please try again in a moment.",
                quote=True,
            )

        if not items:
            return await message.reply(
                "❌ No matching files found.\nPlease try another name or keyword.",
                quote=True,
            )

        query_id = uuid.uuid4().hex[:12]
        cache_query_session(query_id, query, items, has_more)

        try:
            await queries_col.insert_one(
                {
                    "_id": query_id,
                    "query": query[:120],
                    "expireAt": search_session_expire_at(),
                }
            )
        except Exception as exc:
            log.warning("Failed to persist query session %s: %s", query_id, exc)

        page_items, safe_page, total_pages = slice_page(items, 1, config.RESULTS_PER_PAGE)
        text, rows = build_search_view(
            query_text=query,
            query_id=query_id,
            page_items=page_items,
            page=safe_page,
            total_pages=total_pages,
            total_count=len(items),
            has_more=has_more,
        )

        sent_msg = None
        try:
            sent_msg = await message.reply(text, reply_markup=_to_markup(rows), quote=True)
        except FloodWait as exc:
            if exc.value <= 10:
                await asyncio.sleep(exc.value + 0.5)
                try:
                    sent_msg = await message.reply(text, reply_markup=_to_markup(rows), quote=True)
                except Exception as retry_exc:
                    log.warning("Search reply retry failed: %s", retry_exc)
            else:
                log.warning("FloodWait(%s) replying to search", exc.value)
        except Exception as exc:
            log.warning("Failed to reply with search results: %s", exc)

        if sent_msg is not None and getattr(sent_msg, "chat", None) and getattr(sent_msg, "id", None):
            schedule_panel_cleanup(client, sent_msg.chat.id, sent_msg.id, query_id)
    finally:
        _active_search_users.discard(user_id)


@Client.on_message(
    (filters.chat(config.CHANNEL_ID) if config.CHANNEL_ID else filters.channel)
    & (filters.document | filters.video | filters.audio | filters.animation | filters.photo)
)
async def auto_indexer(client: Client, message: Message):
    if not config.CHANNEL_ID or not message.chat or message.chat.id != config.CHANNEL_ID:
        return
    try:
        await save_file(message)
    except Exception:
        log.exception("Failed to auto-index message_id=%s in chat=%s", message.id, message.chat.id)
