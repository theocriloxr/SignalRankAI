"""
engine/admin_pulse.py

Hourly admin pulse that computes engine health summary, including shadow regret
metrics, and posts to owner/admin Telegram IDs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)


def _rejection_bucket(reason: str | None, decision: str | None = None) -> str:
    text = f"{reason or ''} {decision or ''}".lower()
    if any(token in text for token in ("ml", "gemini", "ai", "model", "probability")):
        return "ml"
    if "squeeze" in text:
        return "squeeze"
    if any(token in text for token in ("confluence", "microstructure", "liquidity", "spread", "volume", "orderflow")):
        return "microstructure"
    if any(
        token in text
        for token in ("adx", "mtf", "regime", "session", "market_intelligence", "news", "volatility", "market_hours")
    ):
        return "regime"
    if any(token in text for token in ("score", "threshold", "quality_score")):
        return "score"
    if any(token in text for token in ("risk", "portfolio", "exposure")):
        return "risk"
    if any(token in text for token in ("duplicate", "cooldown", "open_limit")):
        return "dedupe"
    if any(token in text for token in ("candle", "market_data", "stale", "provider", "quote")):
        return "data_unavailable"
    if any(token in text for token in ("strategy", "consensus", "no_signal", "generation")):
        return "generation_empty"
    if any(token in text for token in ("validation", "invalid", "geometry")):
        return "validation"
    if any(token in text for token in ("exception", "error", "failed", "store")):
        return "processing_error"
    if str(reason or "").strip():
        return "policy_other"
    return "unclassified_reason"


def _decision_bucket(decision: str | None) -> str:
    value = str(decision or "").strip().lower()
    if value in {"issued", "accepted", "approved", "sent", "delivered", "selected", "eligible"}:
        return "accepted"
    if value in {"failed", "error", "exception"}:
        return "processing_error"
    if value in {"rejected", "skipped", "delayed", "suppressed"}:
        return "rejection"
    return f"decision_{value}" if value else "decision_unclassified"


def _profile_from_timeframe(timeframe: str | None) -> str:
    tf = str(timeframe or "").strip().lower()
    if tf in {"1m", "3m", "5m"}:
        return "scalp"
    if tf in {"15m", "30m", "1h"}:
        return "day"
    if tf in {"2h", "4h", "6h", "8h", "12h", "1d", "24h"}:
        return "swing"
    if tf in {"1w", "weekly", "1mo", "1mth", "monthly"}:
        return "position"
    return "unknown"


def _top_pairs(rows: list, limit: int = 5) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for row in rows[:limit]:
        try:
            out.append({"name": str(row[0] or "unknown"), "count": int(row[1] or 0)})
        except Exception:
            continue
    return out


def _latest_cycle_state() -> dict[str, Any]:
    try:
        from core.redis_state import state

        raw = state.get_sync("engine:last_cycle")
        if not raw:
            return {}
        if isinstance(raw, dict):
            return raw
        parsed = json.loads(str(raw))
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _cycle_signal_drought_summary(stats: dict[str, Any]) -> list[str]:
    """Explain a healthy-but-selective engine window without fabricating a signal."""
    cycle = stats.get("latest_cycle") if isinstance(stats, dict) else {}
    if not isinstance(cycle, dict):
        return []
    pipeline = cycle.get("pipeline_stats")
    if not isinstance(pipeline, dict):
        pipeline = {}

    def _int(key: str) -> int:
        try:
            return int(pipeline.get(key) or 0)
        except Exception:
            return 0

    def _pct(value: Any) -> str:
        try:
            return f"{float(value) * 100.0:.1f}%"
        except Exception:
            return "n/a"

    delivered = int(stats.get("delivered") or 0)
    strategies = _int("strategy_signals")
    strict = _int("strict_candidates")
    ml_passed = _int("ml_passed")
    if delivered > 0 or strategies <= 0:
        return []

    lines = [
        "Signal drought diagnostic:",
        f"- engine activity: {strategies} strategy ideas -> {strict} strict candidates -> {ml_passed} ML passes",
    ]
    raw_max = pipeline.get("ml_raw_probability_max")
    calibrated_max = pipeline.get("ml_calibrated_probability_max")
    cutoff = pipeline.get("ml_threshold_raw")
    if raw_max is not None or calibrated_max is not None or cutoff is not None:
        lines.append(
            f"- ML gate: raw max {_pct(raw_max)} | calibrated max {_pct(calibrated_max)} | certified cutoff {_pct(cutoff)}"
        )
    best_score = cycle.get("max_score_pre_threshold")
    if best_score is None:
        best_score = pipeline.get("max_score_pre_threshold")
    if best_score is not None:
        try:
            lines.append(f"- best pre-threshold score: {float(best_score):.2f}")
        except Exception:
            pass
    recovery = str(os.getenv("ML_STARVATION_RECOVERY_ENABLED") or "").strip().lower() in {"1", "true", "yes", "on"}
    if recovery:
        lines.append(
            "- starvation recovery: enabled, PAPER-ONLY, broker execution prohibited, max "
            f"{max(0, int(os.getenv('ML_STARVATION_RECOVERY_MAX_SIGNALS_PER_CYCLE', '1') or 1))}/cycle"
        )
    if strict > 0 and ml_passed == 0:
        lines.append("- bottleneck: ML admission; Telegram is waiting for an admitted signal")
    elif strict == 0:
        lines.append("- bottleneck: pre-ML candidate quality/consensus gates")
    if _int("ml_forward_observations_disabled"):
        lines.append("- challenger evidence: recording is disabled on the engine; forward qualification cannot progress")
    if _int("ml_forward_observations_failed"):
        lines.append("- challenger evidence: submission failed; inspect database and background worker health")
    return lines


def _cycle_rejection_buckets(cycle: dict[str, Any]) -> dict[str, int]:
    stats = cycle.get("pipeline_stats") if isinstance(cycle, dict) else {}
    if not isinstance(stats, dict):
        return {}

    def _i(key: str) -> int:
        try:
            return int(stats.get(key) or 0)
        except Exception:
            return 0

    buckets = {
        "microstructure": _i("advanced_filter_failed") + _i("skipped_confluence_block"),
        "score": _i("score_rejected"),
        "risk": _i("risk_failed") + _i("skipped_portfolio_exposure"),
        "dedupe": (
            _i("skipped_open_limit_asset")
            + _i("skipped_open_limit_class")
            + _i("skipped_cycle_cooldown")
            + _i("skipped_cycle_asset_cooldown")
            + _i("skipped_db_cooldown")
            + _i("skipped_db_asset_cooldown")
            + _i("skipped_duplicate_trade")
        ),
        "data_unavailable": _i("no_candles") + _i("stale_data"),
        "generation_empty": _i("no_strategy_signals") + _i("no_consensus"),
        "validation": _i("validation_failed") + _i("invalid_tp"),
        "processing_error": (
            _i("strategy_exception") + _i("consensus_exception") + _i("scoring_exception") + _i("store_failed")
        ),
        "policy_other": _i("quality_rejected"),
    }
    return {name: value for name, value in buckets.items() if value > 0}


def _reconcile_window(
    *,
    scanned: int,
    delivered: int,
    classifications: dict[str, int],
    source: str,
) -> dict[str, Any]:
    """Return a self-accounting counter window without hiding a remainder."""
    scanned = max(0, int(scanned or 0))
    delivered = max(0, int(delivered or 0))
    clean = {
        str(name): max(0, int(value or 0)) for name, value in (classifications or {}).items() if int(value or 0) > 0
    }
    classified = sum(clean.values())
    if classified < scanned:
        clean["classification_gap"] = scanned - classified
        classified = scanned
    return {
        "scanned": scanned,
        "delivered": delivered,
        "classifications": clean,
        "accounted": classified,
        "classification_gap": int(clean.get("classification_gap") or 0),
        "classification_overflow": max(0, classified - scanned),
        "source": source,
    }


def _deployment_window(lifetime: dict[str, Any]) -> dict[str, Any]:
    """Subtract a deployment-scoped Redis baseline from lifetime counters."""
    deployment_id = str(os.getenv("RAILWAY_DEPLOYMENT_ID") or "local").strip()
    key = f"pulse:deployment_baseline:{deployment_id}"
    numeric = {
        "scanned": int(lifetime.get("scanned") or 0),
        "delivered": int(lifetime.get("delivered") or 0),
        **{
            f"classification:{name}": int(value or 0) for name, value in (lifetime.get("classifications") or {}).items()
        },
    }
    baseline = dict(numeric)
    try:
        from core.redis_state import state

        raw = state.get_sync(key)
        if raw:
            baseline = json.loads(str(raw))
        else:
            client = state._get_redis_sync()
            encoded = json.dumps(numeric, sort_keys=True)
            if client is not None:
                client.set(key, encoded, nx=True)
                raw = client.get(key)
                baseline = json.loads(str(raw)) if raw else dict(numeric)
            else:
                state.set_sync(key, encoded)
    except Exception:
        baseline = dict(numeric)
    classifications = {
        name.split(":", 1)[1]: max(0, value - int(baseline.get(name) or 0))
        for name, value in numeric.items()
        if name.startswith("classification:")
    }
    return _reconcile_window(
        scanned=max(0, numeric["scanned"] - int(baseline.get("scanned") or 0)),
        delivered=max(0, numeric["delivered"] - int(baseline.get("delivered") or 0)),
        classifications=classifications,
        source=f"lifetime_minus_deployment_baseline:{deployment_id}",
    )


def _record_engine_pulse_health(
    *,
    status: str,
    stats: dict[str, Any] | None = None,
    error: str | None = None,
    recipients: int = 0,
    recipients_attempted: int = 0,
) -> None:
    payload = {
        "status": str(status or "unknown"),
        "heartbeat_at": datetime.now(timezone.utc).isoformat(),
        "interval_seconds": max(60, int(os.getenv("ENGINE_PULSE_INTERVAL_SECONDS", "3600") or 3600)),
        # "recipients" is retained for backward-compatible consumers and means
        # successfully delivered pulse notifications.
        "recipients": int(recipients or 0),
        "recipients_delivered": int(recipients or 0),
        "recipients_attempted": int(recipients_attempted or 0),
        "notification_complete": bool(
            int(recipients_attempted or 0) > 0 and int(recipients or 0) == int(recipients_attempted or 0)
        ),
        "error": str(error or "") or None,
    }
    if isinstance(stats, dict):
        payload.update(
            {
                "scanned": int(stats.get("scanned") or 0),
                "delivered": int(stats.get("delivered") or 0),
                "accounted": int(stats.get("accounted") or 0),
                "unaccounted": int(stats.get("unaccounted") or 0),
                "db_signals": int((stats.get("sources") or {}).get("db_signals") or 0),
                "db_deliveries": int((stats.get("sources") or {}).get("db_deliveries") or 0),
                "generated_at": stats.get("generated_at"),
            }
        )
        payload["counter_invariant_ok"] = int(payload["unaccounted"]) == 0
    try:
        from core.redis_state import state

        state.set_sync("engine:pulse:health", json.dumps(payload, sort_keys=True))
    except Exception:
        logger.debug("[admin_pulse] unable to persist pulse health", exc_info=True)


def _engine_pulse_health() -> dict[str, Any]:
    try:
        from core.redis_state import state

        raw = state.get_sync("engine:pulse:health")
        payload = raw if isinstance(raw, dict) else json.loads(str(raw or "{}"))
        heartbeat = datetime.fromisoformat(str(payload.get("heartbeat_at") or "").replace("Z", "+00:00"))
        age_seconds = max(0.0, (datetime.now(timezone.utc) - heartbeat.astimezone(timezone.utc)).total_seconds())
        interval = max(60, int(payload.get("interval_seconds") or 3600))
        payload["heartbeat_age_seconds"] = age_seconds
        payload["proven"] = (
            str(payload.get("status") or "") == "healthy"
            and bool(payload.get("counter_invariant_ok"))
            and age_seconds <= max(900, interval * 2)
        )
        return payload
    except Exception:
        return {"status": "missing", "proven": False, "heartbeat_age_seconds": None}


def _shadow_tracker_health() -> dict[str, Any]:
    try:
        from core.redis_state import state

        raw = state.get_sync("shadow:tracker:health")
        payload = raw if isinstance(raw, dict) else json.loads(str(raw or "{}"))
        heartbeat = datetime.fromisoformat(str(payload.get("heartbeat_at") or "").replace("Z", "+00:00"))
        age_seconds = max(0.0, (datetime.now(timezone.utc) - heartbeat.astimezone(timezone.utc)).total_seconds())
        interval = max(15, int(payload.get("interval_seconds") or 60))
        status = str(payload.get("status") or "unknown")
        payload["heartbeat_age_seconds"] = age_seconds
        expected_sha = str(os.getenv("RAILWAY_GIT_COMMIT_SHA") or os.getenv("GIT_COMMIT_SHA") or "")
        payload["release_match"] = not expected_sha or str(payload.get("git_sha") or "") == expected_sha
        payload["proven"] = (
            status in {"starting", "idle", "healthy"}
            and age_seconds <= max(180, interval * 3)
            and payload["release_match"]
        )
        return payload
    except Exception:
        return {"status": "missing", "proven": False, "heartbeat_age_seconds": None}


async def compute_engine_health(window_hours: int = 1) -> dict[str, Any]:
    """Collect engine health stats for the last `window_hours` hours.

    Now uses GlobalStats for real-time engine metrics instead of only DB queries.
    Falls back to DB-only if GlobalStats not available.
    """
    # Try to get stats from GlobalStats first (real-time from engine).
    # A fresh deploy can legitimately have cold Redis/process counters while DB
    # rows already prove recent activity, so DB evidence is merged below.
    global_scanned = 0
    global_delivered = 0
    global_vetoed = {}
    use_global_stats = False

    try:
        from engine.stats_manager import stats

        global_stats = stats.get_stats()
        global_scanned = global_stats.get("scanned", 0)
        global_delivered = global_stats.get("delivered", 0)
        global_vetoed = {
            "regime": global_stats.get("vetoed_regime", 0),
            "squeeze": global_stats.get("vetoed_squeeze", 0),
            "microstructure": global_stats.get("vetoed_microstructure", 0),
            "score": global_stats.get("vetoed_score", 0),
            "ml": global_stats.get("vetoed_ml", 0),
            "unclassified_legacy": global_stats.get("vetoed_other", 0),
        }
        use_global_stats = True
        logger.info("[admin_pulse] Using GlobalStats for real-time metrics")
    except ImportError:
        logger.debug("[admin_pulse] GlobalStats not available, using DB fallback")

    db_reason_rows = []
    db_top_assets: list[dict[str, Any]] = []
    db_top_strategies: list[dict[str, Any]] = []
    db_profile_counts: dict[str, int] = {}
    db_timeframe_counts: dict[str, int] = {}
    db_signal_quality: dict[str, float] = {}
    db_window_failed = False
    db_shadow_ok = False
    db_shadow = {
        "db_total": 0,
        "db_pending": 0,
        "db_tracked": 0,
        "db_false_negative": 0,
        "db_correct_block": 0,
        "db_partial_win": 0,
    }

    # Always get DB-based counts for delivered signals and shadow metrics
    try:
        from db.session import get_session
        from sqlalchemy import text
        from core.redis_state import state

        # Naive UTC: decision_log, signals and signal_deliveries store
        # ``timestamp without time zone``, and asyncpg refuses an aware
        # datetime for them ("can't subtract offset-naive and offset-aware
        # datetimes"). With an aware value every window query here failed and
        # the pulse silently showed lifetime counters (found 8 Nov 2026).
        since = (datetime.now(timezone.utc) - timedelta(hours=max(1, int(window_hours or 1)))).replace(tzinfo=None)
        params = {"since": since, "min_id": 0}

        async with get_session() as session:
            # Bound every decision_log read by primary key as well as time: the
            # table holds millions of rows, and a window query that times out
            # silently dropped the pulse to the engine's lifetime counters
            # (owner report, 4-6 Nov 2026: "ml: 736224" in every hourly pulse).
            try:
                from services.strategy_scorecard import _first_id_after

                max_id = int((await session.execute(text("SELECT COALESCE(MAX(id), 0) FROM decision_log"))).scalar() or 0)
                params["min_id"] = await _first_id_after(session, since, max_id)
            except Exception as bound_err:
                logger.warning("[admin_pulse] decision_log id bound unavailable: %s", bound_err)
            # Check if created_at column exists in decision_log
            try:
                scanned_row = (
                    await session.execute(
                        text("SELECT COUNT(*) FROM decision_log WHERE id >= :min_id AND created_at >= :since"),
                        params,
                    )
                ).first()
                db_scanned = int(scanned_row[0] or 0) if scanned_row else 0

                # Decision counts are useful source evidence, but the admin-facing
                # rejection breakdown below is bucketed by reason so ML/regime/
                # microstructure filters do not disappear into "other".
                rej_rows = (
                    await session.execute(
                        text(
                            "SELECT decision, COUNT(*) FROM decision_log WHERE id >= :min_id AND created_at >= :since "
                            "GROUP BY decision"
                        ),
                        params,
                    )
                ).fetchall()
                db_rejected_by = {str(r[0] or ""): int(r[1] or 0) for r in (rej_rows or [])}
                reason_rows = (
                    await session.execute(
                        text(
                            "SELECT reason, decision, COUNT(*) FROM decision_log "
                            "WHERE id >= :min_id AND created_at >= :since "
                            "AND decision IN ('rejected','skipped','delayed','suppressed') "
                            "GROUP BY reason, decision ORDER BY COUNT(*) DESC"
                        ),
                        params,
                    )
                ).fetchall()
                db_reason_rows = list(reason_rows or [])
            except Exception as e:
                logger.warning("[admin_pulse] decision_log window query failed: %s: %s", type(e).__name__, e)
                db_scanned = 0
                db_rejected_by = {}
                db_window_failed = True

                # Compatibility SQL contract: FROM signal_deliveries WHERE delivered_at >= :since AND sent_ok IS TRUE
                # SignalDelivery uses delivered_at in the ORM; some old tables
                # may have created_at, so try delivered_at first then fallback.
            try:
                delivered_row = (
                    await session.execute(
                        text(
                            "SELECT COUNT(*) FROM signal_deliveries "
                            "WHERE delivered_at >= :since AND sent_ok IS TRUE "
                            "AND telegram_message_id IS NOT NULL "
                            "AND COALESCE(delivery_confirmed_at, delivered_at, last_attempt_at) >= :since"
                        ),
                        params,
                    )
                ).first()
                db_delivered = int(delivered_row[0] or 0) if delivered_row else 0
            except Exception:
                try:
                    delivered_row = (
                        await session.execute(
                            text(
                                "SELECT COUNT(DISTINCT signal_id) FROM signal_deliveries WHERE created_at >= :since AND sent_ok IS TRUE"
                            ),
                            params,
                        )
                    ).first()
                    db_delivered = int(delivered_row[0] or 0) if delivered_row else 0
                except Exception:
                    db_delivered = 0

            try:
                issued_row = (
                    await session.execute(
                        text("SELECT COUNT(*) FROM signals WHERE created_at >= :since"),
                        params,
                    )
                ).first()
                db_issued = int(issued_row[0] or 0) if issued_row else 0
            except Exception:
                db_issued = 0

            try:
                top_asset_rows = (
                    await session.execute(
                        text(
                            "SELECT asset, COUNT(*) FROM signals WHERE created_at >= :since "
                            "GROUP BY asset ORDER BY COUNT(*) DESC LIMIT 5"
                        ),
                        params,
                    )
                ).fetchall()
                db_top_assets = _top_pairs(list(top_asset_rows or []))
            except Exception:
                db_top_assets = []

            try:
                top_strategy_rows = (
                    await session.execute(
                        text(
                            "SELECT strategy_name, COUNT(*) FROM signals WHERE created_at >= :since "
                            "GROUP BY strategy_name ORDER BY COUNT(*) DESC LIMIT 5"
                        ),
                        params,
                    )
                ).fetchall()
                db_top_strategies = _top_pairs(list(top_strategy_rows or []))
            except Exception:
                db_top_strategies = []

            try:
                tf_rows = (
                    await session.execute(
                        text(
                            "SELECT timeframe, COUNT(*) FROM signals WHERE created_at >= :since "
                            "GROUP BY timeframe ORDER BY COUNT(*) DESC"
                        ),
                        params,
                    )
                ).fetchall()
                for row in list(tf_rows or []):
                    tf = str(row[0] or "unknown")
                    count = int(row[1] or 0)
                    db_timeframe_counts[tf] = count
                    profile = _profile_from_timeframe(tf)
                    db_profile_counts[profile] = int(db_profile_counts.get(profile, 0) + count)
            except Exception:
                db_timeframe_counts = {}
                db_profile_counts = {}

            try:
                quality_row = (
                    await session.execute(
                        text(
                            "SELECT AVG(score), MAX(score), AVG(ml_probability), AVG(rr_estimate) "
                            "FROM signals WHERE created_at >= :since"
                        ),
                        params,
                    )
                ).first()
                if quality_row:
                    db_signal_quality = {
                        "avg_score": float(quality_row[0] or 0.0),
                        "max_score": float(quality_row[1] or 0.0),
                        "avg_ml_probability": float(quality_row[2] or 0.0),
                        "avg_rr": float(quality_row[3] or 0.0),
                    }
            except Exception:
                db_signal_quality = {}

            try:
                shadow_row = (
                    await session.execute(
                        text(
                            "SELECT COUNT(*), "
                            "SUM(CASE WHEN outcome_tracked_at IS NULL THEN 1 ELSE 0 END), "
                            "SUM(CASE WHEN outcome_tracked_at IS NOT NULL THEN 1 ELSE 0 END), "
                            "SUM(CASE WHEN actual_outcome LIKE 'tp%' THEN 1 ELSE 0 END), "
                            "SUM(CASE WHEN actual_outcome IN ('sl','stop','stopped') THEN 1 ELSE 0 END), "
                            "SUM(CASE WHEN actual_outcome IN ('tp1','tp2','partial_win') THEN 1 ELSE 0 END) "
                            "FROM ml_rejected_signals WHERE id >= :min_id AND created_at >= :since"
                        ),
                        params,
                    )
                ).first()
                if shadow_row:
                    db_shadow = {
                        "db_total": int(shadow_row[0] or 0),
                        "db_pending": int(shadow_row[1] or 0),
                        "db_tracked": int(shadow_row[2] or 0),
                        "db_false_negative": int(shadow_row[3] or 0),
                        "db_correct_block": int(shadow_row[4] or 0),
                        "db_partial_win": int(shadow_row[5] or 0),
                    }
                    db_shadow_ok = True
            except Exception as shadow_err:
                logger.warning("[admin_pulse] shadow window query failed: %s: %s", type(shadow_err).__name__, shadow_err)
    except Exception as db_err:
        logger.warning("[admin_pulse] DB query failed: %s: %s", type(db_err).__name__, db_err)
        db_window_failed = True
        db_shadow_ok = False
        db_scanned = 0
        db_delivered = 0
        db_issued = 0
        db_rejected_by = {}

    # Get shadow counters from Redis
    try:
        from core.redis_state import state

        total_tracked = int(state.get_sync("shadow:counts:total_tracked") or 0)
        false_neg = int(state.get_sync("shadow:counts:false_negative") or 0)
        correct_block = int(state.get_sync("shadow:counts:correct_block") or 0)
        partial_win = int(state.get_sync("shadow:counts:partial_win") or 0)
    except Exception:
        total_tracked = false_neg = correct_block = partial_win = 0

    # Window figures from the database when the query worked; otherwise the
    # Redis lifetime counters, labelled as such. Mixing the two with max()
    # reported lifetime totals under a "trailing 1h" heading.
    if db_shadow_ok:
        total_tracked = int(db_shadow.get("db_tracked") or 0)
        false_neg = int(db_shadow.get("db_false_negative") or 0)
        correct_block = int(db_shadow.get("db_correct_block") or 0)
        partial_win = int(db_shadow.get("db_partial_win") or 0)
        shadow_source = "window"
    else:
        shadow_source = "lifetime_counters"
    shadow_winner_rate = (false_neg / max(1, total_tracked)) * 100.0 if total_tracked > 0 else 0.0

    latest_cycle = _latest_cycle_state()
    cycle_pipeline = latest_cycle.get("pipeline_stats") if isinstance(latest_cycle, dict) else {}
    if not isinstance(cycle_pipeline, dict):
        cycle_pipeline = {}
    try:
        cycle_attempted = int(latest_cycle.get("assets_attempted") or cycle_pipeline.get("assets_attempted") or 0)
    except Exception:
        cycle_attempted = 0
    try:
        cycle_delivered = int(latest_cycle.get("dispatched") or 0)
    except Exception:
        cycle_delivered = 0
    cycle_rejected_by = _cycle_rejection_buckets(latest_cycle)

    global_total = (
        int(global_scanned or 0) + int(global_delivered or 0) + sum(int(v or 0) for v in (global_vetoed or {}).values())
    )
    # Decision accounting and recipient delivery are different units. Prefer
    # the decision_log row count whenever available; signal rows/deliveries are
    # separate evidence and must never inflate the number of decisions evaluated.
    if int(db_scanned or 0) > 0:
        scanned = int(db_scanned or 0)
    elif cycle_attempted > 0:
        scanned = cycle_attempted
    else:
        scanned = int(global_scanned or 0)

    if int(db_delivered or 0) > 0:
        delivered = int(db_delivered or 0)
    elif latest_cycle:
        delivered = cycle_delivered
    else:
        delivered = int(global_delivered or 0)

    db_rejection_buckets: dict[str, int] = {}
    top_rejection_reasons: list[dict[str, Any]] = []
    for row in list(db_reason_rows or []):
        try:
            reason = str(row[0] or "")
            decision = str(row[1] or "")
            count = int(row[2] or 0)
        except Exception:
            continue
        bucket = _rejection_bucket(reason, decision)
        db_rejection_buckets[bucket] = int(db_rejection_buckets.get(bucket, 0) + count)
        if len(top_rejection_reasons) < 8:
            top_rejection_reasons.append(
                {
                    "bucket": bucket,
                    "reason": reason or decision or "unknown",
                    "count": count,
                }
            )
    if db_rejection_buckets or db_rejected_by:
        rejected_by = db_rejection_buckets or db_rejected_by
        rejected_source = "window"
    elif cycle_rejected_by:
        rejected_by = cycle_rejected_by
        rejected_source = "latest_cycle"
    elif use_global_stats and global_total > 0:
        rejected_by = dict(global_vetoed or {})
        rejected_source = "lifetime_counters"
    else:
        rejected_by = {}
        rejected_source = "none"

    # Account decision rows by decision classification, not by recipient fanout.
    # A generated/accepted/observed decision is still accounted even when zero
    # recipients were delivered in the window. Conversely one signal may have
    # many recipient deliveries, which must not over-count decision rows.
    if int(db_scanned or 0) > 0:
        accounted = sum(int(v or 0) for v in (db_rejected_by or {}).values())
        accounting_source = "decision_log"
    elif cycle_attempted > 0:
        cycle_generated = int(
            (latest_cycle or {}).get("generated_signals")
            or (cycle_pipeline or {}).get("generated_signals")
            or 0
        )
        accounted = cycle_generated + sum(int(v or 0) for v in (cycle_rejected_by or {}).values())
        accounting_source = "engine_cycle"
    else:
        # GlobalStats historically exposes scan attempts and veto counters but
        # not a complete per-decision classification. Do not manufacture a
        # missing-row alert from incomplete units.
        accounted = int(scanned or 0)
        accounting_source = "global_stats_fallback"
    accounting_delta = int(scanned or 0) - int(accounted or 0)
    unaccounted = abs(accounting_delta)

    try:
        from data.fetcher import get_provider_health_snapshot

        provider_snapshot = get_provider_health_snapshot()
        provider_summary = {
            "total": len(provider_snapshot),
            "unhealthy": sum(1 for item in provider_snapshot.values() if not bool((item or {}).get("healthy", True))),
            "alerted": sum(1 for item in provider_snapshot.values() if bool((item or {}).get("alerted"))),
        }
    except Exception:
        provider_summary = {"total": 0, "unhealthy": 0, "alerted": 0}

    return {
        "scanned": scanned,
        "delivered": delivered,
        "rejected_by": rejected_by,
        "rejected_source": rejected_source,
        "db_window_failed": bool(db_window_failed),
        "accounted": accounted,
        "unaccounted": unaccounted,
        "latest_cycle": latest_cycle,
        "top_rejection_reasons": top_rejection_reasons,
        "top_assets": db_top_assets,
        "top_strategies": db_top_strategies,
        "profile_counts": db_profile_counts,
        "timeframe_counts": db_timeframe_counts,
        "signal_quality": db_signal_quality,
        "providers": provider_summary,
        "sources": {
            "global_stats": bool(use_global_stats),
            "global_total": int(global_total),
            "db_decisions": int(db_scanned or 0),
            "db_signals": int(db_issued or 0),
            "db_deliveries": int(db_delivered or 0),
            "cycle_attempted": int(cycle_attempted or 0),
            "cycle_status": str(latest_cycle.get("status") or "") if isinstance(latest_cycle, dict) else "",
            "accounting_source": accounting_source,
            "accounting_delta": int(accounting_delta),
        },
        "shadow": {
            "total_tracked": total_tracked,
            "db_total": int(db_shadow.get("db_total") or 0),
            "pending": int(db_shadow.get("db_pending") or 0),
            "false_negative": false_neg,
            "correct_block": correct_block,
            "partial_win": partial_win,
            "shadow_winner_rate_pct": shadow_winner_rate,
            "tracker": _shadow_tracker_health(),
            "source": shadow_source,
        },
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }


def _source_note(source: Any) -> str:
    return {
        "window": "",
        "latest_cycle": " (latest engine cycle only)",
        "lifetime_counters": " (lifetime totals since the counters started, not this window)",
    }.get(str(source or ""), "")


_PULSE_REASON_LABELS = {
    "ml_filter": "ML filter",
    "candidate_shadow_observation": "challenger shadow log",
    "structure_setup_shadow": "structure shadow log",
    "no_usable_candles": "no usable candles",
}


def _pulse_headline(stats: dict[str, Any], window_hours: int) -> str:
    """Three plain lines on top of the hourly pulse (14 Dec 2026).

    The owner received 117 pulses that opened with raw counters; this says
    first whether the engine is healthy, whether anything was sent and the most
    frequent refusal reasons, and only then the detail.
    """
    scanned = int(stats.get("scanned") or 0)
    unaccounted = int(stats.get("unaccounted") or 0)
    delivered = int(stats.get("delivered") or 0)
    generated = int((stats.get("sources") or {}).get("db_signals") or 0)
    span = "hour" if int(window_hours) == 1 else f"{window_hours} h"
    lines = []
    if unaccounted:
        lines.append(f"⚠️ {unaccounted:,} of {scanned:,} decisions are unaccounted for: check the engine.")
    else:
        lines.append(f"✅ Healthy: {scanned:,} setups checked this {span}, all accounted for.")
    if generated or delivered:
        lines.append(f"📨 {generated:,} signal(s) issued, {delivered:,} delivery(ies) confirmed.")
    else:
        reasons = []
        for item in (stats.get("top_rejection_reasons") or [])[:3]:
            raw = str(item.get("reason") or "").strip()
            label = _PULSE_REASON_LABELS.get(raw, raw[:40] or str(item.get("bucket") or "other"))
            reasons.append(f"{label} {int(item.get('count') or 0):,}")
        lines.append("📭 No signal sent." + (f" Most frequent refusals: {' · '.join(reasons)}." if reasons else ""))
    shadow = stats.get("shadow") or {}
    reached, stopped = int(shadow.get("false_negative") or 0), int(shadow.get("correct_block") or 0)
    if reached + stopped:
        lines.append(f"🛡️ Refused setups tracked: {reached} reached TP1, {stopped} hit the stop first.")
    return "\n".join(lines) + "\n"


async def send_admin_pulse_via_telegram(window_hours: int = 1) -> bool:
    try:
        # Engine health is an accounting/integrity signal. Telegram is only one
        # notification transport and must not make healthy engine counters fail
        # readiness when the channel is intentionally absent (for example
        # isolated staging).
        stats = await compute_engine_health(window_hours=window_hours)
        invariant_ok = int(stats.get("unaccounted") or 0) == 0
        token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        if not token:
            logger.debug("[admin_pulse] no telegram token configured")
            _record_engine_pulse_health(
                status="healthy" if invariant_ok else "degraded",
                stats=stats,
                error="telegram_token_missing" if invariant_ok else "counter_invariant_failed",
            )
            return False

        from config import OWNER_IDS, ADMIN_IDS

        recipients = sorted({int(x) for x in ((OWNER_IDS or set()) | (ADMIN_IDS or set()))})
        if not recipients:
            logger.debug("[admin_pulse] no recipients configured")
            _record_engine_pulse_health(
                status="healthy" if invariant_ok else "degraded",
                stats=stats,
                error="admin_recipients_missing" if invariant_ok else "counter_invariant_failed",
            )
            return False

        txt = (
            f"🫀 Engine Pulse ({window_hours}h)\n"
            + _pulse_headline(stats, window_hours)
            + "\n— Details —\n"
            f"Scope: global | Window: trailing {window_hours}h\n\n"
            f"Decision rows evaluated: {stats.get('scanned', 0)}\n"
            f"Signals generated: {(stats.get('sources') or {}).get('db_signals', 0)}\n"
            f"Confirmed recipient deliveries: {stats.get('delivered', 0)}\n"
            f"Accounted: {stats.get('accounted', 0)}\n"
            f"Unaccounted: {stats.get('unaccounted', 0)}\n"
        )
        if stats.get("db_window_failed"):
            txt += ("⚠️ Decision log unavailable for this window; decision figures below come from the "
                    "latest engine cycle, not the whole window.\n")
        txt += "Rejected breakdown" + _source_note(stats.get("rejected_source")) + ":\n"
        for k, v in (stats.get("rejected_by") or {}).items():
            txt += f"- {k}: {v}\n"
        cycle = stats.get("latest_cycle") or {}
        if cycle:
            pipeline = cycle.get("pipeline_stats") if isinstance(cycle, dict) else {}
            pipeline = pipeline if isinstance(pipeline, dict) else {}
            txt += (
                "\nLatest cycle:\n"
                f"- status: {cycle.get('status', 'unknown')}\n"
                f"- cycle: {cycle.get('cycle', 'n/a')}\n"
                f"- assets attempted: {cycle.get('assets_attempted', pipeline.get('assets_attempted', 0))}\n"
                f"- market data assets: {cycle.get('market_data_assets', pipeline.get('market_data_assets', 0))}\n"
                f"- generated: {cycle.get('generated_signals', 0)}\n"
                f"- max score: {_score_text(cycle.get('max_score'), cycle.get('max_score_pre_threshold', pipeline.get('max_score_pre_threshold')))}\n"
                f"- duration ms: {cycle.get('duration_ms', 'n/a')}\n"
            )
            if cycle.get("max_score_absent_reason"):
                txt += f"- max score absent: {cycle.get('max_score_absent_reason')}\n"
            if cycle.get("market_fetch_error"):
                txt += f"- market fetch error: {cycle.get('market_fetch_error')}\n"
            drought_lines = _cycle_signal_drought_summary(stats)
            if drought_lines:
                txt += "\n" + "\n".join(drought_lines) + "\n"
        if window_hours >= 24 and os.getenv("PULSE_FUNNEL_ENABLED", "1").strip().lower() not in {"0", "false", "off"}:
            # Daily: per market, what refused the setups and how those refused setups turned out
            # (owner, 14 Dec 2026: "no fx, stocks or commodities signals in over a month").
            try:
                from observability.signal_funnel import format_report, fresh_snapshot

                txt += "\n" + "\n".join(format_report(await fresh_snapshot(), per_class=2))[:2500] + "\n"
            except Exception:
                logger.debug("[admin_pulse] funnel summary skipped", exc_info=True)
        quality = stats.get("signal_quality") or {}
        if quality and not float(quality.get("max_score") or 0.0):
            # No signal issued in the window: show the real candidate scores instead of zeros (10 Nov 2026).
            pipeline = (cycle or {}).get("pipeline_stats") if isinstance(cycle, dict) else {}
            pipeline = pipeline if isinstance(pipeline, dict) else {}
            best = (cycle or {}).get("max_score_pre_threshold", pipeline.get("max_score_pre_threshold"))
            raw_max = (cycle or {}).get("ml_raw_max", pipeline.get("ml_raw_probability_max"))
            bar = (cycle or {}).get("ml_threshold_raw", pipeline.get("ml_threshold_raw"))
            txt += (
                "\nQuality snapshot (no signal issued in this window):\n"
                f"- best candidate score this cycle: {_score_text(None, best)}\n"
                f"- best ML raw score this cycle: {_pct_text(raw_max)} (bar {_pct_text(bar)})\n"
            )
            quality = {}
        if quality:
            txt += (
                "\nQuality snapshot:\n"
                f"- avg score: {float(quality.get('avg_score') or 0.0):.1f}\n"
                f"- max score: {float(quality.get('max_score') or 0.0):.1f}\n"
                f"- avg ML: {float(quality.get('avg_ml_probability') or 0.0) * 100.0:.1f}%\n"
                f"- avg R/R: {float(quality.get('avg_rr') or 0.0):.2f}\n"
            )
        profiles = stats.get("profile_counts") or {}
        if profiles:
            ordered_profiles = ["scalp", "day", "swing", "position", "flip", "unknown"]
            profile_txt = ", ".join(
                f"{name}={int(profiles.get(name) or 0)}"
                for name in ordered_profiles
                if int(profiles.get(name) or 0) > 0
            )
            if profile_txt:
                txt += f"\nProfiles: {profile_txt}\n"
        top_assets = stats.get("top_assets") or []
        if top_assets:
            txt += "Top assets: " + ", ".join(f"{x.get('name')}({x.get('count')})" for x in top_assets[:5]) + "\n"
        top_strategies = stats.get("top_strategies") or []
        if top_strategies:
            txt += (
                "Top strategies: " + ", ".join(f"{x.get('name')}({x.get('count')})" for x in top_strategies[:5]) + "\n"
            )
        top_reasons = stats.get("top_rejection_reasons") or []
        if top_reasons:
            txt += "\nTop rejection reasons:\n"
            for item in top_reasons[:5]:
                txt += f"- {item.get('bucket')}: {item.get('reason')} ({item.get('count')})\n"
        sh = stats.get("shadow") or {}
        txt += (
            f"\nShadow{_source_note(sh.get('source'))} (tracked rejects): {sh.get('total_tracked', 0)}\n"
            f"Shadow Pending: {sh.get('pending', 0)} / DB total {sh.get('db_total', 0)}\n"
            # Labels follow the plan since 3 Nov 2026: tp1/tp2/tp3 = highest
            # target reached before the stop, so "would have hit TP3" was wrong.
            f"Blocked setups that reached TP1 or better: {sh.get('false_negative', 0)}\n"
            f"Blocked setups that hit the stop first: {sh.get('correct_block', 0)}\n"
            f"  of the TP1-or-better, stopped at entry after TP1/TP2: {sh.get('partial_win', 0)}\n"
            f"Share of tracked blocks that reached TP1+: {sh.get('shadow_winner_rate_pct', 0.0):.1f}%\n"
        )
        # Where delivery time goes (owner finding, 8 Nov 2026: entries arrive late).
        try:
            from db.session import get_session as _lat_session
            from services.delivery_latency import delivery_latency_report, format_latency_lines

            async with _lat_session(label="admin_pulse.latency", timeout_seconds=10) as _ls:
                _latency = await delivery_latency_report(_ls, hours=max(24, int(window_hours or 1)))
                await _ls.rollback()
            if _latency.get("groups"):
                txt += "\n" + "\n".join(format_latency_lines(_latency, limit=4)) + "\n"
        except Exception as _lat_err:
            logger.debug("[admin_pulse] latency section unavailable: %s", _lat_err)
        providers = stats.get("providers") or {}
        if providers:
            txt += (
                "\nProviders: "
                f"total={int(providers.get('total') or 0)}, "
                f"unhealthy={int(providers.get('unhealthy') or 0)}, "
                f"alerted={int(providers.get('alerted') or 0)}\n"
            )
        src = stats.get("sources") or {}
        if (
            int(src.get("global_total") or 0) == 0
            and int(src.get("db_decisions") or 0) == 0
            and int(src.get("db_signals") or 0) == 0
        ):
            txt += "\nNote: no engine/DB activity was observed in this window yet; this may be a cold-start pulse.\n"

        import requests

        sent = 0
        for rid in recipients:
            try:
                # Telegram caps a message at 4,096 characters; the daily pulse with the funnel can
                # exceed that, so it goes out in parts. A recipient counts as reached on part one.
                parts = [txt[i:i + 3900] for i in range(0, len(txt), 3900)] or [txt]
                ok_first = False
                for index, part in enumerate(parts):
                    response = requests.post(
                        f"https://api.telegram.org/bot{token}/sendMessage",
                        json={"chat_id": int(rid), "text": part},
                        timeout=6,
                    )
                    if index == 0:
                        ok_first = bool(getattr(response, "ok", False))
                if ok_first:
                    sent += 1
            except Exception:
                continue
        # Engine integrity and notification reachability are separate concerns.
        # Readiness consumes the former; this function's boolean return still
        # reports whether Telegram delivery itself succeeded.
        notification_reachable = sent > 0
        status = "healthy" if invariant_ok else "degraded"
        error = None
        if not invariant_ok:
            error = "counter_invariant_failed"
        elif not notification_reachable:
            error = f"telegram_unreachable_0_of_{len(recipients)}"
        elif sent < len(recipients):
            logger.warning(
                "[admin_pulse] partial Telegram fanout delivered=%s attempted=%s; engine health remains valid",
                sent,
                len(recipients),
            )
        _record_engine_pulse_health(
            status=status,
            stats=stats,
            error=error,
            recipients=sent,
            recipients_attempted=len(recipients),
        )
        return bool(invariant_ok and notification_reachable)
    except Exception as exc:
        logger.error("[admin_pulse] send error: %s", exc)
        _record_engine_pulse_health(status="error", error=f"{type(exc).__name__}:{exc}")
        return False


async def send_weekly_filter_efficacy_via_telegram(window_days: int = 7) -> bool:
    """Run the configured AI weekly filter-efficacy review and post summary to admins.

    This delegates to services.gemini_ml.run_gemini_review_pipeline which already
    collects DB aggregates and stores the review in runtime_state.
    """
    token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        logger.debug("[admin_pulse] no telegram token configured for weekly report")
        return False
    try:
        from config import OWNER_IDS, ADMIN_IDS

        recipients = sorted({int(x) for x in ((OWNER_IDS or set()) | (ADMIN_IDS or set()))})
        if not recipients:
            logger.debug("[admin_pulse] no recipients configured for weekly report")
            return False

        has_openai = bool((os.getenv("OPENAI_API_KEY") or os.getenv("CODEX_OPENAI_API_KEY") or "").strip())
        has_gemini = bool((os.getenv("GEMINI_API_KEY") or "").strip())
        if not (has_openai or has_gemini):
            logger.debug("[admin_pulse] no external AI provider configured; skipping weekly filter efficacy")
            return False

        # run the provider-routed weekly pipeline (it persists results and returns review)
        try:
            from services import gemini_ml

            review = await gemini_ml.run_gemini_review_pipeline(trigger="weekly_filter_efficacy", scope="weekly")
        except Exception as exc:
            logger.exception("[admin_pulse] AI weekly review failed: %s", exc)
            return False

        # Build message: concise top-level summary + short delivered vs shadow outcome table
        summary = review.get("review") if isinstance(review, dict) else str(review or "")
        stats = review.get("aggregate") if isinstance(review, dict) else {}

        # Delivered outcomes (DB): last window_days days
        delivered_total = delivered_wins = delivered_losses = 0
        try:
            from db.session import get_session
            from sqlalchemy import text

            # outcomes.closed_at is timestamp without time zone: bind naive UTC.
            since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=max(1, int(window_days or 7)))
            async with get_session() as session:
                row = (
                    await session.execute(
                        text(
                            "SELECT COUNT(*) AS total, SUM(CASE WHEN o.status IN ('tp','tp1','tp2','tp3','partial_tp') THEN 1 ELSE 0 END) AS wins, SUM(CASE WHEN o.status = 'sl' THEN 1 ELSE 0 END) AS losses FROM outcomes o WHERE o.closed_at >= :since"
                        ),
                        {"since": since},
                    )
                ).first()
                if row:
                    delivered_total = int(row[0] or 0)
                    delivered_wins = int(row[1] or 0)
                    delivered_losses = int(row[2] or 0)
        except Exception:
            delivered_total = delivered_wins = delivered_losses = 0

        # Shadow outcomes: prefer Redis counters, but also try DB ml_rejected_signals if available
        try:
            from core.redis_state import state

            total_tracked = int(state.get_sync("shadow:counts:total_tracked") or 0)
            false_neg = int(state.get_sync("shadow:counts:false_negative") or 0)
            correct_block = int(state.get_sync("shadow:counts:correct_block") or 0)
            partial_win = int(state.get_sync("shadow:counts:partial_win") or 0)
        except Exception:
            total_tracked = false_neg = correct_block = partial_win = 0

        txt = (
            f"Weekly Filter Efficacy Report ({window_days}d)\n\n"
            f"Signals Issued (recent): {stats.get('issued', 0)}  Rejected: {stats.get('rejected_or_skipped', 0)}\n"
            f"Outcomes (recent): total={stats.get('outcomes_total', 0)} wins={stats.get('wins', 0)} losses={stats.get('losses', 0)}\n\n"
            "Delivered vs Shadow outcomes (last period):\n"
            f"- Delivered: total={delivered_total} | wins={delivered_wins} | losses={delivered_losses}\n"
            f"- Shadow (tracked rejects): total={total_tracked} | false_negatives={false_neg} | correct_blocks={correct_block} | partial_wins={partial_win}\n\n"
        )
        # Truncate review text to keep Telegram messages reasonable; include top recommendations snippet.
        if summary:
            snippet = summary[:2000]
            txt += f"Top Recommendations:\n{snippet}\n"

        import requests

        for rid in recipients:
            try:
                requests.post(
                    f"https://api.telegram.org/bot{token}/sendMessage",
                    json={"chat_id": int(rid), "text": txt},
                    timeout=10,
                )
            except Exception:
                logger.debug("[admin_pulse] failed to send weekly report to %s", rid, exc_info=True)

        return True
    except Exception as exc:
        logger.error("[admin_pulse] weekly send error: %s", exc, exc_info=True)
        return False


async def _claim_pulse_slot(interval_seconds: int) -> bool:
    """Allow only one replica to emit an hourly pulse for the current interval."""
    if str(os.getenv("ENGINE_PULSE_DISTRIBUTED_LOCK_ENABLED", "1") or "1").strip().lower() not in {
        "1",
        "true",
        "yes",
        "on",
    }:
        return True

    ttl = max(
        60,
        int(
            os.getenv("ENGINE_PULSE_LOCK_TTL_SECONDS", str(max(60, interval_seconds - 30)))
            or max(60, interval_seconds - 30)
        ),
    )
    key = str(os.getenv("ENGINE_PULSE_LOCK_KEY", "signalrank:admin_pulse:hourly") or "signalrank:admin_pulse:hourly")

    require_lock = str(os.getenv("APP_ENV", "") or "").strip().lower() == "production" or str(
        os.getenv("ENGINE_PULSE_REQUIRE_DISTRIBUTED_LOCK", "0") or "0"
    ).lower() in {"1", "true", "yes", "on"}

    def _claim() -> bool:
        try:
            from core.redis_state import state

            client = state._get_redis_sync()
            if client is None:
                logger.warning(
                    "[engine_pulse_leadership] acquired=false reason=lock_unavailable required=%s", require_lock
                )
                return not require_lock
            token = f"{os.getpid()}:{datetime.now(timezone.utc).isoformat()}"
            acquired = bool(client.set(key, token, nx=True, ex=ttl))
            logger.info("[engine_pulse_leadership] acquired=%s key=%s ttl=%s", acquired, key, ttl)
            return acquired
        except Exception as exc:
            logger.warning(
                "[engine_pulse_leadership] acquired=false reason=lock_error required=%s error=%s",
                require_lock,
                type(exc).__name__,
            )
            return not require_lock

    return await asyncio.to_thread(_claim)


async def _run_weekly_report_if_due() -> None:
    """Weekly filter-efficacy report: run once per configured weekday/hour."""
    try:
        # Default weekday env not set -> use current weekday (no-op); recommend ADMIN_WEEKLY_REPORT_WEEKDAY=6 for Sunday
        report_weekday = int(os.getenv("ADMIN_WEEKLY_REPORT_WEEKDAY", "6"))
        report_hour = int(os.getenv("ADMIN_WEEKLY_REPORT_HOUR_UTC", "9"))
        now = datetime.now(timezone.utc)
        if now.weekday() == report_weekday and now.hour == report_hour:
            # Avoid duplicate runs by checking runtime_state key
            try:
                from db.session import get_session
                from sqlalchemy import text

                async with get_session() as session:
                    row = (
                        await session.execute(
                            text("SELECT value FROM runtime_state WHERE key = :k"),
                            {"k": "admin_pulse_last_weekly_run"},
                        )
                    ).first()
                    await session.rollback()
                last = None
                if row and row[0]:
                    last = str(row[0])
                # If last run is today, skip
                if last and str(now.date()) in last:
                    pass
                else:
                    # Run the report with no session held: it opens its own, which
                    # waited on this one (one critical lane) and came back empty.
                    try:
                        await send_weekly_filter_efficacy_via_telegram(window_days=7)
                    except Exception:
                        logger.exception("[admin_pulse] weekly report failed")
                    # persist last run
                    val = json.dumps(now.isoformat())
                    async with get_session() as session:
                        await session.execute(
                            text(
                                "INSERT INTO runtime_state(key,value,expires_at,updated_at) VALUES (:k, CAST(:v AS JSONB), NULL, NOW()) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()"
                            ),
                            {"k": "admin_pulse_last_weekly_run", "v": val},
                        )
                        await session.commit()
            except Exception:
                logger.debug("[admin_pulse] weekly run check failed", exc_info=True)
    except Exception:
        logger.debug("[admin_pulse] weekly scheduling check error", exc_info=True)


async def start_pulse_loop(interval_seconds: int = None) -> None:
    interval = (
        int(os.getenv("ENGINE_PULSE_INTERVAL_SECONDS", "3600") or 3600)
        if interval_seconds is None
        else int(interval_seconds)
    )
    initial_delay = int(os.getenv("ENGINE_PULSE_INITIAL_DELAY_SECONDS", "300") or 300)
    if initial_delay > 0:
        await asyncio.sleep(min(initial_delay, max(60, int(interval))))
    while True:
        try:
            if await _claim_pulse_slot(interval):
                await send_admin_pulse_via_telegram(window_hours=1)
            else:
                logger.info("[admin_pulse] duplicate replica pulse skipped")
        except Exception:
            logger.exception("[admin_pulse] loop send failed")
        await _run_weekly_report_if_due()
        await asyncio.sleep(max(60, int(interval)))


def _score_text(issued: Any, candidate: Any) -> str:
    for value, suffix in ((issued, ""), (candidate, " (best candidate, before gates)")):
        try:
            if value is not None:
                return f"{float(value):.1f}{suffix}"
        except (TypeError, ValueError):
            continue
    return "n/a"


def _pct_text(value: Any) -> str:
    try:
        return f"{float(value) * 100.0:.1f}%"
    except (TypeError, ValueError):
        return "n/a"
