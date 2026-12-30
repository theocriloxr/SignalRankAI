from __future__ import annotations

import asyncio
import logging
import os
import queue
import threading
import time
from typing import Any, Mapping

from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from core.redis_state import state
from db.models import MarketCandle
from db.session import dispose_engine_for_event_loop, get_session
from .data_quality import normalise_candles

logger = logging.getLogger(__name__)

_MAX_QUEUE = max(100, int(os.getenv("ADAPTIVE_CANDLE_QUEUE_MAX", "2000") or 2000))
_QUEUE: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=_MAX_QUEUE)
_LAST_SNAPSHOT: dict[tuple[str, str], tuple[int, float]] = {}
_LAST_REFILL: dict[tuple[str, str], float] = {}
REFILL_INTERVAL_SECONDS = 6 * 3600.0
_LOCK = threading.Lock()
_LOCAL_DRAIN_LOCK = threading.Lock()
_LOCAL_DRAIN_TASK: asyncio.Task | None = None


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    return default if raw is None else raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def _runtime_role() -> str:
    return str(os.getenv("DB_ROLE") or os.getenv("RUN_MODE") or os.getenv("SERVICE_ROLE") or "").strip().lower()


def _is_decomposed_engine() -> bool:
    role = _runtime_role()
    return role == "engine" or role.startswith("engine-")


def _capture_history_limit() -> int:
    """Keep scanner persistence bounded; offline/analytics capture can stay deeper."""
    default = "60" if _is_decomposed_engine() else "200"
    try:
        configured = int(os.getenv("ADAPTIVE_CANDLE_CAPTURE_MAX_PER_TIMEFRAME", default) or default)
    except (TypeError, ValueError):
        configured = int(default)
    return max(10, min(500, configured))


def _capture_db_priority() -> str:
    if str(os.getenv("FULL_SYSTEM_STAGING_TEST_ACTIVE") or "").strip() == "1":
        return "interactive"
    value = str(os.getenv("ADAPTIVE_CANDLE_DB_PRIORITY") or "background").strip().lower()
    return value if value in {"interactive", "critical", "background", "analytics"} else "background"


def _local_drain_batch_size() -> int:
    default = "1" if _is_decomposed_engine() else (os.getenv("ADAPTIVE_CANDLE_CAPTURE_BATCH_SIZE", "24") or "24")
    try:
        configured = int(os.getenv("ADAPTIVE_CANDLE_LOCAL_DRAIN_BATCH_SIZE", default) or default)
    except (TypeError, ValueError):
        configured = int(default)
    return max(1, min(24, configured))


def _transaction_snapshot_limit() -> int:
    """Bound one DB transaction even when the producer queue contains a backfill."""
    try:
        default = "1" if _is_decomposed_engine() else "2"
        configured = int(os.getenv("ADAPTIVE_CANDLE_MAX_SNAPSHOTS_PER_TRANSACTION", default) or default)
    except (TypeError, ValueError):
        configured = 1 if _is_decomposed_engine() else 2
    return max(1, min(8, configured))


def _capture_db_timeout_seconds() -> float:
    """Compatibility timeout for foreground/critical certification modes."""
    try:
        configured = float(os.getenv("ADAPTIVE_CANDLE_DB_TIMEOUT_SECONDS", "4") or 4)
    except (TypeError, ValueError):
        configured = 4.0
    return max(0.1, min(30.0, configured))


def _capture_admission_timeout_seconds() -> float:
    """Short admission budget for noncritical candle persistence."""
    try:
        configured = float(os.getenv("ADAPTIVE_CANDLE_DB_ADMISSION_TIMEOUT_SECONDS", "0.25") or 0.25)
    except (TypeError, ValueError):
        configured = 0.25
    return max(0.0, min(2.0, configured))


def _capture_lock_timeout_ms() -> int:
    try:
        configured = int(os.getenv("ADAPTIVE_CANDLE_DB_LOCK_TIMEOUT_MS", "500") or 500)
    except (TypeError, ValueError):
        configured = 500
    return max(100, min(5000, configured))


def _capture_statement_timeout_ms() -> int:
    try:
        configured = int(os.getenv("ADAPTIVE_CANDLE_DB_STATEMENT_TIMEOUT_MS", "3000") or 3000)
    except (TypeError, ValueError):
        configured = 3000
    return max(500, min(10000, configured))


