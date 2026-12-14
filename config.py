import os
from dotenv import load_dotenv

load_dotenv()


def _env_int(name: str, default: int = 0) -> int:
    raw = os.environ.get(name, "")
    if raw is None or not str(raw).strip():
        return default
    try:
        return int(str(raw).strip())
    except ValueError:
        return default


API_ID = _env_int("API_ID", 0)
API_HASH = os.environ.get("API_HASH", "").strip()
BOT_TOKEN = os.environ.get("BOT_TOKEN", "").strip()
ADMIN_ID = _env_int("ADMIN_ID", 0)
DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
CHANNEL_ID = _env_int("CHANNEL_ID", 0)
SESSION_STRING = os.environ.get("SESSION_STRING", "").strip()
BOT_NAME = os.environ.get("BOT_NAME", "Auto Filter Bot").strip() or "Auto Filter Bot"
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").strip().upper() or "INFO"

# Cap inline result buttons per page to 10 (Telegram allows max 100 buttons total).
RESULTS_PER_PAGE = min(max(_env_int("RESULTS_PER_PAGE", 10), 1), 10)

# Maximum results fetched/cached per search query (keeps 8.5L+ DB queries fast).
MAX_SEARCH_RESULTS = min(max(_env_int("MAX_SEARCH_RESULTS", 200), 20), 500)

# Server-side MongoDB query timeout in milliseconds.
SEARCH_TIMEOUT_MS = min(max(_env_int("SEARCH_TIMEOUT_MS", 5000), 1000), 30000)

# Pyrogram worker count (avoid spawning excessive workers on container host CPU counts).
WORKERS = min(max(_env_int("WORKERS", 16), 4), 32)

# Auto-delete search panel & expire search session after N seconds (default 300s = 5 min; 0 disables).
SEARCH_PANEL_TTL = max(_env_int("SEARCH_PANEL_TTL", 300), 0)
