import asyncio
from collections import OrderedDict
import datetime
import logging
import secrets
import time

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorClient
from pymongo.errors import DuplicateKeyError, OperationFailure

import config

log = logging.getLogger(__name__)

client = AsyncIOMotorClient(
    config.DATABASE_URL or "mongodb://localhost:27017",
    maxPoolSize=50,
    minPoolSize=5,
    serverSelectionTimeoutMS=10000,
    connectTimeoutMS=10000,
    socketTimeoutMS=15000,
    retryWrites=True,
)
db = client["autofilter_bot"]

files_col = db["files"]
users_col = db["users"]
queries_col = db["queries"]
fsub_col = db["fsub_channels"]
share_links_col = db["share_links"]

# Text search availability flag (updated at startup or when background index finishes)
_text_index_ready = False
_index_build_task = None

# Bounded LRU set of known user_ids to avoid redundant MongoDB writes on every message
_MAX_KNOWN_USERS = 20000
_known_users: OrderedDict[int, None] = OrderedDict()

# Short-TTL in-memory cache for force-subscribe channels
_FSUB_CACHE_TTL = 60.0
_fsub_cache = None
_fsub_cache_expires = 0.0

# Bounded TTL cache for viral admin-shared file links
_SHARE_CACHE_TTL = 120.0
_MAX_SHARE_CACHE = 500
_share_cache: OrderedDict[str, tuple[dict, float]] = OrderedDict()


def is_text_search_ready() -> bool:
    return _text_index_ready


def set_text_search_ready(ready: bool) -> None:
    global _text_index_ready
    _text_index_ready = bool(ready)


def _remember_user(user_id: int) -> None:
    if user_id in _known_users:
        _known_users.move_to_end(user_id)
        return
    _known_users[user_id] = None
    if len(_known_users) > _MAX_KNOWN_USERS:
        _known_users.popitem(last=False)


async def _safe_create_index(collection, keys, **kwargs):
    try:
        return await collection.create_index(keys, **kwargs)
    except (OperationFailure, DuplicateKeyError) as exc:
        log.warning("Index creation skipped on %s (%s): %s", collection.name, keys, exc)
        return None


async def _poll_for_ready_text_index(max_checks: int = 15, interval: float = 20.0) -> bool:
    """Poll MongoDB index metadata in case an index build continued server-side."""
    for _ in range(max_checks):
        await asyncio.sleep(interval)
        try:
            idx_info = await files_col.index_information()
        except Exception:
            continue
        name, covers_file_name = _find_text_index(idx_info)
        if name and covers_file_name:
            return True
    return False


async def _ensure_text_search_index(old_text_index: str | None = None) -> None:
    global _text_index_ready
    idx_client = None
    try:
        if old_text_index:
            try:
                await files_col.drop_index(old_text_index)
                log.info("Dropped legacy text index '%s'", old_text_index)
            except Exception as exc:
                log.warning("Could not drop legacy text index '%s': %s", old_text_index, exc)

        log.info("Building background text index on files(file_name, caption)...")
        idx_client = AsyncIOMotorClient(
            config.DATABASE_URL,
            maxPoolSize=2,
            serverSelectionTimeoutMS=15000,
            connectTimeoutMS=15000,
            socketTimeoutMS=600000,
        )
        idx_col = idx_client["autofilter_bot"]["files"]
        await idx_col.create_index(
            [("file_name", "text"), ("caption", "text")],
            default_language="none",
            language_override="__text_lang",
            name="file_name_caption_text",
        )
        _text_index_ready = True
        log.info("Background text index 'file_name_caption_text' is ready.")
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        msg = str(exc).lower()
        if any(
            token in msg
            for token in ("timed out", "timeout", "already in progress", "already being built", "equivalent index", "indexbuild")
        ):
            log.warning(
                "Text index build is still running or timed out on socket (%s); checking server completion in background.",
                exc,
            )
            if await _poll_for_ready_text_index():
                _text_index_ready = True
                log.info("Background text index 'file_name_caption_text' is ready.")
                return
        log.warning("Background text index creation failed (continuing with regex fallback): %s", exc)
    finally:
        if idx_client is not None:
            try:
                idx_client.close()
            except Exception:
                pass


