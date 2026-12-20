import asyncio
import logging
import re

from pyrogram import Client, filters
from pyrogram.errors import FloodWait, InputUserDeactivated, PeerIdInvalid, UserIsBlocked
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup, Message

import config
from database import (
    create_share_link,
    delete_share_link,
    extract_media_doc,
    files_col,
    get_file_by_message,
    is_text_search_ready,
    queries_col,
    total_files,
    total_users,
    users_col,
)
from fsub import is_awaiting_channel
from indexer import index_channel_history
from search import clear_search_caches, format_size

log = logging.getLogger(__name__)

_bot_username_cache: dict[int, str] = {}
_MEDIA_FILTER = filters.document | filters.video | filters.audio | filters.animation | filters.photo


async def is_admin(_, __, message):
    return bool(message.from_user and message.from_user.id == config.ADMIN_ID)


async def _not_awaiting_channel(_, __, message):
    return not (message.from_user and is_awaiting_channel(message.from_user.id))


admin_filter = filters.create(is_admin)
not_awaiting_channel = filters.create(_not_awaiting_channel)


async def _get_bot_username(client: Client) -> str:
    cid = id(client)
    username = _bot_username_cache.get(cid)
    if not username:
        me = getattr(client, "me", None) or await client.get_me()
        username = me.username
        if username:
            _bot_username_cache[cid] = username
    return username


def _parse_link_lookup(arg: str) -> tuple[int | None, int | None]:
    """Parse a message_id or t.me post link into (channel_id, message_id)."""
    text = (arg or "").strip().split("?", 1)[0]
    if re.fullmatch(r"\d+", text):
        return (config.CHANNEL_ID or None), int(text)

    priv = re.fullmatch(r"(?:https?://)?(?:t\.me|telegram\.me)/c/(\d+)/(\d+)/?", text)
    if priv:
        return int(f"-100{priv.group(1)}"), int(priv.group(2))

    pub = re.fullmatch(r"(?:https?://)?(?:t\.me|telegram\.me)/[A-Za-z0-9_]{5,}/(\d+)/?", text)
    if pub:
        return (config.CHANNEL_ID or None), int(pub.group(1))

    return None, None


async def _reply_share_link(client: Client, message: Message, file_doc: dict) -> None:
    try:
        token = await create_share_link(file_doc, message.from_user.id)
        username = await _get_bot_username(client)
        if not username:
            return await message.reply("❌ Could not determine bot username to build link.", quote=True)
    except Exception as exc:
        log.exception("Failed to create share link")
        return await message.reply(f"❌ Failed to generate share link: `{exc}`", quote=True)

    share_url = f"https://t.me/{username}?start=file_{token}"

    safe_name = str(file_doc.get("file_name") or "File").replace("`", "'")[:80]
    size_label = format_size(file_doc.get("file_size", 0))
    markup = InlineKeyboardMarkup(
        [
            [InlineKeyboardButton("🔗 Open Share Link", url=share_url)],
            [InlineKeyboardButton("🗑 Revoke Link", callback_data=f"adm#revlink#{token}")],
        ]
    )
    text = (
        f"🔗 **Shareable Link Generated**\n\n"
        f"📄 **File:** `{safe_name}`\n"
        f"💾 **Size:** `{size_label}`\n"
        f"🌐 **Link:** `{share_url}`\n\n"
        "Anyone can open this link to receive the file directly."
    )
    try:
        await message.reply(
            text,
            reply_markup=markup,
            disable_web_page_preview=True,
            quote=True,
        )
    except FloodWait as exc:
        if exc.value <= 10:
            await asyncio.sleep(exc.value + 0.5)
            try:
                await message.reply(
                    text,
                    reply_markup=markup,
                    disable_web_page_preview=True,
                    quote=True,
                )
            except Exception:
                pass
    except Exception as exc:
        log.warning("Failed to send generated share link reply: %s", exc)


@Client.on_message(filters.private & filters.command("stats") & admin_filter)
async def stats_cmd(client: Client, message: Message):
    users = await total_users()
    files = await total_files()
    index_mode = "Text Index (fast)" if is_text_search_ready() else "Regex Fallback (building index)"
    await message.reply(
        f"📊 **Bot Statistics:**\n\n"
        f"👥 Total Users: `{users}`\n"
        f"📂 Total Indexed Files: `{files}`\n"
        f"⚡ Search Engine: `{index_mode}`"
    )


@Client.on_message(filters.private & filters.command("users") & admin_filter)
async def users_cmd(client: Client, message: Message):
    users = await total_users()
    await message.reply(f"👥 Total Registered Users: `{users}`")


@Client.on_message(filters.private & filters.command("clearcache") & admin_filter)
async def clearcache_cmd(client: Client, message: Message):
    clear_search_caches()
    result = await queries_col.delete_many({})
    await message.reply(
        f"🧹 Search caches cleared.\nRemoved `{result.deleted_count}` stored query sessions."
    )


