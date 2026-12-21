"""Track shadow outcomes for rejected and stale signals without blocking delivery.

Rows are loaded in a short background-priority transaction, prices are fetched
after the transaction is closed, and updates are committed in a second short
transaction.  This prevents provider network latency from occupying scarce DB
connections.
"""

from __future__ import annotations
from utils.timeutils import now_utc_naive

import asyncio
import contextlib
import logging
import os
from collections import Counter
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)


_TIMEFRAME_SECONDS = {
    "1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "2h": 7200,
    "4h": 14400, "6h": 21600, "8h": 28800, "12h": 43200, "1d": 86400, "24h": 86400, "1w": 604800,
}

# Outcome stored when the candles a provider returns start after the bar that
# followed the rejection. The path between the rejection and the first candle
# is unknown, so neither a win nor a loss can be proven; consumers that accept
# only tp*/sl/win/loss labels exclude it automatically.
UNVERIFIABLE_OUTCOME = "unverifiable"

# How a shadow label was decided, stored as ``meta.outcome_label_source``.
# Until 4 Nov 2026 a live price could come from a ``market_ticks`` row last
# written in July (fixed in ``bec9a5f``); the stored labels did not say which
# rule produced them, so biased live-price labels could not be told apart from
# candle-path labels. ``scripts/correct_stale_tick_shadow_labels.py`` re-labels
# those rows from stored candles.
LABEL_SOURCE_CANDLES = "candles"
LABEL_SOURCE_LIVE_PRICE = "live_price"
# 21 Dec 2026: a row the tracker reached after its own timeframe's recent bars had moved
# past it was stored as unverifiable and its evidence lost (200 5m bars cover under 17 h).
# It is now judged on the next coarser series that still covers it; coarser bars can only
# turn more outcomes into "ambiguous" (stop and target inside one bar), never a false label.
LABEL_SOURCE_COARSE_CANDLES = "candles_coarse"
COARSER_TIMEFRAME = {"1m": "1h", "3m": "1h", "5m": "1h", "15m": "1h", "30m": "4h", "1h": "4h",
                     "2h": "1d", "4h": "1d"}


def _timeframe_seconds(timeframe: Any) -> int:
    return _TIMEFRAME_SECONDS.get(str(timeframe or "").strip().lower(), 3600)


def _shadow_db_priority() -> str:
    role = str(os.getenv("DB_ROLE") or os.getenv("RUN_MODE") or "").strip().lower()
    return "analytics" if role == "analytics" or role.startswith("analytics-") else "background"


def _candle_value(candle: Any, *names: str) -> float | None:
    if isinstance(candle, dict):
        for name in names:
            try:
                value = float(candle.get(name))
                if value > 0:
                    return value
            except Exception:
                pass
    return None


def _candle_time(candle: Any) -> datetime | None:
    if not isinstance(candle, dict):
        return None
    raw = None
    for key in ("timestamp", "time", "datetime", "open_time", "openTime", "date"):
        if candle.get(key) not in (None, ""):
            raw = candle.get(key)
            break
    if raw is None:
        return None
    try:
        if isinstance(raw, (int, float)):
            value = float(raw)
            if value > 10_000_000_000:
                value /= 1000.0
            return datetime.fromtimestamp(value, tz=timezone.utc).replace(tzinfo=None)
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc).replace(tzinfo=None) if parsed.tzinfo else parsed
    except Exception:
        return None


