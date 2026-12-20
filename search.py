import asyncio
from collections import OrderedDict
import datetime
import logging
import math
import re
import time

from bson import ObjectId
from pyrogram.errors import FloodWait
from pymongo.errors import ExecutionTimeout, OperationFailure

import config
from database import files_col, is_text_search_ready, queries_col, set_text_search_ready

log = logging.getLogger(__name__)

_MISSING = object()
_MAX_QUERY_LEN = 120
_MAX_WORDS = 8
_HIT_TTL = 300.0
_MISS_TTL = 90.0
_QUERY_SESSION_TTL = float(config.SEARCH_PANEL_TTL + 60) if config.SEARCH_PANEL_TTL > 0 else 3600.0
_PROJECTION = {"_id": 1, "message_id": 1, "channel_id": 1, "file_name": 1, "file_size": 1}
_MAX_PENDING_CLEANUPS = 20000


class SearchBusyError(Exception):
    """Raised when too many unindexed regex scans are concurrently queued."""


class SearchTimeoutError(Exception):
    """Raised when a MongoDB search query exceeds the server timeout."""


class TTLCache:
    """Bounded LRU cache with per-entry TTL."""

    def __init__(self, maxsize: int = 1500):
        self.maxsize = maxsize
        self._data: OrderedDict[str, tuple[object, float]] = OrderedDict()

    def get(self, key: str):
        entry = self._data.get(key)
        if entry is None:
            return _MISSING
        value, expires_at = entry
        if time.monotonic() >= expires_at:
            self._data.pop(key, None)
            return _MISSING
        self._data.move_to_end(key)
        return value

    def set(self, key: str, value, ttl: float) -> None:
        expires_at = time.monotonic() + ttl
        self._data[key] = (value, expires_at)
        self._data.move_to_end(key)
        while len(self._data) > self.maxsize:
            self._data.popitem(last=False)

    def clear(self) -> None:
        self._data.clear()


_search_cache = TTLCache(maxsize=1500)
_query_cache = TTLCache(maxsize=2500)
_in_flight: dict[str, asyncio.Future] = {}
_regex_semaphore = asyncio.Semaphore(3)
_regex_waiters = 0


def format_size(size_bytes) -> str:
    try:
        size = float(size_bytes)
    except (TypeError, ValueError):
        return "0B"
    if size <= 0 or math.isnan(size) or math.isinf(size):
        return "0B"
    size_name = ("B", "KB", "MB", "GB", "TB", "PB")
    i = min(int(math.floor(math.log(size, 1024))), len(size_name) - 1)
    p = math.pow(1024, i)
    s = round(size / p, 2)
    return f"{s} {size_name[i]}"


def normalize_words(query: str) -> list[str]:
    cleaned = (query or "").strip()[:_MAX_QUERY_LEN]
    return [w for w in cleaned.split() if w][:_MAX_WORDS]


def clear_search_caches() -> None:
    _search_cache.clear()
    _query_cache.clear()


async def _run_text_search(words: list[str], fetch_limit: int) -> list[dict] | None:
    clean_terms = []
    for word in words:
        term = word.replace('"', "").strip()
        if term:
            clean_terms.append(f'"{term}"')
    if not clean_terms:
        return []

    text_expr = " ".join(clean_terms)
    text_timeout_ms = min(config.SEARCH_TIMEOUT_MS, 2500)
    try:
        cursor = (
            files_col.find({"$text": {"$search": text_expr}}, _PROJECTION)
            .sort([("message_id", -1)])
            .limit(fetch_limit)
            .max_time_ms(text_timeout_ms)
        )
        return await cursor.to_list(length=fetch_limit)
    except ExecutionTimeout as exc:
        log.warning("MongoDB $text search timed out for '%s'; falling back to reverse index scan: %s", text_expr, exc)
        return None
    except OperationFailure as exc:
        msg = str(exc).lower()
        if "sort" in msg or "memory limit" in msg:
            log.warning("MongoDB $text sort hit memory limit for '%s'; falling back to reverse index scan.", text_expr)
            return None
        # e.g., text index missing or dropped externally
        log.warning("MongoDB $text search unavailable (%s); falling back to regex.", exc)
        set_text_search_ready(False)
        return None


