"""
Force-subscribe helpers.

Channels are managed by the admin at runtime (see handlers/panel.py) and stored
in MongoDB, so nothing needs to be hard-coded or redeployed.
"""
import asyncio
from collections import OrderedDict
import logging
import re
import time

import config
from database import get_fsub_channels, get_share_link, save_fsub_channel, delete_fsub_channel
from delivery import deliver_file
from pyrogram.enums import ChatMemberStatus, ChatType
from pyrogram.errors import FloodWait, InputUserDeactivated, PeerIdInvalid, UserIsBlocked, UserNotParticipant
from pyrogram.types import InlineKeyboardButton, InlineKeyboardMarkup

log = logging.getLogger(__name__)

NOT_JOINED = {ChatMemberStatus.LEFT, ChatMemberStatus.BANNED}
ADMIN_STATUSES = {ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER}
PENDING_TTL = 300  # seconds the admin has to send a channel after tapping "Add"
_MEMBERSHIP_TTL = 90.0
_MAX_MEMBERSHIP_CACHE = 20000

BACK_TO_FSUB = InlineKeyboardMarkup(
    [[InlineKeyboardButton("⬅️ Force Sub menu", callback_data="adm#fsub")]]
)

# admin user_id -> time when the "waiting for a channel" state expires
_pending = {}

# (chat_id, user_id) -> expiration timestamp for verified channel members
_membership_cache: OrderedDict[tuple[int, int], float] = OrderedDict()
_bot_id_cache: dict[int, int] = {}


# ---------- admin "waiting for input" state ----------

def start_pending(user_id):
    _pending[user_id] = time.time() + PENDING_TTL


def clear_pending(user_id):
    _pending.pop(user_id, None)


def is_awaiting_channel(user_id):
    expires = _pending.get(user_id)
    if expires is None:
        return False
    if time.time() > expires:
        _pending.pop(user_id, None)
        return False
    return True


# ---------- parsing ----------

def parse_reference(text):
    """
    Turn admin input into a chat id (int) or '@username'.
    Returns None if the text is not a recognisable channel reference.
    """
    text = (text or "").strip()
    if re.fullmatch(r"-\d+", text):
        return int(text)
    match = re.fullmatch(r"(?:https?://)?(?:t\.me|telegram\.me)/([A-Za-z0-9_]{5,})/?", text)
    if match:
        return f"@{match.group(1)}"
    if re.fullmatch(r"@[A-Za-z0-9_]{5,}", text):
        return text
    return None


# ---------- membership checks (user side) ----------

def _is_cached_member(chat_id: int, user_id: int) -> bool:
    key = (chat_id, user_id)
    expires = _membership_cache.get(key)
    if expires is None:
        return False
    if time.monotonic() >= expires:
        _membership_cache.pop(key, None)
        return False
    _membership_cache.move_to_end(key)
    return True


def _cache_member(chat_id: int, user_id: int) -> None:
    key = (chat_id, user_id)
    _membership_cache[key] = time.monotonic() + _MEMBERSHIP_TTL
    _membership_cache.move_to_end(key)
    if len(_membership_cache) > _MAX_MEMBERSHIP_CACHE:
        _membership_cache.popitem(last=False)


def _clear_channel_membership_cache(chat_id: int) -> None:
    stale = [k for k in _membership_cache if k[0] == chat_id]
    for k in stale:
        _membership_cache.pop(k, None)


async def _get_bot_id(client) -> int:
    cid = id(client)
    bot_id = _bot_id_cache.get(cid)
    if bot_id is None:
        me = await client.get_me()
        bot_id = me.id
        _bot_id_cache[cid] = bot_id
    return bot_id


async def _is_member(client, chat_id, user_id, force_refresh: bool = False):
    if not force_refresh and _is_cached_member(chat_id, user_id):
        return True

    for attempt in range(2):
        try:
            member = await client.get_chat_member(chat_id, user_id)
            is_joined = member.status not in NOT_JOINED
            if is_joined:
                _cache_member(chat_id, user_id)
            else:
                _membership_cache.pop((chat_id, user_id), None)
            return is_joined
        except UserNotParticipant:
            _membership_cache.pop((chat_id, user_id), None)
            return False
        except FloodWait as exc:
            if attempt == 0 and exc.value <= 10:
                await asyncio.sleep(exc.value + 0.5)
                continue
            raise


async def get_missing_channels(client, user_id, force_refresh: bool = False):
    """
    Return the force-sub channels the user has not joined.
    If a channel cannot be checked (e.g. the bot was removed from it), that
    channel is skipped and logged, so one broken channel can't lock everyone out.
    """
    channels = await get_fsub_channels()
    if not channels:
        return []

    missing = []
    for ch in channels:
        try:
            if not await _is_member(client, ch['chat_id'], user_id, force_refresh=force_refresh):
                missing.append(ch)
        except Exception as e:
            log.warning("Force-sub check failed for %s: %s", ch.get('chat_id'), e)
    return missing


def _channel_link(ch):
    if ch.get('username'):
        return f"https://t.me/{ch['username']}"
    return ch.get('invite_link')