def _find_text_index(index_info: dict) -> tuple[str | None, bool]:
    """Return (index_name, covers_file_name) for any existing text index."""
    for name, info in index_info.items():
        keys = info.get("key", [])
        weights = info.get("weights", {})
        is_text = bool(weights) or any(v == "text" for _, v in keys)
        if is_text:
            return name, ("file_name" in weights)
    return None, False


def _has_index_prefix(index_info: dict, field: str) -> bool:
    for info in index_info.values():
        keys = info.get("key", [])
        if keys and keys[0][0] == field:
            return True
    return False


async def init_db():
    global _text_index_ready, _index_build_task

    if not config.DATABASE_URL:
        raise RuntimeError("DATABASE_URL is not configured.")

    # Verify MongoDB connectivity early
    await client.admin.command("ping")

    idx_info = await files_col.index_information()

    if not _has_index_prefix(idx_info, "file_name"):
        await _safe_create_index(files_col, [("file_name", 1)])

    if not _has_index_prefix(idx_info, "message_id"):
        await _safe_create_index(files_col, [("message_id", 1)])
        if not _has_index_prefix(idx_info, "channel_id"):
            await _safe_create_index(files_col, [("channel_id", 1), ("message_id", 1)])

    text_idx_name, covers_file_name = _find_text_index(idx_info)
    if text_idx_name and covers_file_name:
        _text_index_ready = True
        log.info("Using existing text search index '%s'.", text_idx_name)
    else:
        _text_index_ready = False
        _index_build_task = asyncio.create_task(_ensure_text_search_index(text_idx_name))

    # Users index
    users_idx = await users_col.index_information()
    if not _has_index_prefix(users_idx, "user_id"):
        res = await _safe_create_index(users_col, [("user_id", 1)], unique=True)
        if res is None:
            await _safe_create_index(users_col, [("user_id", 1)])

    # TTL index for search session queries
    queries_idx = await queries_col.index_information()
    if not _has_index_prefix(queries_idx, "expireAt"):
        await _safe_create_index(queries_col, [("expireAt", 1)], expireAfterSeconds=86400)


async def close_db():
    global _index_build_task
    if _index_build_task and not _index_build_task.done():
        _index_build_task.cancel()
        try:
            await _index_build_task
        except asyncio.CancelledError:
            pass
    client.close()


async def add_user(user_id: int):
    if user_id in _known_users:
        _known_users.move_to_end(user_id)
        return
    await users_col.update_one(
        {"user_id": user_id},
        {"$set": {"user_id": user_id}},
        upsert=True,
    )
    _remember_user(user_id)


async def total_users() -> int:
    try:
        return await users_col.estimated_document_count()
    except Exception:
        return await users_col.count_documents({})


async def total_files() -> int:
    try:
        return await files_col.estimated_document_count()
    except Exception:
        return await files_col.count_documents({})


def extract_media_doc(message) -> dict | None:
    media = (
        message.document
        or message.video
        or message.audio
        or message.animation
        or message.photo
    )
    if not media:
        return None

    if message.photo:
        media = message.photo[-1] if isinstance(message.photo, list) else message.photo
        file_name = f"Photo_{message.id}.jpg"
        file_type = "photo"
    else:
        file_name = getattr(media, "file_name", None) or f"File_{message.id}"
        file_type = media.__class__.__name__.lower()

    file_size = getattr(media, "file_size", 0) or 0
    caption = message.caption or ""

    return {
        "message_id": message.id,
        "channel_id": message.chat.id,
        "file_name": file_name,
        "caption": caption,
        "file_id": media.file_id,
        "file_type": file_type,
        "file_size": file_size,
    }


