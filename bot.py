import asyncio
import logging

from pyrogram import Client, idle

import config
from database import close_db, init_db
from search import stop_panel_cleanup

log_level = getattr(logging, config.LOG_LEVEL, logging.INFO)
logging.basicConfig(
    level=log_level,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger(__name__)


async def set_command_menu(app: Client) -> None:
    """Fill Telegram's '/' command menu. Admin commands are shown only to ADMIN_ID."""
    try:
        # Imported here so an API mismatch can't stop the bot from starting
        from pyrogram.types import BotCommand, BotCommandScopeChat

        user_cmds = [
            BotCommand("start", "Start the bot"),
            BotCommand("help", "How to use the bot"),
        ]
        admin_cmds = user_cmds + [
            BotCommand("panel", "Open the admin panel"),
            BotCommand("fsub", "Manage force-subscribe channels"),
            BotCommand("addfsub", "Add a force-subscribe channel"),
            BotCommand("delfsub", "Remove a force-subscribe channel"),
            BotCommand("stats", "Bot statistics"),
            BotCommand("users", "Total registered users"),
            BotCommand("clearcache", "Clear search caches"),
            BotCommand("link", "Generate a shareable file link"),
            BotCommand("dellink", "Revoke a shareable file link"),
            BotCommand("broadcast", "Broadcast the replied message"),
        ]
        await app.set_bot_commands(user_cmds)
        if config.ADMIN_ID:
            await app.set_bot_commands(
                admin_cmds,
                scope=BotCommandScopeChat(chat_id=config.ADMIN_ID),
            )
    except Exception as exc:
        log.warning("Could not set bot command menu: %s", exc)


async def warmup_channel_peer(app: Client) -> None:
    """Best-effort channel peer lookup; Bot API copy fallback handles Heroku cold starts."""
    if not config.CHANNEL_ID:
        return
    try:
        await app.get_chat(config.CHANNEL_ID)
        log.info("Channel peer %s warmed up.", config.CHANNEL_ID)
    except Exception as exc:
        log.info(
            "Channel peer %s not cached yet (%s); using file_id / Bot API fallback until next channel post.",
            config.CHANNEL_ID,
            exc,
        )


async def main() -> None:
    missing = [
        name
        for name, val in (
            ("API_ID", config.API_ID),
            ("API_HASH", config.API_HASH),
            ("BOT_TOKEN", config.BOT_TOKEN),
            ("DATABASE_URL", config.DATABASE_URL),
        )
        if not val
    ]
    if missing:
        raise RuntimeError(f"Missing required configuration variable(s): {', '.join(missing)}")

    await init_db()

    app = Client(
        "AutoFilterBot",
        api_id=config.API_ID,
        api_hash=config.API_HASH,
        bot_token=config.BOT_TOKEN,
        workers=config.WORKERS,
        sleep_threshold=15,
        plugins=dict(root="handlers"),
    )
    app.user_client = None

    user_app = None
    await app.start()
    try:
        me = await app.get_me()
        log.info("Bot Started as @%s (workers=%s)", me.username, config.WORKERS)
        await set_command_menu(app)
        await warmup_channel_peer(app)

        if config.SESSION_STRING:
            try:
                user_app = Client(
                    "UserBot",
                    api_id=config.API_ID,
                    api_hash=config.API_HASH,
                    session_string=config.SESSION_STRING,
                    in_memory=True,
                )
                await user_app.start()
                app.user_client = user_app
                log.info("User Session Started")
            except Exception as exc:
                log.warning("Failed to start optional UserBot session: %s", exc)
                user_app = None

        await idle()
    finally:
        await stop_panel_cleanup()
        if user_app is not None:
            try:
                await user_app.stop()
            except Exception:
                pass
        try:
            await app.stop()
        except Exception:
            pass
        await close_db()


if __name__ == "__main__":
    asyncio.run(main())
