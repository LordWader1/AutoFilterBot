import asyncio
import logging
import time

from pyrogram.errors import FloodWait, MessageNotModified

import config
from database import save_file

log = logging.getLogger(__name__)


async def _safe_edit(status_message, text: str) -> None:
    try:
        await status_message.edit(text)
    except MessageNotModified:
        pass
    except FloodWait as exc:
        if exc.value <= 15:
            await asyncio.sleep(exc.value + 0.5)
            try:
                await status_message.edit(text)
            except Exception:
                pass
    except Exception:
        pass


async def index_channel_history(client, status_message):
    if not config.CHANNEL_ID:
        return await _safe_edit(status_message, "❌ **CHANNEL_ID is not configured.**")

    count = 0
    last_edit = time.monotonic()
    await _safe_edit(status_message, "⏳ **Indexing started... Please wait.**")

    try:
        async for message in client.get_chat_history(config.CHANNEL_ID):
            saved = await save_file(message)
            if saved:
                count += 1
                now = time.monotonic()
                if count % 200 == 0 and (now - last_edit) >= 5.0:
                    last_edit = now
                    await _safe_edit(
                        status_message,
                        f"⏳ **Indexing in progress...**\nIndexed **{count}** files so far.",
                    )

        await _safe_edit(
            status_message,
            f"✅ **Indexing Complete!**\nSuccessfully indexed **{count}** files.",
        )
    except Exception as exc:
        log.exception("Error during channel indexing")
        await _safe_edit(status_message, f"❌ **Error during indexing:**\n`{exc}`")
