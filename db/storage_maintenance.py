from __future__ import annotations

import asyncio
import logging
import os
from typing import Any

from sqlalchemy import text

from db.session import get_session

logger = logging.getLogger(__name__)


def _retention_db_priority() -> str:
    role = str(os.getenv("DB_ROLE") or os.getenv("RUN_MODE") or "").strip().lower()
    return "analytics" if role == "analytics" or role.startswith("analytics-") else "background"


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, minimum: int, maximum: int) -> int:
    try:
        value = int(str(os.getenv(name) or default).strip())
    except Exception:
        value = default
    return max(minimum, min(maximum, value))


def retention_config() -> dict[str, int | bool]:
    """Return bounded retention settings.

    Retention is disabled by default. Environments must opt in explicitly.
    The tracked-rejection default exceeds the ML trainer's normal 90-day
    lookback so enabling defaults does not discard samples used by training.
    """
    return {
        "enabled": _env_bool("LEARNING_HISTORY_RETENTION_ENABLED", False),
        "interval_seconds": _env_int("LEARNING_HISTORY_RETENTION_INTERVAL_SECONDS", 3600, 300, 86400),
        "startup_delay_seconds": _env_int("LEARNING_HISTORY_RETENTION_STARTUP_DELAY_SECONDS", 300, 0, 3600),
        "batch_size": _env_int("LEARNING_HISTORY_RETENTION_BATCH_SIZE", 5000, 100, 25000),
        # Unused since passes sweep id windows on a time budget; kept so existing env files still parse.
        "max_batches": _env_int("LEARNING_HISTORY_RETENTION_MAX_BATCHES", 4, 1, 20),
        "decision_days": _env_int("DECISION_LOG_RETENTION_DAYS", 30, 1, 3650),
        "rejection_tracked_days": _env_int("REJECTION_TRACKED_RETENTION_DAYS", 120, 91, 3650),
        "rejection_untracked_days": _env_int("REJECTION_UNTRACKED_RETENTION_DAYS", 14, 2, 3650),
        "statement_timeout_ms": _env_int("LEARNING_HISTORY_RETENTION_STATEMENT_TIMEOUT_MS", 8000, 1000, 30000),
        # Wall-clock budget for one pass, shared by the three categories.
        "pass_seconds": _env_int("LEARNING_HISTORY_RETENTION_PASS_SECONDS", 120, 10, 3600),
        # Pause between passes while a backlog remains (instead of the full interval).
        "catchup_seconds": _env_int("LEARNING_HISTORY_RETENTION_CATCHUP_SECONDS", 60, 5, 3600),
    }


async def _first_id_newer_than(session: Any, days: int) -> int:
    """Smallest decision_log id created within the last ``days`` days.

    ``decision_log.created_at`` has no index (the table holds millions of JSON
    rows), so a date filter alone forces a sequential scan that exceeds the
    statement timeout. Ids grow with time: a binary search over the primary key
    (a few dozen indexed lookups) bounds every delete to an index range instead.
    """
    max_id = int((await session.execute(text("SELECT COALESCE(MAX(id), 0) FROM decision_log"))).scalar() or 0)
    low, high = 0, max_id + 1
    while low < high:
        mid = (low + high) // 2
        row = (
            await session.execute(
                text(
                    "SELECT id, created_at < NOW() - (CAST(:days AS INTEGER) * INTERVAL '1 day') "
                    "FROM decision_log WHERE id >= :mid ORDER BY id LIMIT 1"
                ),
                {"mid": mid, "days": int(days)},
            )
        ).first()
        if row is None or not bool(row[1]):
            high = mid
        else:
            low = int(row[0]) + 1
    return low


async def _delete_batch(session: Any, sql: str, params: dict[str, Any]) -> int:
    result = await session.execute(text(sql), params)
    return int(getattr(result, "rowcount", 0) or 0)


# Where each category's sweep has reached. A pass resumes here, so rows that are
# kept (recent ML rejections at the front of the table) are not re-read every pass.
_cursors: dict[str, int] = {}
# True when the last pass stopped on its time budget before reaching the cutoff.
_work_remaining = False

_STATEMENTS: tuple[tuple[str, str, str], ...] = (
    (
        "decision_log",
        """
        WITH doomed AS (
            SELECT id FROM decision_log
            WHERE id >= CAST(:lo AS BIGINT)
              AND id < CAST(:hi AS BIGINT)
              AND NOT (
                decision = 'rejected'
                AND COALESCE(meta->>'layer', '') = 'ml'
            )
              AND id < CAST(:max_id AS BIGINT)
              AND created_at < NOW() - (CAST(:days AS INTEGER) * INTERVAL '1 day')
        )
        DELETE FROM decision_log AS target
        USING doomed
        WHERE target.id = doomed.id
        """,
        "decision_days",
    ),
    (
        "rejections_tracked",
        """
        WITH doomed AS (
            SELECT id FROM decision_log
            WHERE id >= CAST(:lo AS BIGINT)
              AND id < CAST(:hi AS BIGINT)
              AND decision = 'rejected'
              AND COALESCE(meta->>'layer', '') = 'ml'
              AND NULLIF(meta->>'outcome_tracked_at', '') IS NOT NULL
              AND id < CAST(:max_id AS BIGINT)
              AND created_at < NOW() - (CAST(:days AS INTEGER) * INTERVAL '1 day')
        )
        DELETE FROM decision_log AS target
        USING doomed
        WHERE target.id = doomed.id
        """,
        "rejection_tracked_days",
    ),
    (
        "rejections_untracked",
        """
        WITH doomed AS (
            SELECT id FROM decision_log
            WHERE id >= CAST(:lo AS BIGINT)
              AND id < CAST(:hi AS BIGINT)
              AND decision = 'rejected'
              AND COALESCE(meta->>'layer', '') = 'ml'
              AND NULLIF(meta->>'outcome_tracked_at', '') IS NULL
              AND id < CAST(:max_id AS BIGINT)
              AND created_at < NOW() - (CAST(:days AS INTEGER) * INTERVAL '1 day')
        )
        DELETE FROM decision_log AS target
        USING doomed
        WHERE target.id = doomed.id
        """,
        "rejection_untracked_days",
    ),
)

