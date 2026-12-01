from pyrogram import Client, filters
from pyrogram.errors import UserNotParticipant
from pyrogram.types import InlineKeyboardMarkup, InlineKeyboardButton

# Replace with your actual channel ID (must start with -100) or @username
FORCE_SUB_CHANNEL = -1001234567890 

async def check_fsub(client, message):
    """
    Helper function to check if a user is in the required channel.
    Returns True if subscribed, False otherwise.
    """
    # Skip the check if no channel is set
    if not FORCE_SUB_CHANNEL:
        return True
    
    try:
        # Attempt to get the user's member status in the channel
        await client.get_chat_member(FORCE_SUB_CHANNEL, message.from_user.id)
        return True
    
    except UserNotParticipant:
        # If the user is not a participant, get the channel link and ask them to join
        try:
            chat = await client.get_chat(FORCE_SUB_CHANNEL)
            invite_link = chat.invite_link or chat.username
            
            # Format the link correctly if it's a public username
            if not invite_link.startswith("http"):
                invite_link = f"https://t.me/{invite_link}"
                
            await message.reply_text(
                "🛑 **Access Denied!**\n\nYou must join our updates channel to use this bot. Click the button below to join, then try again.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("📢 Join Channel to Use Bot", url=invite_link)]
                ])
            )
        except Exception as e:
            print(f"Error fetching channel link: {e}")
            
        return False
        
    except Exception as e:
        # Failsafe for other errors (e.g., bot is not admin in the channel)
        print(f"Force Sub Error: {e}")
        return True

# --- How to use it in your message handler ---

@Client.on_message(filters.private & filters.text)
async def my_bot_handler(client, message):
    
    # 1. Check Force Subscribe first
    is_subscribed = await check_fsub(client, message)
    if not is_subscribed:
        # Stop processing the message if they haven't joined
        return 

    # 2. If they are subscribed, the bot continues normal operations
    await message.reply_text("✅ You are subscribed! Processing your request...")
    # (Add your file fetching/filter logic here)
