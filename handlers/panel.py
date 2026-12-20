from pyrogram import Client, filters
from pyrogram.errors import MessageNotModified
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

import config
from database import delete_share_link, get_fsub_channels, total_files, total_users
from fsub import (
    add_channel,
    clear_pending,
    diagnose_channel,
    handle_channel_input,
    is_awaiting_channel,
    parse_reference,
    remove_channel,
    start_pending,
)

admin_only = filters.user(config.ADMIN_ID)


async def _awaiting(_, __, message):
    return bool(message.from_user) and is_awaiting_channel(message.from_user.id)


awaiting_channel = filters.create(_awaiting)

PANEL_TEXT = "🛠 **Admin Panel**\n\nChoose an option:"

ADD_PROMPT = (
    "➕ **Add a force-subscribe channel**\n\n"
    "Send one of the following:\n"
    "• Channel ID, e.g. `-1001234567890`\n"
    "• Channel @username\n"
    "• A t.me link\n"
    "• Or forward any post from the channel\n\n"
    "The bot must be an admin in that channel.\n"
    "Send /cancel to stop."
)


def main_menu():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📢 Force Subscribe", callback_data="adm#fsub")],
        [InlineKeyboardButton("📊 Statistics", callback_data="adm#stats")],
        [InlineKeyboardButton("📣 Broadcast", callback_data="adm#bcast")],
        [InlineKeyboardButton("✖️ Close", callback_data="adm#close")],
    ])


def back_button(target="adm#main"):
    return InlineKeyboardMarkup([[InlineKeyboardButton("⬅️ Back", callback_data=target)]])


async def fsub_view(notice=""):
    channels = await get_fsub_channels()
    lines = []
    if notice:
        lines += [notice, ""]
    lines += ["📢 **Force Subscribe**", ""]

    rows = []
    if channels:
        lines.append("Users must join **all** of these before using the bot:")
        for i, ch in enumerate(channels, 1):
            title = ch.get('title') or "Untitled"
            ref = f"@{ch['username']}" if ch.get('username') else str(ch['chat_id'])
            lines.append(f"{i}. {title} ({ref})")
            rows.append([InlineKeyboardButton(
                f"❌ Remove {title[:25]}",
                callback_data=f"adm#fsub_del#{ch['chat_id']}",
            )])
    else:
        lines.append("No channels set, so force subscribe is **off**.")

    rows.append([InlineKeyboardButton("➕ Add channel", callback_data="adm#fsub_add")])
    rows.append([InlineKeyboardButton("🔍 Check access", callback_data="adm#fsub_check")])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="adm#main")])
    return "\n".join(lines), InlineKeyboardMarkup(rows)


async def check_report(client):
    channels = await get_fsub_channels()
    if not channels:
        return "No force-subscribe channels to check yet."
    lines = ["🔍 **Access check**", ""]
    for ch in channels:
        status = await diagnose_channel(client, ch)
        lines.append(f"• {ch.get('title') or ch['chat_id']}: {status}")
    return "\n".join(lines)


# ---------- commands ----------

@Client.on_message(filters.private & filters.command(["panel", "admin"]) & admin_only)
async def panel_cmd(client: Client, message):
    clear_pending(message.from_user.id)
    await message.reply(PANEL_TEXT, reply_markup=main_menu(), quote=True)


@Client.on_message(filters.private & filters.command("fsub") & admin_only)
async def fsub_cmd(client: Client, message):
    text, markup = await fsub_view()
    await message.reply(text, reply_markup=markup, quote=True)


@Client.on_message(filters.private & filters.command("addfsub") & admin_only)
async def addfsub_cmd(client: Client, message):
    if len(message.command) < 2:
        return await message.reply(
            "Usage: `/addfsub -1001234567890` or `/addfsub @channelname`", quote=True
        )
    ref = parse_reference(message.command[1])
    if ref is None:
        return await message.reply(
            "❌ Invalid channel. Use a `-100...` ID, an @username, or a t.me link.", quote=True
        )
    _, text = await add_channel(client, ref, message.from_user.id)
    await message.reply(text, quote=True)