def label_from_candles(row: dict[str, Any], candles: Any) -> str | None:
    """Label a rejected setup by the published plan, bar by bar.

    The plan closes part at TP1 and moves the stop to entry, so the label
    is the highest target reached before the active stop: ``sl`` (stop
    before any target), ``tp1``/``tp2`` (target reached, then back to
    entry), ``tp3`` (final target). Until 3 Nov 2026 only the final
    target was checked, so a setup that reached TP1 and then fell back
    was labelled ``sl``; the setup-evidence filter, which measures
    TP1-or-better, then saw 20-45 % where the plan needs 57-67 %.
    """
    from engine.realtime_outcome_tracker import _parse_tp_levels

    if not isinstance(candles, list):
        return None
    created_at = row.get("created_at")
    if isinstance(created_at, datetime) and created_at.tzinfo is not None:
        created_at = created_at.astimezone(timezone.utc).replace(tzinfo=None)
    direction = str(row.get("direction") or "long").lower()
    is_long = direction not in {"short", "sell", "bearish"}
    stop = float(row.get("stop_loss") or 0.0)
    entry = float(row.get("entry") or 0.0)
    targets = [float(t) for t in _parse_tp_levels(row.get("take_profit")) if float(t) > 0][:3]
    if stop <= 0 or not targets:
        return None
    if isinstance(created_at, datetime) and candles:
        times = [t for t in (_candle_time(c) for c in candles) if t is not None]
        # Providers return a fixed number of recent bars (often 200:
        # under 17 hours of 5m bars). When the tracker reaches a row
        # after that window has moved past it, the first barrier touch
        # may be missing; judging the rest of the path would record
        # false wins and false losses.
        bar = timedelta(seconds=_timeframe_seconds(row.get("timeframe")))
        if times and min(times) > created_at + bar:
            return UNVERIFIABLE_OUTCOME
    final = len(targets)
    protect = entry > 0 and ((is_long and entry > stop) or (not is_long and entry < stop))

    def label(level: int) -> str:
        return "tp3" if level >= final else f"tp{level}"

    highest = 0
    for candle in candles:
        candle_time = _candle_time(candle)
        # A rejected signal can only be judged on market data observed
        # after the rejection. Using older candles creates false wins
        # and false losses that the engine could never have traded.
        if isinstance(created_at, datetime):
            if candle_time is None or candle_time < created_at:
                continue
        high = _candle_value(candle, "high", "h")
        low = _candle_value(candle, "low", "l")
        if high is None or low is None:
            continue
        active_stop = entry if (highest >= 1 and protect) else stop
        stop_hit = low <= active_stop if is_long else high >= active_stop
        reached = highest
        for index, target in enumerate(targets, start=1):
            if (high >= target) if is_long else (low <= target):
                reached = max(reached, index)
        if stop_hit:
            if highest == 0 and reached > 0:
                # Candle resolution cannot prove which barrier occurred first.
                return "ambiguous"
            if highest == 0:
                return "sl"
            # Back to the protected stop; a new target in the same bar is
            # not credited because the order inside the bar is unknown.
            return label(highest)
        if reached >= final:
            return "tp3"
        highest = reached
    return None


