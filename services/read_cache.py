"""Read-through cache for data that rarely changes, with invalidation on edit (28 Dec 2026).

Usage::

    rows = await read_cache.cached("billing_products", 300, loader)   # loader: async () -> value
    read_cache.invalidate("billing_products")                         # call wherever the data is written

Each process keeps its own copy for at most ``ttl`` seconds. Invalidation is shared across the
bot, worker, engine and web processes through a version number in Redis: ``invalidate`` bumps
it, and a cached copy whose version is behind is reloaded on the next read. The version is
checked at most every ``VERSION_CHECK_SECONDS`` (2 s) per name, so a read costs no Redis
round trip in the common case. If Redis is unavailable the cache still expires by ``ttl``.

Never cache anything a payment, an entitlement or a risk decision depends on: those read live.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

VERSION_CHECK_SECONDS = 2.0
_PREFIX = "read_cache:version:"
_entries: dict[str, tuple[float, int, Any]] = {}  # name -> (loaded_at, version, value)
_checked: dict[str, tuple[float, int]] = {}  # name -> (checked_at, version)
_locks: dict[str, asyncio.Lock] = {}


def _redis():
    try:
        from core.redis_state import state

        return state.get_redis_sync()
    except Exception:
        return None


def _version(name: str) -> int:
    now = time.monotonic()
    seen = _checked.get(name)
    if seen and now - seen[0] < VERSION_CHECK_SECONDS:
        return seen[1]
    version = seen[1] if seen else 0
    client = _redis()
    if client is not None:
        try:
            version = int(client.get(_PREFIX + name) or 0)
        except Exception:
            logger.debug("[read_cache] version read failed name=%s", name, exc_info=True)
    _checked[name] = (now, version)
    return version


async def cached(name: str, ttl: float, loader: Callable[[], Awaitable[Any]]) -> Any:
    """The cached value of ``name``, loading it with ``loader`` when missing, stale or invalidated."""
    version = _version(name)
    hit = _entries.get(name)
    if hit and time.monotonic() - hit[0] < ttl and hit[1] == version:
        return hit[2]
    lock = _locks.setdefault(name, asyncio.Lock())
    async with lock:  # one reload at a time per name
        hit = _entries.get(name)
        if hit and time.monotonic() - hit[0] < ttl and hit[1] == version:
            return hit[2]
        value = await loader()
        _entries[name] = (time.monotonic(), version, value)
        return value


def invalidate(*names: str) -> None:
    """Drop ``names`` here now and in every other process within ``VERSION_CHECK_SECONDS``."""
    for name in names:
        _entries.pop(name, None)
        _checked.pop(name, None)
        client = _redis()
        if client is None:
            continue
        try:
            client.incr(_PREFIX + name)
        except Exception:
            logger.debug("[read_cache] shared invalidation unavailable name=%s", name, exc_info=True)


def clear() -> None:
    """Tests only: forget everything in this process."""
    _entries.clear()
    _checked.clear()
