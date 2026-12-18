from collections import OrderedDict
import logging
import time

from pyrogram import Client, filters
from pyrogram.types import Message

import config
from database import add_user, get_share_link
from delivery import deliver_file
from fsub import require_subscription

log = logging.getLogger(__name__)

_LINK_COOLDOWN = 1.5
_MAX_TRACKED = 10000
_last_link_request: OrderedDict[int, float] = OrderedDict()


def _allow_link_request(user_id: int) -> bool:
    if user_id == config.ADMIN_ID:
        return True
    now = time.monotonic()
    last = _last_link_request.get(user_id)
    if last is not None and (now - last) < _LINK_COOLDOWN:
        return False
    _last_link_request[user_id] = now
    _last_link_request.move_to_end(user_id)
    if len(_last_link_request) > _MAX_TRACKED:
        _last_link_request.popitem(last=False)
    return True


@Client.on_message(filters.private & filters.command("start"))
async def start_cmd(client: Client, message: Message):
    if not message.from_user:
        return

    user_id = message.from_user.id
    try:
        await add_user(user_id)
    except Exception:
        pass

    args = (getattr(message, "command", None) or [])[1:]
    if args and args[0].startswith("file_"):
        token = args[0][5:].strip()
        if not token:
            return await message.reply("❌ Invalid share link.", quote=True)

        if not _allow_link_request(user_id):
            return await message.reply("⏳ Please wait a moment before requesting again.", quote=True)

        try:
            link_doc = await get_share_link(token)
        except Exception as exc:
            log.warning("Failed to fetch share link token=%s: %s", token, exc)
            return await message.reply("❌ Could not open this link right now. Please try again.", quote=True)

        if not link_doc:
            return await message.reply("❌ This file link is invalid or has been revoked.", quote=True)

        if not await require_subscription(client, user_id, retry_callback=f"fsubchk#file#{token}"):
            return

        status = await deliver_file(client, user_id, link_doc)
        if status == "flood_wait":
            await message.reply("⏳ High traffic right now. Please tap the link again in a few seconds.", quote=True)
        elif status in ("deleted", "failed"):
            await message.reply("❌ Failed to deliver this file. Please contact admin.", quote=True)
        return

    welcome_text = (
        f"👋 Welcome to **{config.BOT_NAME}**!\n\n"
        "🔎 Search for any movie, series, document, or file by sending its name or keyword. powered by @dooms_bot \n"
        "📂 I'll search my database and show you matching files.\n\n"
        "👇 Simply type what you're looking for!"
    )
    await message.reply(welcome_text, quote=True)


@Client.on_message(filters.private & filters.command("help"))
async def help_cmd(client: Client, message: Message):
    help_text = (
        "**How to use this bot:**\n"
        "1. Just type the name of the movie/file you want.\n"
        "2. Click on the button from the search results.\n"
        "3. The bot will send the file directly to you. IF YOU DONT GET FILES MSG TO ADMIN = @IM_MrDoom \n\n"
        "Note: Minor spelling mistakes might lead to no results, try to be accurate!"
    )
    await message.reply(help_text, quote=True)