async def save_file(message) -> bool:
    doc = extract_media_doc(message)
    if not doc:
        return False

    try:
        await files_col.update_one(
            {"channel_id": doc["channel_id"], "message_id": doc["message_id"]},
            {"$set": doc},
            upsert=True,
        )
    except DuplicateKeyError:
        # Fallback when legacy unique index exists on message_id alone
        await files_col.update_one(
            {"message_id": doc["message_id"]},
            {"$set": doc},
            upsert=True,
        )
    return True


def _cache_share_doc(token: str, doc: dict) -> None:
    _share_cache[token] = (doc, time.monotonic() + _SHARE_CACHE_TTL)
    _share_cache.move_to_end(token)
    if len(_share_cache) > _MAX_SHARE_CACHE:
        _share_cache.popitem(last=False)


async def create_share_link(file_doc: dict, created_by: int) -> str:
    token = secrets.token_urlsafe(9)
    link_doc = {
        "_id": token,
        "file_id": file_doc.get("file_id"),
        "file_type": file_doc.get("file_type") or "",
        "file_name": file_doc.get("file_name") or f"File_{file_doc.get('message_id', '')}",
        "file_size": file_doc.get("file_size", 0) or 0,
        "caption": file_doc.get("caption") or "",
        "channel_id": file_doc.get("channel_id"),
        "message_id": file_doc.get("message_id"),
        "created_by": created_by,
        "created_at": datetime.datetime.now(datetime.timezone.utc),
    }
    await share_links_col.insert_one(link_doc)
    _cache_share_doc(token, link_doc)
    return token


async def get_share_link(token: str) -> dict | None:
    if not token or len(token) > 64:
        return None
    cached = _share_cache.get(token)
    if cached is not None:
        doc, expires_at = cached
        if time.monotonic() < expires_at:
            _share_cache.move_to_end(token)
            return doc
        _share_cache.pop(token, None)

    doc = await share_links_col.find_one({"_id": token})
    if doc:
        _cache_share_doc(token, doc)
    return doc


async def delete_share_link(token: str) -> bool:
    _share_cache.pop(token, None)
    res = await share_links_col.delete_one({"_id": token})
    return bool(res.deleted_count)


async def get_file_by_id(raw_id, id_kind: str = "id"):
    if id_kind == "id":
        if isinstance(raw_id, ObjectId):
            query_id = raw_id
        elif ObjectId.is_valid(str(raw_id)):
            query_id = ObjectId(str(raw_id))
        else:
            return None
    elif id_kind == "i":
        try:
            query_id = int(raw_id)
        except (TypeError, ValueError):
            return None
    else:
        query_id = str(raw_id)
    return await files_col.find_one({"_id": query_id})


async def get_file_by_message(message_id: int, channel_id: int | None = None):
    if channel_id:
        doc = await files_col.find_one({"channel_id": channel_id, "message_id": message_id})
        if doc:
            return doc
    return await files_col.find_one({"message_id": message_id})


async def delete_file(message_id: int, doc_id=None, channel_id: int | None = None):
    if doc_id is not None:
        await files_col.delete_one({"_id": doc_id})
        return
    if channel_id:
        res = await files_col.delete_one({"channel_id": channel_id, "message_id": message_id})
        if res.deleted_count:
            return
    await files_col.delete_one({"message_id": message_id})


def invalidate_fsub_cache() -> None:
    global _fsub_cache, _fsub_cache_expires
    _fsub_cache = None
    _fsub_cache_expires = 0.0


async def get_fsub_channels():
    global _fsub_cache, _fsub_cache_expires
    now = time.monotonic()
    if _fsub_cache is not None and now < _fsub_cache_expires:
        return list(_fsub_cache)

    channels = await fsub_col.find({}).to_list(length=None)
    _fsub_cache = channels
    _fsub_cache_expires = now + _FSUB_CACHE_TTL
    return list(channels)


async def save_fsub_channel(doc):
    await fsub_col.update_one({"_id": doc["chat_id"]}, {"$set": doc}, upsert=True)
    invalidate_fsub_cache()


async def delete_fsub_channel(chat_id):
    await fsub_col.delete_one({"_id": chat_id})
    invalidate_fsub_cache()