@Client.on_message(filters.private & filters.command("delfsub") & admin_only)
async def delfsub_cmd(client: Client, message):
    if len(message.command) < 2:
        return await message.reply(
            "Usage: `/delfsub -1001234567890` or `/delfsub @channelname`", quote=True
        )
    ref = parse_reference(message.command[1])
    if ref is None:
        return await message.reply(
            "❌ Invalid channel. Use a `-100...` ID, an @username, or a t.me link.", quote=True
        )
    title = await remove_channel(ref)
    if title is None:
        return await message.reply("❌ That channel isn't in the force-subscribe list.", quote=True)
    await message.reply(f"✅ Removed **{title}** from force subscribe.", quote=True)


@Client.on_message(filters.private & filters.command("cancel") & admin_only)
async def cancel_cmd(client: Client, message):
    clear_pending(message.from_user.id)
    await message.reply("❌ Cancelled.", quote=True)


# Admin forwarded a channel post while the panel is waiting for a channel.
# (Plain-text replies are handled in handlers/search.py.)
@Client.on_message(filters.private & filters.forwarded & awaiting_channel & admin_only)
async def forwarded_channel_input(client: Client, message):
    await handle_channel_input(client, message)


# ---------- panel buttons ----------

async def _show(query, text, markup=None):
    try:
        await query.message.edit_text(text, reply_markup=markup)
    except MessageNotModified:
        pass


@Client.on_callback_query(filters.regex(r"^adm#") & admin_only)
async def admin_callbacks(client: Client, query):
    try:
        await query.answer()
    except Exception:
        pass

    parts = query.data.split("#")
    action = parts[1]
    arg = parts[2] if len(parts) > 2 else None
    user_id = query.from_user.id

    if action == "main":
        clear_pending(user_id)
        await _show(query, PANEL_TEXT, main_menu())

    elif action == "fsub":
        clear_pending(user_id)
        text, markup = await fsub_view()
        await _show(query, text, markup)

    elif action == "fsub_add":
        start_pending(user_id)
        await _show(query, ADD_PROMPT, back_button("adm#fsub_cancel"))

    elif action == "fsub_cancel":
        clear_pending(user_id)
        text, markup = await fsub_view()
        await _show(query, text, markup)

    elif action == "fsub_del" and arg:
        try:
            chat_id = int(arg)
        except ValueError:
            return
        title = await remove_channel(chat_id)
        notice = f"✅ Removed **{title}**." if title else "❌ That channel was already removed."
        text, markup = await fsub_view(notice)
        await _show(query, text, markup)

    elif action == "fsub_check":
        await _show(query, await check_report(client), back_button("adm#fsub"))

    elif action == "stats":
        users = await total_users()
        files = await total_files()
        channels = len(await get_fsub_channels())
        await _show(
            query,
            "📊 **Bot Statistics**\n\n"
            f"👥 Users: `{users}`\n"
            f"📂 Indexed files: `{files}`\n"
            f"📢 Force-sub channels: `{channels}`",
            back_button(),
        )

    elif action == "bcast":
        await _show(
            query,
            "📣 **Broadcast**\n\nReply to any message with `/broadcast` to send it to all users.",
            back_button(),
        )

    elif action == "close":
        await _show(query, "🛠 Admin panel closed. Send /panel to open it again.")

    elif action == "revlink" and arg:
        revoked = await delete_share_link(arg)
        text = (
            "🗑 **Shareable link revoked.**\n\nThis link is now disabled."
            if revoked
            else "ℹ️ This shareable link was already revoked."
        )
        await _show(query, text)


@Client.on_callback_query(filters.regex(r"^adm#") & ~admin_only)
async def admin_callbacks_denied(client: Client, query):
    try:
        await query.answer("🔒 Admins only.", show_alert=True)
    except Exception:
        pass