@Client.on_message(filters.private & filters.command("index") & admin_filter)
async def index_cmd(client: Client, message: Message):
    user_client = getattr(client, "user_client", None)
    if user_client is None:
        return await message.reply(
            "ℹ️ **Bot-only mode active** (`SESSION_STRING` is not configured).\n\n"
            "Telegram Bot API does not allow bots to scan old channel history via `/index`.\n"
            "New posts in `CHANNEL_ID` are indexed automatically while the bot is running.",
            quote=True,
        )

    status_msg = await message.reply("⏳ Starting indexing task...")
    asyncio.create_task(index_channel_history(user_client, status_msg))


@Client.on_message(filters.private & filters.command("reindex") & admin_filter)
async def reindex_cmd(client: Client, message: Message):
    user_client = getattr(client, "user_client", None)
    if user_client is None:
        return await message.reply(
            "⚠️ `/reindex` is disabled in **bot-only mode** (`SESSION_STRING` is not set) "
            "to protect your existing indexed files from being wiped.\n\n"
            "Configure `SESSION_STRING` if you need full historical reindexing.",
            quote=True,
        )

    if len(message.command) < 2 or message.command[1].lower() != "confirm":
        return await message.reply(
            "⚠️ **Warning:** `/reindex confirm` will delete all indexed file records and re-scan the channel.\n"
            "Send `/reindex confirm` to proceed.",
            quote=True,
        )

    await files_col.drop()
    clear_search_caches()
    status_msg = await message.reply("🗑 Database cleared. ⏳ Starting fresh indexing...")
    asyncio.create_task(index_channel_history(user_client, status_msg))


@Client.on_message(filters.private & filters.command("broadcast") & admin_filter)
async def broadcast_cmd(client: Client, message: Message):
    if not message.reply_to_message:
        return await message.reply("Reply to a message to broadcast it.")

    status_msg = await message.reply("📣 Broadcasting started...")
    success, failed = 0, 0
    processed = 0

    cursor = users_col.find({}, {"user_id": 1}, batch_size=500)
    async for user in cursor:
        uid = user.get("user_id")
        if not uid:
            continue
        processed += 1
        try:
            await message.reply_to_message.copy(uid)
            success += 1
        except FloodWait as exc:
            await asyncio.sleep(exc.value + 0.5)
            try:
                await message.reply_to_message.copy(uid)
                success += 1
            except Exception:
                failed += 1
        except (UserIsBlocked, InputUserDeactivated, PeerIdInvalid):
            failed += 1
        except Exception as exc:
            log.warning("Broadcast error for user_id=%s: %s", uid, exc)
            failed += 1

        if processed % 25 == 0:
            await asyncio.sleep(0.05)

    summary = (
        f"✅ **Broadcast Complete**\n"
        f"• Success: `{success}`\n"
        f"• Failed: `{failed}`"
    )
    try:
        await status_msg.edit(summary)
    except Exception:
        try:
            await message.reply(summary)
        except Exception:
            pass


@Client.on_message(filters.private & filters.command(["link", "genlink"]) & admin_filter)
async def link_cmd(client: Client, message: Message):
    if message.reply_to_message:
        file_doc = extract_media_doc(message.reply_to_message)
        if not file_doc:
            return await message.reply(
                "❌ Reply to a file (document, video, audio, photo, or animation) to generate a share link.",
                quote=True,
            )
        return await _reply_share_link(client, message, file_doc)

    if len(message.command) >= 2:
        cid, mid = _parse_link_lookup(message.command[1])
        if mid is None:
            return await message.reply(
                "❌ Invalid argument. Reply to a file or pass a message ID / channel post link.\n"
                "Example: `/link 12345`",
                quote=True,
            )
        file_doc = await get_file_by_message(mid, channel_id=cid)
        if not file_doc:
            return await message.reply("❌ No indexed file found for that message ID.", quote=True)
        return await _reply_share_link(client, message, file_doc)

    await message.reply(
        "🔗 **Generate a Shareable File Link**\n\n"
        "• Forward or send any file directly to me\n"
        "• Reply `/link` to any file in this chat\n"
        "• Or send `/link <message_id>` (or channel post link) for a database file",
        quote=True,
    )


@Client.on_message(filters.private & filters.command("dellink") & admin_filter)
async def dellink_cmd(client: Client, message: Message):
    if len(message.command) < 2:
        return await message.reply("Usage: `/dellink <token_or_share_link>`", quote=True)

    raw = message.command[1].strip()
    token = (raw.split("file_")[-1] if "file_" in raw else raw).split("&")[0].strip("/")
    if await delete_share_link(token):
        await message.reply("🗑 Shareable link revoked.", quote=True)
    else:
        await message.reply("❌ Share link not found or already revoked.", quote=True)


@Client.on_message(filters.private & _MEDIA_FILTER & admin_filter & not_awaiting_channel)
async def share_media_auto(client: Client, message: Message):
    file_doc = extract_media_doc(message)
    if file_doc:
        await _reply_share_link(client, message, file_doc)
