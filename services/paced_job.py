"""Pacing for infrequent, paid background jobs (28 Dec 2026).

The next run is timed from the last *successful* result, which is stored, so a restart does not
repeat a paid run that just finished, and one failed pass does not lose a whole day or week.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping

NOT_CONFIGURED_RETRY = 3600.0  # no key yet: costs nothing to look again
CLAUDE_ERROR_RETRY = 6 * 3600.0  # the call may have been billed: do not hammer it
CRASH_RETRY = 900.0  # database busy and similar, before any paid call


def seconds_until_due(last: Mapping[str, Any] | None, interval: float, now: datetime | None = None) -> float:
    """0 when the job should run now; otherwise how long the last successful result stays fresh."""
    if not last or not last.get("ok"):
        return 0.0
    try:
        done = datetime.fromisoformat(str(last.get("generated_at")))
    except ValueError:
        return 0.0
    if done.tzinfo is None:
        done = done.replace(tzinfo=timezone.utc)
    age = ((now or datetime.now(timezone.utc)) - done).total_seconds()
    return min(float(interval), max(0.0, float(interval) - age))


def retry_delay(result: Mapping[str, Any] | None) -> float:
    """How long to wait after a pass that returned without raising."""
    if result and result.get("ok"):
        return 0.0
    if not result or result.get("error") == "claude_not_available":
        return NOT_CONFIGURED_RETRY
    return CLAUDE_ERROR_RETRY


async def paced_loop(*, name: str, run_once: Callable[[], Awaitable[Any]], latest: Callable[[], Any],
                     interval: float, startup_delay: float, logger: logging.Logger,
                     stop: asyncio.Event | None = None) -> None:
    await asyncio.sleep(startup_delay)
    while stop is None or not stop.is_set():
        wait = seconds_until_due(latest(), interval)
        if wait <= 0:
            try:
                result = await run_once()
                # A stored success sets the next due time; the floor covers a failed store.
                wait = retry_delay(result) or interval
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("[%s] pass failed, retrying in %ds: %s", name, int(CRASH_RETRY), str(exc)[:300])
                wait = CRASH_RETRY
        await asyncio.sleep(max(1.0, wait))