class ShadowOutcomeWorker:
    """Track rejected rows of one ``decision_log`` layer.

    ``ml`` (the original tracker) also writes ML shadow predictions and metrics.
    ``expectancy`` rows are candidates refused only for missing expectancy
    evidence; they store the realized R on the row and never feed ML metrics.
    """

    def __init__(self, layer: str = "ml") -> None:
        self._layer = str(layer)
        prefix = "shadow:tracker" if self._layer == "ml" else f"shadow:{self._layer}:tracker"
        self._cursor_key = f"{prefix}:scan_after_id"
        self._revisit_cursor_key = f"{prefix}:revisit_after_id"
        self._health_key = f"{prefix}:health"
        self._task: asyncio.Task | None = None
        self._stop = asyncio.Event()
        self._interval = max(15, int(os.getenv("SHADOW_TRACKER_INTERVAL_SECONDS", "60") or 60))
        self._min_age_minutes = max(1, int(os.getenv("REJECT_OUTCOME_MIN_TRACK_AGE_MINUTES", "5") or 5))
        self._batch_size = max(1, min(250, int(os.getenv("SHADOW_TRACKER_BATCH_SIZE", "50") or 50)))
        self._price_concurrency = max(1, min(8, int(os.getenv("SHADOW_PRICE_CONCURRENCY", "3") or 3)))
        self._scan_after_id = 0
        self._pending_scan_after_id = 0
        # Second cursor over rows the head scan has already passed but that are
        # still unresolved (most setups need hours to reach a stop or target).
        self._revisit_after_id = 0
        self._pending_revisit_after_id = 0

    def _restore_scan_cursor(self) -> None:
        try:
            from core.redis_state import state

            self._scan_after_id = max(0, int(state.get_sync(self._cursor_key) or 0))
        except (TypeError, ValueError, OverflowError):
            self._scan_after_id = 0
        except Exception:
            logger.debug("[shadow_tracker] cursor restore unavailable", exc_info=True)
        try:
            from core.redis_state import state

            self._revisit_after_id = max(0, int(state.get_sync(self._revisit_cursor_key) or 0))
        except (TypeError, ValueError, OverflowError):
            self._revisit_after_id = 0
        except Exception:
            logger.debug("[shadow_tracker] revisit cursor restore unavailable", exc_info=True)

    def _checkpoint_scan_cursor(self) -> None:
        # The cursor is scheduling state, never an outcome or performance claim.
        # Revisit unresolved rows after wrapping instead of pinning every pass
        # to the same oldest batch. A lost checkpoint only repeats safe work.
        self._scan_after_id = self._pending_scan_after_id
        self._revisit_after_id = self._pending_revisit_after_id
        try:
            from core.redis_state import state

            state.set_sync(self._cursor_key, str(self._scan_after_id), ex=86400)
            state.set_sync(self._revisit_cursor_key, str(self._revisit_after_id), ex=86400)
        except Exception:
            logger.debug("[shadow_tracker] cursor checkpoint unavailable", exc_info=True)

    def _publish_health(
        self,
        status: str,
        *,
        scanned: int = 0,
        evaluated: int = 0,
        tracked: int = 0,
        error: str | None = None,
    ) -> None:
        """Publish durable proof that the configured tracker is actually running."""
        try:
            import json
            from core.redis_state import state

            payload = {
                "status": str(status),
                "heartbeat_at": datetime.now(timezone.utc).isoformat(),
                "interval_seconds": self._interval,
                "deployment_id": str(os.getenv("RAILWAY_DEPLOYMENT_ID") or "local"),
                "git_sha": str(os.getenv("RAILWAY_GIT_COMMIT_SHA") or os.getenv("GIT_COMMIT_SHA") or "unknown"),
                "scanned": max(0, int(scanned or 0)),
                "evaluated": max(0, int(evaluated or 0)),
                "tracked": max(0, int(tracked or 0)),
                "scan_after_id": self._scan_after_id,
                "revisit_after_id": self._revisit_after_id,
                "error": str(error)[:240] if error else None,
            }
            state.set_sync(
                self._health_key,
                json.dumps(payload, sort_keys=True),
                ex=max(300, self._interval * 5),
            )
        except Exception:
            logger.debug("[shadow_tracker] health publication failed", exc_info=True)

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stop.clear()
        self._restore_scan_cursor()
        self._publish_health("starting")
        self._task = asyncio.create_task(self._run_loop(), name=f"shadow-outcome-tracker-{self._layer}")
        logger.info("[shadow_tracker] started layer=%s interval=%ss batch=%s", self._layer, self._interval,
                    self._batch_size)

    async def stop(self) -> None:
        self._stop.set()
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
        self._publish_health("stopped")

    async def _load_rows(self) -> list[dict[str, Any]]:
        from db.models import DecisionLog
        from db.session import NoncriticalWriteDropped, get_session
        from sqlalchemy import select

        cutoff = now_utc_naive() - timedelta(minutes=self._min_age_minutes)
        try:
            async with get_session(
                priority=_shadow_db_priority(),
                label="shadow_outcome_scan",
                timeout_seconds=float(os.getenv("SHADOW_OUTCOME_DB_TIMEOUT_SECONDS", "20") or 20),
                drop_if_busy=False,
            ) as session:
                query = (
                    select(DecisionLog)
                    .where(DecisionLog.decision == "rejected")
                    .where(DecisionLog.meta["layer"].as_string() == self._layer)
                    .where(DecisionLog.meta["outcome_tracked_at"].as_string().is_(None))
                    .where(DecisionLog.created_at <= cutoff)
                    .order_by(DecisionLog.id.asc())
                    .limit(self._batch_size)
                )
                # Every read covers at most SHADOW_SCAN_WINDOW_IDS ids (default 20k). Unbounded keyset
                # reads walked up to 300k mostly-resolved rows filtering JSON; under load the first pass
                # after a restart held the session 46 s, hit its timeout, readyz reported the tracker
                # degraded and the 15 Nov 2026 deploys were rolled back.
                span = max(1000, int(os.getenv("SHADOW_SCAN_WINDOW_IDS", "20000") or 20000))
                # Head: rows the scan has not reached yet.
                head_hi = self._scan_after_id + span
                rows = list((await session.execute(
                    query.where(DecisionLog.id > self._scan_after_id).where(DecisionLog.id <= head_hi)
                )).scalars().all())
                if rows and len(rows) >= self._batch_size:
                    self._pending_scan_after_id = int(rows[-1].id)
                else:
                    # The window is exhausted. Ids grow with time: when a row above the window is
                    # already past the minimum age, every id in the window is final and was
                    # eligible, so the cursor moves to the window's top (crossing empty or fully
                    # resolved stretches). Otherwise it stops at the last row read.
                    above = (await session.execute(
                        select(DecisionLog.id, DecisionLog.created_at)
                        .where(DecisionLog.id > head_hi).order_by(DecisionLog.id.asc()).limit(1)
                    )).first()
                    if above is not None and above[1] is not None and above[1] <= cutoff:
                        self._pending_scan_after_id = head_hi
                    else:
                        self._pending_scan_after_id = int(rows[-1].id) if rows else self._scan_after_id
                self._pending_revisit_after_id = self._revisit_after_id
                spare = self._batch_size - len(rows)
                if spare > 0 and self._scan_after_id:
                    # Revisit: unresolved rows behind the head, oldest first.
                    # Production 10 Nov 2026: new rejections arrive every pass,
                    # so the head scan never ran dry, the old wrap-around never
                    # happened, and each row was judged once ~5 minutes after
                    # it was logged (146k rows pending, ~1 % resolved). At most
                    # two more bounded keyset queries; no OFFSET scan and no
                    # provider calls while the transaction is open.
                    # Bounded to the last SHADOW_REVISIT_WINDOW_ROWS ids (default 300k): starting at
                    # id 0 scanned millions of already-tracked rows and timed out every pass that
                    # left spare room (production 10 Nov 2026, readyz degraded). Inside the window
                    # about half the rows are unresolved, so the keyset read stops almost at once.
                    window = max(1000, int(os.getenv("SHADOW_REVISIT_WINDOW_ROWS", "300000") or 300000))
                    floor = max(0, self._scan_after_id - window)
                    start = max(floor, self._revisit_after_id)
                    stop = min(self._scan_after_id, start + span)
                    revisit = list(
                        (await session.execute(
                            query.limit(spare).where(DecisionLog.id > start).where(DecisionLog.id <= stop)
                        )).scalars().all()
                    )
                    if revisit and len(revisit) >= spare:
                        self._pending_revisit_after_id = int(revisit[-1].id)
                    else:
                        # Sub-window done: continue above it next pass, wrap to the floor at the head.
                        self._pending_revisit_after_id = stop if stop < self._scan_after_id else 0
                    rows.extend(revisit)
                # Copy only primitive values before closing the session.
                snapshots: list[dict[str, Any]] = []
                for record in rows:
                    meta = dict(record.meta or {})
                    snapshots.append(
                        {
                            "id": int(record.id),
                            "signal_id": record.signal_id,
                            "asset": record.asset,
                            "timeframe": record.timeframe,
                            "direction": str(meta.get("direction") or ""),
                            "entry": float(meta.get("entry") or 0.0),
                            "stop_loss": float(meta.get("stop_loss") or 0.0),
                            "take_profit": meta.get("take_profit"),
                            "ml_probability": float(meta.get("ml_probability") or 0.0),
                            "rejection_reason": record.reason,
                            "features": dict(meta.get("features") or {}),
                            "created_at": record.created_at,
                        }
                    )
                return snapshots
        except NoncriticalWriteDropped:
            logger.info("[shadow_tracker] deferred reason=db_background_capacity")
            return []

    async def _evaluate_rows(self, rows: list[dict[str, Any]]) -> list[tuple[dict[str, Any], str]]:
        from data.fetcher import async_get_candles
        from engine.realtime_outcome_tracker import _check_hit, _get_live_price, _parse_tp_levels

        semaphore = asyncio.Semaphore(self._price_concurrency)

        # One provider fetch per asset x timeframe per batch. The engine logs the
        # same setup on every scan, so a 150-row batch holds only a few distinct
        # series; fetching per row made each batch take ~90 s on production
        # (3 Nov) while ML-layer rejections arrive at ~165k/day.
        def _series_key(row: dict[str, Any]) -> tuple[str, str]:
            return str(row["asset"]), str(row.get("timeframe") or "1h")

        async def fetch_series(key: tuple[str, str]):
            async with semaphore:
                try:
                    return key, await async_get_candles(key[0], key[1])
                except Exception:
                    return key, []

        series = dict(await asyncio.gather(*(fetch_series(k) for k in {_series_key(r) for r in rows})))

        coarse_series: dict[tuple[str, str], list] = {}

        async def coarse_label(row: dict[str, Any]) -> str | None:
            coarse_tf = COARSER_TIMEFRAME.get(str(row.get("timeframe") or "").strip().lower())
            if not coarse_tf or os.getenv("SHADOW_COARSE_FALLBACK_ENABLED", "1").strip().lower() in {"0", "false", "off"}:
                return None
            key = (str(row["asset"]), coarse_tf)
            if key not in coarse_series:
                try:
                    coarse_series[key] = await async_get_candles(key[0], key[1]) or []
                except Exception:
                    coarse_series[key] = []
            if not coarse_series[key]:
                return None
            # None from the labeller means covered but not resolved yet: retry on a later pass
            return label_from_candles({**row, "timeframe": coarse_tf}, coarse_series[key]) or "pending"

        async def one(row: dict[str, Any]):
            async with semaphore:
                candles = series.get(_series_key(row)) or []
                historical = label_from_candles(row, candles)
                if historical == UNVERIFIABLE_OUTCOME:
                    coarse = await coarse_label(row)
                    if coarse == "pending":
                        return None
                    if coarse and coarse != UNVERIFIABLE_OUTCOME:
                        return {**row, "_label_source": LABEL_SOURCE_COARSE_CANDLES}, coarse
                    return {**row, "_label_source": LABEL_SOURCE_CANDLES}, UNVERIFIABLE_OUTCOME
                if not candles and not self._live_price_can_judge(row):
                    # No candle history: a current price cannot tell which
                    # barrier was touched first for an older rejection. Retry
                    # on a later pass when candles are available.
                    return None
                if historical == "ambiguous":
                    # Persist ambiguous candle ordering as an explicit excluded
                    # research result. Retrying forever would leave shadow
                    # pending counts at zero/unknown and could later convert an
                    # unknowable sequence into a false win or false loss.
                    return {**row, "_label_source": LABEL_SOURCE_CANDLES}, "ambiguous"
                if historical:
                    return {**row, "_label_source": LABEL_SOURCE_CANDLES}, historical
                price = await _get_live_price(str(row["asset"]))
            if price is None:
                return None
            hit = _check_hit(
                str(row["direction"]),
                float(row["entry"]),
                float(row["stop_loss"]),
                _parse_tp_levels(row["take_profit"]),
                float(price),
            )
            return ({**row, "_label_source": LABEL_SOURCE_LIVE_PRICE}, str(hit).lower()) if hit else None

        results = await asyncio.gather(*(one(row) for row in rows), return_exceptions=True)
        return [item for item in results if isinstance(item, tuple)]

    def _live_price_can_judge(self, row: dict[str, Any]) -> bool:
        """A live price alone may decide a row only shortly after its rejection."""
        created_at = row.get("created_at")
        if not isinstance(created_at, datetime):
            return True
        if created_at.tzinfo is not None:
            created_at = created_at.astimezone(timezone.utc).replace(tzinfo=None)
        limit = max(2 * _timeframe_seconds(row.get("timeframe")), 30 * 60)
        return (now_utc_naive() - created_at).total_seconds() <= limit

    async def _persist(self, evaluated: list[tuple[dict[str, Any], str]]) -> int:
        if not evaluated:
            return 0
        from core.redis_state import state
        from db.models import DecisionLog, MLShadowPrediction
        from db.session import NoncriticalWriteDropped, get_session
        from sqlalchemy import select

        ids = [row["id"] for row, _ in evaluated]
        by_id = {row["id"]: (row, outcome) for row, outcome in evaluated}
        now = now_utc_naive()
        try:
            async with get_session(
                priority=_shadow_db_priority(),
                label="shadow_outcome_write",
                timeout_seconds=float(os.getenv("SHADOW_OUTCOME_DB_TIMEOUT_SECONDS", "20") or 20),
                drop_if_busy=False,
            ) as session:
                db_rows = list(
                    (
                        await session.execute(
                            select(DecisionLog)
                            .where(DecisionLog.id.in_(ids))
                            .where(DecisionLog.decision == "rejected")
                            .where(DecisionLog.meta["layer"].as_string() == self._layer)
                            .with_for_update(skip_locked=True)
                        )
                    )
                    .scalars()
                    .all()
                )
                tracked = 0
                metric_deltas: Counter[str] = Counter()
                for record in db_rows:
                    source, outcome = by_id.get(int(record.id), ({}, ""))
                    record_meta = dict(record.meta or {})
                    if not outcome or record_meta.get("outcome_tracked_at"):
                        continue
                    if self._layer != "ml":
                        from engine.expectancy_shadow import realized_r

                        shadow_r = realized_r(source.get("direction"), source.get("entry"), source.get("stop_loss"),
                                              source.get("take_profit"), outcome)
                        record.meta = {**record_meta, "actual_outcome": outcome[:32],
                                       "outcome_tracked_at": now.isoformat(), "shadow_r": shadow_r,
                                       "outcome_label_source": source.get("_label_source")}
                        tracked += 1
                        bucket = "win" if (shadow_r or 0) > 0 else "loss" if shadow_r is not None else "unscored"
                        metric_deltas[f"{self._layer}_shadow:counts:{bucket}"] += 1
                        continue
                    source_features = dict(source.get("features") or {})
                    is_candidate_forward = (
                        str(source_features.get("rejection_type") or "").strip().lower() == "candidate_shadow"
                    )
                    session.add(
                        MLShadowPrediction(
                            signal_id=source.get("signal_id"),
                            model_name=(
                                "candidate_forward_outcome" if is_candidate_forward else "rejection_outcome_tracker"
                            ),
                            model_version=(
                                str(source_features.get("candidate_model_version") or "unknown")
                                if is_candidate_forward
                                else os.getenv("ML_MODEL_VERSION", "v1")
                            ),
                            probability=float(source.get("ml_probability") or 0.0),
                            is_shadow=True,
                            feature_schema_ok=True,
                            meta={
                                "asset": source.get("asset"),
                                "direction": source.get("direction"),
                                "entry": source.get("entry"),
                                "stop_loss": source.get("stop_loss"),
                                "take_profit": str(source.get("take_profit")),
                                "actual_outcome": outcome,
                                "outcome_label_source": source.get("_label_source"),
                                "rejection_reason": source.get("rejection_reason"),
                                "learning_category": source_features.get(
                                    "learning_category",
                                    ("CANDIDATE_FORWARD" if is_candidate_forward else "SHADOW_REJECTED"),
                                ),
                                "candidate_artifact_hash_sha256": source_features.get("candidate_artifact_hash_sha256"),
                                "candidate_observation_key": source_features.get("candidate_observation_key"),
                                "rejection_id": int(record.id),
                            },
                            created_at=now,
                        )
                    )
                    record.meta = {
                        **record_meta,
                        "actual_outcome": outcome[:32],
                        "outcome_tracked_at": now.isoformat(),
                        "outcome_label_source": source.get("_label_source"),
                    }
                    tracked += 1
                    if is_candidate_forward:
                        bucket = "win" if outcome.startswith("tp") else "loss" if outcome == "sl" else "other_outcome"
                        metric_deltas[f"candidate_forward:counts:{bucket}"] += 1
                        metric_deltas["candidate_forward:counts:total_tracked"] += 1
                    else:
                        bucket = "false_negative" if outcome.startswith("tp") else "correct_block" if outcome == "sl" else "other_outcome"
                        metric_deltas[f"shadow:counts:{bucket}"] += 1
                        metric_deltas["shadow:counts:total_tracked"] += 1
                await session.commit()
            # Redis counters are projections. Never advertise outcomes whose
            # authoritative transaction failed to commit. incr_sync's second
            # argument is expiry, not increment; these totals must not expire
            # after one second. The database remains the authoritative ledger.
            for key, delta in metric_deltas.items():
                try:
                    for _ in range(delta):
                        state.incr_sync(key)
                except Exception:
                    logger.debug("[shadow_tracker] redis metric failed", exc_info=True)
            return tracked
        except NoncriticalWriteDropped:
            logger.info("[shadow_tracker] write deferred reason=db_background_capacity")
            return 0

    async def run_once(self) -> int:
        rows = await self._load_rows()
        if not rows:
            self._checkpoint_scan_cursor()
            self._publish_health("idle")
            return 0
        evaluated = await self._evaluate_rows(rows)
        tracked = await self._persist(evaluated)
        self._checkpoint_scan_cursor()
        self._publish_health(
            "healthy",
            scanned=len(rows),
            evaluated=len(evaluated),
            tracked=tracked,
        )
        if tracked:
            logger.info("[shadow_tracker] processed=%s scanned=%s", tracked, len(rows))
        return tracked

    async def _run_loop(self) -> None:
        while not self._stop.is_set():
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if type(exc).__name__ == "AnalyticsWorkDeferred":
                    logger.info("[shadow_tracker] deferred reason=db_foreground_pressure detail=%s", exc)
                    self._publish_health("deferred", error=str(exc))
                else:
                    logger.error("[shadow_tracker] iteration failed: %s", exc, exc_info=True)
                    self._publish_health("degraded", error=f"{type(exc).__name__}: {exc}")
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=self._interval)
            except asyncio.TimeoutError:
                pass


shadow_outcome_worker = ShadowOutcomeWorker()
expectancy_shadow_worker = ShadowOutcomeWorker(layer="expectancy")
# Setups refused inside a high-impact release window (core/news_evidence.py, 10 Dec 2026).
news_shadow_worker = ShadowOutcomeWorker(layer="news")
# Delivered signals that ended at a time limit (engine/beyond_limit.py, 21 Dec 2026).
beyond_limit_shadow_worker = ShadowOutcomeWorker(layer="beyond_limit")