async def require_subscription(client, user_id, retry_callback: str = "fsubchk"):
    """
    True if the user may continue. Otherwise sends the join prompt and returns False.
    Admins always pass so they can test the bot.
    """
    if user_id == config.ADMIN_ID:
        return True

    missing = await get_missing_channels(client, user_id)
    if not missing:
        return True

    rows = []
    for ch in missing:
        link = _channel_link(ch)
        if link:
            title = (ch.get('title') or 'channel')[:30]
            rows.append([InlineKeyboardButton(f"📢 Join {title}", url=link)])
    rows.append([InlineKeyboardButton("✅ I've Joined", callback_data=retry_callback)])

    try:
        await client.send_message(
            user_id,
            "🛑 **Access Denied!**\n\nJoin the channel(s) below to use this bot, then tap **I've Joined**.",
            reply_markup=InlineKeyboardMarkup(rows),
        )
    except (UserIsBlocked, InputUserDeactivated, PeerIdInvalid):
        pass
    except FloodWait as exc:
        if exc.value <= 5:
            await asyncio.sleep(exc.value + 0.5)
            try:
                await client.send_message(
                    user_id,
                    "🛑 **Access Denied!**\n\nJoin the channel(s) below to use this bot, then tap **I've Joined**.",
                    reply_markup=InlineKeyboardMarkup(rows),
                )
            except Exception:
                pass
    except Exception as exc:
        log.warning("Failed to send force-sub prompt to %s: %s", user_id, exc)
    return False


async def recheck_subscription(client, query):
    """Handles the "I've Joined" button."""
    if not query.from_user:
        return
    missing = await get_missing_channels(client, query.from_user.id, force_refresh=True)
    if missing:
        try:
            return await query.answer("❌ You haven't joined all the required channels yet.", show_alert=True)
        except Exception:
            return

    try:
        await query.answer("✅ Verified! You can use the bot now.")
    except Exception:
        pass

    data = query.data or ""
    if data.startswith("fsubchk#file#"):
        token = data.split("#", 2)[2]
        link_doc = await get_share_link(token)
        if not link_doc:
            try:
                await query.message.edit_text("❌ This share link is invalid or has been revoked.")
            except Exception:
                pass
            return
        try:
            await query.message.edit_text("✅ Verified! Sending your file...")
        except Exception:
            pass
        status = await deliver_file(client, query.from_user.id, link_doc)
        if status in ("deleted", "failed"):
            try:
                await query.message.reply("❌ Failed to deliver this file. Contact admin.")
            except Exception:
                pass
        elif status == "flood_wait":
            try:
                await query.message.reply("⏳ High traffic right now. Please tap the link again in a few seconds.")
            except Exception:
                pass
        return

    try:
        await query.message.edit_text("✅ Thanks for joining! Send your search again.")
    except Exception:
        pass


# ---------- admin side: add / remove / check ----------

async def add_channel(client, ref, added_by):
    """
    Validate a channel reference (id, @username) and save it.
    Returns (ok, message_text).
    """
    try:
        chat = await client.get_chat(ref)
    except Exception as e:
        log.warning("get_chat(%s) failed: %s", ref, e)
        return False, (
            "❌ Couldn't find that chat. Check the ID or username, and make sure "
            "the bot has been added to the channel."
        )

    if chat.type not in (ChatType.CHANNEL, ChatType.SUPERGROUP):
        return False, "❌ That is not a channel or supergroup."

    try:
        bot_id = await _get_bot_id(client)
        member = await client.get_chat_member(chat.id, bot_id)
        bot_is_admin = member.status in ADMIN_STATUSES
    except Exception as e:
        log.warning("Admin check failed for %s: %s", chat.id, e)
        bot_is_admin = False

    if not bot_is_admin:
        return False, "❌ The bot must be an **admin** in that channel. Add it as admin, then try again."

    if chat.username:
        link = f"https://t.me/{chat.username}"
    else:
        try:
            link = chat.invite_link or await client.export_chat_invite_link(chat.id)
        except Exception as e:
            log.warning("Invite link failed for %s: %s", chat.id, e)
            return False, (
                "❌ Couldn't get an invite link for this private channel. Give the bot "
                "the **Invite Users via Link** permission and try again."
            )

    await save_fsub_channel({
        'chat_id': chat.id,
        'title': chat.title,
        'username': chat.username,
        'invite_link': link,
        'added_by': added_by,
    })
    _clear_channel_membership_cache(chat.id)
    return True, f"✅ **{chat.title}** is now a force-subscribe channel."


async def remove_channel(ref):
    """ref is a chat id (int) or '@username'. Returns the removed channel's title, or None."""
    for ch in await get_fsub_channels():
        if isinstance(ref, int):
            hit = ch['chat_id'] == ref
        else:
            hit = (ch.get('username') or '').lower() == ref[1:].lower()
        if hit:
            await delete_fsub_channel(ch['chat_id'])
            _clear_channel_membership_cache(ch['chat_id'])
            return ch.get('title') or str(ch['chat_id'])
    return None


async def diagnose_channel(client, ch):
    """Short status line for the admin's 'Check access' view."""
    try:
        bot_id = await _get_bot_id(client)
        member = await client.get_chat_member(ch['chat_id'], bot_id)
    except Exception as e:
        return f"❌ can't read this channel ({e.__class__.__name__})"
    if member.status in ADMIN_STATUSES:
        return "✅ OK"
    return "⚠️ bot is not an admin, so this channel is not being enforced"


async def handle_channel_input(client, message):
    """Called by the admin panel while it is waiting for a channel."""
    user_id = message.from_user.id
    if message.forward_from_chat:
        ref = message.forward_from_chat.id
    else:
        ref = parse_reference(message.text)

    if ref is None:
        start_pending(user_id)
        return await message.reply(
            "❌ Send a channel ID like `-1001234567890`, an @username, a t.me link, "
            "or forward a post from the channel. Send /cancel to stop.",
            quote=True,
        )

    ok, text = await add_channel(client, ref, user_id)
    if ok:
        clear_pending(user_id)
    else:
        # Keep waiting: the admin can fix the problem (e.g. make the bot admin) and resend
        start_pending(user_id)
    await message.reply(text, reply_markup=BACK_TO_FSUB, quote=True)