def _capture_transaction_budget_seconds() -> float:
    """Hard wall-clock budget for one noncritical candle DB transaction.

    PostgreSQL statement_timeout does not cover every wait/commit path. This
    outer budget guarantees learning evidence cannot hold a scarce pooled
    session indefinitely under contention.
    """
    default = "4.5" if _is_decomposed_engine() else "6.0"
    try:
        configured = float(os.getenv("ADAPTIVE_CANDLE_TRANSACTION_BUDGET_SECONDS", default) or default)
    except (TypeError, ValueError):
        configured = float(default)
    return max(1.0, min(10.0, configured))


def _error_text(exc: BaseException) -> str:
    return str(exc).strip() or "<empty>"


async def _drain_local_queue() -> None:
    """Drain the process-local queue in the process that produced it.

    SignalRank runs the scanner/engine and background worker as separate Railway
    processes. A Python ``queue.Queue`` is not shared between those processes,
    so relying only on the worker's ``candle_capture_loop`` leaves snapshots
    produced by the engine stranded until its local queue fills. This short-lived
    consumer is scheduled on the producer's running event loop and exits once the
    queue is empty. The worker loop remains useful for monolithic deployments.
    """
    retry_delay = max(
        0.25,
        float(os.getenv("ADAPTIVE_CANDLE_LOCAL_DRAIN_RETRY_SECONDS", "2") or 2),
    )
    while True:
        if queue_depth() <= 0:
            return
        try:
            result = await persist_queued_snapshots(_local_drain_batch_size())
            if result["snapshots"]:
                logger.info(
                    "[adaptive_candles] local_drain persisted=%s queue_depth=%s",
                    result,
                    queue_depth(),
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Keep the evidence queued and retry in the same producer process.
            logger.info(
                "[adaptive_candles] local_drain deferred error_type=%s error=%s queue_depth=%s",
                type(exc).__name__,
                _error_text(exc),
                queue_depth(),
            )
            await asyncio.sleep(retry_delay)
        else:
            # Yield to the engine between DB batches so candle persistence cannot
            # monopolise the scanner event loop during the initial history backfill.
            await asyncio.sleep(0)


def _local_drain_finished(task: asyncio.Task) -> None:
    global _LOCAL_DRAIN_TASK
    try:
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.warning("[adaptive_candles] local drain task crashed: %s", exc)
    except Exception as exc:
        logger.debug("[adaptive_candles] local drain completion inspection failed: %s", exc)
    finally:
        with _LOCAL_DRAIN_LOCK:
            if _LOCAL_DRAIN_TASK is task:
                _LOCAL_DRAIN_TASK = None


def ensure_local_drain() -> bool:
    """Start one producer-local drain task when an asyncio loop is available."""
    global _LOCAL_DRAIN_TASK
    if not _env_bool("ADAPTIVE_CANDLE_LOCAL_DRAIN_ENABLED", True):
        return False
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        # Synchronous tests/maintenance scripts can still call
        # ``persist_queued_snapshots`` or run ``candle_capture_loop`` explicitly.
        return False

    with _LOCAL_DRAIN_LOCK:
        if _LOCAL_DRAIN_TASK is not None and not _LOCAL_DRAIN_TASK.done():
            return False
        task = loop.create_task(_drain_local_queue(), name="adaptive-candle-local-drain")
        task.add_done_callback(_local_drain_finished)
        _LOCAL_DRAIN_TASK = task
        return True


def enqueue_market_snapshot(asset: str, market_data: Mapping[str, Any]) -> int:
    """Queue only the changed candle suffix without blocking strategy evaluation.

    The former implementation re-enqueued as many as 200 historical candles
    whenever a new bar appeared. Across several assets and timeframes that
    created avoidable write pressure and made a second database look necessary.
    The first observation still backfills the bounded history; later snapshots
    contain only the previous bar (for finalisation) and the new/open bar.

    In decomposed deployments the queue is process-local, so the producer also
    schedules a local asynchronous drain. This prevents the engine service from
    depending on a different Railway process to consume Python memory it cannot
    access.
    """
    if not _env_bool("ADAPTIVE_CANDLE_CAPTURE_ENABLED", True):
        return 0
    queued = 0
    max_per_tf = _capture_history_limit()
    now = time.monotonic()
    for timeframe, tf_data in market_data.items():
        if not isinstance(tf_data, Mapping) or timeframe.startswith("_"):
            continue
        rows = normalise_candles(tf_data.get("candles") or [])
        if not rows:
            continue
        last_ts = int(rows[-1].get("open_time_ms") or 0)
        key = (str(asset).upper(), str(timeframe).lower())
        with _LOCK:
            previous = _LAST_SNAPSHOT.get(key)
            # The stored history has a hole (an outage longer than ``max_per_tf`` bars): write the
            # whole provider history over it, at most once per REFILL_INTERVAL_SECONDS.
            if tf_data.get("refill_history") and now - _LAST_REFILL.get(key, -REFILL_INTERVAL_SECONDS) >= (
                REFILL_INTERVAL_SECONDS
            ):
                _LAST_REFILL[key] = now
                previous = None
            else:
                rows = rows[-max_per_tf:]
            rows_to_queue = rows
            if previous:
                previous_ts, previous_queued_at = previous
                if last_ts == previous_ts:
                    refresh_interval = max(
                        5.0,
                        float(
                            os.getenv(
                                "ADAPTIVE_CANDLE_OPEN_UPDATE_INTERVAL_SECONDS",
                                "30",
                            )
                            or 30
                        ),
                    )
                    if now - previous_queued_at < refresh_interval:
                        continue
                    rows_to_queue = rows[-1:]
                elif last_ts > previous_ts:
                    # Include the previous open time so the now-final candle is
                    # updated, then include the newly opened bar.
                    rows_to_queue = [row for row in rows if int(row.get("open_time_ms") or 0) >= previous_ts]
                    if not rows_to_queue:
                        rows_to_queue = rows[-2:]
            _LAST_SNAPSHOT[key] = (last_ts, now)
        payload = {
            "asset": key[0],
            "timeframe": key[1],
            "provider": str(tf_data.get("source") or tf_data.get("provider") or "unknown")[:64],
            "candles": rows_to_queue,
        }
        try:
            _QUEUE.put_nowait(payload)
            queued += 1
        except queue.Full:
            try:
                state.set_sync("adaptive:candle_capture:backpressure", "1", ex=300)
            except Exception:
                pass
            logger.warning("[adaptive_candles] queue full; snapshot dropped asset=%s tf=%s", asset, timeframe)
            break

    if queued:
        ensure_local_drain()
    return queued


def queue_depth() -> int:
    return int(_QUEUE.qsize())


def _take_batch(max_items: int) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    while len(out) < max_items:
        try:
            out.append(_QUEUE.get_nowait())
        except queue.Empty:
            break
    return out


async def persist_queued_snapshots(max_items: int = 12) -> dict[str, int]:
    # One snapshot can contain a first-observation backfill of up to hundreds of
    # candles. Bound snapshots per transaction so noncritical learning writes can
    # never monopolise the tiny Railway staging pool.
    batch = _take_batch(max(1, min(int(max_items), _transaction_snapshot_limit())))
    if not batch:
        return {"snapshots": 0, "candles": 0}
    records: list[dict[str, Any]] = []
    for item in batch:
        candles = list(item.get("candles") or [])
        for index, candle in enumerate(candles):
            ts = int(candle.get("open_time_ms") or 0)
            if not ts:
                continue
            records.append(
                {
                    "symbol": item["asset"],
                    "timeframe": item["timeframe"],
                    "open_time_ms": ts,
                    "close_time_ms": candle.get("close_time_ms"),
                    "open": float(candle.get("open") or 0),
                    "high": float(candle.get("high") or 0),
                    "low": float(candle.get("low") or 0),
                    "close": float(candle.get("close") or 0),
                    "volume": float(candle.get("volume") or 0),
                    "is_final": bool(candle.get("is_final", index < len(candles) - 1)),
                }
            )
    if not records:
        return {"snapshots": len(batch), "candles": 0}

    # A single drain batch can contain overlapping snapshots for the same
    # asset/timeframe while an open candle is refreshed or a newly opened bar
    # causes the previous bar to be re-finalised. PostgreSQL cannot update the
    # same ON CONFLICT target twice inside one INSERT statement, so collapse the
    # batch to the exact database unique key first. Last observation wins,
    # preserving the freshest OHLC/finality values without dropping the batch.
    unique_records: dict[tuple[str, str, int], dict[str, Any]] = {}
    for record in records:
        unique_records[
            (
                str(record["symbol"]),
                str(record["timeframe"]),
                int(record["open_time_ms"]),
            )
        ] = record
    duplicate_records = len(records) - len(unique_records)
    if duplicate_records:
        logger.info(
            "[adaptive_candles] deduplicated batch duplicates=%s unique=%s snapshots=%s",
            duplicate_records,
            len(unique_records),
            len(batch),
        )
    records = list(unique_records.values())

    capture_priority = _capture_db_priority()
    noncritical = capture_priority in {"background", "analytics"}
    admission_timeout = _capture_admission_timeout_seconds() if noncritical else _capture_db_timeout_seconds()
    inserted = 0
    try:
        # Commit each bounded upsert chunk independently. Initial history
        # snapshots can contain hundreds of candles; keeping every chunk inside
        # one transaction holds row/index locks for the whole backfill and can
        # starve interactive/analytics work. The operation is idempotent, so
        # short transactions are safer and a later retry can replay the batch.
        chunk_size = max(
            10,
            min(
                100,
                int(
                    os.getenv(
                        "ADAPTIVE_CANDLE_UPSERT_CHUNK_SIZE",
                        "10" if _is_decomposed_engine() else "50",
                    )
                    or ("10" if _is_decomposed_engine() else "50")
                ),
            ),
        )
        lock_timeout_ms = _capture_lock_timeout_ms()
        statement_timeout_ms = _capture_statement_timeout_ms()
        for offset in range(0, len(records), chunk_size):
            chunk = records[offset : offset + chunk_size]
            for read_write_attempt in range(2):
                try:
                    transaction_budget = _capture_transaction_budget_seconds()
                    async with asyncio.timeout(transaction_budget):
                        async with get_session(
                            priority=capture_priority,
                            label="adaptive.candle_capture",
                            timeout_seconds=admission_timeout,
                            # Candle snapshots are idempotent learning evidence. Under DB
                            # pressure they yield immediately to decisions, delivery and
                            # interactive commands.
                            drop_if_busy=noncritical,
                        ) as session:
                            # This path is intentionally a durable write path. Some pooled
                            # production connections can inherit a read-only transaction
                            # characteristic from prior audit/read workloads; declare the
                            # bounded candle transaction READ WRITE before any SET LOCAL or
                            # DML so idempotent learning evidence cannot be stranded.
                            await session.execute(sql_text("SET TRANSACTION READ WRITE"))
                            await session.execute(
                                sql_text("SELECT set_config('lock_timeout', :value, true)"),
                                {"value": f"{lock_timeout_ms}ms"},
                            )
                            await session.execute(
                                sql_text("SELECT set_config('statement_timeout', :value, true)"),
                                {"value": f"{statement_timeout_ms}ms"},
                            )
                            stmt = pg_insert(MarketCandle).values(chunk)
                            stmt = stmt.on_conflict_do_update(
                                constraint="uq_market_candles_symbol_tf_open",
                                set_={
                                    "close_time_ms": stmt.excluded.close_time_ms,
                                    "open": stmt.excluded.open,
                                    "high": stmt.excluded.high,
                                    "low": stmt.excluded.low,
                                    "close": stmt.excluded.close,
                                    "volume": stmt.excluded.volume,
                                    "is_final": stmt.excluded.is_final,
                                    "updated_at": stmt.excluded.updated_at,
                                },
                            )
                            await session.execute(stmt)
                            await session.commit()
                            inserted += len(chunk)
                    break
                except Exception as exc:
                    readonly_error = "read-only transaction" in _error_text(exc).lower()
                    if not readonly_error or read_write_attempt >= 1:
                        raise
                    evicted = await dispose_engine_for_event_loop()
                    logger.warning(
                        "[adaptive_candles] evicted read-only DB engine evicted=%s chunk=%s retry=1 queue_depth=%s",
                        evicted,
                        offset // chunk_size,
                        queue_depth(),
                    )
    except Exception:
        # Some earlier chunks may already be committed. Requeueing the full batch
        # is still correct because the unique-key upsert is idempotent.
        requeued = 0
        for item in batch:
            try:
                _QUEUE.put_nowait(item)
                requeued += 1
            except queue.Full:
                break
        if requeued != len(batch):
            logger.warning(
                "[adaptive_candles] requeue incomplete restored=%s expected=%s queue_depth=%s",
                requeued,
                len(batch),
                queue_depth(),
            )
        raise
    try:
        state.set_sync("adaptive:candle_capture:last_inserted", str(inserted), ex=3600)
        state.set_sync("adaptive:candle_capture:queue_depth", str(queue_depth()), ex=3600)
    except Exception:
        pass
    return {"snapshots": len(batch), "candles": inserted}


async def candle_capture_loop(stop_event: asyncio.Event) -> None:
    interval = max(2.0, float(os.getenv("ADAPTIVE_CANDLE_CAPTURE_INTERVAL_SECONDS", "10") or 10))
    batch_size = max(1, int(os.getenv("ADAPTIVE_CANDLE_CAPTURE_BATCH_SIZE", "12") or 12))
    while not stop_event.is_set():
        try:
            result = await persist_queued_snapshots(batch_size)
            if result["snapshots"]:
                logger.info("[adaptive_candles] persisted result=%s queue_depth=%s", result, queue_depth())
        except Exception as exc:
            logger.info(
                "[adaptive_candles] persistence deferred error_type=%s error=%s queue_depth=%s",
                type(exc).__name__,
                _error_text(exc),
                queue_depth(),
            )
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=interval)
        except asyncio.TimeoutError:
            continue
