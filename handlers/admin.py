import asyncio
import logging

from pyrogram import Client, filters
from pyrogram.errors import FloodWait, InputUserDeactivated, PeerIdInvalid, UserIsBlocked
from pyrogram.types import Message

import config
from database import files_col, is_text_search_ready, queries_col, total_files, total_users, users_col
from indexer import index_channel_history
from search import clear_search_caches

log = logging.getLogger(__name__)


async def is_admin(_, __, message):
    return bool(message.from_user and message.from_user.id == config.ADMIN_ID)


admin_filter = filters.create(is_admin)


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