_MIN_WINDOW = 25


def _session(cfg: dict[str, Any]):
    return get_session(
        priority=_retention_db_priority(),
        label="learning_history_retention",
        timeout_seconds=max(10.0, float(os.getenv("LEARNING_HISTORY_DB_TIMEOUT_SECONDS", "60") or 60)),
        drop_if_busy=False,
    )


async def _set_timeout(session: Any, cfg: dict[str, Any]) -> None:
    await session.execute(
        text("SELECT set_config('statement_timeout', :timeout, true)"),
        {"timeout": f"{int(cfg['statement_timeout_ms'])}ms"},
    )


async def run_learning_history_retention_once() -> dict[str, int]:
    """Delete only telemetry outside configured hot-data windows.

    Each category sweeps the table in fixed primary-key windows (``batch_size``
    ids per statement, one transaction per window), so a statement reads a
    bounded number of rows however many of them are kept. The old
    ``ORDER BY id LIMIT n`` form had to read past every kept row and every dead
    tuple at the front of the table to find n deletable rows, and timed out on
    every pass once the table grew. A pass stops on its time budget and the next
    pass resumes from the saved cursor.

    PostgreSQL can reuse the freed pages for future inserts, which prevents the
    append-only tables from continually extending the volume. This intentionally
    does not run VACUUM FULL or any operation requiring extra disk headroom.
    """
    global _work_remaining
    cfg = retention_config()
    totals = {"decision_log": 0, "rejections_tracked": 0, "rejections_untracked": 0}
    if not cfg["enabled"]:
        _work_remaining = False
        return totals

    loop = asyncio.get_running_loop()
    category_budget = float(cfg["pass_seconds"]) / len(_STATEMENTS)
    remaining = False
    failed = False
    for key, sql, days_key in _STATEMENTS:
        days = int(cfg[days_key])
        deadline = loop.time() + category_budget
        window = int(cfg["batch_size"])
        try:
            async with _session(cfg) as session:
                await _set_timeout(session, cfg)
                max_id = await _first_id_newer_than(session, days)
                min_id = int(
                    (await session.execute(text("SELECT COALESCE(MIN(id), 0) FROM decision_log"))).scalar() or 0
                )
        except Exception as exc:
            failed = True
            logger.warning("[storage_maintenance] retention cutoff lookup failed category=%s: %s", key, str(exc)[:300])
            continue
        lo = max(int(_cursors.get(key, 0)), min_id)
        if lo >= max_id:
            # Swept to the cutoff: start again from the front next time, where
            # rows kept by a longer window may have aged out since.
            _cursors[key] = 0
            continue
        while lo < max_id:
            if loop.time() >= deadline:
                remaining = True
                break
            hi = min(lo + window, max_id)
            try:
                async with _session(cfg) as session:
                    await _set_timeout(session, cfg)
                    deleted = await _delete_batch(
                        session, sql, {"days": days, "lo": lo, "hi": hi, "max_id": max_id}
                    )
                    await session.commit()
            except Exception as exc:
                if window > _MIN_WINDOW:
                    window = max(_MIN_WINDOW, window // 2)
                    continue
                failed = True
                logger.warning(
                    "[storage_maintenance] retention window skipped category=%s ids=%s..%s: %s",
                    key,
                    lo,
                    hi,
                    str(exc)[:300],
                )
                deleted = 0
            totals[key] += deleted
            lo = hi
            _cursors[key] = lo
        else:
            _cursors[key] = 0

    _work_remaining = remaining
    if any(totals.values()) or remaining:
        logger.info(
            "[storage_maintenance] pruned decision=%s tracked_rejections=%s untracked_rejections=%s more_to_do=%s failed=%s",
            totals["decision_log"],
            totals["rejections_tracked"],
            totals["rejections_untracked"],
            remaining,
            failed,
        )
    return totals


async def learning_history_maintenance_loop() -> None:
    """Run bounded retention periodically while the maintenance service is alive."""
    cfg = retention_config()
    if not cfg["enabled"]:
        logger.info("[storage_maintenance] disabled")
        return

    interval = int(cfg["interval_seconds"])
    startup_delay = int(cfg["startup_delay_seconds"])
    logger.info(
        "[storage_maintenance] enabled interval=%ss startup_delay=%ss decision_days=%s tracked_rejection_days=%s untracked_rejection_days=%s",
        interval,
        startup_delay,
        cfg["decision_days"],
        cfg["rejection_tracked_days"],
        cfg["rejection_untracked_days"],
    )
    if startup_delay > 0:
        await asyncio.sleep(startup_delay)
    while True:
        try:
            await run_learning_history_retention_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("[storage_maintenance] unexpected pass error: %s", exc)
        # Work through a backlog in short steps, then settle to the normal interval.
        await asyncio.sleep(int(cfg["catchup_seconds"]) if _work_remaining else interval)