async def _run_regex_search(words: list[str], fetch_limit: int, allow_load_shed: bool = True) -> list[dict]:
    global _regex_waiters

    # If fast $text index already checked and regex queue is saturated, shed load gracefully
    if allow_load_shed and is_text_search_ready() and _regex_waiters >= 4:
        return []

    if _regex_waiters >= 12:
        raise SearchBusyError("Too many concurrent regex searches.")

    regex_queries = [
        {
            "$or": [
                {"file_name": {"$regex": re.escape(w), "$options": "i"}},
                {"caption": {"$regex": re.escape(w), "$options": "i"}},
            ]
        }
        for w in words
    ]
    db_query = {"$and": regex_queries} if len(regex_queries) > 1 else regex_queries[0]

    _regex_waiters += 1
    acquired = False
    try:
        await asyncio.wait_for(_regex_semaphore.acquire(), timeout=3.0)
        acquired = True
        cursor = (
            files_col.find(db_query, _PROJECTION)
            .sort([("message_id", -1)])
            .limit(fetch_limit)
            .max_time_ms(config.SEARCH_TIMEOUT_MS)
        )
        return await cursor.to_list(length=fetch_limit)
    except asyncio.TimeoutError as exc:
        raise SearchBusyError("Search queue is busy right now.") from exc
    except ExecutionTimeout as exc:
        log.warning("MongoDB regex search timed out for words=%s: %s", words, exc)
        raise SearchTimeoutError("Search timed out.") from exc
    finally:
        _regex_waiters = max(0, _regex_waiters - 1)
        if acquired:
            _regex_semaphore.release()


async def _execute_search(words: list[str]) -> tuple[list[dict], bool]:
    limit = config.MAX_SEARCH_RESULTS
    fetch_limit = limit + 1
    text_fallback_only = False

    if is_text_search_ready():
        docs = await _run_text_search(words, fetch_limit)
        if docs is not None and len(docs) > 0:
            return docs[:limit], len(docs) > limit
        text_fallback_only = docs is None
        if docs is not None and len(docs) == 0:
            # $text already found 0 matches; run regex bonus check but don't fail user on timeout/load
            try:
                docs = await _run_regex_search(words, fetch_limit, allow_load_shed=True)
            except (SearchBusyError, SearchTimeoutError):
                return [], False
            return docs[:limit], len(docs) > limit

    docs = await _run_regex_search(words, fetch_limit, allow_load_shed=not text_fallback_only)
    return docs[:limit], len(docs) > limit


async def search_query_items(query: str) -> tuple[list[dict], bool]:
    words = normalize_words(query)
    if not words:
        return [], False

    cache_key = " ".join(w.lower() for w in words)
    cached = _search_cache.get(cache_key)
    if cached is not _MISSING:
        return cached

    existing_future = _in_flight.get(cache_key)
    if existing_future is not None:
        return await asyncio.shield(existing_future)

    loop = asyncio.get_running_loop()
    fut = loop.create_future()
    _in_flight[cache_key] = fut
    try:
        items, has_more = await _execute_search(words)
        ttl = _HIT_TTL if items else _MISS_TTL
        _search_cache.set(cache_key, (items, has_more), ttl)
        if not fut.done():
            fut.set_result((items, has_more))
        return items, has_more
    except BaseException as exc:
        if not fut.done():
            fut.set_exception(exc)
            fut.exception()
        raise
    finally:
        _in_flight.pop(cache_key, None)


def cache_query_session(query_id: str, query_text: str, items: list[dict], has_more: bool) -> None:
    ttl = float(config.SEARCH_PANEL_TTL + 60) if config.SEARCH_PANEL_TTL > 0 else _QUERY_SESSION_TTL
    _query_cache.set(query_id, (query_text, items, has_more), ttl)


def get_cached_query_session(query_id: str):
    cached = _query_cache.get(query_id)
    if cached is _MISSING:
        return None
    return cached


def remove_query_session(query_id: str) -> None:
    _query_cache._data.pop(query_id, None)


def search_session_expire_at() -> datetime.datetime:
    """Compute MongoDB TTL timestamp aligned with expireAfterSeconds=86400."""
    now = datetime.datetime.now(datetime.timezone.utc)
    if config.SEARCH_PANEL_TTL > 0:
        offset = max(0, 86400 - config.SEARCH_PANEL_TTL)
        return now - datetime.timedelta(seconds=offset)
    return now


# query_id -> (delete_at_monotonic, chat_id, message_id, client)
_pending_cleanups: OrderedDict[str, tuple[float, int, int, object]] = OrderedDict()
_cleanup_task: asyncio.Task | None = None


async def _delete_message_safe(client, chat_id: int, message_id: int) -> None:
    try:
        await client.delete_messages(chat_id, message_id)
    except FloodWait as exc:
        if exc.value <= 15:
            await asyncio.sleep(exc.value + 0.5)
            try:
                await client.delete_messages(chat_id, message_id)
            except Exception:
                pass
    except Exception:
        pass


async def _cleanup_worker() -> None:
    try:
        while _pending_cleanups:
            now = time.monotonic()
            _, (oldest_at, _, _, _) = next(iter(_pending_cleanups.items()))
            if oldest_at > now:
                await asyncio.sleep(min(oldest_at - now, 5.0))
                continue

            expired: list[tuple[str, int, int, object]] = []
            while _pending_cleanups and len(expired) < 50:
                qid, entry = next(iter(_pending_cleanups.items()))
                if entry[0] > now:
                    break
                _pending_cleanups.pop(qid, None)
                expired.append((qid, entry[1], entry[2], entry[3]))

            expired_qids: list[str] = []
            for qid, cid, mid, cli in expired:
                remove_query_session(qid)
                expired_qids.append(qid)
                await _delete_message_safe(cli, cid, mid)
                await asyncio.sleep(0.05)

            if expired_qids:
                try:
                    await queries_col.delete_many({"_id": {"$in": expired_qids}})
                except Exception as exc:
                    log.warning("Failed to delete expired search sessions: %s", exc)
    except asyncio.CancelledError:
        pass


