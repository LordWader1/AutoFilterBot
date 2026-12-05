from pyrogram import Client, idle
import config
from database import init_db
import asyncio
import logging

logging.basicConfig(level=logging.INFO)

async def set_command_menu(app):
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
            BotCommand("broadcast", "Broadcast the replied message"),
        ]
        await app.set_bot_commands(user_cmds)
        if config.ADMIN_ID:
            await app.set_bot_commands(admin_cmds, scope=BotCommandScopeChat(chat_id=config.ADMIN_ID))
    except Exception as e:
        logging.warning(f"Could not set bot command menu: {e}")

async def main():
    await init_db()
    
    app = Client(
        "AutoFilterBot",
        api_id=config.API_ID,
        api_hash=config.API_HASH,
        bot_token=config.BOT_TOKEN,
        plugins=dict(root="handlers")
    )
    
    await app.start()
    logging.info(f"Bot Started as @{(await app.get_me()).username}")
    await set_command_menu(app)
    
    if config.SESSION_STRING:
        user_app = Client(
            "UserBot",
            api_id=config.API_ID,
            api_hash=config.API_HASH,
            session_string=config.SESSION_STRING
        )
        await user_app.start()
        logging.info("User Session Started")
        
    await idle()
    
    await app.stop()
    if config.SESSION_STRING:
        await user_app.stop()

if __name__ == "__main__":
    asyncio.run(main())