def schedule_panel_cleanup(client, chat_id: int, message_id: int, query_id: str) -> None:
    """Schedule deletion of a search panel message and its session after SEARCH_PANEL_TTL."""
    global _cleanup_task
    if config.SEARCH_PANEL_TTL <= 0 or not chat_id or not message_id:
        return

    delete_at = time.monotonic() + config.SEARCH_PANEL_TTL
    _pending_cleanups[query_id] = (delete_at, chat_id, message_id, client)
    _pending_cleanups.move_to_end(query_id)
    while len(_pending_cleanups) > _MAX_PENDING_CLEANUPS:
        _pending_cleanups.popitem(last=False)

    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return

    if _cleanup_task is None or _cleanup_task.done():
        _cleanup_task = asyncio.create_task(_cleanup_worker())


async def stop_panel_cleanup() -> None:
    global _cleanup_task
    if _cleanup_task and not _cleanup_task.done():
        _cleanup_task.cancel()
        try:
            await _cleanup_task
        except asyncio.CancelledError:
            pass
    _cleanup_task = None
    _pending_cleanups.clear()


def slice_page(items: list[dict], page: int, results_per_page: int) -> tuple[list[dict], int, int]:
    total = len(items)
    total_pages = max(1, math.ceil(total / results_per_page)) if total else 1
    safe_page = min(max(page, 1), total_pages)
    start = (safe_page - 1) * results_per_page
    end = start + results_per_page
    return items[start:end], safe_page, total_pages


async def search_files_paginated(query: str, page: int, results_per_page: int) -> tuple[list[dict], int, bool]:
    items, has_more = await search_query_items(query)
    page_items, _, _ = slice_page(items, page, results_per_page)
    return page_items, len(items), has_more


async def search_files_db(query: str, page: int, results_per_page: int) -> tuple[list[dict], int]:
    page_items, total, _ = await search_files_paginated(query, page, results_per_page)
    return page_items, total


def encode_file_callback(file_doc: dict) -> str:
    """Encode a compact <=64-byte Telegram callback_data key for a file document."""
    doc_id = file_doc.get("_id")
    if doc_id is not None:
        if isinstance(doc_id, ObjectId):
            cb = f"get#id#{doc_id}"
            if len(cb.encode("utf-8")) <= 64:
                return cb
        elif isinstance(doc_id, int):
            cb = f"get#i#{doc_id}"
            if len(cb.encode("utf-8")) <= 64:
                return cb
        elif isinstance(doc_id, str):
            cb = f"get#s#{doc_id}"
            if len(cb.encode("utf-8")) <= 64:
                return cb

    cid = file_doc.get("channel_id")
    mid = file_doc.get("message_id")
    if cid is not None and mid is not None:
        cb = f"get#{cid}#{mid}"
        if len(cb.encode("utf-8")) <= 64:
            return cb
    if mid is not None:
        return f"get#{mid}"[:64]
    return "get#invalid"


def build_search_view(
    query_text: str,
    query_id: str,
    page_items: list[dict],
    page: int,
    total_pages: int,
    total_count: int,
    has_more: bool,
) -> tuple[str, list[list[tuple[str, str]]]]:
    """Build result message text and button rows as (label, callback_data) tuples."""
    rows: list[list[tuple[str, str]]] = []
    for file_doc in page_items:
        raw_name = str(file_doc.get("file_name") or f"File {file_doc.get('message_id', '')}")
        raw_name = " ".join(raw_name.split())
        size = format_size(file_doc.get("file_size", 0))
        prefix = f"[{size}] "
        max_name_len = max(20, 62 - len(prefix))
        if len(raw_name) > max_name_len:
            raw_name = raw_name[: max_name_len - 3] + "..."
        rows.append([(f"{prefix}{raw_name}", encode_file_callback(file_doc))])

    nav_row: list[tuple[str, str]] = []
    if page > 1:
        nav_row.append(("⬅️ Prev", f"prev#{query_id}#{page - 1}"))
    if page < total_pages:
        nav_row.append(("Next ➡️", f"next#{query_id}#{page + 1}"))
    if nav_row:
        rows.append(nav_row)

    safe_query = (query_text or "").replace("`", "'")[:100]
    total_label = f"{total_count}+" if has_more else str(total_count)
    text = (
        f"🔎 **Search Results for:** `{safe_query}`\n"
        f"📄 Page {page} of {total_pages}\n"
        f"🔢 Total files: {total_label}"
    )
    return text, rows
