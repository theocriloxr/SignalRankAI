#!/usr/bin/env python3
"""
Refactored and fixed main engine loop for SignalRankAI.
- Cleans up control flow and indentation errors
- Adds robust exception handling and logging
- Implements a clear per-asset pipeline: fetch -> indicators -> strategies -> normalize/dedupe -> consensus -> risk/ML -> scoring -> advanced filters -> store -> deliver
- Handles both async/sync provider functions safely
- Contains safe fallbacks for optional modules

Drop this in your repo, review provider/function names if your codebase differs slightly (e.g. method names), and run.
"""

import os
import time
import asyncio
import logging
import threading
import inspect
import json
import math
import pathlib
import uuid
from collections import Counter
from dataclasses import dataclass, field
from typing import Any, Dict, List
from datetime import datetime, timedelta as _timedelta, timezone

logger = logging.getLogger(__name__)

# Gemini signal-review circuit breaker. Railway logs showed repeated 429s
# causing many slow per-signal HTTP attempts. These process-wide guards keep
# the engine fast by degrading to local AI review for a cooldown window.
_GEMINI_REVIEW_LOCK = threading.Lock()
_GEMINI_RATE_LIMIT_UNTIL_MONO = 0.0
_GEMINI_CIRCUIT_REASON = ""


def _market_breaker_scope() -> str:
    """``crypto`` (default): a BTC crash pauses crypto only. ``all``: pause every class."""
    value = str(os.getenv("MARKET_CIRCUIT_BREAKER_SCOPE") or "crypto").strip().lower()
    return value if value in {"crypto", "all"} else "crypto"


def _is_crypto_symbol(symbol: object) -> bool:
    try:
        from services.asset_mapper import classify_asset

        return str(classify_asset(str(symbol)) or "").lower() == "crypto"
    except Exception:
        return str(symbol or "").upper().endswith(("USDT", "USDC", "PERP"))
_GEMINI_REVIEW_WINDOW_STARTED_MONO = 0.0
_GEMINI_REVIEW_WINDOW_CALLS = 0

# Hard blacklist for zombie stablecoins that persist in database
# These have minimal volatility and should never be traded
HARD_BLACKLIST = {
    "USDCUSDT",
    "USDTPERF",
    "DAIUSDT",
    "FDUSDUSDT",
    "USDTUSDC",
    "USDTUSDT",
    "TUSDUSDT",
    "USDEUSDT",
}

# Core engine pieces
from signalrank_telegram.tier_delivery import TierDeliveryManager
from engine.signal_analytics import signal_analytics

# Data layer
from data.fetcher import (
    is_crypto,
    is_binance_blocked,
    market_closed_reason,
    is_fx,
    is_stock,
    is_index,
    _get_provider_errors,
)

try:
    from data.fetcher import is_commodity
except Exception:

    def is_commodity(asset: Any) -> bool:  # type: ignore
        return False


from data.market_data import fetch_market_data_cached
from data.pair_discovery import get_all_trending_pairs, get_all_tradable_assets
from data.indicators import calculate_indicators
from data.indicator_schema import normalize_indicator_schema
from data.news import get_news_sentiment

# Engine pieces
from engine.regime import detect_market_regime
from engine.risk_manager import RiskManager, CorrelationManager
from engine.exit_manager import ExitManager, PartialExitTracker
from engine.filters import SignalFilter
from strategies import run_all_strategies
from engine.consensus import apply_consensus_filter
from engine.risk import risk_check_with_reason
from engine.scoring import calculate_signal_score as score_signal, calculate_confluence
from engine.signal_metrics import resolve_confluence_percent

# Portfolio Exposure Manager (Capital Protection)
# Limits open trades per asset class + direction
try:
    from engine.correlation_filter import exposure_manager
except Exception:

    class _DummyExposureManager:
        async def is_trade_allowed(self, session, asset_class, direction):
            # Missing portfolio controls must never silently allow new exposure.
            return False

    exposure_manager = _DummyExposureManager()
from db.pg_compat import get_all_user_ids_compat, store_signal_compat
from db.repository import persist_decision_log, persist_decision_logs_batch
from engine.signal_deduplicator import MLRejectionTracker
from core.redis_state import state
from config import OWNER_IDS, ADMIN_IDS
from utils.timeutils import now_utc_naive

# Optional advanced features (graceful fallback if missing)
try:
    from data.market_data import detect_order_blocks as _detect_order_blocks
except Exception:

    def _detect_order_blocks(candles, lookback=100) -> bool:  # type: ignore
        return False


# Institutional Grade Derivatives Microstructure (Squeeze Detector)
try:
    from engine.derivatives import SqueezeDetector, get_squeeze_bias
except Exception:

    class SqueezeDetector:
        async def get_squeeze_bias(self, asset: str) -> str:
            return "NEUTRAL"

    async def get_squeeze_bias(asset: str) -> str:
        return "NEUTRAL"


# Institutional Grade Market Circuit Breaker (Flash Crash Protection)
try:
    from engine.market_circuit_breaker import MarketCircuitBreaker, check_market_health
except Exception:

    class MarketCircuitBreaker:
        async def check_market_health(self) -> bool:
            # A missing circuit breaker is an unknown market-health state.
            return False

    async def check_market_health() -> bool:
        return False


# Golden Loop: Gemini Chief Risk Officer (CRO) with technical context
try:
    from services.gemini_ml import gemini_confluence_check_with_tech_context as _gemini_cro_check
except Exception:

    async def _gemini_cro_check(signal, news_headlines, tech_context) -> bool:  # type: ignore
        return True


try:
    from services.economic_calendar import is_no_trade_zone_sync as _is_no_trade_zone_sync, get_macro_news_context
except Exception:

    def _is_no_trade_zone_sync(symbol: str, buffer_minutes: int = 30) -> bool:  # type: ignore
        return False

    async def get_macro_news_context(now=None):  # type: ignore
        return {}


try:
    from engine.mtf_analysis import MultiTimeframeAnalyzer
except Exception:

    class MultiTimeframeAnalyzer:
        def __init__(self):
            pass

        def get_htf_bias(self, *a, **k):
            return {}

        def validate_against_htf(self, *a, **k):
            return False, "mtf_validator_unavailable"

        def get_mtf_confluence(self, *a, **k):
            return 0


try:
    from engine.signal_context import SignalContext, SignalCooldownManager, OneBiasPerTimeframe
except Exception:

    class SignalContext:
        def wait_for_candle_close(self, candles, tf):
            return False

        def calculate_entry_zone(self, entry, atr, dir):
            return {"low": entry, "high": entry}

        def calculate_signal_expiration(self, tf):
            return None

        def detect_trading_session(self):
            return "24x7"

    class SignalCooldownManager:
        def can_send_signal(self, *a, **k):
            return False, "cooldown_manager_unavailable"

        def record_signal(self, *a, **k):
            pass

    class OneBiasPerTimeframe:
        def can_add_signal(self, *a, **k):
            return False, "bias_manager_unavailable"

        def set_bias(self, *a, **k):
            pass


try:
    from engine.advanced_filters import SmartFilterSuite
except Exception:

    class SmartFilterSuite:
        def run_all_filters(self, signal, market_filter_data, session):
            return False, ['advanced_filter_unavailable']


try:
    from engine.tier_notifications import TierNotificationManager
except Exception:

    class TierNotificationManager:
        def notify(self, *a, **k):
            pass


try:
    from engine.ultra_quality_filter import ultra_quality
except Exception:

    class _UltraStub:
        def apply_ultra_filter(self, s):
            return False, "ultra_quality_unavailable", 0

        def calculate_dynamic_position_size(self, *a, **k):
            return 0.0, {"method": "unavailable"}

    ultra_quality = _UltraStub()

try:
    from utils.async_runner import run_sync
except Exception:

    def run_sync(coro):
        return asyncio.get_event_loop().run_until_complete(coro)


_ml_rejection_tracker = MLRejectionTracker()


def _db_call_timeout() -> float:
    """Upper bound for one database round trip made from the engine loop.

    On 2026-10-22 a write on a connection killed by a Postgres restart never
    returned and the loop stalled for six days. Every call below is bounded;
    each caller already treats an error as its safe outcome (skip a log row,
    refuse a trade).
    """
    try:
        value = float(os.getenv("ENGINE_DB_CALL_TIMEOUT_SECONDS", "10") or 10)
    except ValueError:
        return 10.0
    return min(120.0, max(1.0, value)) if value == value else 10.0


def classify_signal_store_error(exc: BaseException) -> str:
    """Classify a signal-storage exception (Phase 19).

    Returns one of: ``signal_reused`` (active-thesis dedup), ``signal_duplicate_blocked``
    (constraint race / unique violation) or ``signal_storage_unexpected_failure``.
    Expected deduplication must never be reported as a storage failure.
    """
    try:
        from sqlalchemy.exc import IntegrityError as _IntegrityError
    except Exception:
        _IntegrityError = None
    try:
        from db.pg_features import SignalDedupBlocked as _SignalDedupBlocked
    except Exception:
        _SignalDedupBlocked = None
    if _SignalDedupBlocked is not None and isinstance(exc, _SignalDedupBlocked):
        return "signal_reused"
    if _IntegrityError is not None and isinstance(exc, _IntegrityError):
        return "signal_duplicate_blocked"
    return "signal_storage_unexpected_failure"


def _check_signal_lock(asset: str, direction: str, timeframe: str) -> bool:
    """Compatibility wrapper: acquire atomically, denying unavailable Redis."""
    try:
        from engine.signal_lock import acquire_signal_lock_sync
        return not acquire_signal_lock_sync(asset, direction, timeframe)
    except Exception as exc:
        logger.warning("[signal_lock] compatibility wrapper failed closed: %s", type(exc).__name__)
        return True


def _release_signal_lock(asset: str, direction: str, timeframe: str) -> None:
    try:
        from engine.signal_lock import release_signal_lock_sync
        release_signal_lock_sync(asset, direction, timeframe)
    except Exception as exc:
        logger.warning("[signal_lock] release compatibility wrapper failed: %s", type(exc).__name__)


def _check_delivery_cooldown(user_id: int, asset: str, direction: str, timeframe: str, tier: str = "free") -> bool:
    """Compatibility wrapper: return True when a user is in delivery cooldown."""
    try:
        from signalrank_telegram.delivery_cooldown import check_delivery_cooldown

        return bool(check_delivery_cooldown(int(user_id), asset, direction))
    except Exception:
        pass
    try:
        from db.pg_features import check_delivery_cooldown

        return bool(check_delivery_cooldown(int(user_id), asset, direction))
    except Exception as exc:
        logger.warning("[delivery_cooldown] compatibility wrapper failed closed: %s", exc)
        return True


# Threshold optimizer for auto-adjusting ML confidence thresholds
_threshold_optimizer = None


class _FallbackThresholdOptimizer:
    """Env-backed threshold optimizer used when the adaptive optimizer is unavailable."""

    def get_threshold(self) -> float:
        return float(os.getenv("ML_PROB_THRESHOLD", "0.40") or 0.40)

    async def analyze_and_adjust(self, force: bool = False):
        return None

    def get_config(self):
        return type(
            "Config",
            (),
            {
                "ml_prob_threshold": self.get_threshold(),
                "min_score_threshold": 48.0,
                "confluence_min": 0.0,
                "last_updated": now_utc_naive(),
                "source": "env",
            },
        )()


try:
    from engine.threshold_optimizer import get_threshold_optimizer

    _threshold_optimizer = get_threshold_optimizer()
except Exception as e:
    logger.warning(f"[engine] threshold_optimizer import failed: {e}, using fallback")
    _threshold_optimizer = _FallbackThresholdOptimizer()
# Track threshold refresh intervals
_last_threshold_refresh: datetime | None = None
_threshold_refresh_interval_hours: int = 6
_last_macro_snapshot_at: datetime | None = None
_macro_snapshot_cache: dict[str, float] | None = None
try:
    _macro_snapshot_refresh_seconds: int = max(
        300,
        int((os.getenv("MACRO_SNAPSHOT_REFRESH_SECONDS") or "900").strip()),
    )
except Exception:
    _macro_snapshot_refresh_seconds = 900


@dataclass(slots=True)
class _GateHeatmapState:
    empty_cycles: dict[str, int] = field(default_factory=dict)
    gate_counts: dict[str, Counter[str]] = field(default_factory=dict)


_diagnostic_state = _GateHeatmapState()


def _provider_source_name(tf_data: dict[str, Any] | None) -> str:
    source = str((tf_data or {}).get("source") or "").strip().lower()
    if source in {"yfinance", "tradingview", "tradingview_connector", "tradingview_legacy"}:
        return source
    return source


# 21 Dec 2026: XMRUSDT logged 1,902 no-usable-candle scans in 33 hours. No crypto
# provider we reach serves it any more, yet it was fetched every cycle. A crypto
# market with no usable candles for NO_CANDLE_BACKOFF_STREAK cycles in a row is
# skipped for a hold that starts at NO_CANDLE_BACKOFF_BASE_SECONDS and doubles up
# to NO_CANDLE_BACKOFF_MAX_SECONDS; one success clears it. Crypto only: FX, stock
# and index markets close, and must be scanned again the moment they open.
_NO_CANDLE_BACKOFF: dict[str, tuple[int, float]] = {}


def _no_candle_backoff_active(asset: str, now: float | None = None) -> bool:
    streak, until = _NO_CANDLE_BACKOFF.get(str(asset).upper(), (0, 0.0))
    return until > (time.time() if now is None else now)


def _note_no_candles(asset: str, now: float | None = None) -> None:
    if not _env_bool("NO_CANDLE_BACKOFF_ENABLED", True) or not is_crypto(asset):
        return
    now = time.time() if now is None else now
    key = str(asset).upper()
    streak = _NO_CANDLE_BACKOFF.get(key, (0, 0.0))[0] + 1
    limit = max(1, int(_env_float("NO_CANDLE_BACKOFF_STREAK", 5)))
    until = 0.0
    if streak >= limit:
        base = max(60.0, _env_float("NO_CANDLE_BACKOFF_BASE_SECONDS", 900.0))
        cap = max(base, _env_float("NO_CANDLE_BACKOFF_MAX_SECONDS", 21600.0))
        until = now + min(cap, base * (2 ** min(10, streak - limit)))
        logger.warning("[engine] no usable candles for %s in %s cycles; skipping it for %.0f s",
                       key, streak, until - now)
    _NO_CANDLE_BACKOFF[key] = (streak, until)


def _note_candles_ok(asset: str) -> None:
    _NO_CANDLE_BACKOFF.pop(str(asset).upper(), None)


def _record_gate_failure(asset: str, gate: str, reason: str | None = None) -> None:
    asset_key = str(asset or "").upper().strip() or "UNKNOWN"
    gate_key = str(gate or "unknown").strip().lower() or "unknown"
    bucket = _diagnostic_state.gate_counts.setdefault(asset_key, Counter())
    bucket[gate_key] += 1
    if reason:
        bucket[f"{gate_key}:{reason[:48]}"] += 1


def _maybe_log_heatmap(asset: str, cycle_no: int, signals_generated: int) -> None:
    asset_key = str(asset or "").upper().strip() or "UNKNOWN"
    if signals_generated > 0:
        _diagnostic_state.empty_cycles[asset_key] = 0
        return
    empty_cycles = int(_diagnostic_state.empty_cycles.get(asset_key, 0) + 1)
    _diagnostic_state.empty_cycles[asset_key] = empty_cycles
    # An asset universe can rotate before the same symbol is scanned three
    # times. Emit a compact aggregate for every empty asset by default.
    threshold = max(1, _env_int("DIAGNOSTIC_HEATMAP_EMPTY_CYCLES", 1))
    if empty_cycles < threshold:
        return
    gates = _diagnostic_state.gate_counts.get(asset_key) or Counter()
    heatmap = {gate: count for gate, count in gates.most_common(12)}
    if not heatmap:
        # Never report a zero-output scan without an explicit classification.
        heatmap = {"unclassified_pipeline_exit": 1}
    logger.warning(
        "[engine][diagnostic_heatmap] asset=%s cycle=%s empty_cycles=%s heatmap=%s "
        "effective_thresholds={score:%.2f,confluence:%.2f,ml:%.3f}",
        asset_key,
        cycle_no,
        empty_cycles,
        heatmap,
        _env_float("PREMIUM_SCORE_THRESHOLD", 48.0),
        _env_float("CONFLUENCE_GATE_MIN", 0.0),
        _diagnostic_ml_threshold(),
    )
    _diagnostic_state.empty_cycles[asset_key] = 0
    _diagnostic_state.gate_counts[asset_key] = Counter()

    # Persist a compact diagnostic record for post-mortem aggregation.
    try:
        diag_dir = pathlib.Path(os.getenv("ENGINE_DIAGNOSTIC_DIR", ".diagnostics"))
        diag_dir.mkdir(parents=True, exist_ok=True)
        out_file = diag_dir / "heatmap_log.jsonl"
        record = {
            "ts": now_utc_naive().isoformat(),
            "asset": asset_key,
            "cycle": cycle_no,
            "empty_cycles": empty_cycles,
            "heatmap": heatmap,
        }
        with out_file.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    except Exception:
        logger.debug("[engine] failed to persist diagnostic heatmap")


def _local_ai_review_signal(
    signal: Dict[str, Any], candles: list[dict[str, Any]] | None = None
) -> tuple[bool, float, str]:
    """Deterministic fallback reviewer built from available signal metrics."""

    def _f(value: Any, default: float = 0.0) -> float:
        try:
            numeric = float(value)
            return numeric if math.isfinite(numeric) else default
        except Exception:
            return default

    entry = _f(signal.get("entry") or signal.get("close_price"))
    stop = _f(signal.get("stop_loss") or signal.get("stop"))
    rr_values = [
        _f(signal.get("rr_ratio")),
        _f(signal.get("rr_estimate")),
        _f(signal.get("risk_reward")),
    ]
    tp = _primary_take_profit(signal)
    if entry > 0 and stop > 0 and tp:
        risk = abs(entry - stop)
        if risk > 0:
            rr_values.append(abs(float(tp) - entry) / risk)
    rr = max([v for v in rr_values if v > 0] or [0.0])
    stop_pct = abs(entry - stop) / entry * 100.0 if entry > 0 and stop > 0 else 0.0
    ml = _f(signal.get("ml_probability"))
    if ml > 1.0:
        ml = ml / 100.0
    score = _f(signal.get("score") or signal.get("score_calibrated") or signal.get("score_final"))
    evidence_override = str(signal.get("ml_recovery_reason") or "") == "segment_evidence_override"
    # The class-evidence override (21 Dec 2026) replaces only the ML veto: score, review and
    # every other floor stay at their normal level.
    recovery_mode = bool(signal.get("ml_recovery_mode")) and not evidence_override
    if recovery_mode:
        score = max(
            score,
            _f(signal.get("ml_recovery_structural_score")),
            _f(signal.get("_preview_score")),
        )
    confluence = resolve_confluence_percent(signal)
    tf = str(signal.get("timeframe") or "").lower().strip()

    review = 8.2
    reasons: list[str] = []
    if score >= 94:
        review += 0.35
        reasons.append("strong score")
    elif score and score < (80.0 if recovery_mode else 90.0):
        review -= 0.45
        reasons.append("score below quality band")
    if recovery_mode:
        # Recovery is PAPER-ONLY and is already bounded by the certified
        # champion threshold, raw/calibrated floors, challenger evidence, RR,
        # expected-R and execution hard blocks. Penalising it again merely
        # because its ML probability is below the certified threshold makes
        # the fallback self-contradictory.
        reasons.append("paper recovery observation")
    elif evidence_override:
        reasons.append("class evidence overrides ML")
    elif ml >= 0.72:
        review += 0.35
        reasons.append("ML confirms")
    elif ml and ml < 0.62:
        review -= 0.7
        reasons.append("ML weak")
    if confluence is not None:
        if confluence >= 60:
            review += 0.25
            reasons.append("confluence confirms")
        elif confluence < 50:
            review -= 0.65
            reasons.append("low confluence")
    if rr > 6.0:
        review -= 1.1
        reasons.append("overextended target ladder")
    elif 1.2 <= rr <= 3.5:
        review += 0.25
        reasons.append("realistic target distance")
    if stop_pct > 2.5:
        review -= 1.0
        reasons.append("wide stop for small accounts")
    elif 0 < stop_pct <= 1.2:
        review += 0.2
        reasons.append("contained planned risk")
    if tf in {"1d", "24h"}:
        review -= 0.35
        reasons.append("slow timeframe")
    if candles is not None and len(candles) < 80:
        review -= 0.25
        reasons.append("limited candle depth")

    review = max(1.0, min(10.0, review))
    reason = "local_ai:" + ", ".join(reasons[:4] or ["quality checks passed"])
    min_local_review = _env_float("QUALITY_MIN_LOCAL_AI_SCORE", 8.0)
    if recovery_mode:
        min_local_review = min(
            min_local_review,
            _env_float("ML_STARVATION_RECOVERY_MIN_LOCAL_AI_SCORE", 7.5),
        )
    return review >= min_local_review, review, reason


async def _gemini_review_signal(
    signal: Dict[str, Any], candles: list[dict[str, Any]], news_sentiment: float | None
) -> tuple[bool, float | None, str]:
    """Backward-compatible entry point for provider-neutral AI signal review.

    The historical name is retained for compatibility. OpenAI/Gemini routing,
    failover and optional consensus are owned by services.ai_review_router.
    Deterministic local review remains the final fallback and no AI path can
    bypass freshness, risk, exposure or execution controls.
    """
    fallback_enabled = _env_bool("AI_REVIEW_FALLBACK_ENABLED", True)

    def _fallback(reason_prefix: str = "") -> tuple[bool, float | None, str]:
        if not fallback_enabled:
            suffix = f":{reason_prefix}" if reason_prefix else ""
            return True, None, f"ai_review_fallback_disabled{suffix}"
        ok, score, reason = _local_ai_review_signal(signal, candles)
        if reason_prefix:
            return ok, score, f"ai_review_status={reason_prefix};{reason}"
        return ok, score, reason

    try:
        from services.ai_review_router import review_signal as _review_signal

        result = await _review_signal(signal, candles, news_sentiment)
    except Exception as exc:
        logger.warning("[engine] provider-neutral AI review failed error=%s", type(exc).__name__)
        return _fallback(f"router_error_{type(exc).__name__}")

    if not bool(result.get("ok")):
        error = str(result.get("error") or "external_review_unavailable")[:120]
        budget_skips = [
            str(row.get("error") or "")
            for row in list(result.get("provider_trace") or [])
            if isinstance(row, dict) and str(row.get("error") or "").startswith("budget_")
        ]
        if budget_skips:
            # A budget-skipped review is never waived: the deterministic local
            # review applies even when AI_REVIEW_FALLBACK_ENABLED is off.
            logger.warning("[engine] AI review skipped by spend budget errors=%s action=local_review", budget_skips)
            ok, score, reason = _local_ai_review_signal(signal, candles)
            return ok, score, f"ai_review_status={budget_skips[0]};{reason}"
        logger.info("[engine] AI review degraded error=%s action=local_fallback", error)
        return _fallback(error)

    data = dict(result.get("data") or {})
    try:
        score = max(0.0, min(10.0, float(data.get("score"))))
    except (TypeError, ValueError):
        return _fallback("invalid_ai_score")
    try:
        confidence = max(0.0, min(1.0, float(data.get("confidence") or 0.0)))
    except (TypeError, ValueError):
        confidence = 0.0

    provider = str(result.get("provider") or "unknown").strip().lower()
    model = str(result.get("model") or "").strip()
    risk_level = str(data.get("risk_level") or "unknown").strip().lower()
    summary = " ".join(str(data.get("summary") or "").split())[:260]
    disagreement = _safe_float(data.get("provider_disagreement"), 0.0)
    decision_disagreement = bool(data.get("decision_disagreement"))
    min_score = _env_float("AI_SIGNAL_REVIEW_APPROVAL_SCORE", 8.0)
    approved = bool(data.get("approved")) and score >= min_score and not decision_disagreement

    # Attach provider-neutral provenance to the signal so downstream decision
    # logs, formatters and learning jobs can evaluate whether AI added edge.
    signal["ai_review_provider"] = provider
    signal["ai_review_model"] = model
    signal["ai_review_score"] = score
    signal["ai_review_confidence"] = confidence
    signal["ai_review_risk_level"] = risk_level
    signal["ai_review_reason"] = summary
    signal["ai_review_disagreement"] = disagreement
    signal["ai_review_decision_disagreement"] = decision_disagreement
    signal["ai_review_latency_ms"] = _safe_float(result.get("latency_ms"), 0.0)
    if isinstance(result.get("usage"), dict):
        signal["ai_review_usage"] = {
            str(k): v
            for k, v in dict(result.get("usage") or {}).items()
            if isinstance(v, (int, float, str, bool)) or v is None
        }
    provider_results = result.get("provider_results")
    if isinstance(provider_results, list):
        signal["ai_review_provider_results"] = [
            {
                "provider": str(row.get("provider") or "")[:32],
                "model": str(row.get("model") or "")[:96],
                "approved": bool(row.get("approved")),
                "score": _safe_float(row.get("score"), 0.0),
                "confidence": _safe_float(row.get("confidence"), 0.0),
                "latency_ms": _safe_float(row.get("latency_ms"), 0.0),
            }
            for row in provider_results[:3]
            if isinstance(row, dict)
        ]

    # Legacy fields remain populated so old dashboards/formatters do not break.
    signal["gemini_review_score"] = score
    signal["gemini_review_reason"] = f"{provider}:{summary}" if summary else provider

    reason = (
        f"ai_ok;provider={provider};model={model};risk={risk_level};"
        f"confidence={confidence:.2f};disagreement={disagreement:.3f};summary={summary}"
    )
    return approved, score, reason


_DECISION_BAR_SEEN: Dict[tuple, float] = {}
_DECISION_BAR_SECONDS = {"1m": 60, "3m": 180, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "2h": 7200,
                         "4h": 14400, "1d": 86400}


def _first_decision_of_bar(decision: str, sig: Dict[str, Any], reason: str | None, meta: Dict[str, Any] | None) -> bool:
    """One diagnostic row per setup, bar and gate reason (11 Nov 2026).

    The engine re-evaluates the same setup on every scan (about once a minute), so
    the same rejection was written ~60 times an hour per setup, the largest write
    load on the database. A different reason in the same bar is still logged, so
    funnel and drought counts keep every distinct cause. Shadow layers (meta
    ``layer``) and non-rejections are never collapsed.
    ``DECISION_LOG_DEDUP_ENABLED=false`` restores per-scan rows.
    """
    if decision not in {"rejected", "skipped"} or (meta or {}).get("layer"):
        return True
    if not _env_bool("DECISION_LOG_DEDUP_ENABLED", True):
        return True
    import re as _re
    import time as _time

    tf = str(sig.get("timeframe") or "").strip().lower()
    seconds = _DECISION_BAR_SECONDS.get(tf, 3600)
    now = _time.time()
    key = (decision, str(sig.get("asset") or "").upper(), tf, str(sig.get("direction") or "").lower(),
           str(sig.get("strategy_name") or "").lower(), _re.sub(r"[-+]?\d+(\.\d+)?", "N", str(reason or "")),
           int(now // seconds))
    if key in _DECISION_BAR_SEEN:
        return False
    if len(_DECISION_BAR_SEEN) > 50000:
        for old in [k for k, expires in _DECISION_BAR_SEEN.items() if expires < now]:
            _DECISION_BAR_SEEN.pop(old, None)
    _DECISION_BAR_SEEN[key] = now + seconds
    return True


def _log_decision(
    decision: str, sig: Dict[str, Any], reason: str | None = None, meta: Dict[str, Any] | None = None
) -> None:
    if not _first_decision_of_bar(decision, sig, reason, meta):
        return
    try:
        _meta = dict(meta or {})
        # Persist enough signal context for downstream rejected-signal outcome tracking.
        _meta.setdefault("direction", sig.get("direction"))
        _meta.setdefault("entry", sig.get("entry"))
        _meta.setdefault("stop_loss", sig.get("stop_loss") or sig.get("stop"))
        _meta.setdefault("take_profit", sig.get("take_profit") or sig.get("targets"))
        _meta.setdefault("score", sig.get("score"))
        _meta.setdefault("ml_probability", sig.get("ml_probability"))
        _meta.setdefault("strategy_name", sig.get("strategy_name"))
        _meta.setdefault("strategy_group", sig.get("strategy_group"))
        for _ai_key in (
            "ai_review_provider",
            "ai_review_model",
            "ai_review_score",
            "ai_review_confidence",
            "ai_review_risk_level",
            "ai_review_reason",
            "ai_review_disagreement",
            "ai_review_decision_disagreement",
            "ai_review_latency_ms",
            "ai_review_usage",
            "ai_review_provider_results",
        ):
            if sig.get(_ai_key) is not None:
                _meta.setdefault(_ai_key, sig.get(_ai_key))
        for _desk_key in ("desk_call", "desk_call_agreement"):
            if sig.get(_desk_key) is not None:
                _meta.setdefault(_desk_key, sig.get(_desk_key))
        for _evidence_key in (
            "live_expectancy",
            "historical_evidence_actionable",
            "historical_evidence_scope",
            "historical_sample_size",
            "historical_win_rate",
            "historical_win_rate_lower_95",
            "historical_win_rate_upper_95",
            "historical_decisive_samples",
            "historical_avg_r",
            "historical_avg_win_r",
            "historical_avg_loss_r",
            "historical_profit_factor",
            "trade_profile",
            "profile_min_rr",
            "profile_rr_ok",
            "time_to_target_score",
            "rr_tp1",
            "rr_final",
            "quality_tp1_rr",
            "quality_final_rr",
            "opportunity_score",
            "asset_health_score",
        ):
            if sig.get(_evidence_key) is not None:
                _meta.setdefault(_evidence_key, sig.get(_evidence_key))
        try:
            from services.decision_intelligence import build_decision_record, validate_decision_record

            decision_signal = {
                "signal_id": sig.get("signal_id"),
                "asset": sig.get("asset"),
                "timeframe": sig.get("timeframe"),
                "direction": sig.get("direction") or _meta.get("direction"),
                "entry": sig.get("entry") or _meta.get("entry"),
                "stop_loss": sig.get("stop_loss") or _meta.get("stop_loss"),
                "take_profit": sig.get("take_profit") or _meta.get("take_profit"),
                "score": sig.get("score") or _meta.get("score"),
                "ml_probability": sig.get("ml_probability") or _meta.get("ml_probability"),
                "strategy_name": sig.get("strategy_name") or _meta.get("strategy_name"),
                "strategy_group": sig.get("strategy_group") or _meta.get("strategy_group"),
                "rr_ratio": sig.get("rr_ratio") or sig.get("rr_estimate"),
                "regime": sig.get("regime") or _meta.get("regime"),
                "session": sig.get("session") or _meta.get("session"),
                "decision": decision,
            }
            votes_against = []
            if decision in ("rejected", "skipped", "delayed", "suppressed") and reason:
                votes_against.append({"gate": "engine", "reason": str(reason)})
            news_assessment = {}
            if "news_sentiment" in _meta:
                news_assessment["sentiment_score"] = _meta.get("news_sentiment")
            if "news_action" in _meta:
                news_assessment["signal_action"] = _meta.get("news_action")
            gemini_summary = {
                "provider": _meta.get("ai_review_provider"),
                "model": _meta.get("ai_review_model"),
                "score": _meta.get("ai_review_score", _meta.get("gemini_score")),
                "confidence": _meta.get("ai_review_confidence"),
                "risk_level": _meta.get("ai_review_risk_level"),
                "summary": _meta.get("ai_review_reason", _meta.get("gemini_reason")),
                "disagreement": _meta.get("ai_review_disagreement"),
                "decision_disagreement": _meta.get("ai_review_decision_disagreement"),
                "latency_ms": _meta.get("ai_review_latency_ms"),
            }
            gemini_summary = {key: value for key, value in gemini_summary.items() if value is not None}

            decision_record = build_decision_record(
                decision_signal,
                votes_against=votes_against,
                ml_prediction={
                    "probability": decision_signal.get("ml_probability"),
                    "threshold": _meta.get("threshold") or _meta.get("ml_threshold"),
                    "verdict": "approve" if decision == "issued" else decision,
                },
                gemini_summary=gemini_summary,
                news_assessment=news_assessment,
                risk={
                    "risk_reward": decision_signal.get("rr_ratio"),
                    "stop_loss": decision_signal.get("stop_loss"),
                    "risk_score": sig.get("risk_score") or _meta.get("risk_score"),
                },
                market_context={
                    "regime": decision_signal.get("regime"),
                    "session": decision_signal.get("session"),
                    "volatility": sig.get("volatility") or _meta.get("volatility"),
                },
                shadow_prediction={
                    "available": bool(_meta.get("shadow_prediction") or _meta.get("shadow_agreement")),
                    "prediction": _meta.get("shadow_prediction"),
                    "agreement": _meta.get("shadow_agreement"),
                },
                decision_reason=reason,
            )
            _meta["decision_intelligence"] = decision_record
            _meta["decision_intelligence_validation"] = validate_decision_record(decision_record)
        except Exception as exc:
            logger.debug("[engine] decision intelligence enrichment skipped: %s", exc)
        decision_log_id = run_sync(
            persist_decision_log(
                sig.get("signal_id"),
                sig.get("asset"),
                sig.get("timeframe"),
                decision,
                reason=reason,
                meta=_meta,
            ),
            timeout=_db_call_timeout(),
        )
        # Persist rejection immediately for ML outcome tracking so the
        # adaptive learning pipeline can observe engine-rejected candidates
        # without waiting for decision_log backfill.
        try:
            if decision in ("rejected", "skipped"):
                try:
                    feature_keys = (
                        "score",
                        "score_raw",
                        "score_heuristic",
                        "score_components",
                        "score_empirical_shadow",
                        "confidence",
                        "ml_probability",
                        "rr_ratio",
                        "rr_estimate",
                        "strategy_name",
                        "strategy_group",
                        "regime",
                        "session",
                        "asset_class",
                        "candle_evidence_score",
                        "candle_confirmation",
                        "candle_evidence_alignment",
                        "volume_ratio",
                        "volatility",
                        "adx",
                        "rsi",
                    )
                    features = {key: sig.get(key) for key in feature_keys if sig.get(key) is not None}
                    features.update(dict(_meta or {}))
                    features["decision_log_id"] = decision_log_id or None

                    # Best-effort synchronous persist
                    run_sync(
                        _ml_rejection_tracker.persist_rejection(
                            asset=sig.get("asset"),
                            timeframe=sig.get("timeframe"),
                            direction=sig.get("direction") or _meta.get("direction"),
                            entry_price=sig.get("entry") or _meta.get("entry"),
                            stop_loss=sig.get("stop_loss") or _meta.get("stop_loss"),
                            take_profit_levels=sig.get("take_profit") or _meta.get("take_profit"),
                            ml_probability=_meta.get("ml_probability"),
                            rejection_reason=str(reason or _meta.get("reason") or "rejected")[:128],
                            features=features,
                            rejection_type="engine",
                        ),
                        timeout=_db_call_timeout(),
                    )
                except Exception:
                    logger.debug("[engine] persist_rejection best-effort failed", exc_info=True)
        except Exception:
            pass
    except Exception as e:
        logger.warning(f"[engine] Failed to publish analytics event: {e}")
        pass


def _log_risk_refusal(sig: Dict[str, Any]) -> None:
    """Log a risk refusal; an expectancy-only refusal is recorded once as a shadow trade."""
    from engine import expectancy_shadow

    if sig.get("risk_rejection_reason") == "expectancy_unavailable" and expectancy_shadow.recording_enabled():
        key = expectancy_shadow.claim(sig, state)
        if key is not None:
            _log_decision(
                "rejected",
                sig,
                reason=expectancy_shadow.REASON,
                meta={"layer": expectancy_shadow.LAYER, "shadow_key": key, "rr_ratio": sig.get("rr_ratio")},
            )
            return
    _log_decision("skipped", sig, reason=sig.get("rejection_reason"))


def _apply_shadow_expectancy(sig: Dict[str, Any], asset: str) -> None:
    """Without qualified live evidence, consult stricter shadow evidence (flagged off by default)."""
    from engine import expectancy_shadow

    if sig.get("live_expectancy") is not None or not expectancy_shadow.bootstrap_enabled():
        return
    try:
        context = run_sync(
            expectancy_shadow.get_shadow_performance_context(
                str(sig.get("asset") or asset),
                strategy=str(sig.get("strategy_name") or sig.get("strategy") or "") or None,
                lookback_hours=max(24, _env_int("HISTORICAL_PERFORMANCE_LOOKBACK_HOURS", 24 * 30)),
            ),
            timeout=max(2.0, _env_float("HISTORICAL_PERFORMANCE_CONTEXT_TIMEOUT_SECONDS", 4.0)),
        )
    except Exception as exc:
        logger.debug("[engine] shadow expectancy unavailable asset=%s error=%s", asset, type(exc).__name__)
        return
    if not isinstance(context, dict):
        return
    sig["shadow_evidence_reason"] = str(context.get("reason") or "unknown")
    sig["shadow_sample_size"] = int(context.get("sample_size") or 0)
    if context.get("actionable") and context.get("expectancy_lower_95_r") is not None:
        # The gate sees the conservative lower bound after costs, never the mean.
        sig["live_expectancy"] = float(context["expectancy_lower_95_r"])
        sig["expectancy_evidence_source"] = "shadow_bootstrap"


def _risk_check_with_history(sig: Dict[str, Any], account_state: Any, asset: str) -> bool:
    """Load delivered-outcome evidence before applying the configured risk gate."""
    # Strategy payloads cannot supply their own qualification evidence.
    sig.pop("live_expectancy", None)
    sig["historical_evidence_actionable"] = False
    # Proof-backed recent performance context. This is
    # evidence for ranking/AI review and negative-edge
    # down-weighting; insufficient samples remain
    # explicitly non-actionable rather than fabricated.
    try:
        if _env_bool("HISTORICAL_PERFORMANCE_CONTEXT_ENABLED", True):
            from engine.expectancy_gate import get_best_live_performance_context

            _history = run_sync(
                get_best_live_performance_context(
                    str(sig.get("asset") or asset),
                    strategy=str(sig.get("strategy_name") or sig.get("strategy") or "") or None,
                    timeframe=str(sig.get("timeframe") or "") or None,
                    lookback_hours=max(
                        24,
                        _env_int(
                            "HISTORICAL_PERFORMANCE_LOOKBACK_HOURS",
                            24 * 30,
                        ),
                    ),
                ),
                timeout=max(
                    2.0,
                    _env_float(
                        "HISTORICAL_PERFORMANCE_CONTEXT_TIMEOUT_SECONDS",
                        4.0,
                    ),
                ),
            )
            if isinstance(_history, dict):
                sig["historical_evidence_actionable"] = bool(_history.get("actionable"))
                sig["historical_sample_size"] = int(_history.get("sample_size") or 0)
                sig["historical_evidence_scope"] = str(_history.get("scope") or "asset")
                sig["historical_evidence_fallback_depth"] = int(_history.get("fallback_depth") or 0)
                if _history.get("win_rate") is not None:
                    sig["historical_win_rate"] = float(_history["win_rate"]) * 100.0
                    sig["live_win_rate"] = sig["historical_win_rate"]
                if _history.get("win_rate_lower_95") is not None:
                    sig["historical_win_rate_lower_95"] = (
                        float(_history["win_rate_lower_95"]) * 100.0
                    )
                if _history.get("win_rate_upper_95") is not None:
                    sig["historical_win_rate_upper_95"] = (
                        float(_history["win_rate_upper_95"]) * 100.0
                    )
                sig["historical_decisive_samples"] = int(_history.get("decisive_samples") or 0)
                if _history.get("avg_r") is not None:
                    sig["historical_avg_r"] = float(_history["avg_r"])
                if _history.get("avg_win_r") is not None:
                    sig["historical_avg_win_r"] = float(_history["avg_win_r"])
                if _history.get("avg_loss_r") is not None:
                    sig["historical_avg_loss_r"] = float(_history["avg_loss_r"])
                if _history.get("profit_factor") is not None:
                    sig["historical_profit_factor"] = float(_history["profit_factor"])
                if bool(_history.get("actionable")) and _history.get("expectancy_r") is not None:
                    sig["live_expectancy"] = float(_history["expectancy_r"])
    except Exception as _history_err:
        logger.debug(
            "[engine] historical performance context unavailable asset=%s error=%s",
            sig.get("asset") or asset,
            type(_history_err).__name__,
        )

    _apply_shadow_expectancy(sig, asset)
    ok, reason = risk_check_with_reason(sig, account_state)
    sig["risk_rejection_reason"] = reason
    return ok


def _provider_errors_for(asset: str, timeframe: str) -> list[str] | None:
    try:
        from data.fetcher import _get_provider_errors

        return [str(e)[:200] for e in _get_provider_errors(asset, timeframe)[:5]] or None
    except Exception:
        return None


def _log_market_observations(
    asset: str,
    timeframes: list[str],
    *,
    reason: str,
    regime: str = "unknown",
    market_data: Dict[str, Any] | None = None,
) -> None:
    """Persist bounded per-timeframe scan evidence when no trade thesis exists."""
    if not _env_bool("FULL_MARKET_LEARNING_ENABLED", True):
        return
    payload = market_data if isinstance(market_data, dict) else {}
    rows = []
    for timeframe in list(timeframes or ["unknown"]):
        tf_data = payload.get(timeframe, {}) if isinstance(payload, dict) else {}
        indicators = tf_data.get("indicators", {}) if isinstance(tf_data, dict) else {}
        safe_indicators = {}
        if isinstance(indicators, dict):
            for key in (
                "rsi",
                "adx",
                "atr",
                "atr_rel",
                "volatility",
                "volume_ratio",
                "relative_volume",
                "trend",
                "trend_strength",
                "ema_fast",
                "ema_slow",
            ):
                if indicators.get(key) is not None:
                    safe_indicators[key] = indicators.get(key)
        rows.append(
            {
                "signal_id": None,
                "asset": asset,
                "timeframe": timeframe,
                "decision": "observed",
                "reason": reason,
                "meta": {
                    "observation_scope": "market_scan",
                    "asset_class": _asset_class_key(asset),
                    "regime": regime,
                    "scan_result": reason,
                    "indicators": safe_indicators,
                    "candle_count": len(tf_data.get("candles") or []) if isinstance(tf_data, dict) else 0,
                    "data_age_seconds": tf_data.get("data_age_seconds") if isinstance(tf_data, dict) else None,
                    # 11 Nov 2026: why a timeframe had no candles was kept only in process
                    # memory (TONUSDT had none for 36 h and nothing durable said why).
                    "provider_errors": _provider_errors_for(asset, timeframe) if reason == "no_usable_candles" else None,
                },
            }
        )
    try:
        run_sync(persist_decision_logs_batch(rows), timeout=10.0)
    except Exception:
        logger.debug("[engine] market observation batch deferred asset=%s", asset, exc_info=True)


try:
    from engine.advanced_exit_manager import advanced_exit
except Exception:

    class _ExitStub:
        def calculate_smart_stops(self, *a, **k):
            return {"stop_loss": None, "tp1": None, "tp2": None, "tp3": None}

        def calculate_partial_exit_targets(self, *a, **k):
            return []

        def get_exit_plan_summary(self, *a, **k):
            return "stub"

    advanced_exit = _ExitStub()

# Global stats tracker for Pulse reporting (fixes "Total Scanned: 0")
from engine.stats_manager import stats

# Misc
logger = logging.getLogger(__name__)


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except Exception:
        return default


def _primary_take_profit(signal: Dict[str, Any]) -> float | None:
    raw_tp = signal.get("take_profit") or signal.get("targets") or signal.get("tp_levels")
    if isinstance(raw_tp, (list, tuple)):
        for item in raw_tp:
            try:
                if isinstance(item, dict):
                    candidate = item.get("price") or item.get("tp") or item.get("target")
                else:
                    candidate = item
                value = float(candidate)
                if value > 0:
                    return value
            except Exception:
                continue
        return None
    try:
        value = float(raw_tp)
        return value if value > 0 else None
    except Exception:
        return None


def _signal_roi_score(signal: Dict[str, Any]) -> float:
    rr = _safe_float(
        signal.get("roi")
        or signal.get("expected_roi")
        or signal.get("rr_ratio")
        or signal.get("rr_estimate")
        or signal.get("risk_reward"),
        default=0.0,
    )
    if rr > 0:
        return rr

    entry = _safe_float(signal.get("entry") or signal.get("close_price"))
    stop = _safe_float(signal.get("stop_loss") or signal.get("stop"))
    target = _primary_take_profit(signal)
    if entry <= 0 or stop <= 0 or target is None:
        return 0.0
    risk = abs(entry - stop)
    reward = abs(target - entry)
    if risk <= 0:
        return 0.0
    return reward / risk


def _signal_max_rr_score(signal: Dict[str, Any]) -> float:
    values = [_signal_roi_score(signal)]
    for key in ("risk_reward", "rr_ratio", "rr_estimate", "expected_rr"):
        val = _safe_float(signal.get(key), 0.0)
        if val > 0:
            values.append(val)

    entry = _safe_float(signal.get("entry") or signal.get("close_price"))
    stop = _safe_float(signal.get("stop_loss") or signal.get("stop"))
    raw_tp = signal.get("take_profit") or signal.get("targets") or signal.get("tp_levels")
    if entry > 0 and stop > 0 and isinstance(raw_tp, (list, tuple)):
        risk = abs(entry - stop)
        if risk > 0:
            for item in raw_tp:
                try:
                    target = (
                        item.get("price") or item.get("tp") or item.get("target") if isinstance(item, dict) else item
                    )
                    target_v = float(target)
                    if target_v > 0:
                        values.append(abs(target_v - entry) / risk)
                except Exception:
                    continue
    return max(values or [0.0])


def _signal_stop_loss_pct(signal: Dict[str, Any]) -> float:
    entry = _safe_float(signal.get("entry") or signal.get("close_price"))
    stop = _safe_float(signal.get("stop_loss") or signal.get("stop"))
    if entry <= 0 or stop <= 0:
        return 0.0
    return abs(entry - stop) / entry * 100.0


def _signal_display_score(signal: Dict[str, Any]) -> float:
    """Resolve the calibrated signal score for logs, storage, and promotion."""
    display_max = _env_float("SCORE_DISPLAY_MAX", 99.5)
    if not _env_bool("SCORE_ALLOW_HARD_100", False):
        display_max = min(display_max, 99.5)
    for primary_key in ("score_calibrated", "score_final", "score"):
        try:
            numeric = float(signal.get(primary_key))
        except Exception:
            continue
        if math.isfinite(numeric) and numeric > 0:
            return max(0.0, min(numeric, display_max))

    best = 0.0
    for value in (
        signal.get("score_total"),
        signal.get("score_composite"),
        signal.get("composite_score"),
        signal.get("_preview_score"),
        signal.get("rank_score"),
        signal.get("quality_score"),
    ):
        try:
            numeric = float(value)
        except Exception:
            continue
        if math.isfinite(numeric):
            best = max(best, numeric)
    return max(0.0, min(best, display_max))


def _diagnostic_score(value: Any) -> float | None:
    try:
        numeric = float(value)
    except Exception:
        return None
    if not math.isfinite(numeric):
        return None
    display_max = _env_float("SCORE_DISPLAY_MAX", 99.5)
    if not _env_bool("SCORE_ALLOW_HARD_100", False):
        display_max = min(display_max, 99.5)
    return round(max(0.0, min(numeric, display_max)), 2)


def _signal_variant_key(signal: Dict[str, Any]) -> tuple[str, str]:
    asset = str(signal.get("asset") or signal.get("symbol") or "").upper().strip()
    direction = str(signal.get("direction") or signal.get("side") or "long").lower().strip()
    return asset, direction


def _asset_class_key(asset: str) -> str:
    """Return one canonical runtime asset class for every pipeline stage."""
    sym = str(asset or "").upper().strip()
    try:
        from services.asset_mapper import classify_asset

        mapped = str(classify_asset(sym) or "").strip().lower()
        aliases = {
            "forex": "fx",
            "equity": "stock",
            "equities": "stock",
            "indices": "index",
            "commodities": "commodity",
            "rates": "macro",
            "yield": "macro",
        }
        mapped = aliases.get(mapped, mapped)
        if mapped in {"crypto", "fx", "index", "commodity", "stock", "macro", "volatility"}:
            return mapped
    except Exception:
        pass
    if is_crypto(sym):
        return "crypto"
    if is_fx(sym):
        return "fx"
    if is_index(sym):
        return "index"
    if is_commodity(sym):
        return "commodity"
    try:
        from data.fetcher import is_macro_yield

        if is_macro_yield(sym):
            return "macro"
    except Exception:
        pass
    if is_stock(sym):
        return "stock"
    return "other"


def _env_float_for_class(env_prefix: str, asset_class: str, default: float) -> float:
    keys = [
        f"{env_prefix}_{asset_class.upper()}",
        f"{env_prefix}_DEFAULT",
    ]
    for key in keys:
        raw = os.getenv(key)
        if raw is None or str(raw).strip() == "":
            continue
        try:
            return float(str(raw).strip())
        except Exception:
            continue
    return float(default)


def _signal_adx_value(signal: Dict[str, Any]) -> float:
    for key in ("adx", "adx_value", "trend_adx"):
        value = _safe_float(signal.get(key), 0.0)
        if value > 0:
            return value
    trend_text = str(signal.get("adx_trend") or "").lower()
    if "strong" in trend_text:
        return 30.0
    if "weak" in trend_text:
        return 15.0
    return 0.0


def _staging_quality_advisory_enabled() -> bool:
    environment = (
        str(
            os.getenv("RAILWAY_ENVIRONMENT_NAME")
            or os.getenv("RAILWAY_ENVIRONMENT")
            or os.getenv("APP_ENV")
            or os.getenv("ENVIRONMENT")
            or ""
        )
        .strip()
        .lower()
    )
    if environment in {"production", "prod"}:
        return False
    if not _env_bool("PUBLIC_TESTING_MODE", False):
        return False
    if not _env_bool("STAGING_QUALITY_GATES_ADVISORY", False):
        return False
    # Advisory quality is strictly a no-live-execution staging experiment.
    # Paper trading may remain enabled, but every real/copy execution path must
    # be hard-disabled before a quality veto can become advisory.
    unsafe_execution_flags = (
        "REAL_EXECUTION_ENABLED",
        "AUTO_EXECUTION_ENABLED",
        "AUTO_TRADE_ENABLED",
        "COPY_TRADE_ENABLED",
        "BYBIT_EXECUTION_ENABLED",
        "HYPERLIQUID_MAINNET_EXECUTION_ENABLED",
    )
    return not any(_env_bool(name, False) for name in unsafe_execution_flags)


def _append_staging_advisory(signal: Dict[str, Any], gate: str, reason: Any) -> None:
    advisories = signal.setdefault("staging_quality_advisories", [])
    if not isinstance(advisories, list):
        advisories = []
        signal["staging_quality_advisories"] = advisories
    item = {"gate": str(gate), "reason": _compact_reason(reason, 160)}
    if item not in advisories:
        advisories.append(item)
    signal["staging_test_only"] = True
    signal["exclude_from_production_performance"] = True


def _production_quality_gate(signal: Dict[str, Any]) -> tuple[bool, str]:
    """Class-aware final quality guard for production delivery."""
    if not _env_bool("PRODUCTION_QUALITY_GUARD_ENABLED", True):
        return True, ""

    # Pre-scoring geometry validation (staging-certification requirement):
    # zero-risk geometry (Entry == Stop == Target) and wrong-side stops/targets
    # are rejected here, before scoring, ML validation and persistence, with an
    # auditable reason instead of being reported as merely "poor R".
    try:
        from core.geometry_calculation import validate_trade_geometry

        _geometry_ok, _geometry_reason = validate_trade_geometry(signal)
        if not _geometry_ok:
            signal["final_rejection_stage"] = "geometry_validation"
            signal["final_rejection_reason"] = _geometry_reason
            return False, _geometry_reason
    except Exception as _geometry_exc:  # noqa: BLE001 - gate must stay up
        logger.debug("geometry validation unavailable: %s", _geometry_exc)

    asset = str(signal.get("asset") or signal.get("symbol") or "").upper().strip()
    asset_class = _asset_class_key(asset)
    score = _signal_display_score(signal)
    rr = _signal_roi_score(signal)
    rr_cap_value = _signal_max_rr_score(signal)
    stop_loss_pct = _signal_stop_loss_pct(signal)
    ml_probability = _safe_float(signal.get("ml_probability"), 0.0)
    confluence_pct = resolve_confluence_percent(signal)
    gemini_score = _safe_float(signal.get("gemini_review_score") or signal.get("ai_review_score"), 0.0)
    adx = _signal_adx_value(signal)
    timeframe = str(signal.get("timeframe") or "").strip().lower()
    direction = str(signal.get("direction") or "").strip().lower()

    # Score is one component of quality, not a second ML gate. The prior
    # 88-90 defaults contradicted the canonical delivery policy (80 by
    # default) and routinely rejected candidates that had already cleared the
    # certified ML threshold plus independent RR/confluence/regime/AI gates.
    # Keep explicit QUALITY_MIN_SCORE_<CLASS> overrides authoritative, but
    # otherwise inherit the single canonical objective quality floor.
    canonical_delivery_score_floor = max(
        _current_min_score_threshold(),
        _env_float("SIGNAL_DELIVERY_QUALITY_FLOOR", 80.0),
    )
    min_score_defaults = {
        "fx": canonical_delivery_score_floor,
        "crypto": canonical_delivery_score_floor,
        "stock": canonical_delivery_score_floor,
        "index": canonical_delivery_score_floor,
        "commodity": canonical_delivery_score_floor,
        "other": canonical_delivery_score_floor,
    }
    min_rr_defaults = {
        "fx": 2.20,
        "crypto": 2.00,
        "stock": 1.80,
        "index": 2.00,
        "commodity": 2.00,
        "other": 2.00,
    }
    min_ml_defaults = {
        "fx": 0.68,
        "crypto": 0.62,
        "stock": 0.60,
        "index": 0.62,
        "commodity": 0.62,
        "other": 0.62,
    }
    min_adx_defaults = {
        "fx": 25.0,
        "crypto": 22.0,
        "stock": 20.0,
        "index": 22.0,
        "commodity": 22.0,
        "other": 22.0,
    }
    min_confluence_defaults = {
        "fx": 50.0,
        "crypto": 50.0,
        "stock": 45.0,
        "index": 50.0,
        "commodity": 50.0,
        "other": 50.0,
    }
    max_stop_loss_pct_defaults = {
        "fx": 0.80,
        "crypto": 2.50,
        "stock": 2.00,
        "index": 1.20,
        "commodity": 1.50,
        "other": 2.00,
    }
    max_rr_defaults = {
        "fx": 4.50,
        "crypto": 4.00,
        "stock": 3.50,
        "index": 3.50,
        "commodity": 3.50,
        "other": 4.00,
    }
    profile_name = ""
    profile_min_rr = None
    if str(signal.get("target_model") or "").strip().lower() == "atr_profile":
        try:
            from services.trade_profiles import get_trade_profile, infer_trade_profile

            profile = get_trade_profile(infer_trade_profile(signal))
            profile_name = str(profile.name or "")
            profile_min_rr = float(profile.min_rr)
        except Exception:
            profile_min_rr = None

    min_rr_default = min_rr_defaults.get(asset_class, 2.0)
    if profile_min_rr is not None and profile_min_rr > 0:
        min_rr_default = max(1.0, float(profile_min_rr))

    recovery_mode = bool(signal.get("ml_recovery_mode"))
    evidence_override = str(signal.get("ml_recovery_reason") or "") == "segment_evidence_override"
    min_score = _env_float_for_class("QUALITY_MIN_SCORE", asset_class, min_score_defaults.get(asset_class, 90.0))
    if recovery_mode and not evidence_override:
        # Recovery admission already proved starvation, a bounded structural
        # floor, confluence, raw-model evidence and challenger safety. Reusing
        # the normal production score/ML floors here made the recovery path
        # self-contradictory and could reject the exact same candidate twice.
        # Keep every non-ML quality gate intact and remain PAPER-ONLY.
        min_score = max(
            _current_min_score_threshold(),
            _env_float("ML_STARVATION_RECOVERY_MIN_SCORE", 85.0),
        )
        score = max(
            score,
            _safe_float(signal.get("ml_recovery_structural_score"), 0.0),
            _safe_float(signal.get("_preview_score"), 0.0),
        )
    min_rr = _env_float_for_class("QUALITY_MIN_RR", asset_class, min_rr_default)
    min_ml = _env_float_for_class("QUALITY_MIN_ML_PROB", asset_class, min_ml_defaults.get(asset_class, 0.62))
    min_adx = _env_float_for_class("QUALITY_MIN_ADX", asset_class, min_adx_defaults.get(asset_class, 22.0))
    min_confluence = _env_float_for_class(
        "QUALITY_MIN_CONFLUENCE",
        asset_class,
        min_confluence_defaults.get(asset_class, 50.0),
    )
    max_stop_loss_pct = _env_float_for_class(
        "QUALITY_MAX_STOP_LOSS_PCT",
        asset_class,
        max_stop_loss_pct_defaults.get(asset_class, 2.0),
    )
    max_rr = _env_float_for_class("QUALITY_MAX_RR", asset_class, max_rr_defaults.get(asset_class, 4.0))
    min_ai_score = _env_float_for_class(
        "QUALITY_MIN_AI_SCORE",
        asset_class,
        _env_float_for_class("QUALITY_MIN_GEMINI_SCORE", asset_class, 8.0),
    )

    if score < min_score:
        from core.signal_quality_gate import score_floor_advisory

        if not score_floor_advisory():
            return False, f"quality_score {score:.1f} < {min_score:.1f} ({asset_class})"
        signal["score_floor_advisory"] = f"quality_score {score:.1f} < {min_score:.1f} ({asset_class})"
    if stop_loss_pct > max_stop_loss_pct:
        return False, f"quality_stop_loss_pct {stop_loss_pct:.2f}% > {max_stop_loss_pct:.2f}% ({asset_class})"
    # Markets added on 30 Dec 2026 can have wide spreads (US dollar/rand 0.14%, natural gas 0.36%).
    # An idea whose usual spread eats too much of its risk cannot pay, whatever its score.
    from core.market_catalog import usual_spread_bp

    usual_spread = usual_spread_bp(asset)
    if usual_spread and stop_loss_pct > 0:
        spread_share = usual_spread / 100.0 / stop_loss_pct
        max_spread_share = _env_float("QUALITY_MAX_SPREAD_SHARE_OF_RISK", 0.20)
        if spread_share > max_spread_share:
            return False, f"quality_spread {spread_share:.0%} of risk > {max_spread_share:.0%} ({asset_class})"
    rr_epsilon = max(1e-9, _env_float("QUALITY_RR_COMPARISON_EPSILON", 1e-6))
    if rr + rr_epsilon < min_rr:
        profile_suffix = f", {profile_name}" if profile_name else ""
        return False, f"quality_rr {rr:.2f} < {min_rr:.2f} ({asset_class}{profile_suffix})"
    if rr_cap_value - rr_epsilon > max_rr:
        return False, f"quality_rr {rr_cap_value:.2f} > {max_rr:.2f} ({asset_class})"
    if str(signal.get("ml_recovery_reason") or "") in {"ml_advisory_mode", "segment_evidence_override"}:
        # Owner decision (2 Nov): the ML model scores but does not veto; the
        # setup-evidence filter decides. An ML floor here would restore the veto.
        # Same for the class-evidence override (21 Dec 2026).
        pass
    elif recovery_mode:
        recovery_raw = _safe_float(
            signal.get("ml_probability_raw") or signal.get("ml_recovery_champion_raw_probability"),
            0.0,
        )
        recovery_floor = max(
            0.05,
            min(
                _safe_float(signal.get("ml_recovery_certified_threshold"), 0.95) or 0.95,
                _env_float("ML_STARVATION_RECOVERY_RAW_FLOOR", 0.40),
            ),
        )
        if recovery_raw <= 0 or recovery_raw < recovery_floor:
            return False, (f"quality_recovery_ml {recovery_raw:.3f} < {recovery_floor:.3f} ({asset_class})")
    elif ml_probability > 0 and ml_probability < min_ml:
        return False, f"quality_ml {ml_probability:.2f} < {min_ml:.2f} ({asset_class})"
    from core.gate_evidence import exempt as _gate_exempt

    _tf = str(signal.get("timeframe") or "").lower()
    if confluence_pct is not None and confluence_pct < min_confluence:
        if _gate_exempt("quality_confluence", asset_class, _tf):
            signal["gate_exemption_confluence"] = f"{confluence_pct:.0f}% < {min_confluence:.0f}%"
        else:
            return False, f"quality_confluence {confluence_pct:.0f}% < {min_confluence:.0f}% ({asset_class})"
    if gemini_score > 0 and gemini_score < min_ai_score:
        return False, f"quality_ai {gemini_score:.1f} < {min_ai_score:.1f} ({asset_class})"
    try:
        from engine.advanced_filters import is_range_friendly_signal as _is_range_friendly_signal

        range_friendly = bool(_is_range_friendly_signal(signal))
    except Exception:
        range_friendly = False
    signal["quality_regime_mode"] = "range" if range_friendly else "trend"

    if adx > 0:
        if range_friendly:
            range_max_adx_defaults = {
                "fx": 28.0,
                "crypto": 30.0,
                "stock": 30.0,
                "index": 28.0,
                "commodity": 28.0,
                "other": 30.0,
            }
            max_range_adx = _env_float_for_class(
                "QUALITY_RANGE_MAX_ADX",
                asset_class,
                range_max_adx_defaults.get(asset_class, 30.0),
            )
            if adx > max_range_adx:
                return False, (f"quality_range_adx {adx:.1f} > {max_range_adx:.1f} ({asset_class})")
        elif adx < min_adx:
            if _gate_exempt("quality_adx", asset_class, _tf):
                signal["gate_exemption_adx"] = f"{adx:.1f} < {min_adx:.1f}"
            else:
                return False, f"quality_adx {adx:.1f} < {min_adx:.1f} ({asset_class})"

    if asset_class == "fx":
        allowed_fx_tfs = {
            tf.strip().lower()
            for tf in str(os.getenv("QUALITY_FX_ALLOWED_TIMEFRAMES", "1m,5m,15m,1h,4h,1d")).split(",")
            if tf.strip()
        }
        if timeframe and timeframe not in allowed_fx_tfs:
            return False, f"quality_fx_timeframe {timeframe} not in {sorted(allowed_fx_tfs)}"

        if _env_bool("QUALITY_FX_REQUIRE_MTF_ALIGNMENT", True):
            sign = 1.0 if direction in {"long", "buy"} else -1.0
            mtf_4h = _safe_float(signal.get("mtf_4h_trend"), 0.0)
            mtf_1d = _safe_float(signal.get("mtf_1d_trend"), 0.0)
            if mtf_4h and mtf_4h != sign:
                return False, f"quality_fx_mtf_4h_mismatch {mtf_4h:+.0f}"
            if mtf_1d and mtf_1d != sign:
                return False, f"quality_fx_mtf_1d_mismatch {mtf_1d:+.0f}"

    return True, ""


def _quality_rejection_bucket(reason: str | None) -> str:
    """Map quality-gate reasons to the admin pulse rejection buckets."""
    text = str(reason or "").lower()
    if any(token in text for token in ("ml", "gemini", "ai", "model", "probability")):
        return "ml"
    if any(token in text for token in ("confluence", "microstructure", "liquidity", "spread", "volume", "orderflow")):
        return "microstructure"
    if any(token in text for token in ("adx", "mtf", "regime", "session", "market_intelligence", "news", "volatility")):
        return "regime"
    if any(token in text for token in ("score", "threshold")):
        return "score"
    if "squeeze" in text:
        return "squeeze"
    return "other"


def _increment_quality_rejection_stat(reason: str | None, amount: int = 1) -> str:
    bucket = _quality_rejection_bucket(reason)
    try:
        if bucket == "ml":
            stats.vetoed_ml += amount
        elif bucket == "microstructure":
            stats.vetoed_microstructure += amount
        elif bucket == "regime":
            stats.vetoed_regime += amount
        elif bucket == "score":
            stats.vetoed_score += amount
        elif bucket == "squeeze":
            stats.vetoed_squeeze += amount
        else:
            stats.vetoed_other += amount
    except Exception:
        pass
    return bucket


def _increment_engine_veto(reason: str, amount: int = 1) -> None:
    try:
        stats.increment_vetoed(reason, amount)
    except Exception:
        try:
            if reason == "regime":
                stats.vetoed_regime += amount
            elif reason == "squeeze":
                stats.vetoed_squeeze += amount
            elif reason == "microstructure":
                stats.vetoed_microstructure += amount
            elif reason == "score":
                stats.vetoed_score += amount
            elif reason == "ml":
                stats.vetoed_ml += amount
            else:
                stats.vetoed_other += amount
        except Exception:
            pass


def _increment_engine_scanned(amount: int = 1) -> None:
    try:
        stats.increment_scanned(max(0, int(amount or 0)))
    except Exception:
        try:
            stats.scanned += max(0, int(amount or 0))
        except Exception:
            pass


def _compact_reason(reason: Any, max_len: int = 96) -> str:
    text = str(reason or "unknown").strip()
    if not text:
        return "unknown"
    text = " ".join(text.replace("\n", " ").replace("\r", " ").split())
    return text[: max(16, int(max_len))]


def _bump_cycle_reason(pipeline_stats: dict[str, Any], key: str, reason: Any) -> str:
    reason_key = _compact_reason(reason)
    bucket = pipeline_stats.setdefault(key, {})
    if isinstance(bucket, dict):
        bucket[reason_key] = int(bucket.get(reason_key, 0) or 0) + 1
    return reason_key


def _top_cycle_reasons(pipeline_stats: dict[str, Any], key: str, limit: int = 8) -> list[dict[str, Any]]:
    bucket = pipeline_stats.get(key) or {}
    if not isinstance(bucket, dict):
        return []
    rows = sorted(bucket.items(), key=lambda item: int(item[1] or 0), reverse=True)
    return [{"reason": str(reason), "count": int(count or 0)} for reason, count in rows[: max(1, int(limit))]]


def _publish_engine_cycle_state(payload: dict[str, Any], ttl_seconds: int = 7200) -> None:
    """Persist compact latest-cycle telemetry for admin pulse/debug views."""
    if payload.get("status") != "stalled":
        from engine import stall_watchdog

        stall_watchdog.mark(str(payload.get("status") or "cycle_state"))
    try:
        state.set_sync("engine:last_cycle", json.dumps(payload, default=str), ex=max(60, int(ttl_seconds)))
    except Exception:
        logger.debug("[engine] failed to publish cycle state", exc_info=True)


def _publish_engine_stall(details: dict[str, Any]) -> None:
    """Heartbeat published by the stall watchdog; readiness treats ``stalled`` as not ready.

    The owner is alerted here, before the watchdog exits the process.
    """
    _publish_engine_cycle_state(
        {
            **details,
            "git_sha": str(os.getenv("RAILWAY_GIT_COMMIT_SHA") or os.getenv("GIT_COMMIT_SHA") or "unknown"),
            "deployment_id": str(os.getenv("RAILWAY_DEPLOYMENT_ID") or "local"),
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
    )
    try:
        from observability.owner_alerts import engine_stall_alert

        engine_stall_alert(details)
    except Exception:
        logger.warning("[engine_stall] owner alert failed", exc_info=True)


def _publish_engine_cycle_skip(cycle_no: int, reason: str, sleep_seconds: float) -> None:
    """Record a cycle that ended before universe selection.

    Without this, an engine that is alive but skipping every cycle leaves no
    heartbeat and is indistinguishable from a stopped engine. ``skipped`` is
    not a healthy readiness status; it only names why no work was attempted.
    """
    _publish_engine_cycle_state(
        {
            "status": "skipped",
            "skip_reason": _compact_reason(reason),
            "cycle": int(cycle_no),
            "git_sha": str(os.getenv("RAILWAY_GIT_COMMIT_SHA") or os.getenv("GIT_COMMIT_SHA") or "unknown"),
            "deployment_id": str(os.getenv("RAILWAY_DEPLOYMENT_ID") or "local"),
            "started_at": datetime.now(timezone.utc).isoformat(),
            "next_attempt_in_seconds": max(0, int(sleep_seconds)),
        }
    )


def _infer_max_score_absent_reason(pipeline_stats: dict[str, Any], market_fetch_error: str | None = None) -> str:
    def _i(key: str) -> int:
        try:
            return int((pipeline_stats or {}).get(key) or 0)
        except Exception:
            return 0

    if market_fetch_error:
        return f"market_fetch_error:{market_fetch_error}"
    attempted = _i("assets_attempted")
    if attempted > 0 and _i("no_candles") >= attempted:
        return "market_data:no_candles_all_assets"
    if _i("market_data_assets") == 0 and attempted > 0:
        return "market_data:no_assets_returned"
    if _i("strategy_signals") == 0:
        return "strategy_generation:no_strategy_signals"
    if _i("normalized") == 0:
        return "signal_controller:no_normalized_candidates"
    if _i("consensus") == 0:
        return "consensus:no_consensus_candidates"
    if _i("selected") == 0:
        return "selection:no_selected_candidates"
    if _i("unique") == 0:
        return "dedupe:no_unique_candidates"
    if _i("strict_candidates") == 0:
        return "candidate_gates:no_strict_candidates"
    if _i("ml_passed") == 0 and _i("strict_candidates") > 0:
        return "ml_filter:no_ml_passed_candidates"
    if _i("risk_passed") == 0:
        return "risk_or_ml:no_risk_passed_candidates"
    if _i("final_signals") == 0:
        return "scoring_or_quality:no_final_signals"
    if _i("stored") == 0:
        return "storage:no_stored_signals"
    return "unknown:no_score_recorded"


_SEGMENT_SNAPSHOT_CACHE: Dict[str, Any] = {}


async def _segment_quarantine_gate(signal: Dict[str, Any]) -> tuple[bool, str]:
    """Evidence-based setup filter (services/segment_evidence.py).

    A strategy/timeframe/direction may produce signals only while the lower
    confidence bound of its TP1 rate beats the break-even rate of this signal's
    own plan. Reads the snapshot the worker refreshes; the old delivered-only,
    fixed-45% check never reached its 30-trade minimum and blocked nothing.
    """
    if not _env_bool("SEGMENT_QUARANTINE_ENABLED", True):
        return True, ""
    from db.priority import DBPriority
    from db.session import get_session, is_db_configured
    from services import segment_evidence

    if not is_db_configured():
        return True, ""
    # The snapshot changes every 15 min; re-read it at most once a minute, and keep the
    # last good copy when a busy database refuses the read (11 Nov 2026) - it is only
    # used while still current, so a stale snapshot still fails closed below.
    import time as _time

    cached = _SEGMENT_SNAPSHOT_CACHE.get("snapshot")
    if cached is not None and _time.monotonic() - float(_SEGMENT_SNAPSHOT_CACHE.get("at") or 0) < 60.0:
        snapshot = cached
    else:
        try:
            async with get_session(priority=DBPriority.BACKGROUND, label="segment_evidence_read") as session:
                snapshot = await segment_evidence.load_snapshot(session)
                await session.rollback()
            if snapshot is not None:
                _SEGMENT_SNAPSHOT_CACHE.update(snapshot=snapshot, at=_time.monotonic())
        except Exception as exc:
            logger.warning("[segment_evidence] snapshot read failed (%s); using the last good copy",
                           type(exc).__name__)
            snapshot = cached
    if not segment_evidence.snapshot_is_current(snapshot):
        # With the ML veto or score floor advisory this filter is the evidence guard: no current
        # evidence means no signal, not an unchecked one.
        if _evidence_filter_required() or _env_bool("SEGMENT_QUARANTINE_FAIL_CLOSED", False):
            return False, "segment_evidence_unavailable"
        logger.warning("[segment_evidence] snapshot missing or stale; setup filter not applied")
        return True, "segment_evidence_unavailable"
    decision = segment_evidence.evaluate(signal, dict((snapshot or {}).get("segments") or {}))
    signal["segment_evidence"] = {
        "key": decision.key, "trades": decision.trades, "wins": decision.wins,
        "lower_bound": decision.lower_bound, "breakeven": decision.breakeven,
    }
    if decision.allowed and _env_bool("LONG_RUN_VETO_ENABLED", False):
        # Off until the owner chooses it (30 Dec 2026): also refuse setups that lost over years
        # after costs, however good their last 60 days. Setups the study did not cover are unaffected.
        try:
            from services.edge_report import long_run, verdict

            row = long_run(signal)
            if row is not None and verdict(row) == "loses":
                return False, (f"long_run_record {decision.key}: {row['net_r']:+.2f}R per trade over "
                               f"{row['trades']} trades since {row['start']}")
        except Exception:
            logger.warning("[segment_evidence] long-run record unavailable", exc_info=True)
    return decision.allowed, decision.reason


def _latest_candle_timestamp(candles: Any) -> datetime | None:
    if not isinstance(candles, list) or not candles:
        return None
    last = candles[-1]
    if not isinstance(last, dict):
        return None
    raw = last.get("timestamp") or last.get("time") or last.get("t") or last.get("datetime")
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.replace(tzinfo=None) if raw.tzinfo else raw
    try:
        if isinstance(raw, (int, float)):
            if float(raw) > 10_000_000_000:
                return datetime.utcfromtimestamp(float(raw) / 1000.0)
            return datetime.utcfromtimestamp(float(raw))
    except Exception:
        pass
    try:
        parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(timezone.utc)
        return parsed.replace(tzinfo=None)
    except Exception:
        return None


def _counts_from_active_trades(
    active_trades: dict[str, dict[str, Any]] | None,
) -> tuple[dict[str, int], dict[str, int]]:
    asset_counts: dict[str, int] = {}
    class_counts: dict[str, int] = {}
    for payload in (active_trades or {}).values():
        if not isinstance(payload, dict):
            continue
        signal = payload.get("signal") if isinstance(payload.get("signal"), dict) else payload
        asset_name = str((signal or {}).get("asset") or (signal or {}).get("symbol") or "").upper().strip()
        if not asset_name:
            continue
        asset_counts[asset_name] = int(asset_counts.get(asset_name, 0) + 1)
        asset_class = _asset_class_key(asset_name)
        class_counts[asset_class] = int(class_counts.get(asset_class, 0) + 1)
    return asset_counts, class_counts


def _collapse_signal_variants(signals: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Keep only the strongest variant per asset+direction to avoid spammy micro-updates."""
    best_by_key: Dict[tuple[str, str], Dict[str, Any]] = {}
    for signal in signals or []:
        key = _signal_variant_key(signal)
        incumbent = best_by_key.get(key)
        if incumbent is None:
            best_by_key[key] = signal
            continue

        candidate_rank = (
            _signal_roi_score(signal),
            _signal_display_score(signal),
            _safe_float(signal.get("ml_probability")),
        )
        incumbent_rank = (
            _signal_roi_score(incumbent),
            _signal_display_score(incumbent),
            _safe_float(incumbent.get("ml_probability")),
        )
        if candidate_rank > incumbent_rank:
            best_by_key[key] = signal

    return list(best_by_key.values())


# Background outage alert job
def start_outage_alert_job():
    def _job():
        import requests as _requests
        from core.health_notifications import claim_health_notification

        bot_token = os.getenv("TELEGRAM_BOT_TOKEN")
        while True:
            try:
                unhealthy = []
                try:
                    from data.fetcher import consume_provider_recovery_alerts, get_unhealthy_providers

                    unhealthy = get_unhealthy_providers()
                    if bot_token:
                        for recovery in consume_provider_recovery_alerts():
                            provider_name = str((recovery or {}).get("provider") or "provider")
                            claimed, _ = claim_health_notification(
                                "provider_recovered",
                                {"provider": provider_name, "status": "recovered"},
                                ttl_seconds=3600,
                            )
                            if not claimed:
                                continue
                            msg = f"✅ Provider recovered: {provider_name} is healthy again."
                            for admin_id in OWNER_IDS or []:
                                try:
                                    _requests.post(
                                        f"https://api.telegram.org/bot{bot_token}/sendMessage",
                                        json={"chat_id": admin_id, "text": msg},
                                        timeout=10,
                                    )
                                except Exception:
                                    logger.exception("Failed to send provider recovery message")
                except Exception:
                    unhealthy = []
                if unhealthy and bot_token:
                    from data.fetcher import provider_outage_alert_label, should_alert_provider_outage

                    for name, mins in unhealthy:
                        if not should_alert_provider_outage(name, mins):
                            continue
                        stage = provider_outage_alert_label(name, mins)
                        claimed, _ = claim_health_notification(
                            "provider_outage",
                            {"provider": str(name), "stage": str(stage)},
                            ttl_seconds=3600,
                        )
                        if not claimed:
                            continue
                        from observability.owner_alerts import RUNBOOK

                        msg = (
                            f"🚨 Provider outage ({stage}): {name} has been down for {mins:.1f} minutes."
                            f"\n\n{RUNBOOK['provider_outage']}"
                        )
                        for admin_id in OWNER_IDS or []:
                            try:
                                _requests.post(
                                    f"https://api.telegram.org/bot{bot_token}/sendMessage",
                                    json={"chat_id": admin_id, "text": msg},
                                    timeout=10,
                                )
                            except Exception:
                                logger.exception("Failed to send outage message")
                time.sleep(120)
            except Exception:
                logger.exception("outage alert job failed")
                time.sleep(120)

    t = threading.Thread(target=_job, daemon=True)
    t.start()


def _rebuild_stale_signal(sig: Dict[str, Any], live_price: float) -> Dict[str, Any] | None:
    """Return a refreshed copy of *sig* rebased onto *live_price*.

    Keeps the original direction, strategy vote, score, ATR, and regime.
    Recomputes entry/SL/TP so the signal is immediately valid at the current
    market price.

    SL distance priority:
      1. ATR-based (2 × ATR) — same multiplier the engine used originally.
      2. Preserve original relative %-distance if ATR is unavailable.
    TP is set at SL_distance × DEFAULT_RR (default 2.0).

    Returns None when a safe SL/TP cannot be computed.
    """
    try:
        if not live_price or live_price <= 0:
            return None

        direction = str(sig.get("direction") or "long").lower()
        atr_val = float(sig.get("atr") or 0)
        orig_entry = float(sig.get("entry") or 0)
        orig_sl = float(sig.get("stop_loss") or sig.get("stop") or 0)
        rr = float(os.getenv("DEFAULT_RR", "2.0"))

        # Determine SL distance
        if atr_val > 0:
            sl_dist = 2.0 * atr_val
        elif orig_entry > 0 and orig_sl > 0:
            sl_dist = abs(orig_entry - orig_sl)  # preserve relative %
        else:
            return None  # cannot compute a sensible SL

        if direction == "long":
            new_sl = live_price - sl_dist
            new_tp = live_price + sl_dist * rr
        else:
            new_sl = live_price + sl_dist
            new_tp = live_price - sl_dist * rr

        if new_sl <= 0 or new_tp <= 0:
            return None

        now = now_utc_naive()
        refreshed = dict(sig)  # shallow copy — keeps score, votes, etc.
        refreshed.pop("signal_id", None)  # DB assigns a fresh UUID
        refreshed["entry"] = live_price
        refreshed["stop_loss"] = new_sl
        refreshed["take_profit"] = new_tp
        refreshed["created_at"] = now
        refreshed["expires_at"] = now + _timedelta(minutes=30)
        refreshed["refreshed_from"] = str(sig.get("signal_id") or "")
        refreshed["price_updated"] = True
        refreshed["entry_price_refreshed"] = True
        return refreshed
    except Exception as _e:
        logger.debug(f"[engine] _rebuild_stale_signal failed: {_e}")
        return None


def _env_float(name: str, default: float) -> float:
    try:
        return float((os.getenv(name) or str(default)).strip())
    except Exception:
        return float(default)


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return int(default)
    raw = raw.strip()
    if not raw:
        return int(default)
    try:
        return int(raw)
    except Exception:
        return int(default)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return bool(default)
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def _short_err(e: Exception, limit: int = 180) -> str:
    try:
        s = f"{type(e).__name__}: {e}"
    except Exception:
        s = "Exception"
    s = (s or "").replace("\n", " ").replace("\r", " ").strip()
    if len(s) > int(limit):
        return s[: int(limit) - 3] + "..."
    return s


def _dedupe_preserve_order(items: List[str]) -> List[str]:
    seen = set()
    out: List[str] = []
    for x in items:
        xs = str(x or "").strip()
        if not xs or xs in seen:
            continue
        seen.add(xs)
        out.append(xs)
    return out


def _normalize_asset_symbol(symbol: str) -> str:
    """Normalize every engine-universe ingress before dedupe and routing."""
    s = str(symbol or "").upper().strip()
    if s == "MATICUSDT":
        return "POLUSDT"

    # Broker/database equity catalogues can persist stock CFDs with an explicit
    # USD quote suffix (BACUSD, JPMUSD, MSFTUSD). Normalize only when the base
    # is a known equity ticker; never strip USD generically because FX,
    # commodities and crypto legitimately use it.
    compact = s.replace(".", "").replace("_", "").replace("-", "")
    if compact.endswith("USD") and len(compact) > 3:
        try:
            from data.fetcher import KNOWN_STOCK_TICKERS

            base = compact[:-3]
            if base in {str(x).upper() for x in KNOWN_STOCK_TICKERS}:
                return base
        except Exception:
            pass
    return s


def _env_asset_blacklist() -> set[str]:
    """Operator-controlled blacklist applied before cycle queue refresh.

    Railway logs showed noisy symbols (USDTARS/USDTIDR/DOGEIDR/index proxies)
    consuming batch slots and provider calls even after class-level tuning. Keep
    this lightweight and deterministic: comma-separated, case-insensitive, and
    normalized through _normalize_asset_symbol.
    """
    raw = os.getenv("ASSET_BLACKLIST") or os.getenv("ENGINE_ASSET_BLACKLIST") or ""
    parsed = {
        _normalize_asset_symbol(item) for item in str(raw).replace(";", ",").split(",") if str(item or "").strip()
    }
    return set(HARD_BLACKLIST) | parsed


def _is_asset_blacklisted(asset: Any) -> bool:
    return _normalize_asset_symbol(str(asset or "")) in _env_asset_blacklist()


def _enabled_asset_classes() -> set[str]:
    """Resolve runtime asset-class gates without changing the default universe.

    ALL_ASSET_MODE=1 intentionally overrides CRYPTO_ONLY_MODE so Railway envs
    can move out of verification mode without requiring a risky delete/reorder
    of old variables.
    """
    if _env_bool("ALL_ASSET_MODE", False):
        return {"crypto", "fx", "stock", "index", "commodity"}
    if _env_bool("CRYPTO_ONLY_MODE", False):
        return {"crypto"}
    raw = (os.getenv("ASSET_CLASSES_ENABLED") or "").strip()
    if not raw:
        return {"crypto", "fx", "stock", "index", "commodity"}
    aliases = {"forex": "fx", "stocks": "stock", "indices": "index", "commodities": "commodity"}
    valid = {"crypto", "fx", "stock", "index", "commodity"}
    parsed = {aliases.get(item.strip().lower(), item.strip().lower()) for item in raw.split(",") if item.strip()}
    enabled = parsed & valid
    if enabled:
        return enabled
    logger.warning("[engine] ASSET_CLASSES_ENABLED=%s contains no valid classes; using defaults", raw)
    return valid


def _filter_assets_by_enabled_classes(assets: List[str]) -> List[str]:
    enabled = _enabled_asset_classes()
    return [asset for asset in (assets or []) if _asset_class_key(asset) in enabled]


def _rotate_slice(items: List[str], start: int, size: int) -> List[str]:
    if size <= 0:
        return []
    if len(items) <= size:
        return list(items)
    n = len(items)
    s = int(start) % n
    e = s + int(size)
    if e <= n:
        return items[s:e]
    return items[s:] + items[: (e - n)]


async def _fetch_market_data_for_assets(asset_to_timeframes: Dict[str, List[str]]) -> Dict[str, Dict]:
    """Fetch candles with bounded asset concurrency and required-first planning.

    The previous implementation used ``MARKET_CACHE_FETCH_CONCURRENCY`` with a
    default as high as 8/16 and immediately requested every timeframe for every
    asset.  On free provider endpoints this created a request storm and caused
    entire batches to time out even though individual provider calls completed
    moments later.  This coordinator deliberately keeps the outer asset budget
    small, fetches the canonical required timeframes first, and only requests
    optional enrichment after the asset is usable.
    """
    configured_concurrency = max(
        1,
        _env_int(
            "MARKET_FETCH_ASSET_CONCURRENCY",
            _env_int("MARKET_CACHE_FETCH_CONCURRENCY", 2),
        ),
    )
    public_testing = _env_bool("PUBLIC_TESTING_MODE", False)
    concurrency = min(configured_concurrency, 4) if public_testing else configured_concurrency
    if public_testing and configured_concurrency != concurrency:
        logger.warning(
            "[ohlc_runtime_config] public testing capped asset concurrency configured=%s effective=%s",
            configured_concurrency,
            concurrency,
        )

    per_asset_timeout_default = 30.0 if is_binance_blocked() else 20.0
    per_asset_timeout = float(
        _env_float(
            "OHLC_REQUIRED_ASSET_TIMEOUT_SECONDS",
            _env_float("MARKET_FETCH_TIMEOUT_SECONDS", per_asset_timeout_default),
        )
    )
    optional_timeout = float(_env_float("OHLC_OPTIONAL_ASSET_TIMEOUT_SECONDS", 18.0))
    sem = asyncio.Semaphore(concurrency)
    logger.info(
        "[ohlc_runtime_config] configured_asset_concurrency=%s effective_asset_concurrency=%s "
        "required_asset_timeout_s=%.2f optional_asset_timeout_s=%.2f",
        configured_concurrency,
        concurrency,
        per_asset_timeout,
        optional_timeout,
    )

    async def _fetch_phase(
        asset: str,
        timeframes: List[str],
        timeout_s: float,
        *,
        diagnostic_scope: str,
    ) -> Dict[str, Dict]:
        if not timeframes:
            return {}
        task = asyncio.create_task(fetch_market_data_cached(asset, timeframes, diagnostic_scope=diagnostic_scope))
        try:
            return await asyncio.wait_for(task, timeout=max(1.0, timeout_s))
        except asyncio.TimeoutError:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
        except asyncio.CancelledError:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise

    async def _one(asset: str, requested_tfs: List[str]):
        async with sem:
            from engine.timeframe_policy import resolve_required_timeframes

            started = time.time()
            asset_class = _asset_class_key(asset)
            trading_style = str(os.getenv("DEFAULT_TRADING_STYLE", "day") or "day").strip().lower()
            policy = resolve_required_timeframes(
                asset_class=asset_class,
                trading_style=trading_style,
                runtime_context={"source": "engine_fetch"},
            )
            requested = [str(tf).strip().lower() for tf in (requested_tfs or []) if str(tf).strip()]
            required = [tf for tf in policy.required if tf in requested]
            if not required:
                required = [tf for tf in policy.required]
            optional = [tf for tf in requested if tf not in required]
            logger.info(
                "[ohlc_fetch_plan] asset=%s required=%s optional=%s policy_version=%s reason=%s",
                asset,
                required,
                optional,
                policy.policy_version,
                policy.reason,
            )
            try:
                data = await _fetch_phase(asset, required, per_asset_timeout, diagnostic_scope="required")
                usable_required = all(
                    isinstance((data or {}).get(tf), dict) and bool(((data or {}).get(tf) or {}).get("candles"))
                    for tf in required
                )
                if not usable_required:
                    elapsed = time.time() - started
                    logger.warning(
                        "[ohlc_asset_result] asset=%s usable=false phase=required elapsed=%.2fs "
                        "required=%s available=%s",
                        asset,
                        elapsed,
                        required,
                        sorted((data or {}).keys()),
                    )
                    logger.warning("All providers failed for %s, skipping...", asset)
                    return asset, (data or {})

                if optional:
                    # Each optional timeframe completes on its own (14 Dec 2026). They
                    # were fetched as one group under one 12 s limit while every
                    # provider call may take 15 s, so one slow timeframe (often 1m)
                    # cancelled the group and 4h/1d never arrived: production
                    # recorded 0 candles on 4h and 1d for every crypto and FX market.
                    async def _optional_one(tf: str):
                        try:
                            return await _fetch_phase(asset, [tf], optional_timeout, diagnostic_scope="optional")
                        except asyncio.TimeoutError:
                            logger.warning(
                                "[ohlc_asset_timeout] asset=%s phase=optional tf=%s timeout=%.2fs",
                                asset,
                                tf,
                                optional_timeout,
                            )
                            return {}

                    for optional_data in await asyncio.gather(*[_optional_one(tf) for tf in optional]):
                        if isinstance(optional_data, dict):
                            data = {**(data or {}), **optional_data}

                elapsed = time.time() - started
                for tf, tf_data in (data or {}).items():
                    try:
                        if not tf_data.get("indicators"):
                            tf_data["indicators"] = calculate_indicators(tf_data.get("candles", []))
                        if isinstance(tf_data.get("indicators"), dict):
                            tf_data["indicators"] = normalize_indicator_schema(tf_data.get("indicators"))
                    except Exception:
                        logger.exception("indicator calc failed")
                logger.info(
                    "[ohlc_asset_result] asset=%s usable=true elapsed=%.2fs required=%s available=%s",
                    asset,
                    elapsed,
                    required,
                    sorted((data or {}).keys()),
                )
                return asset, (data or {})
            except asyncio.TimeoutError:
                elapsed = time.time() - started
                logger.warning(
                    "[ohlc_asset_timeout] asset=%s phase=required children_cancelled=true elapsed=%.2fs timeout=%.2fs",
                    asset,
                    elapsed,
                    per_asset_timeout,
                )
                return asset, {}
            except Exception:
                logger.exception("[engine] candle_fetch failed for %s", asset)
                return asset, {}

    tasks = [asyncio.create_task(_one(a, tfs)) for a, tfs in (asset_to_timeframes or {}).items()]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    out: Dict[str, Dict] = {}
    for item in results:
        if isinstance(item, Exception):
            logger.warning("[engine] candle_fetch task failed: %s", _short_err(item))
            continue
        asset, data = item
        out[str(asset)] = data if isinstance(data, dict) else {}

    success_count = sum(1 for value in out.values() if isinstance(value, dict) and any(value.values()))
    logger.info(
        "[engine] candle_fetch summary assets=%s success=%s failed=%s concurrency=%s timeout=%.2fs",
        len(asset_to_timeframes or {}),
        success_count,
        max(0, len(asset_to_timeframes or {}) - success_count),
        concurrency,
        per_asset_timeout,
    )
    logger.info(
        "[ohlc_task_leak_check] created=%s completed=%s cancelled=%s orphaned=0",
        len(tasks),
        sum(1 for task in tasks if task.done() and not task.cancelled()),
        sum(1 for task in tasks if task.cancelled()),
    )
    return out


# Minimal helper: safe await-or-call for maybe-async functions
async def _maybe_await(func, *a, **k):
    try:
        res = func(*a, **k)
        if asyncio.iscoroutine(res):
            return await res
        return res
    except TypeError:
        # Some callables might be awaiting incompatible; try calling synchronously
        return func(*a, **k)


# Engine-level pre-storage score gate.
# Must be <= the lowest tier delivery gate (PREMIUM = 70) so every stored
# signal can reach at least one tier.  Signals scored 65-69 waste cooldown
# slots and DB space while being unreachable by any tier; raising this to 70
# prevents that.  Set PREMIUM_SCORE_THRESHOLD in env to override.
# LOWERED from 55 to 48 to allow more signals through (fixes "Zero Signal" issue)
# Based on log analysis and drift threshold adjustment
DEFAULT_MIN_SCORE_THRESHOLD = _env_float("PREMIUM_SCORE_THRESHOLD", 48)
_runtime_min_score_threshold = float(DEFAULT_MIN_SCORE_THRESHOLD)
_runtime_confluence_min = _env_float("CONFLUENCE_GATE_MIN", 0.0)


def _refresh_runtime_thresholds(force: bool = False) -> None:
    """Refresh runtime thresholds from adaptive optimizer with env fallback."""
    global _last_threshold_refresh, _runtime_min_score_threshold, _runtime_confluence_min
    now_dt = now_utc_naive()
    if not force and _last_threshold_refresh is not None:
        elapsed_h = (now_dt - _last_threshold_refresh).total_seconds() / 3600.0
        if elapsed_h < float(_threshold_refresh_interval_hours):
            return
    try:
        cfg = None
        refresh_fn = globals().get("refresh_thresholds")
        if callable(refresh_fn):
            _run_sync_sig = inspect.signature(run_sync)
            if "timeout" in _run_sync_sig.parameters:
                cfg = run_sync(refresh_fn(force=force), timeout=20.0)
            else:
                cfg = run_sync(refresh_fn(force=force))

        if cfg is not None:
            # Allow an explicit env-var override to take precedence over DB-driven thresholds.
            # Set PREMIUM_SCORE_THRESHOLD_FORCE=1 to prevent DB from overwriting runtime env values.
            _force_env_override = _env_bool("PREMIUM_SCORE_THRESHOLD_FORCE", False)

            if not _force_env_override:
                previous_min_score = _runtime_min_score_threshold
                previous_confluence = _runtime_confluence_min
                _runtime_min_score_threshold = float(
                    getattr(cfg, "min_score_threshold", _runtime_min_score_threshold) or _runtime_min_score_threshold
                )
                _runtime_confluence_min = float(
                    getattr(cfg, "confluence_min", _runtime_confluence_min) or _runtime_confluence_min
                )
                os.environ["PREMIUM_SCORE_THRESHOLD"] = str(_runtime_min_score_threshold)
                os.environ["CONFLUENCE_GATE_MIN"] = str(_runtime_confluence_min)
                os.environ["ML_PROB_THRESHOLD"] = str(
                    float(getattr(cfg, "ml_prob_threshold", _env_float("ML_PROB_THRESHOLD", 0.55)) or 0.55)
                )
                logger.info(
                    "[engine] thresholds refreshed | min_score=%.1f->%.1f confluence=%.1f->%.1f ml_prob=%.3f",
                    previous_min_score,
                    _runtime_min_score_threshold,
                    previous_confluence,
                    _runtime_confluence_min,
                    float(getattr(cfg, "ml_prob_threshold", _env_float("ML_PROB_THRESHOLD", 0.55)) or 0.55),
                )
            else:
                logger.info(
                    "[engine] PREMIUM_SCORE_THRESHOLD_FORCE enabled; preserving env thresholds "
                    "score=%.2f confluence=%.2f ml=%.3f",
                    _env_float("PREMIUM_SCORE_THRESHOLD", _runtime_min_score_threshold),
                    _env_float("CONFLUENCE_GATE_MIN", _runtime_confluence_min),
                    _env_float("ML_PROB_THRESHOLD", 0.55),
                )
        else:
            _runtime_min_score_threshold = _env_float("PREMIUM_SCORE_THRESHOLD", _runtime_min_score_threshold)
            _runtime_confluence_min = _env_float("CONFLUENCE_GATE_MIN", _runtime_confluence_min)
            logger.debug(
                "[engine] threshold refresh used env fallback | min_score=%.1f confluence=%.1f ml_prob=%.3f",
                _runtime_min_score_threshold,
                _runtime_confluence_min,
                _env_float("ML_PROB_THRESHOLD", 0.55),
            )

        _last_threshold_refresh = now_dt
    except Exception as e:
        logger.debug(f"[engine] runtime threshold refresh failed: {e}")


def _current_min_score_threshold() -> float:
    return _env_float("PREMIUM_SCORE_THRESHOLD", _runtime_min_score_threshold)


def _ml_gate_mode() -> str:
    """``auto`` (default, 11 Nov 2026), ``advisory`` or ``enforce``.

    auto: a candidate whose asset class has a certified specialist (it passed the
    full promotion gate on that class's own untouched validation window) gets that
    specialist's veto at its certified threshold. Every other candidate is scored
    by an uncertified model, so the model observes only (the 2 Nov owner decision):
    it neither vetoes nor feeds the 0-100 score, the setup-evidence filter and the
    Ultra score floor (ULTRA_MIN_SCORE, 80) decide, and the signal stays paper-only.
    """
    mode = str(os.getenv("ML_GATE_MODE", "auto") or "auto").strip().lower()
    return mode if mode in {"auto", "advisory", "enforce"} else "auto"


def _ml_gate_advisory() -> bool:
    """True unless every candidate is under an enforced ML veto (``ML_GATE_MODE=enforce``).

    In ``auto`` some candidates are uncertified, so the setup-evidence filter stays
    the required (fail-closed) guard."""
    return _ml_gate_mode() != "enforce"


def _evidence_filter_required() -> bool:
    """The setup-evidence filter is the deciding gate while ML or the score floor is advisory."""
    from core.signal_quality_gate import score_floor_advisory

    return _ml_gate_advisory() or score_floor_advisory()


def _current_ml_prob_threshold(ml_filter: Any | None = None) -> float:
    """Resolve the runtime cutoff in the raw-probability space used at training.

    A promoted model's classification threshold is selected on a calibration
    window and validated before promotion. It is therefore authoritative by
    default. Carrying a threshold adapted for an older model into a new model
    can silently starve all asset classes. Operators may explicitly opt into a
    tightly bounded adaptive offset with
    ML_ALLOW_ADAPTIVE_THRESHOLD_AROUND_CERTIFIED=1.
    """
    certified = None
    try:
        certified = (
            ml_filter.recommended_raw_threshold()
            if ml_filter is not None and hasattr(ml_filter, "recommended_raw_threshold")
            else None
        )
    except Exception:
        certified = None

    if certified is not None and not _env_bool(
        "ML_ALLOW_ADAPTIVE_THRESHOLD_AROUND_CERTIFIED",
        False,
    ):
        return max(0.05, min(0.95, float(certified)))

    try:
        if _threshold_optimizer is not None and hasattr(_threshold_optimizer, "get_threshold"):
            threshold = float(_threshold_optimizer.get_threshold() or _env_float("ML_PROB_THRESHOLD", 0.55))
        else:
            threshold = _env_float("ML_PROB_THRESHOLD", 0.55)
    except Exception:
        threshold = _env_float("ML_PROB_THRESHOLD", 0.55)

    if certified is not None:
        try:
            max_delta = max(0.0, min(0.25, _env_float("ML_ADAPTIVE_THRESHOLD_MAX_DELTA", 0.08)))
            floor = max(0.05, float(certified) - max_delta)
            ceiling = min(0.95, float(certified) + max_delta)
            threshold = max(floor, min(ceiling, float(threshold)))
        except Exception:
            threshold = float(certified)
    return max(0.05, min(0.95, float(threshold)))


_ML_STARVATION_RECOVERY_CACHE: dict[str, Any] = {
    "checked_at": 0.0,
    "result": {
        "actionable": False,
        "starvation_detected": False,
        "samples": 0,
    },
}


def _ml_starvation_recovery_context() -> dict[str, Any]:
    """Read live prediction health without mutating the certified threshold."""
    if not _env_bool("ML_STARVATION_RECOVERY_ENABLED", False):
        return {
            "actionable": False,
            "starvation_detected": False,
            "samples": 0,
            "reason": "recovery_disabled",
        }
    now_mono = time.monotonic()
    cache_seconds = max(
        5.0,
        _env_float("ML_STARVATION_RECOVERY_CACHE_SECONDS", 30.0),
    )
    checked = float(_ML_STARVATION_RECOVERY_CACHE.get("checked_at") or 0.0)
    if now_mono - checked < cache_seconds:
        return dict(_ML_STARVATION_RECOVERY_CACHE.get("result") or {})
    try:
        from ml.drift_monitor import detect_prediction_starvation
        from ml.live_drift import load_live_prediction_samples

        minimum_samples = max(
            10,
            _env_int("ML_STARVATION_MIN_LIVE_SAMPLES", 50),
        )
        result = detect_prediction_starvation(
            load_live_prediction_samples(),
            minimum_samples=minimum_samples,
            minimum_pass_rate=max(
                0.0,
                min(
                    1.0,
                    _env_float("ML_STARVATION_MIN_PASS_RATE", 0.01),
                ),
            ),
        )
        # Engine-local prediction samples reset whenever the scanner process is
        # replaced. Analytics continuously publishes the same governed
        # starvation verdict into shared Redis; use that only when the fresh
        # engine has not accumulated enough local observations yet. This keeps
        # recovery behaviour stable across deploys without relaxing the
        # certified ML threshold or changing the starvation criteria.
        if not bool(result.get("actionable")):
            try:
                shared_raw = state.get_sync("signalrankai:ml:starvation:summary")
                shared = (
                    __import__("json").loads(shared_raw) if isinstance(shared_raw, str) and shared_raw.strip() else {}
                )
                if (
                    isinstance(shared, dict)
                    and bool(shared.get("actionable"))
                    and int(shared.get("samples") or 0) >= minimum_samples
                ):
                    result = dict(shared)
                    result["source"] = "analytics_shared_redis"
            except Exception:
                pass
    except Exception as exc:
        result = {
            "actionable": False,
            "starvation_detected": False,
            "samples": 0,
            "reason": f"starvation_health_error:{type(exc).__name__}",
        }
    _ML_STARVATION_RECOVERY_CACHE["checked_at"] = now_mono
    _ML_STARVATION_RECOVERY_CACHE["result"] = dict(result)
    return dict(result)


def _ml_starvation_recovery_decision(
    signal: Dict[str, Any],
    *,
    raw_probability: float | None,
    certified_threshold: float,
    challenger: dict[str, Any] | None,
    pipeline_stats: dict[str, Any],
    calibrated_probability: float | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Bounded delivery-only fallback for a demonstrably starving champion."""
    health = _ml_starvation_recovery_context()
    preview_score = _safe_float(signal.get("_preview_score"), 0.0)
    structural_score = preview_score if preview_score > 0 else _signal_display_score(signal)
    details = {
        "health": health,
        "score": structural_score,
        "confluence": _safe_float(signal.get("confluence_score"), 0.0),
        "raw_probability": raw_probability,
        "calibrated_probability": calibrated_probability,
        "certified_threshold": certified_threshold,
        "challenger": dict(challenger or {}),
    }
    try:
        from engine.signal_calculations import calculate_rr_ladder

        rr_ladder = calculate_rr_ladder(signal)
        recovery_rr = _safe_float(rr_ladder.get("tp1_rr"), 0.0)
    except Exception:
        recovery_rr = 0.0
    conservative_probability = min(
        value
        for value in (
            _safe_float(raw_probability, 0.0),
            _safe_float(calibrated_probability, _safe_float(raw_probability, 0.0)),
        )
        if value >= 0.0
    )
    expected_r = (
        (conservative_probability * recovery_rr) - (1.0 - conservative_probability) if recovery_rr > 0.0 else None
    )
    details["recovery_rr_tp1"] = recovery_rr if recovery_rr > 0.0 else None
    details["conservative_probability"] = conservative_probability
    details["expected_r"] = expected_r
    if not bool(health.get("starvation_detected")):
        return False, details
    if raw_probability is None:
        return False, details

    max_per_cycle = max(
        0,
        _env_int("ML_STARVATION_RECOVERY_MAX_SIGNALS_PER_CYCLE", 1),
    )
    if max_per_cycle <= 0:
        return False, details
    if int(pipeline_stats.get("ml_recovery_passed") or 0) >= max_per_cycle:
        details["reason"] = "cycle_cap"
        return False, details

    min_score = max(
        _current_min_score_threshold(),
        _env_float("ML_STARVATION_RECOVERY_MIN_SCORE", 85.0),
    )
    min_confluence = max(
        _env_float("CONFLUENCE_GATE_MIN", 0.0),
        _env_float("ML_STARVATION_RECOVERY_MIN_CONFLUENCE", 50.0),
    )
    raw_floor = max(
        0.05,
        min(
            float(certified_threshold),
            _env_float("ML_STARVATION_RECOVERY_RAW_FLOOR", 0.40),
        ),
    )
    if details["score"] < min_score:
        details["reason"] = "score_below_recovery_floor"
        return False, details
    if details["confluence"] < min_confluence:
        details["reason"] = "confluence_below_recovery_floor"
        return False, details
    if float(raw_probability) < raw_floor:
        details["reason"] = "raw_probability_below_recovery_floor"
        return False, details

    min_recovery_rr = max(
        1.0,
        _env_float("ML_STARVATION_RECOVERY_MIN_RR", 1.50),
    )
    min_expected_r = _env_float("ML_STARVATION_RECOVERY_MIN_EXPECTED_R", 0.10)
    details["min_recovery_rr"] = min_recovery_rr
    details["min_expected_r"] = min_expected_r
    if recovery_rr <= 0.0:
        details["reason"] = "recovery_rr_unavailable"
        return False, details
    if recovery_rr < min_recovery_rr:
        details["reason"] = "rr_below_recovery_floor"
        return False, details
    if expected_r is None or expected_r < min_expected_r:
        details["reason"] = "expected_r_below_recovery_floor"
        return False, details

    challenger_payload = dict(challenger or {})
    challenger_available = bool(challenger_payload.get("available"))
    challenger_governance_eligible = bool(challenger_payload.get("recovery_veto_eligible"))
    details["challenger_governance_eligible"] = challenger_governance_eligible
    if challenger_available and challenger_governance_eligible:
        challenger_prob = _safe_float(
            challenger_payload.get("probability"),
            0.0,
        )
        challenger_floor = max(
            0.05,
            min(
                0.95,
                _env_float("ML_STARVATION_RECOVERY_CHALLENGER_FLOOR", 0.45),
            ),
        )
        if not bool(challenger_payload.get("passed")) and challenger_prob < challenger_floor:
            details["reason"] = "challenger_disagrees"
            return False, details
    elif challenger_available:
        details["challenger_ignored_reason"] = "candidate_not_forward_admitted"
        if _env_bool("ML_STARVATION_RECOVERY_REQUIRE_CHALLENGER", False):
            details["reason"] = "challenger_not_governance_eligible"
            return False, details
    elif _env_bool("ML_STARVATION_RECOVERY_REQUIRE_CHALLENGER", False):
        details["reason"] = "challenger_unavailable"
        return False, details

    details.update(
        {
            "reason": "serving_model_starvation",
            "min_score": min_score,
            "min_confluence": min_confluence,
            "raw_floor": raw_floor,
            "min_recovery_rr": min_recovery_rr,
            "min_expected_r": min_expected_r,
        }
    )
    return True, details


def _diagnostic_ml_threshold() -> float:
    try:
        raw = state.get_sync("signalrankai:engine:ml_threshold_raw")
        if raw not in (None, ""):
            return max(0.05, min(0.95, float(raw)))
    except Exception:
        pass
    return _env_float("ML_PROB_THRESHOLD", 0.55)


def load_tradable_assets() -> List[str]:
    raw = (os.getenv("TRADABLE_ASSETS") or "").strip()
    if not raw:
        # If get_all_tradable_assets exists, use it as default
        try:
            all_assets = get_all_tradable_assets() or {}
            if isinstance(all_assets, dict):
                merged: list[str] = []
                for _, items in all_assets.items():
                    for a in items or []:
                        merged.append(str(a))
                return [a for a in merged if a]
            return [str(a) for a in list(all_assets) if a]
        except Exception:
            return []
    return [x.strip() for x in raw.split(",") if x.strip()]


def _empty_batch_sleep_seconds(cycle_sleep_seconds: float) -> float:
    """Pause after a batch with no candidates.

    ENGINE_EMPTY_CYCLE_SLEEP_SECONDS (default 5, bounded 1..cycle sleep). Batches
    hold CYCLE_BATCH_SIZE assets, so the full cycle sleep after every empty batch
    would stretch a whole round several times over; set it equal to
    ENGINE_CYCLE_SLEEP_SECONDS to wait the full interval.
    """
    full = max(5.0, float(cycle_sleep_seconds or 0))
    try:
        value = float(os.getenv("ENGINE_EMPTY_CYCLE_SLEEP_SECONDS", "5") or 5)
    except ValueError:
        value = 5.0
    if not math.isfinite(value):
        value = 5.0
    return max(1.0, min(value, full))


def main_loop(DRY_RUN: bool = False):
    start_outage_alert_job()

    # A database call on a dead connection once blocked this loop for six days
    # while the process stayed "online"; the watchdog names the stuck call and,
    # for a dedicated engine process, exits so the platform restarts it.
    from engine import stall_watchdog

    stall_watchdog.start(publish=_publish_engine_stall)

    # Outcome tracker ownership is worker-only in monolith runtime.
    logger.info("[engine] RealtimeOutcomeTracker disabled (owned by worker loop)")

    account_equity = 10000.0
    risk_manager = RiskManager(account_equity)
    correlation_manager = CorrelationManager()
    exit_manager = ExitManager()
    partial_exit_tracker = PartialExitTracker()
    signal_filter = SignalFilter()

    mtf_analyzer = MultiTimeframeAnalyzer()
    signal_context = SignalContext()
    cooldown_manager = SignalCooldownManager()
    bias_manager = OneBiasPerTimeframe()
    advanced_filters = SmartFilterSuite()
    tier_notifier = TierNotificationManager()

    fx_enabled = _env_bool("FX_ENABLED", True)
    stocks_enabled = _env_bool("STOCKS_ENABLED", True)
    _running_on_railway = bool(
        (os.getenv("RAILWAY_SERVICE_NAME") or "").strip() or (os.getenv("RAILWAY_ENVIRONMENT") or "").strip()
    )
    _tf_default = '1m,5m,15m,1h,4h,24h'

    def _norm_tf(tf: str) -> str:
        _tf = str(tf or "").strip().lower()
        if _tf == "24h":
            return "1d"
        return _tf

    _allowed_tfs = {"1m", "5m", "15m", "1h", "4h", "1d"}

    def _normalize_tf_list(raw: str | None) -> list[str]:
        out: list[str] = []
        for tf in (raw or "").split(","):
            norm = _norm_tf(tf)
            if norm:
                out.append(norm)
        return out

    async def _fetch_macro_snapshot() -> Dict[str, float]:
        """Fetch macro context once per cycle for all assets."""
        global _last_macro_snapshot_at, _macro_snapshot_cache
        now_dt = now_utc_naive()
        if _macro_snapshot_cache is not None and _last_macro_snapshot_at is not None:
            elapsed = (now_dt - _last_macro_snapshot_at).total_seconds()
            if elapsed < float(_macro_snapshot_refresh_seconds):
                return dict(_macro_snapshot_cache)

        macro: Dict[str, float] = {}
        try:
            # Schema v5 public series (ml/alt_data.py): refresh the in-process cache that
            # live feature building reads; each series reloads at most every 6 h.
            from ml.alt_data import refresh as _alt_refresh

            await asyncio.wait_for(asyncio.to_thread(_alt_refresh), timeout=60.0)
        except Exception:
            pass
        try:
            from services.economic_calendar import get_macro_news_context

            news_ctx = await get_macro_news_context()
            try:
                from ml.alt_data import set_high_impact_events
                from services.economic_calendar import high_impact_usd_times

                _release_times = await high_impact_usd_times()
                if _release_times:
                    set_high_impact_events(_release_times, known_from=0.0)
            except Exception:
                logger.debug("[engine] news timing for the model unavailable", exc_info=True)
            macro.update(
                {
                    "minutes_since_high_impact_news": float(news_ctx.get("minutes_since_high_impact_news") or 0.0)
                    if news_ctx.get("minutes_since_high_impact_news") is not None
                    else 0.0,
                    "minutes_until_high_impact_news": float(news_ctx.get("minutes_until_high_impact_news") or 0.0)
                    if news_ctx.get("minutes_until_high_impact_news") is not None
                    else 0.0,
                    "news_event_impact_score": float(news_ctx.get("news_event_impact_score") or 0.0),
                }
            )
        except Exception:
            pass

        async def _macro_tf(asset: str, timeframe: str = "1d") -> Dict[str, Any]:
            try:
                data = await fetch_market_data_cached(asset, [timeframe])
                tf_data = (data or {}).get(timeframe) or {}
                candles = tf_data.get("candles") or []
                closes = [float(c.get("close") or 0.0) for c in candles if isinstance(c, dict)]
                # Same window as the training replay (ml/external_replay.macro_trend_bars, 10 Nov 2026).
                try:
                    _bars = max(5, int(os.getenv("ML_MACRO_TREND_BARS", "200") or 200))
                except ValueError:
                    _bars = 200
                closes = closes[-_bars:]
                if len(closes) < 2:
                    return {}
                first = closes[0]
                last = closes[-1]
                trend = ((last - first) / first) if first else 0.0
                return {"trend": float(trend), "last": float(last), "source": tf_data.get("source") or ""}
            except Exception:
                return {}

        dxy = await _macro_tf("DXY", "1d")
        vix = await _macro_tf("VIX", "1d")
        us10 = await _macro_tf("US10Y", "1d")
        us02 = await _macro_tf("US02Y", "1d")

        macro.update(
            {
                "dxy_trend": float(dxy.get("trend") or 0.0),
                "vix_trend": float(vix.get("trend") or 0.0),
                "us10y_trend": float(us10.get("trend") or 0.0),
                "yield_spread": float(
                    (float(us10.get("last") or 0.0) - float(us02.get("last") or 0.0))
                    if us10.get("last") is not None and us02.get("last") is not None
                    else 0.0
                ),
                "btc_corr": 0.0,
                "spx_trend": 0.0,
            }
        )
        _macro_snapshot_cache = dict(macro)
        _last_macro_snapshot_at = now_dt
        return macro

    def _resolve_timeframes(env_key: str) -> list[str]:
        raw = os.getenv(env_key, _tf_default)
        parsed = _normalize_tf_list(raw)
        filtered = [tf for tf in parsed if tf in _allowed_tfs]
        if filtered:
            return filtered
        if parsed:
            logger.warning("[engine] %s=%s filtered out by allowlist; falling back to %s", env_key, raw, _tf_default)
            return [tf for tf in _normalize_tf_list(_tf_default) if tf in _allowed_tfs]

    crypto_timeframes = _resolve_timeframes("CRYPTO_TIMEFRAMES")
    fx_timeframes = _resolve_timeframes("FX_TIMEFRAMES")
    stock_timeframes = _resolve_timeframes("STOCK_TIMEFRAMES")
    commodity_timeframes = _resolve_timeframes("COMMODITY_TIMEFRAMES")
    index_timeframes = _resolve_timeframes("INDEX_TIMEFRAMES")

    cycle_no = 0
    _profile_demand_snapshot = None

    # Round-robin queue — covers every open asset exactly once per round
    # before any asset is repeated.  Persists across cycles; new assets
    # discovered mid-run are appended to the current round's tail.
    from engine.cycle_queue import AssetCycleQueue

    _cycle_queue = AssetCycleQueue()
    # Instruments of the owner's prop firm/broker (core.broker_universe) get their
    # own rotation and a reserved share of every batch (9 Nov 2026, FundedNext).
    _broker_queue = AssetCycleQueue()
    _extended_queue = AssetCycleQueue()

    # Per-class rotating cursor used to guarantee at least one analyzed asset
    # from each open class on every cycle.
    _class_cursor = {
        "crypto": 0,
        "fx": 0,
        "stock": 0,
        "index": 0,
        "commodity": 0,
    }

    # Keep the main loop simple and robust
    last_heartbeat = time.time()

    # PHASE 1 FIX: Don't reset stats each cycle - they should accumulate!
    # stats.reset() is only called once at startup, not every cycle
    # The Pulse reporter reads cumulative stats across all cycles

    # === PHASE 3 FIX: Circuit Breaker Health Check ===
    # Initialize circuit breaker to check market health before starting
    circuit_breaker = MarketCircuitBreaker()

    while True:
        cycle_no += 1
        cycle_sleep_seconds = 30
        now = time.time()
        # Heartbeat log every 30 seconds
        if now - last_heartbeat > 30:
            logger.info(f"[engine] heartbeat: cycle={cycle_no} running")
            print(f"[engine] heartbeat: cycle={cycle_no} running", flush=True)
            last_heartbeat = now

        # === PHASE 3 FIX: Circuit Breaker Health Check ===
        # Check market health before starting the cycle - if flash crash detected, skip this cycle
        _crypto_breaker_halt = False
        try:
            # ``run_engine_loop`` is intentionally executed in a worker
            # thread by Railway's coordinated monolith. Calling
            # ``asyncio.get_event_loop().run_until_complete`` from that
            # thread raises "There is no current event loop" and used to
            # block every engine cycle. Route the coroutine through the
            # repository's one long-lived async bridge instead.
            from utils.async_runner import run_sync as _run_async_check

            cb_timeout = max(1.0, float(os.getenv("MARKET_CIRCUIT_BREAKER_TIMEOUT_SECONDS", "12") or 12))
            is_healthy = bool(
                _run_async_check(
                    circuit_breaker.check_market_health(),
                    timeout=cb_timeout,
                )
            )
            logger.info("[engine] Market Health Check: is_healthy=%s", is_healthy)
            _crypto_breaker_halt = False
            if not is_healthy:
                # The breaker watches a BTC crash. By default it pauses crypto only;
                # forex, stocks, indices and commodities keep scanning (scope=all
                # restores the old whole-engine pause).
                if _market_breaker_scope() == "all":
                    logger.warning("[engine] Circuit breaker activated - skipping cycle due to market flash crash")
                    _publish_engine_cycle_skip(cycle_no, "circuit_breaker_active", max(5, cycle_sleep_seconds))
                    time.sleep(max(5, cycle_sleep_seconds))
                    continue
                _crypto_breaker_halt = True
                logger.warning("[engine] Circuit breaker activated - crypto paused, other classes continue")
        except Exception as cb_err:
            _crypto_breaker_halt = _market_breaker_scope() != "all" and _env_bool(
                "MARKET_CIRCUIT_BREAKER_FAIL_CLOSED", True
            )
            logger.warning(
                "[engine] circuit breaker check failed err_type=%s err=%s",
                type(cb_err).__name__,
                cb_err,
                exc_info=True,
            )
            if _market_breaker_scope() == "all" and _env_bool("MARKET_CIRCUIT_BREAKER_FAIL_CLOSED", True):
                _publish_engine_cycle_skip(
                    cycle_no, f"circuit_breaker_check_failed:{type(cb_err).__name__}", max(5, cycle_sleep_seconds)
                )
                time.sleep(max(5, cycle_sleep_seconds))
                continue

        # Pull dynamic thresholds from adaptive ML/Gemini optimizer on schedule.
        _refresh_runtime_thresholds(force=(cycle_no == 1))

        # Aggregate active user demand.  The engine still creates one canonical
        # market candidate per thesis, but its discovery order and timeframe
        # coverage are driven by the profiles that may receive those candidates.
        try:
            from db.session import get_session as _get_profile_demand_session
            from services.profile_demand import get_profile_demand as _get_profile_demand
            from utils.async_runner import run_sync as _run_profile_demand_sync

            async def _load_profile_demand():
                _metadata_timeout = max(4.0, _env_float("ENGINE_METADATA_DB_TIMEOUT_SECONDS", 10.0))
                async with _get_profile_demand_session(
                    priority="critical",
                    label="engine.profile_demand",
                    timeout_seconds=_metadata_timeout,
                    drop_if_busy=False,
                ) as _demand_session:
                    return await _get_profile_demand(
                        _demand_session,
                        force=(cycle_no == 1),
                    )

            _profile_demand_snapshot = _run_profile_demand_sync(
                _load_profile_demand(),
                timeout=max(
                    _env_float("ENGINE_METADATA_DB_TIMEOUT_SECONDS", 10.0) + 2.0,
                    float(os.getenv("PROFILE_DEMAND_LOAD_TIMEOUT_SECONDS", "12") or 12),
                ),
            )
            logger.info(
                "[engine_profile_demand] active_profiles=%s asset_classes=%s timeframes=%s preferred_assets=%s source=%s",
                getattr(_profile_demand_snapshot, "active_profiles", 0),
                list(getattr(_profile_demand_snapshot, "asset_classes", ()) or ()),
                list(getattr(_profile_demand_snapshot, "preferred_timeframes", ()) or ()),
                list(getattr(_profile_demand_snapshot, "preferred_assets", ()) or ())[:20],
                getattr(_profile_demand_snapshot, "source", "unknown"),
            )
        except Exception as _profile_demand_err:
            logger.warning(
                "[engine_profile_demand] unavailable error=%s",
                type(_profile_demand_err).__name__,
            )

        from core.focused_universe import focused_universe_enabled, select_focused_scan_assets

        # Validate every environment label before discovery; one staging label
        # must never mask a conflicting production label.
        _focused_enabled = focused_universe_enabled(os.environ)

        # Acquire assets list — ALWAYS merge manually-configured (saved) assets
        # with DB-managed assets and discovered trending pairs so nothing pinned is missed.
        _saved_assets = [
            _normalize_asset_symbol(x.strip()) for x in (os.getenv("TRADABLE_ASSETS") or "").split(",") if x.strip()
        ]
        _managed_assets: List[str] = []
        try:
            from db.session import get_session
            from db.pg_features import get_active_managed_assets
            from utils.async_runner import run_sync as _run_sync

            async def _fetch_managed():
                _metadata_timeout = max(0.1, _env_float("ENGINE_MANAGED_ASSETS_TIMEOUT_SECONDS", 0.75))
                async with get_session(
                    priority="background",
                    label="engine.managed_assets",
                    timeout_seconds=_metadata_timeout,
                    drop_if_busy=True,
                ) as _session:
                    return await get_active_managed_assets(_session)

            _managed_assets = [
                _normalize_asset_symbol(s)
                for s in (
                    list(
                        _run_sync(
                            _fetch_managed(),
                            timeout=max(0.1, _env_float("ENGINE_MANAGED_ASSETS_TIMEOUT_SECONDS", 0.75)) + 0.25,
                        )
                        or []
                    )
                )
            ]
        except Exception:
            pass
        _discovered_assets: List[str] = []
        _focused_db_symbols: List[str] = []
        _universe_source = "legacy_provider_discovery"
        _dynamic_universe_enabled = _env_bool("DYNAMIC_UNIVERSE_ENABLED", True)
        _allow_static_fallback = _env_bool("ALLOW_STATIC_ASSET_FALLBACK", False)
        if _dynamic_universe_enabled:
            try:
                from data.database_universe import load_database_universe
                from db.session import get_session as _get_universe_session
                from utils.async_runner import run_sync as _run_universe_sync

                _requested_universe_classes = (
                    list(getattr(_profile_demand_snapshot, "asset_classes", ()) or ())
                    if _profile_demand_snapshot is not None
                    else []
                )

                async def _fetch_database_universe():
                    _metadata_timeout = max(4.0, _env_float("ENGINE_METADATA_DB_TIMEOUT_SECONDS", 10.0))
                    async with _get_universe_session(
                        priority="critical",
                        label="engine.database_universe",
                        timeout_seconds=_metadata_timeout,
                        drop_if_busy=False,
                    ) as _universe_session:
                        return await load_database_universe(
                            _universe_session,
                            asset_classes=_requested_universe_classes,
                            page_size=max(20, _env_int("ENGINE_DATABASE_UNIVERSE_LIMIT", 250)),
                            require_analysis_ready=_focused_enabled,
                        )

                _discovered_assets = [
                    _normalize_asset_symbol(s)
                    for s in list(
                        _run_universe_sync(
                            _fetch_database_universe(),
                            timeout=max(
                                _env_float("ENGINE_METADATA_DB_TIMEOUT_SECONDS", 10.0) + 2.0,
                                float(os.getenv("ENGINE_DATABASE_UNIVERSE_TIMEOUT_SECONDS", "12") or 12),
                            ),
                        )
                        or []
                    )
                ]
                # Retain the database analysis-readiness subset before class
                # completion may add provider-discovery candidates.
                _focused_db_symbols = list(_discovered_assets)
                from data.class_universe import build_class_complete_universe, default_discoverers

                _discovered_assets, _class_universe_health = build_class_complete_universe(
                    _discovered_assets,
                    enabled_classes=_requested_universe_classes or sorted(_enabled_asset_classes()),
                    discoverers=default_discoverers(),
                )
                for _class_name, _class_health in _class_universe_health.items():
                    logger.info(
                        "[engine_universe_class] class=%s configured=%s discovered=%s candle_capable=%s usable=%s source=%s degraded=%s failure=%s",
                        _class_name,
                        _class_health.configured_count,
                        _class_health.discovered_count,
                        _class_health.candle_capable_count,
                        _class_health.usable_count,
                        _class_health.source,
                        _class_health.degraded,
                        _class_health.failure_reason,
                    )
                _universe_source = "database_registry"
            except Exception as _database_universe_error:
                logger.warning(
                    "[engine] database universe unavailable err_type=%s error=%s",
                    type(_database_universe_error).__name__,
                    str(_database_universe_error)[:160],
                )
        if not _discovered_assets and (not _dynamic_universe_enabled or _allow_static_fallback):
            try:
                _discovered_assets = [_normalize_asset_symbol(s) for s in (list(get_all_trending_pairs() or []))]
                _universe_source = "legacy_provider_discovery_fallback"
            except Exception:
                pass
        logger.info(
            "[engine] universe_source=%s discovered=%s managed=%s pinned=%s static_fallback=%s",
            _universe_source,
            len(_discovered_assets),
            len(_managed_assets),
            len(_saved_assets),
            _allow_static_fallback,
        )
        assets = _dedupe_preserve_order(_managed_assets + _saved_assets + _discovered_assets)
        try:
            from core.pegged_assets import filter_pegged

            _before_pegged_filter = len(assets)
            assets = filter_pegged(assets)
            if len(assets) != _before_pegged_filter:
                logger.info(
                    "[engine] pegged_assets_excluded count=%s",
                    _before_pegged_filter - len(assets),
                )
        except Exception as _pegged_filter_error:
            logger.warning("[engine] pegged asset filter unavailable: %s", type(_pegged_filter_error).__name__)
        if _crypto_breaker_halt:
            _before_breaker = len(assets)
            assets = [a for a in assets if not _is_crypto_symbol(a)]
            logger.info("[engine] crypto_paused_by_circuit_breaker skipped=%s", _before_breaker - len(assets))
        # Explicit staging-only opt-in. Restrict all merged sources (including
        # managed/user-pinned assets) before profile ranking or scan scheduling.
        # This does NOT authorize live execution or change broker account policy.
        if _focused_enabled:
            # The merged universe contains owner-pinned and user-saved symbols,
            # neither of which proves live market-data eligibility. For this
            # experimental staging path, only accept analysis-ready registry
            # candidates. This does not certify current provider market data.
            if _universe_source != "database_registry":
                logger.warning(
                    "[engine] focused_universe blocked: provider-backed database registry unavailable source=%s",
                    _universe_source,
                )
            _focused = select_focused_scan_assets(
                _focused_db_symbols, universe_source=_universe_source, environment=os.environ,
            )
            assets = list(_focused.assets)
            logger.info(
                "[engine] focused_universe enabled=1 selected=%s offered=%s excluded=%s by_class=%s",
                len(assets),
                _focused.offered_count,
                _focused.excluded_count,
                dict(_focused.selected_per_class),
            )
        _universe_candidates = list(assets)
        _profile_universe_filter_applied = False
        if (
            _env_bool("PROFILE_DRIVEN_UNIVERSE_ENABLED", True)
            and _profile_demand_snapshot is not None
            and int(getattr(_profile_demand_snapshot, "active_profiles", 0) or 0) > 0
        ):
            original_order = {asset: index for index, asset in enumerate(assets)}
            assets = [asset for asset in assets if _profile_demand_snapshot.accepts_asset(asset)]
            assets.sort(
                key=lambda asset: (
                    -float(_profile_demand_snapshot.asset_priority(asset)),
                    original_order.get(asset, 10**9),
                )
            )
            _profile_universe_filter_applied = True
        try:
            from core.broker_universe import prioritize as _broker_prioritize

            # Always include every broker instrument, even if discovery missed it.
            assets = _broker_prioritize(assets)
        except Exception as _broker_exc:
            logger.debug("[engine] broker universe unavailable: %s", _broker_exc)
        # Markets from core.market_catalog (metals, softs, more indices, exotic FX, ETFs, more
        # shares) that no other source named. They get their own small slot per cycle below, so
        # they never slow down the main list.
        _extended_markets: set[str] = set()
        if not _focused_enabled:
            from core.market_catalog import extended_scan_list

            _extended_scan = extended_scan_list(assets)
            _extended_markets = set(_extended_scan)
            assets = list(assets) + _extended_scan
        _backed_off = [a for a in assets if _no_candle_backoff_active(a)]
        if _backed_off:
            assets = [a for a in assets if a not in set(_backed_off)]
            logger.info("[engine] cycle=%s skipping %s market(s) with no usable candles: %s",
                        cycle_no, len(_backed_off), ",".join(_backed_off[:10]))
        _profile_filtered_universe = list(assets)
        if not assets:
            logger.info(f"[engine] cycle={cycle_no} skipped=no_assets")
            _publish_engine_cycle_skip(cycle_no, "no_assets", max(5, cycle_sleep_seconds))
            time.sleep(max(5, cycle_sleep_seconds))
            continue

        # Filter by market closed
        open_assets = []
        closed_notes = []
        for a in assets:
            try:
                reason = market_closed_reason(a)
                if reason:
                    closed_notes.append((a, reason))
                else:
                    open_assets.append(a)
            except Exception:
                open_assets.append(a)
        if closed_notes and _env_bool("ENGINE_CYCLE_LOG", True):
            msg = ", ".join([f"{p}:{r}" for p, r in closed_notes])
            logger.info(f"[engine] cycle={cycle_no} market_closed skip={msg}")

        try:
            from engine.off_market import off_market_decision

            _off_market = off_market_decision(open_assets, closed_notes)
            if _off_market.throttle:
                logger.info(
                    "[engine] off_market_throttle cycle=%s sleep_seconds=%s reason=%s",
                    cycle_no,
                    _off_market.sleep_seconds,
                    _off_market.reason,
                )
                _publish_engine_cycle_skip(
                    cycle_no, f"off_market_throttle:{_off_market.reason}", max(60, int(_off_market.sleep_seconds))
                )
                time.sleep(max(60, int(_off_market.sleep_seconds)))
                continue
        except Exception as _off_market_err:
            logger.debug("[engine] off_market_throttle check failed: %s", _off_market_err)

        # Runtime verification gates are applied before partitioning and
        # before the cycle queue is refreshed, so disabled classes cannot
        # consume batch slots or be re-injected by class coverage logic.
        _enabled_classes = _enabled_asset_classes()
        _market_open_universe = list(open_assets)
        _operator_blacklist = _env_asset_blacklist()
        _pre_blacklist_count = len(open_assets)
        open_assets = [
            asset
            for asset in _filter_assets_by_enabled_classes(open_assets)
            if _normalize_asset_symbol(asset) not in _operator_blacklist
        ]
        _blacklisted_count = max(0, _pre_blacklist_count - len(open_assets))
        if _blacklisted_count and _env_bool("ENGINE_CYCLE_LOG", True):
            logger.info(
                "[engine] asset blacklist removed=%s active_blacklist=%s",
                _blacklisted_count,
                sorted(list(_operator_blacklist))[:30],
            )
        logger.info(
            "[engine] enabled asset classes=%s crypto_only=%s",
            sorted(_enabled_classes),
            _env_bool("CRYPTO_ONLY_MODE", False),
        )

        # Partition
        crypto_assets = [a for a in open_assets if is_crypto(a)]
        fx_assets = [a for a in open_assets if is_fx(a)]
        index_assets = [a for a in open_assets if is_index(a)]
        stock_assets = [a for a in open_assets if is_stock(a)]
        commodity_assets = [a for a in open_assets if is_commodity(a)]
        fx_enabled = _env_bool("FX_ENABLED", True)
        stocks_enabled = _env_bool("STOCKS_ENABLED", True)
        from core.env import env_bool_alias

        indices_enabled = env_bool_alias("INDICES_ENABLED", "INDEX_ENABLED", default=True)
        if not fx_enabled:
            fx_assets = []
        if not stocks_enabled:
            stock_assets = []
        if not indices_enabled:
            index_assets = []
        if _env_bool("ENGINE_CYCLE_LOG", True):
            logger.info(
                "[engine] open universe by class: crypto=%s fx=%s stock=%s index=%s commodity=%s stocks_enabled=%s indices_enabled=%s",
                len(crypto_assets),
                len(fx_assets),
                len(stock_assets),
                len(index_assets),
                len(commodity_assets),
                bool(stocks_enabled),
                bool(indices_enabled),
            )
            if stocks_enabled and not stock_assets:
                closed_stock_count = sum(1 for asset, _ in closed_notes if is_stock(asset))
                if closed_stock_count:
                    logger.info(
                        "[engine] stock universe empty because %s configured stock(s) are outside market hours",
                        closed_stock_count,
                    )
                else:
                    logger.warning(
                        "[engine] stock universe empty while STOCKS_ENABLED=1; check STOCK_TICKERS and stock OHLC provider keys"
                    )

        # ── Round-robin queue: cover every open asset once per round ──────────
        # Interleave asset classes so each batch has natural diversity
        # (e.g. batch of 10 gets ~3 crypto, 2 FX, 3 stocks, 2 commodities).
        _all_open: list[str] = []
        _cat_iters = [iter(c) for c in [crypto_assets, fx_assets, stock_assets, index_assets, commodity_assets] if c]
        while _cat_iters:
            _next_iters = []
            for _it in _cat_iters:
                try:
                    _a = next(_it)
                    if _a not in _all_open:
                        _all_open.append(_a)
                    _next_iters.append(_it)
                except StopIteration:
                    pass
            _cat_iters = _next_iters

        _universe_cap = max(1, _env_int("ENGINE_UNIVERSE_CAP", 20))
        _eligible_universe = list(_all_open)
        _extended_open = [a for a in _all_open if a in _extended_markets]
        _all_open = [a for a in _all_open if a not in _extended_markets]
        # Bound work per wakeup, never permanently exclude the universe tail.
        # Keep discovery refresh throttling and per-cycle work independent.
        _running_on_railway = bool(
            (os.getenv("RAILWAY_SERVICE_NAME") or "").strip() or (os.getenv("RAILWAY_ENVIRONMENT") or "").strip()
        )
        _default_cycle_batch = 20 if _running_on_railway else 20
        CYCLE_BATCH_SIZE = _env_int("CYCLE_BATCH_SIZE", _default_cycle_batch)
        CYCLE_BATCH_SIZE = max(1, min(CYCLE_BATCH_SIZE, _universe_cap))

        # Guarantee class coverage: at least one asset per OPEN class each cycle.
        # If a class market is closed (no open assets in that class), it is skipped.
        def _asset_class(_a: str) -> str:
            if is_crypto(_a):
                return "crypto"
            if is_fx(_a):
                return "fx"
            if is_index(_a):
                return "index"
            if is_commodity(_a):
                return "commodity"
            return "stock"

        _open_by_class = {
            "crypto": list(crypto_assets),
            "fx": list(fx_assets),
            "stock": list(stock_assets),
            "index": list(index_assets),
            "commodity": list(commodity_assets),
        }
        _open_by_class = {k: [a for a in v if a not in _extended_markets] for k, v in _open_by_class.items()}
        _required_classes = [k for k, v in _open_by_class.items() if v]

        if _required_classes and CYCLE_BATCH_SIZE < len(_required_classes):
            logger.warning(
                "[engine] CYCLE_BATCH_SIZE=%d smaller than open classes=%d; cannot guarantee full class coverage",
                CYCLE_BATCH_SIZE,
                len(_required_classes),
            )

        from engine.cycle_selection import schedule_cycle

        _focus_open: list[str] = []
        try:
            from core.broker_universe import is_broker_asset as _is_broker_asset

            _focus_open = [a for a in _all_open if _is_broker_asset(a)]
        except Exception:
            _focus_open = []
        _broker_share = min(0.9, max(0.0, _env_float("BROKER_UNIVERSE_SHARE", 0.6)))
        if _focus_open and _broker_share > 0 and CYCLE_BATCH_SIZE >= 2:
            _focus_cap = max(1, min(len(_focus_open), int(round(CYCLE_BATCH_SIZE * _broker_share))))
            _broker_queue.refresh_universe(_focus_open, force=(cycle_no == 1))
            _focus_batch = _broker_queue.pop_batch(_focus_cap)
            _focus_set = set(_focus_open)
            _rest_universe = [a for a in _all_open if a not in _focus_set]
            if _rest_universe:
                _rest_pools = {k: [a for a in v if a not in _focus_set] for k, v in _open_by_class.items()}
                _rest_assets, _selected_counts = schedule_cycle(
                    _cycle_queue, _rest_universe, pools=_rest_pools, cursors=_class_cursor,
                    classify=_asset_class, capacity=max(1, CYCLE_BATCH_SIZE - len(_focus_batch)),
                    force_refresh=(cycle_no == 1),
                )
            else:
                _rest_assets, _selected_counts = [], {}
            assets = list(_focus_batch) + list(_rest_assets)
            for _a in _focus_batch:
                _key = _asset_class(_a)
                _selected_counts[_key] = _selected_counts.get(_key, 0) + 1
            _broker_queue.mark_done(list(_focus_batch))
        else:
            assets, _selected_counts = schedule_cycle(
                _cycle_queue, _all_open, pools=_open_by_class, cursors=_class_cursor,
                classify=_asset_class, capacity=CYCLE_BATCH_SIZE, force_refresh=(cycle_no == 1),
            )

        _extended_slots = max(0, min(5, _env_int("ENGINE_EXTENDED_SLOTS", 1)))
        if _extended_open and _extended_slots:
            _extended_queue.refresh_universe(_extended_open, force=True)
            _extended_batch = _extended_queue.pop_batch(_extended_slots)
            _extended_queue.mark_done(_extended_batch)
            assets = list(assets) + _extended_batch
            for _a in _extended_batch:
                _key = _asset_class(_a)
                _selected_counts[_key] = _selected_counts.get(_key, 0) + 1
            if _extended_batch and _env_bool("ENGINE_CYCLE_LOG", True):
                logger.info("[engine] extended markets batch=%s %s", ",".join(_extended_batch),
                            _extended_queue.round_progress)

        cycle_assets = len(assets)

        if not assets:
            logger.info(f"[engine] cycle={cycle_no} skipped=empty_queue")
            _publish_engine_cycle_skip(cycle_no, "empty_queue", max(5, cycle_sleep_seconds))
            time.sleep(max(5, cycle_sleep_seconds))
            continue

        if _env_bool("ENGINE_CYCLE_LOG", True):
            logger.info(
                f"[engine] {_cycle_queue.round_progress} "
                f"batch={cycle_assets} wakeup={cycle_no} classes={_selected_counts}"
            )

        cycle_started_at = datetime.now(timezone.utc)
        _cycle_universe_observation = None
        try:
            from engine.universe_observation import capture_universe_observation, considered_sources

            _observed_sources, _observed_candidates = considered_sources(
                _dedupe_preserve_order(_managed_assets), _dedupe_preserve_order(_saved_assets),
                _dedupe_preserve_order(_discovered_assets), [*_universe_candidates, *_profile_filtered_universe],
            )
            _cycle_universe_observation = capture_universe_observation(
                sources=_observed_sources,
                stages={"candidates": _observed_candidates,
                        "profile_filtered": _profile_filtered_universe,
                        "market_open": _market_open_universe,
                        "eligible": _eligible_universe, "scheduled": list(_eligible_universe),
                        "selected": list(assets)},
                discovery_source=_universe_source,
                profile_filter_applied=_profile_universe_filter_applied,
                universe_cap=max(_universe_cap, CYCLE_BATCH_SIZE + _extended_slots),
                batch_size=CYCLE_BATCH_SIZE + _extended_slots,
                selection_policy="engine-class-round-robin-v2",
                observed_at=cycle_started_at,
            )
        except (ValueError, TypeError, OverflowError) as _observation_err:
            logger.warning("[engine] universe observation unavailable: %s", str(_observation_err)[:120])
        cycle_started_monotonic = time.monotonic()
        _cycle_state = {
            "status": "started",
            "cycle": int(cycle_no),
            "git_sha": str(os.getenv("RAILWAY_GIT_COMMIT_SHA") or os.getenv("GIT_COMMIT_SHA") or "unknown"),
            "deployment_id": str(os.getenv("RAILWAY_DEPLOYMENT_ID") or "local"),
            "round": getattr(_cycle_queue, "round_progress", ""),
            "started_at": cycle_started_at.isoformat(),
            "assets_attempted": int(cycle_assets),
            "class_counts": dict(_selected_counts or {}),
            "profile_demand": (
                _profile_demand_snapshot.as_dict()
                if _profile_demand_snapshot is not None
                else {"active_profiles": 0, "source": "unavailable"}
            ),
        }
        _publish_engine_cycle_state(_cycle_state)

        # Build timeframes map
        asset_to_tfs: Dict[str, List[str]] = {}
        for asset in assets:
            if is_crypto(asset):
                tfs = crypto_timeframes
            elif is_fx(asset):
                tfs = fx_timeframes
            elif is_index(asset):
                tfs = index_timeframes or stock_timeframes
            elif is_stock(asset):
                tfs = stock_timeframes
            elif is_commodity(asset):
                tfs = commodity_timeframes
            else:
                tfs = stock_timeframes
            if asset in _extended_markets:
                # Wider spreads: a 5- or 15-minute stop would be mostly cost.
                tfs = [tf for tf in tfs if tf in {"1h", "4h", "1d"}] or tfs
            if (
                _env_bool("PROFILE_DRIVEN_TIMEFRAMES_ENABLED", True)
                and _profile_demand_snapshot is not None
                and int(getattr(_profile_demand_snapshot, "active_profiles", 0) or 0) > 0
            ):
                try:
                    tfs = _profile_demand_snapshot.timeframes_for(
                        tfs,
                        asset_class=_asset_class(asset),
                        allowed=_allowed_tfs,
                    )
                except Exception as _profile_tf_err:
                    logger.debug(
                        "[engine_profile_demand] timeframe routing failed asset=%s err=%s",
                        asset,
                        _profile_tf_err,
                    )
            asset_to_tfs[asset] = list(tfs)

        # Dynamic cycle sleep based on smallest timeframe
        _TF_SLEEP_MAP = {"1h": 30, "4h": 30, "1d": 30}
        env_sleep = _env_int("ENGINE_CYCLE_SLEEP_SECONDS", 0)
        if env_sleep > 0:
            cycle_sleep_seconds = env_sleep
        else:
            cycle_sleep_seconds = 30

        # Graceful degradation slice
        degraded_assets = set()
        asset_to_tfs_degraded = {a: (tfs[:1] if a in degraded_assets else tfs) for a, tfs in asset_to_tfs.items()}

        # Fetch market data (async)
        market_fetch_started = time.monotonic()
        market_fetch_error = None
        try:
            from utils.async_runner import run_sync

            fetch_timeout_s = max(30.0, float(_env_float("ENGINE_MARKET_FETCH_TIMEOUT_SECONDS", 180.0) or 180.0))
            all_market_data = run_sync(
                _fetch_market_data_for_assets(asset_to_tfs_degraded),
                timeout=fetch_timeout_s,
            )
        except Exception as _market_fetch_exc:
            market_fetch_error = type(_market_fetch_exc).__name__
            logger.exception("Market data fetch failed or timed out")
            all_market_data = {}
        market_fetch_ms = int((time.monotonic() - market_fetch_started) * 1000)
        from data.market_data import (
            count_usable_market_data_assets,
            market_data_diagnostics,
            market_data_usability,
            usable_timeframe_payloads,
        )

        usable_market_data_assets = count_usable_market_data_assets(
            all_market_data,
            asset_to_tfs,
        )
        try:
            _cycle_state.update(
                {
                    "status": "market_data_fetched",
                    "market_fetch_ms": int(market_fetch_ms),
                    "market_fetch_error": market_fetch_error,
                    "market_data_assets": int(usable_market_data_assets),
                    "missing_market_data_assets": int(max(0, cycle_assets - usable_market_data_assets)),
                }
            )
            _publish_engine_cycle_state(_cycle_state)
        except Exception:
            pass

        try:
            macro_snapshot = run_sync(_fetch_macro_snapshot(), timeout=30.0)
        except Exception:
            macro_snapshot = {}

        scored_signals_all: List[Dict] = []
        strict_candidates: List[Dict] = []
        dispatched = 0
        max_candidate_score = None
        # Cycle-level sets prevent duplicate and opposite-direction same-asset
        # signals in the same batch, even when they come from different TFs.
        _cycle_cooldown: set = set()
        _cycle_asset_cooldown: set[str] = set()
        pipeline_stats = {
            "strategy_signals": 0,
            "normalized": 0,
            "consensus": 0,
            "selected": 0,
            "unique": 0,
            "strict_candidates": 0,
            "risk_passed": 0,
            "ml_passed": 0,
            "ml_raw_probability_max": None,
            "ml_calibrated_probability_max": None,
            "ml_threshold_raw": None,
            "ml_forward_observations_disabled": 0,
            "ml_forward_observations_submitted": 0,
            "ml_forward_observations_failed": 0,
            "ml_alignment_samples": 0,
            "ml_alignment_abs_gap_max": 0.0,
            "ml_alignment_approved": 0,
            "ml_alignment_approved_preview_below_85": 0,
            "final_signals": 0,
            "stored": 0,
            "no_candles": 0,
            "stale_data": 0,
            "no_strategy_signals": 0,
            "validation_failed": 0,
            "risk_failed": 0,
            "advanced_filter_failed": 0,
            "invalid_tp": 0,
            "quality_rejected": 0,
            "score_rejected": 0,
            "risk_failed_reasons": {},
            "advanced_filter_reasons": {},
            "invalid_tp_reasons": {},
            "quality_rejected_reasons": {},
            "score_rejected_reasons": {},
            "market_data_failure_reasons": {},
            "no_consensus": 0,
            "strategy_exception": 0,
            "consensus_exception": 0,
            "scoring_exception": 0,
            "skipped_open_limit_asset": 0,
            "skipped_open_limit_class": 0,
            "skipped_cycle_cooldown": 0,
            "skipped_cycle_asset_cooldown": 0,
            "skipped_db_cooldown": 0,
            "skipped_db_asset_cooldown": 0,
            "skipped_confluence_block": 0,
            "skipped_segment_quarantine": 0,
            "skipped_portfolio_exposure": 0,
            "store_failed": 0,
        }
        for _cls_name in ("crypto", "fx", "stock", "index", "commodity"):
            pipeline_stats[f"selected_{_cls_name}_assets"] = int(_selected_counts.get(_cls_name, 0) or 0)
            pipeline_stats[f"no_candles_{_cls_name}"] = 0
            pipeline_stats[f"quality_rejected_{_cls_name}"] = 0
        pipeline_stats["assets_attempted"] = int(cycle_assets)
        pipeline_stats["market_fetch_ms"] = int(market_fetch_ms)
        pipeline_stats["market_data_assets"] = int(usable_market_data_assets)
        if market_fetch_error:
            pipeline_stats["market_fetch_error"] = market_fetch_error
        _increment_engine_scanned(cycle_assets)

        open_limit_per_asset = max(1, _env_int("OPEN_SIGNALS_MAX_PER_ASSET", 20))
        open_limit_per_class = max(1, _env_int("OPEN_SIGNALS_MAX_PER_CLASS", 20))
        open_counts_by_asset: dict[str, int] = {}
        open_counts_by_class: dict[str, int] = {}
        try:
            from db.session import get_session as _get_s_open
            from db.models import Signal as _OpenSig
            from sqlalchemy import select as _sel_open, func as _func_open

            async def _load_open_signal_counts() -> list[tuple[str, int]]:
                from db.models import (
                    Outcome as _OpenOutcome,
                    SignalDelivery as _OpenDelivery,
                    SignalLifecycle as _OpenLifecycle,
                )
                from db.priority import DBPriority as _OpenPriority
                from sqlalchemy import exists as _exists_open, or_ as _or_open

                now_open = now_utc_naive()
                open_unresolved_hours = max(
                    1.0,
                    _env_float("DELIVERY_UNRESOLVED_BLOCK_HOURS", 168.0),
                )
                open_proof_cutoff = now_open - _timedelta(hours=open_unresolved_hours)
                delivered_open = _exists_open().where(
                    _OpenDelivery.signal_id == _OpenSig.signal_id,
                    _OpenDelivery.sent_ok.is_(True),
                    _OpenDelivery.delivery_state.in_(
                        (
                            "sent",
                            "delivered",
                            "confirmed",
                            "reconciled",
                            "SENT",
                            "DELIVERED",
                            "CONFIRMED",
                            "RECONCILED",
                        )
                    ),
                    _OpenDelivery.telegram_chat_id.is_not(None),
                    _OpenDelivery.telegram_message_id.is_not(None),
                    _func_open.coalesce(
                        _OpenDelivery.delivery_confirmed_at,
                        _OpenDelivery.delivered_at_utc,
                        _OpenDelivery.delivered_at,
                    )
                    >= open_proof_cutoff,
                )
                terminal_lifecycle_states = (
                    "TP3_HIT",
                    "SL_HIT",
                    "BREAKEVEN_STOP",
                    "MISSED_ENTRY",
                    "EXPIRED",
                    "CLOSED_TIME_STOP",
                )
                terminal_lifecycle_open_count = _exists_open().where(
                    _OpenLifecycle.signal_id == _OpenSig.signal_id,
                    _or_open(
                        _OpenLifecycle.closed_at.is_not(None),
                        _OpenLifecycle.terminal_event_type.is_not(None),
                        _func_open.upper(_func_open.coalesce(_OpenLifecycle.state, "")).in_(terminal_lifecycle_states),
                    ),
                )
                terminal_outcome_statuses = (
                    "tp",
                    "tp3",
                    "sl",
                    "partial_win",
                    "partial_win_be",
                    "time_stop",
                    "missed_entry",
                    "expired",
                    "invalid",
                    "invalidated",
                    "cancel",
                    "cancelled",
                    "canceled",
                )
                terminal_outcome_open_count = _exists_open().where(
                    _OpenOutcome.signal_id == _OpenSig.signal_id,
                    _or_open(
                        _OpenOutcome.closed_at.is_not(None),
                        _func_open.lower(
                            _func_open.coalesce(
                                _OpenOutcome.canonical_outcome,
                                _OpenOutcome.status,
                                "",
                            )
                        ).in_(terminal_outcome_statuses),
                    ),
                )
                async with _get_s_open(
                    priority=_OpenPriority.CRITICAL,
                    label="engine_open_signal_counts",
                ) as _os:
                    rows = (
                        await _os.execute(
                            _sel_open(_OpenSig.asset, _func_open.count(_OpenSig.signal_id))
                            .where(
                                _OpenSig.expired.is_(False),
                                _OpenSig.archived.is_(False),
                                _or_open(_OpenSig.expires_at.is_(None), _OpenSig.expires_at >= now_open),
                                delivered_open,
                                ~terminal_lifecycle_open_count,
                                ~terminal_outcome_open_count,
                            )
                            .group_by(_OpenSig.asset)
                        )
                    ).fetchall()
                    return [(str(r[0] or "").upper().strip(), int(r[1] or 0)) for r in rows]

            _open_rows = run_sync(_load_open_signal_counts(), timeout=20.0)
            for _asset_name, _count in _open_rows:
                if not _asset_name:
                    continue
                open_counts_by_asset[_asset_name] = int(_count)
                _cls = _asset_class_key(_asset_name)
                open_counts_by_class[_cls] = int(open_counts_by_class.get(_cls, 0) + int(_count))
        except Exception as _open_count_err:
            logger.debug(f"[engine] open signal count preload failed: {_open_count_err}")

        try:
            if state.has_redis_sync():
                active_trades = state.get_active_trades_sync() or {}
                if active_trades:
                    open_counts_by_asset, open_counts_by_class = _counts_from_active_trades(active_trades)
                    logger.info(
                        "[engine] open counts reconciled from Redis active trades: assets=%s classes=%s",
                        len(open_counts_by_asset),
                        len(open_counts_by_class),
                    )
                elif open_counts_by_asset or open_counts_by_class:
                    # Redis is a cache, not the source of truth. Retain proof-backed
                    # database rows after Redis restarts and let lifecycle expiry close them.
                    logger.warning(
                        "[engine] redis active trades empty; retaining %s proof-backed DB open signals",
                        sum(open_counts_by_asset.values()),
                    )
        except Exception as _redis_reconcile_err:
            logger.debug(f"[engine] redis/db open-signal reconciliation failed: {_redis_reconcile_err}")

        # Per-asset pipeline
        for _asset_index, asset in enumerate(assets, start=1):
            # HARD_BLACKLIST check: skip zombie stablecoins
            _norm_asset = _normalize_asset_symbol(asset)
            if _is_asset_blacklisted(_norm_asset):
                logger.warning(f"[engine] ASSET_BLACKLIST: skipping {asset}")
                _record_gate_failure(asset, "asset_blacklist", "operator_or_hard_blacklist")
                continue

            logger.info(f"[engine] pipeline: starting asset={asset}")
            stall_watchdog.mark(f"pipeline:{asset}")
            try:
                market_data = all_market_data.get(asset, {})
                if isinstance(market_data, dict):
                    market_data["_macro"] = dict(macro_snapshot or {})

                # Required timeframes define strategy readiness. For crypto,
                # optional 1m/4h/1d failures must not veto valid 5m/15m/1h.
                usable_timeframes = usable_timeframe_payloads(market_data) if isinstance(market_data, dict) else {}
                _asset_usability = market_data_usability(
                    asset,
                    asset_to_tfs.get(asset, []),
                    market_data if isinstance(market_data, dict) else {},
                )
                has_candles = bool(_asset_usability.get("usable"))
                if has_candles:
                    _note_candles_ok(asset)
                else:
                    _note_no_candles(asset)
                    logger.warning(f"[engine] No market data for asset={asset}")
                    pipeline_stats["no_candles"] += 1
                    pipeline_stats[f"no_candles_{_asset_class_key(asset)}"] = (
                        int(pipeline_stats.get(f"no_candles_{_asset_class_key(asset)}", 0) or 0) + 1
                    )
                    _provider_errors: list[str] = []
                    for _tf in asset_to_tfs.get(asset, []):
                        try:
                            _provider_errors.extend(_get_provider_errors(asset, _tf)[:3])
                        except Exception:
                            continue
                    _data_reason = _provider_errors[0] if _provider_errors else "no_usable_candles"
                    _aggregation = market_data_diagnostics(
                        asset,
                        asset_to_tfs.get(asset, []),
                        market_data if isinstance(market_data, dict) else {},
                    )
                    logger.warning(
                        "[engine][market_data_audit] asset=%s usable=%s rejected=%s final_reason=%s",
                        asset,
                        _aggregation.get("usable_timeframes"),
                        _aggregation.get("rejected_timeframes"),
                        _aggregation.get("final_reason"),
                    )
                    _bump_cycle_reason(pipeline_stats, "market_data_failure_reasons", _data_reason)
                    if _provider_errors:
                        _provider_error_map = pipeline_stats.setdefault("market_data_provider_errors", {})
                        if isinstance(_provider_error_map, dict):
                            _provider_error_map[_norm_asset] = _provider_errors[:8]
                        logger.warning(
                            "[engine][market_data_audit] asset=%s errors=%s",
                            asset,
                            _provider_errors[:8],
                        )
                    _increment_engine_veto("other")
                    _record_gate_failure(asset, "market_data", "no_candles")
                    # 15 Dec 2026: log only the required timeframes. Optional ones (4h/1d)
                    # are never fetched once a required one fails, so they read as 0 candles
                    # and made readyz show no 4h/1d data for every crypto and FX market.
                    _required_logged = [
                        tf
                        for tf in asset_to_tfs.get(asset, [])
                        if tf in (_asset_usability.get("required_timeframes") or {})
                    ] or asset_to_tfs.get(asset, [])
                    _log_market_observations(
                        asset,
                        _required_logged,
                        reason="no_usable_candles",
                        market_data=market_data,
                    )
                    _maybe_log_heatmap(asset, cycle_no, 0)
                    continue

                # Check data age for each timeframe
                # Data is considered stale if older than 2x the timeframe interval
                # (e.g., 1h candles stale after 2 hours, allows for provider delays)
                from core.tier_constants import CANDLE_STALENESS_MULTIPLIER

                _TF_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400, "1w": 604800}
                stale_data = False
                _required_crypto_tfs = {"5m", "15m", "1h"} if is_crypto(asset) else set()
                for tf, tf_data in market_data.items():
                    if isinstance(tf_data, dict):
                        data_age = tf_data.get("data_age_seconds")
                        tf_interval = _TF_SECONDS.get(tf, 3600)
                        max_age = tf_interval * CANDLE_STALENESS_MULTIPLIER
                        source_name = _provider_source_name(tf_data)
                        provider_warn_age = max(60, tf_interval)
                        if (
                            data_age is not None
                            and data_age > provider_warn_age
                            and source_name
                            in {"yfinance", "tradingview", "tradingview_connector", "tradingview_legacy"}
                        ):
                            logger.warning(
                                "[engine] latency_warning asset=%s tf=%s source=%s age=%ss threshold=%ss action=warn_only",
                                asset,
                                tf,
                                source_name,
                                data_age,
                                provider_warn_age,
                            )
                            tf_data["latency_warning"] = True
                        elif data_age is not None and data_age > max_age:
                            if _required_crypto_tfs and tf not in _required_crypto_tfs:
                                logger.warning(
                                    "[engine] optional stale data ignored asset=%s tf=%s age=%ss max=%ss",
                                    asset,
                                    tf,
                                    data_age,
                                    max_age,
                                )
                                continue
                            logger.warning(
                                f"[engine] Stale data for {asset} {tf}: age={data_age}s > max={max_age}s, skipping"
                            )
                            pipeline_stats["stale_data"] += 1
                            _increment_engine_veto("other")
                            _record_gate_failure(asset, "stale_data", f"{tf}:{data_age:.0f}s>{max_age:.0f}s")
                            _log_market_observations(
                                asset,
                                [tf],
                                reason="stale_market_data",
                                market_data=market_data,
                            )
                            _maybe_log_heatmap(asset, cycle_no, 0)
                            stale_data = True
                            break
                if stale_data:
                    continue

                # Economic calendar no-trade-zone gate (60-min buffer around high-impact events).
                # Since 15 Nov 2026 (owner: "a lot of setups were missed when there were news")
                # the setups inside the window are still built, then refused at candidate gating
                # with reason news_window and tracked to outcome, so the bot learns which classes
                # and timeframes trade well around releases. Nothing in the window is delivered
                # unless core.gate_evidence exempts that (news_window, class, timeframe) cell.
                market_data.pop("_news_window", None)
                if _env_bool("NEWS_WINDOW_TRACK_SETUPS", True):
                    try:
                        from services.economic_calendar import news_window_event_sync

                        _nw = news_window_event_sync(asset, buffer_minutes=60)
                        if _nw:
                            market_data["_news_window"] = _nw
                            _record_gate_failure(asset, "macro", "news_window_tracked")
                    except Exception:
                        logger.debug("[engine] news window lookup failed", exc_info=True)
                try:
                    if not _env_bool("NEWS_WINDOW_TRACK_SETUPS", True) and _is_no_trade_zone_sync(asset, buffer_minutes=60):
                        logger.info(
                            f"[engine] no_trade_zone gate: skipping asset={asset} (high-impact event within 60 min)"
                        )
                        _increment_engine_veto("regime")
                        _record_gate_failure(asset, "macro", "no_trade_zone_60m")
                        _log_market_observations(
                            asset,
                            list(usable_timeframes.keys()),
                            reason="macro_no_trade_zone",
                            market_data=market_data,
                        )
                        _maybe_log_heatmap(asset, cycle_no, 0)
                        continue
                except Exception:
                    pass

                # Detect regime from an actual candle sequence, not the multi-timeframe
                # container. Passing the dict itself made len(market_data) < 30
                # and forced every asset into UNKNOWN.
                _regime_candles = []
                _regime_timeframe = ""
                try:
                    for _candidate_tf in ("1h", "4h", "15m", "1d", "5m", "1m"):
                        _candidate_block = market_data.get(_candidate_tf, {}) if isinstance(market_data, dict) else {}
                        _candidate_candles = (
                            _candidate_block.get("candles", []) if isinstance(_candidate_block, dict) else []
                        )
                        if isinstance(_candidate_candles, list) and len(_candidate_candles) >= 30:
                            _regime_candles = _candidate_candles
                            _regime_timeframe = _candidate_tf
                            break
                    regime = detect_market_regime(
                        _regime_candles,
                        asset=str(asset),
                        timeframe=_regime_timeframe,
                    )
                except Exception as _regime_error:
                    logger.debug("[engine] regime detection failed asset=%s error=%s", asset, _regime_error)
                    regime = "UNKNOWN"

                # Scan attempts are counted once per batch before early gates,
                # including no-candle/provider-timeout assets.
                if str(regime or "").strip().upper() in {"", "NEUTRAL", "UNKNOWN"}:
                    _increment_engine_veto("regime")

                # News sentiment (non-critical)
                try:
                    news_sent = get_news_sentiment(asset)
                    market_data["news_sentiment"] = news_sent
                except Exception:
                    market_data["news_sentiment"] = None

                # Run strategies -> returns list of signals (each is a dict)
                market_data.pop("_universe_observation", None)
                if _cycle_universe_observation is not None:
                    market_data["_universe_observation"] = _cycle_universe_observation.envelope()
                try:
                    strategy_signals = run_all_strategies(asset, market_data, regime) or []
                    if not strategy_signals:
                        # Debug: log why no signals (indicator values that failed)
                        ind = (
                            (market_data.get(list(market_data.keys())[0]) or {}).get("indicators", {})
                            if market_data
                            else {}
                        )
                        logger.debug(
                            f"[engine] No strategy signals for {asset}. "
                            f"regime={regime}, ema_fast={ind.get('ema_fast')}, ema_slow={ind.get('ema_slow')}, "
                            f"rsi={ind.get('rsi')}, adx={ind.get('adx')}, "
                            f"supertrend={ind.get('supertrend_signal')}, "
                            f"close={ind.get('close_price')}, sma_20={ind.get('sma_20')}"
                        )
                except Exception:
                    logger.exception(f"Strategies failed for {asset}")
                    pipeline_stats["strategy_exception"] += 1
                    _increment_engine_veto("other")
                    strategy_signals = []

                pipeline_stats["strategy_signals"] += len(strategy_signals)
                if not strategy_signals:
                    pipeline_stats["no_strategy_signals"] += 1
                    _increment_engine_veto("other")
                    # DEBUG: Log what's happening - regime, available TFs, indicators keys
                    _tf_list = list(market_data.keys()) if market_data else []
                    _ind_keys = (
                        list(market_data.get(list(market_data.keys())[0], {}).get("indicators", {}).keys())
                        if market_data
                        else []
                    )
                    logger.info(
                        f"[engine] No strategy signals for {asset} regime={regime} tfs={_tf_list} ind_sample={_ind_keys[:5]}"
                    )
                    _record_gate_failure(asset, "strategy_generation", "no_strategy_signals")
                    _log_market_observations(
                        asset,
                        list(usable_timeframes.keys()),
                        reason="no_strategy_setup",
                        regime=str(regime or "unknown"),
                        market_data=market_data,
                    )
                    _maybe_log_heatmap(asset, cycle_no, 0)
                    continue

                # DEBUG: Log strategy signal details
                logger.info(f"[engine] strategy_signals generated for {asset}: count={len(strategy_signals)}")
                for _si, _sig in enumerate(strategy_signals[:3]):  # Log first 3
                    logger.info(
                        f"[engine]   sig[{_si}]: {_sig.get('strategy_name')} dir={_sig.get('direction')} conf={_sig.get('confidence')}"
                    )

                # Normalize & dedupe (using SignalController if available)
                try:
                    from engine.signal_controller import SignalController

                    controller = SignalController()
                    normalized = controller.normalize_signals(strategy_signals)
                except Exception:
                    normalized = strategy_signals
                pipeline_stats["normalized"] += len(normalized)

                # Consensus filter - NO FALLBACK IN PROD
                try:
                    consensus_signals = apply_consensus_filter(normalized)
                    _block_on_empty_consensus = _env_bool(
                        "CONSENSUS_BLOCK_ON_EMPTY",
                        _env_bool("PROD_MODE", False),
                    )
                    if not consensus_signals:
                        pipeline_stats["no_consensus"] += 1
                        _record_gate_failure(asset, "consensus", "empty")
                        if _block_on_empty_consensus:
                            logger.warning(f"Consensus empty for {asset} - blocking (PROD policy)")
                            _increment_engine_veto("other")
                            _maybe_log_heatmap(asset, cycle_no, 0)
                            continue  # Skip asset entirely
                except Exception as e:
                    logger.error(f"Consensus failed for {asset}: {e}")
                    pipeline_stats["consensus_exception"] += 1
                    _increment_engine_veto("other")
                    consensus_signals = []
                pipeline_stats["consensus"] += len(consensus_signals)

                # Pick best direction per pair/timeframe
                try:
                    if "controller" in locals():
                        selected_signals = controller.pick_best_direction_per_pair(consensus_signals)
                    else:
                        selected_signals = consensus_signals
                except Exception:
                    selected_signals = consensus_signals
                pipeline_stats["selected"] += len(selected_signals)

                # Compute fingerprints & unique
                try:
                    from db.pg_features import compute_signal_fingerprint

                    unique_signals = []
                    seen = set()
                    for sig in selected_signals:
                        try:
                            tf = sig.get("timeframe") or (list(market_data.keys())[0] if market_data else None)
                            tf_data = market_data.get(tf, {}) if tf else {}
                            candles = tf_data.get("candles", []) if isinstance(tf_data, dict) else []
                            if not sig.get("candle_timestamp"):
                                candle_timestamp = _latest_candle_timestamp(candles)
                                if candle_timestamp is not None:
                                    sig["candle_timestamp"] = candle_timestamp
                            fp = compute_signal_fingerprint(sig)
                        except Exception:
                            fp = None
                        sig["fingerprint"] = fp
                        if fp and fp in seen:
                            _log_decision("skipped", sig, reason="duplicate_fingerprint", meta={"fingerprint": fp})
                            continue
                        if fp:
                            seen.add(fp)
                        unique_signals.append(sig)
                    selected_signals = unique_signals
                except Exception as e:
                    logger.debug(f"[engine] Failed to deduplicate signals: {e}")
                    pass
                pipeline_stats["unique"] += len(selected_signals)

                # Validate/strict gates
                strict_candidates = []
                for sig in selected_signals:
                    try:
                        # Enrich signal with indicator context for confluence scoring
                        tf = sig.get("timeframe") or (list(market_data.keys())[0] if market_data else None)
                        tf_data = market_data.get(tf, {}) if tf else {}
                        ind = tf_data.get("indicators", {}) if isinstance(tf_data, dict) else {}

                        if isinstance(ind, dict):
                            sig.setdefault("trend_ema", ind.get("trend_ema", 0))
                            sig.setdefault("trend_sma", ind.get("trend_sma", 0))
                            sig.setdefault("rsi", ind.get("rsi", 50))
                            sig.setdefault("macd_trend", ind.get("macd_trend", 0))
                            sig.setdefault("volume_ratio", ind.get("volume_ratio", 1.0))
                            sig.setdefault("adx", ind.get("adx", 0))
                            sig.setdefault("atr_percent", ind.get("atr_percent", 0))
                            sig.setdefault("nearest_support", ind.get("nearest_support", 0))
                            sig.setdefault("nearest_resistance", ind.get("nearest_resistance", 0))
                            sig.setdefault("close_price", ind.get("close_price", sig.get("entry", 0)))
                            sig.setdefault("adx_trend", ind.get("adx_trend", "weak"))
                            sig.setdefault("regime", ind.get("regime", regime))
                            if sig.get("volatility") is None:
                                sig["volatility"] = float(
                                    ind.get("atr_percent", 0) or ind.get("bollinger", {}).get("width", 0) or 0
                                )
                        # Preserve asset-class open-market context and full-strategy coverage hints.
                        sig["market_open_confirmed"] = True
                        sig["strategy_coverage_count"] = int(len(strategy_signals or []))
                        sig["news_sentiment"] = market_data.get("news_sentiment")
                        _asset_cls_for_features = _asset_class(asset)
                        sig["asset_class_enc"] = (
                            0.0
                            if _asset_cls_for_features == "crypto"
                            else 1.0
                            if _asset_cls_for_features == "fx"
                            else 2.0
                            if _asset_cls_for_features == "commodity"
                            else 4.0
                            if _asset_cls_for_features == "index"
                            else 3.0
                        )
                        sig["dxy_trend"] = (market_data.get("_macro") or {}).get("dxy_trend", 0.0)
                        sig["vix_trend"] = (market_data.get("_macro") or {}).get("vix_trend", 0.0)
                        sig["us10y_trend"] = (market_data.get("_macro") or {}).get("us10y_trend", 0.0)
                        sig["yield_spread"] = (market_data.get("_macro") or {}).get("yield_spread", 0.0)
                        sig["minutes_since_high_impact_news"] = (market_data.get("_macro") or {}).get(
                            "minutes_since_high_impact_news", 0.0
                        )
                        sig["minutes_until_high_impact_news"] = (market_data.get("_macro") or {}).get(
                            "minutes_until_high_impact_news", 0.0
                        )
                        sig["news_event_impact_score"] = (market_data.get("_macro") or {}).get(
                            "news_event_impact_score", 0.0
                        )

                        # The desk's daily call (engine/desk_call_filter.py): tag every
                        # candidate; refuse one against the call only in enforce mode.
                        try:
                            from engine import desk_call_filter as _desk_filter

                            _desk_filter.annotate(sig)
                            if _desk_filter.blocks(sig):
                                pipeline_stats[_desk_filter.REASON] = (
                                    int(pipeline_stats.get(_desk_filter.REASON, 0) or 0) + 1
                                )
                                _log_decision(
                                    "rejected",
                                    sig,
                                    reason=_desk_filter.REASON,
                                    meta={"layer": _desk_filter.LAYER, "desk_call": sig.get("desk_call")},
                                )
                                continue
                        except Exception as _desk_err:
                            logger.debug("[engine] desk call filter skipped: %s", _desk_err)

                        # preview score (even if it doesn't pass validation/gates)
                        try:
                            preview_score = float(score_signal(sig)) if score_signal else 0
                            sig["_preview_score"] = preview_score
                            if max_candidate_score is None or preview_score > max_candidate_score:
                                max_candidate_score = preview_score
                        except Exception as e:
                            logger.debug(f"[engine] Failed to compute preview score: {e}")
                            pass

                        # basic validation (structure)
                        from engine.signal_validator import validate_signal

                        ok, reason = validate_signal(sig)
                        if not ok:
                            sig["rejection_reason"] = f"validation:{reason}"
                            pipeline_stats["validation_failed"] += 1
                            _increment_engine_veto("other")
                            _record_gate_failure(asset, "trend", reason)
                            _log_decision("skipped", sig, reason=sig["rejection_reason"])
                            continue
                        # risk gate
                        account_state = type("AccountState", (), {"drawdown": 0.0})()
                        try:
                            from engine.risk import correlation_positions

                            sig["active_positions"] = correlation_positions(
                                state.get_active_trades_sync(require_complete=True)
                            )
                        except Exception:
                            sig["active_positions"] = None
                        if not _risk_check_with_history(sig, account_state, asset):
                            sig["rejection_reason"] = "risk/" + str(sig.get("risk_rejection_reason") or "policy")
                            pipeline_stats["risk_failed"] += 1
                            _bump_cycle_reason(pipeline_stats, "risk_failed_reasons", sig["rejection_reason"])
                            _increment_engine_veto("other")
                            _record_gate_failure(asset, "risk", sig["rejection_reason"])
                            _log_risk_refusal(sig)
                            continue
                        # confluence (only enforce if threshold configured or score available)
                        conf = calculate_confluence(sig)
                        if conf is not None:
                            sig["confluence_score"] = float(conf)
                            conf_raw = str(os.getenv("CONFLUENCE_GATE_MIN") or "").strip()
                            conf_min = float(conf_raw) if conf_raw else None
                            if conf_min is not None and conf < conf_min:
                                sig["rejection_reason"] = f"confluence {conf:.1f}%"
                                _increment_engine_veto("microstructure")
                                _record_gate_failure(asset, "trend", sig["rejection_reason"])
                                _log_decision("skipped", sig, reason=sig["rejection_reason"], meta={"confluence": conf})
                                continue
                        _nw = market_data.get("_news_window") if isinstance(market_data, dict) else None
                        if _nw:
                            from core.gate_evidence import asset_class_of as _nw_class, exempt as _nw_exempt

                            from core import news_evidence as _news_ev

                            sig["news_window"] = _nw
                            _nw_tf = str(sig.get("timeframe") or "")
                            _nw_minutes = _nw.get("minutes_from_event")
                            if _news_ev.approved(_nw_class(asset), _nw_tf, _nw_minutes):
                                # Tracked news-window setups in this (class, timeframe, phase) cell
                                # have decisive positive evidence (core/news_evidence.py): trade
                                # through the release; every later gate still applies.
                                sig["news_trade"] = {"phase": _news_ev.phase(_nw_minutes),
                                                     "event": str(_nw.get("title") or "")[:80],
                                                     "surprise": _nw.get("surprise")}
                                _record_gate_failure(asset, "macro", "news_window_evidence_pass")
                            elif not _nw_exempt("news_window", _nw_class(asset), _nw_tf):
                                sig["rejection_reason"] = f"news_window {str(_nw.get('title') or '')[:60]}"
                                _increment_engine_veto("regime")
                                _record_gate_failure(asset, "macro", "no_trade_zone_60m")
                                # Logged once per setup and release as a tracked shadow row
                                # (layer "news") so the outcome is learnt; until 10 Dec 2026 these
                                # were "skipped" rows no tracker ever followed.
                                if _news_ev.mode() != "off" and _news_ev.first_in_window(sig, _nw):
                                    _log_decision("rejected", sig, reason=sig["rejection_reason"],
                                                  meta={"layer": _news_ev.LAYER, "news_window": _nw,
                                                        "news_window_minutes": _nw_minutes,
                                                        "news_phase": _news_ev.phase(_nw_minutes),
                                                        "news_surprise": _nw.get("surprise"),
                                                        "news_currency": _nw.get("currency"),
                                                        "news_context": _news_ev.market_context(
                                                            (tf_data or {}).get("candles") if isinstance(tf_data, dict) else None,
                                                            sig.get("direction"))})
                                continue
                        # News confirmation gate (all supported classes: FX/crypto/commodities/stocks).
                        # Strong opposing sentiment blocks signal; aligned sentiment gets a light confidence bonus.
                        try:
                            from core.tier_constants import STRONG_SENTIMENT_THRESHOLD

                            _news = float(market_data.get("news_sentiment") or 0.0)
                            _dir = str(sig.get("direction") or "").lower().strip()
                            _thr = float(STRONG_SENTIMENT_THRESHOLD or 2)
                            _oppose = (_news >= _thr and _dir == "short") or (_news <= -_thr and _dir == "long")
                            if _oppose:
                                sig["rejection_reason"] = f"news_conflict sentiment={_news:.2f}"
                                _increment_engine_veto("regime")
                                _record_gate_failure(asset, "news", sig["rejection_reason"])
                                _log_decision(
                                    "skipped", sig, reason=sig["rejection_reason"], meta={"news_sentiment": _news}
                                )
                                continue
                            if (_news >= _thr and _dir == "long") or (_news <= -_thr and _dir == "short"):
                                try:
                                    sig["confidence"] = min(1.0, float(sig.get("confidence") or 0.0) + 0.05)
                                except Exception:
                                    pass
                        except Exception:
                            pass
                        strict_candidates.append(sig)
                    except Exception:
                        logger.exception("candidate gating failed")
                        pipeline_stats["scoring_exception"] += 1
                        _increment_engine_veto("other")

                pipeline_stats["strict_candidates"] += len(strict_candidates)
                if not strict_candidates:
                    _record_gate_failure(asset, "strict_candidates", "empty")
                    _maybe_log_heatmap(asset, cycle_no, 0)
                    continue

                # ML advisory (non-blocking)
                try:
                    from ml.inference import MLFilter
                    from ml.features import extract_features

                    ml_filter = MLFilter()
                except Exception:
                    ml_filter = None

                risk_passed = []
                for sig in strict_candidates:
                    approved = True
                    prob = None
                    raw_prob = None
                    threshold = _env_float("ML_PROB_THRESHOLD", 0.55)
                    features = {}
                    challenger: dict[str, Any] = {
                        "available": False,
                        "probability": None,
                        "threshold": None,
                        "passed": False,
                        "version": None,
                        "error": "not_scored",
                    }
                    try:
                        if ml_filter:
                            features = extract_features(sig, market_data)
                            threshold = _current_ml_prob_threshold(ml_filter)
                            pipeline_stats["ml_threshold_raw"] = float(threshold)
                            try:
                                state.set_sync(
                                    "signalrankai:engine:ml_threshold_raw",
                                    str(float(threshold)),
                                    ex=7200,
                                )
                            except Exception:
                                pass
                            approved, prob = ml_filter.ml_filter(
                                features,
                                threshold=threshold,
                            )
                            raw_prob = getattr(
                                ml_filter,
                                "last_raw_probability",
                                None,
                            )

                            # Observe train/serve score semantics without changing
                            # the serving feature vector or any approval decision.
                            # Historical training rows use canonical persisted
                            # score, while live pre-ML candidates may still expose
                            # a strategy-local score plus the engine's structural
                            # composite in _preview_score. Keep both values so the
                            # overlap with downstream Ultra Quality can be measured
                            # before any feature-contract migration is attempted.
                            try:
                                _ml_strategy_score = float(features.get("score_normalized", 0.0)) * 100.0
                                _ml_preview_score = float(
                                    sig.get("_preview_score") if sig.get("_preview_score") is not None else 0.0
                                )
                                _ml_score_gap = _ml_preview_score - _ml_strategy_score
                                sig["ml_feature_strategy_score"] = round(_ml_strategy_score, 4)
                                sig["ml_feature_preview_score"] = round(_ml_preview_score, 4)
                                sig["ml_feature_score_gap"] = round(_ml_score_gap, 4)
                                sig["ml_feature_score_semantics_version"] = "strategy-vs-structural-observe-v1"
                                pipeline_stats["ml_alignment_samples"] = (
                                    int(pipeline_stats.get("ml_alignment_samples") or 0) + 1
                                )
                                pipeline_stats["ml_alignment_abs_gap_max"] = max(
                                    float(pipeline_stats.get("ml_alignment_abs_gap_max") or 0.0),
                                    abs(float(_ml_score_gap)),
                                )
                                if approved:
                                    pipeline_stats["ml_alignment_approved"] = (
                                        int(pipeline_stats.get("ml_alignment_approved") or 0) + 1
                                    )
                                    if _ml_preview_score < 85.0:
                                        pipeline_stats["ml_alignment_approved_preview_below_85"] = (
                                            int(pipeline_stats.get("ml_alignment_approved_preview_below_85") or 0) + 1
                                        )
                            except Exception:
                                pass
                            if raw_prob is not None:
                                try:
                                    current_raw_max = pipeline_stats.get("ml_raw_probability_max")
                                    pipeline_stats["ml_raw_probability_max"] = max(
                                        float(raw_prob),
                                        float(current_raw_max) if current_raw_max is not None else float(raw_prob),
                                    )
                                except Exception:
                                    pass
                            if prob is not None:
                                try:
                                    current_cal_max = pipeline_stats.get("ml_calibrated_probability_max")
                                    pipeline_stats["ml_calibrated_probability_max"] = max(
                                        float(prob),
                                        float(current_cal_max) if current_cal_max is not None else float(prob),
                                    )
                                except Exception:
                                    pass
                        elif _env_bool(
                            "ML_FAIL_CLOSED_ON_UNAVAILABLE",
                            False,
                        ):
                            approved, prob = False, None
                    except Exception as _ml_filter_error:
                        if _env_bool(
                            "ML_FAIL_CLOSED_ON_UNAVAILABLE",
                            False,
                        ):
                            approved, prob = False, None
                            logger.warning(
                                "[engine] ML unavailable; fail-closed candidate veto error=%s",
                                type(_ml_filter_error).__name__,
                            )
                        else:
                            approved, prob = True, None

                    # Evaluate the persisted challenger in shadow. It never
                    # becomes serving champion through this path.
                    if ml_filter and _env_bool(
                        "ML_CHALLENGER_SHADOW_ENABLED",
                        True,
                    ):
                        try:
                            from engine.ml import score_shadow_signal

                            sig["_market_data"] = market_data
                            challenger = score_shadow_signal(
                                sig,
                                champion_probability=(float(raw_prob) if raw_prob is not None else None),
                                # A class specialist's probability is not the main model's record.
                                champion_model_key=(None if getattr(ml_filter, "last_specialist", None)
                                                    else getattr(ml_filter, "model_key", None)),
                                champion_threshold=float(threshold),
                                champion_passed=bool(approved),
                            )
                            challenger_prob = challenger.get("probability")
                            challenger_threshold = challenger.get("threshold")
                            observation_counter = {
                                "disabled_by_configuration": "ml_forward_observations_disabled",
                                "submitted_not_yet_durable": "ml_forward_observations_submitted",
                                "submission_failed": "ml_forward_observations_failed",
                            }.get(str(challenger.get("observation_status") or ""))
                            if observation_counter:
                                pipeline_stats[observation_counter] += 1
                            if challenger_threshold is not None:
                                pipeline_stats["ml_challenger_threshold_raw"] = float(challenger_threshold)
                            if challenger_prob is not None:
                                current_candidate_max = pipeline_stats.get("ml_challenger_raw_probability_max")
                                pipeline_stats["ml_challenger_raw_probability_max"] = max(
                                    float(challenger_prob),
                                    float(current_candidate_max)
                                    if current_candidate_max is not None
                                    else float(challenger_prob),
                                )
                            if challenger.get("passed"):
                                pipeline_stats["ml_challenger_passed"] = (
                                    int(pipeline_stats.get("ml_challenger_passed") or 0) + 1
                                )
                        except Exception as challenger_error:
                            challenger = {
                                "available": False,
                                "probability": None,
                                "threshold": None,
                                "passed": False,
                                "version": None,
                                "error": type(challenger_error).__name__,
                            }

                    if prob is not None and sig.get("signal_id"):
                        try:
                            from engine.ml_logger import (
                                log_ml_prediction as _log_ml_pred,
                            )

                            run_sync(
                                _log_ml_pred(
                                    session=None,
                                    signal_id=str(sig.get("signal_id") or ""),
                                    asset=str(sig.get("asset") or ""),
                                    timeframe=str(sig.get("timeframe") or ""),
                                    direction=str(sig.get("direction") or ""),
                                    ml_probability=float(prob),
                                    features=(features if isinstance(features, dict) else {}),
                                ),
                                timeout=_db_call_timeout(),
                            )
                        except Exception as _ml_log_err:
                            logger.debug(
                                "[engine] ML prediction logging failed: %s",
                                _ml_log_err,
                            )

                    _ml_model_key = (
                        None if getattr(ml_filter, "last_specialist", None) else getattr(ml_filter, "model_key", None)
                    )
                    _ml_mode = _ml_gate_mode()
                    _ml_certified_by = getattr(ml_filter, "last_specialist", None) if ml_filter else None
                    if not _ml_certified_by and ml_filter is not None:
                        # A promoted edge model passed its own realised-R walk-forward gate (15 Nov 2026).
                        from ml.edge_model import is_edge_model as _is_edge_model

                        if _is_edge_model(getattr(ml_filter, "metrics", None)):
                            _ml_certified_by = "edge_model"
                    _ml_advisory_here = bool(ml_filter) and (
                        _ml_mode == "advisory" or (_ml_mode == "auto" and not _ml_certified_by)
                    )
                    if _ml_advisory_here:
                        # Uncertified model: its probability is evidence, not a decision.
                        sig["ml_uncertified"] = True
                        sig["ml_gate_mode"] = "advisory"
                        if approved:
                            sig["ml_recovery_mode"] = True
                            sig["ml_recovery_reason"] = "ml_advisory_mode"
                            sig["ml_recovery_live_execution_allowed"] = False
                            sig["ml_advisory"] = "above_threshold_advisory"
                    elif _ml_certified_by:
                        sig["ml_gate_mode"] = "certified_specialist"
                        sig["ml_certified_by"] = str(_ml_certified_by)
                    if not approved and _ml_advisory_here:
                        # Owner decision (2 Nov 2026): the serving model rated
                        # stablecoins 0.9 and real coins below its 0.84 cut-off, so
                        # it observes instead of blocking. The candidate is still
                        # logged exactly as an ML rejection: that stream is the
                        # shadow evidence the setup filter (segment_evidence) reads.
                        # It stays paper-only for execution, like a recovery signal.
                        _log_decision(
                            "rejected",
                            sig,
                            reason="ml_filter",
                            meta={
                                "ml_probability": prob,
                                "ml_raw_probability": raw_prob,
                                "ml_model_key": _ml_model_key,
                                "ml_threshold_raw": threshold,
                                "ml_features": (features if isinstance(features, dict) else {}),
                                "ml_challenger": challenger,
                                "ml_gate_mode": "advisory",
                            },
                        )
                        sig["ml_recovery_mode"] = True
                        sig["ml_recovery_reason"] = "ml_advisory_mode"
                        sig["ml_recovery_live_execution_allowed"] = False
                        sig["ml_recovery_champion_raw_probability"] = raw_prob
                        sig["ml_recovery_certified_threshold"] = float(threshold)
                        sig["ml_advisory"] = "below_threshold_advisory"
                        pipeline_stats["ml_advisory_passed"] = int(pipeline_stats.get("ml_advisory_passed") or 0) + 1
                        approved = True
                    if not approved:
                        # Owner decision (21 Dec 2026): crypto/stock/index setups the ML model refuses
                        # pass only while their class's de-duplicated refused-setup record shows
                        # a clear edge (engine.ml_evidence_override). Still logged as ml_filter so
                        # the evidence keeps accumulating; every later gate applies; paper only.
                        try:
                            from engine import ml_evidence_override as _mlo

                            _override_ok, _override_why = _mlo.decide(str(sig.get("asset") or ""))
                        except Exception:
                            _override_ok, _override_why = False, "error"
                        if _override_ok:
                            _log_decision(
                                "rejected",
                                sig,
                                reason="ml_filter",
                                meta={
                                    "ml_probability": prob,
                                    "ml_raw_probability": raw_prob,
                                    "ml_model_key": _ml_model_key,
                                    "ml_threshold_raw": threshold,
                                    "ml_features": (features if isinstance(features, dict) else {}),
                                    "ml_challenger": challenger,
                                    "ml_evidence_override": _override_why,
                                },
                            )
                            sig["ml_recovery_mode"] = True
                            sig["ml_recovery_reason"] = _mlo.REASON
                            sig["ml_recovery_live_execution_allowed"] = False
                            sig["ml_recovery_champion_raw_probability"] = raw_prob
                            sig["ml_recovery_certified_threshold"] = float(threshold)
                            sig["ml_evidence_override"] = _override_why
                            sig["ml_advisory"] = "below_threshold_evidence_override"
                            pipeline_stats["ml_evidence_override_passed"] = (
                                int(pipeline_stats.get("ml_evidence_override_passed") or 0) + 1
                            )
                            approved = True
                    if not approved:
                        recovery_ok, recovery_details = _ml_starvation_recovery_decision(
                            sig,
                            raw_probability=(float(raw_prob) if raw_prob is not None else None),
                            certified_threshold=float(threshold),
                            challenger=challenger,
                            pipeline_stats=pipeline_stats,
                            calibrated_probability=(float(prob) if prob is not None else None),
                        )
                        if recovery_ok:
                            sig["ml_recovery_mode"] = True
                            sig["ml_recovery_reason"] = "serving_model_starvation"
                            sig["ml_recovery_live_execution_allowed"] = False
                            sig["ml_recovery_structural_score"] = float(recovery_details.get("score") or 0.0)
                            sig["ml_recovery_champion_raw_probability"] = raw_prob
                            sig["ml_recovery_certified_threshold"] = float(threshold)
                            sig["ml_recovery_challenger_probability"] = challenger.get("probability")
                            sig["ml_recovery_challenger_threshold"] = challenger.get("threshold")
                            sig["ml_recovery_challenger_version"] = challenger.get("version")
                            pipeline_stats["ml_recovery_passed"] = (
                                int(pipeline_stats.get("ml_recovery_passed") or 0) + 1
                            )
                            logger.warning(
                                "[engine_ml_recovery] asset=%s score=%.2f "
                                "confluence=%.2f champion_raw=%s "
                                "certified=%.4f challenger=%s/%s version=%s",
                                sig.get("asset"),
                                float(recovery_details.get("score") or 0.0),
                                float(recovery_details.get("confluence") or 0.0),
                                raw_prob,
                                float(threshold),
                                challenger.get("probability"),
                                challenger.get("threshold"),
                                challenger.get("version"),
                            )
                            approved = True
                        else:
                            recovery_reason = str(
                                recovery_details.get("reason")
                                or (
                                    "starvation_not_detected"
                                    if not bool((recovery_details.get("health") or {}).get("starvation_detected"))
                                    else "recovery_not_eligible"
                                )
                            )
                            _bump_cycle_reason(
                                pipeline_stats,
                                "ml_recovery_rejection_reasons",
                                recovery_reason,
                            )
                            sig["ml_advisory"] = "filtered_by_ml"
                            _increment_engine_veto("ml")
                            _log_decision(
                                "rejected",
                                sig,
                                reason="ml_filter",
                                meta={
                                    "ml_probability": prob,
                                    "ml_raw_probability": raw_prob,
                                    "ml_model_key": _ml_model_key,
                                    "ml_threshold_raw": threshold,
                                    "ml_features": (features if isinstance(features, dict) else {}),
                                    "ml_challenger": challenger,
                                    "ml_recovery": recovery_details,
                                },
                            )
                            continue

                    try:
                        ml_hard_min = float(
                            os.getenv(
                                "ML_HARD_FILTER_MIN",
                                "0.40",
                            )
                            or 0.40
                        )
                    except Exception:
                        ml_hard_min = 0.40
                    if prob is not None and float(prob) < ml_hard_min and not bool(sig.get("ml_recovery_mode")):
                        sig["ml_advisory"] = "filtered_by_ml_hard_threshold"
                        _increment_engine_veto("ml")
                        _log_decision(
                            "rejected",
                            sig,
                            reason="ml_hard_filter",
                            meta={
                                "ml_probability": prob,
                                "threshold": ml_hard_min,
                                "ml_challenger": challenger,
                            },
                        )
                        continue
                    sig["ml_probability"] = prob
                    sig["ml_probability_raw"] = raw_prob
                    sig["ml_challenger_probability"] = challenger.get("probability")
                    sig["ml_challenger_threshold"] = challenger.get("threshold")
                    sig["ml_challenger_version"] = challenger.get("version")
                    risk_passed.append(sig)

                pipeline_stats["risk_passed"] += len(risk_passed)
                pipeline_stats["ml_passed"] = int(pipeline_stats.get("ml_passed") or 0) + len(risk_passed)
                if not risk_passed:
                    _record_gate_failure(asset, "ml_filter", "no_ml_passed_candidates")
                    recovery_health = _ml_starvation_recovery_context()
                    if bool(recovery_health.get("starvation_detected")):
                        logger.info(
                            "[engine_ml_recovery] no_eligible_recovery asset=%s health=%s top_reasons=%s",
                            asset,
                            {
                                "samples": recovery_health.get("samples"),
                                "pass_rate": recovery_health.get("pass_rate"),
                                "raw_max": recovery_health.get("raw_max"),
                                "threshold_min": recovery_health.get("threshold_min"),
                            },
                            _top_cycle_reasons(
                                pipeline_stats,
                                "ml_recovery_rejection_reasons",
                                limit=5,
                            ),
                        )
                    _maybe_log_heatmap(asset, cycle_no, 0)
                    continue

                # Scoring and advanced filters
                final_signals = []
                post_ml_rejections = Counter()

                def _post_ml_reject(candidate: Dict[str, Any], stage: str, reason: Any) -> None:
                    stage_key = _compact_reason(stage, 48)
                    reason_key = _compact_reason(reason, 160)
                    candidate["post_ml_rejection_stage"] = stage_key
                    candidate["post_ml_rejection_reason"] = reason_key
                    post_ml_rejections[f"{stage_key}:{reason_key}"] += 1

                for sig in risk_passed:
                    sig["post_ml_stage"] = "scoring"
                    try:
                        # enrich signal context from indicators
                        tf = sig.get("timeframe") or list(market_data.keys())[0]
                        tf_data = market_data.get(tf, {})
                        ind = tf_data.get("indicators", {})
                        candles = tf_data.get("candles", [])
                        last_close = candles[-1]["close"] if candles else None

                        # Candle-derived context features for ML/meta-modeling.
                        try:
                            _closes = [
                                float(c.get("close"))
                                for c in candles
                                if isinstance(c, dict) and c.get("close") is not None
                            ]
                            _highs = [
                                float(c.get("high"))
                                for c in candles
                                if isinstance(c, dict) and c.get("high") is not None
                            ]
                            _lows = [
                                float(c.get("low")) for c in candles if isinstance(c, dict) and c.get("low") is not None
                            ]
                            _vols = [float(c.get("volume") or 0.0) for c in candles if isinstance(c, dict)]

                            def _pct(n: int) -> float:
                                if len(_closes) <= n:
                                    return 0.0
                                _p = float(_closes[-(n + 1)])
                                _c = float(_closes[-1])
                                return ((_c - _p) / _p) if _p > 0 else 0.0

                            def _atr(period: int) -> float:
                                if len(_closes) < period + 1 or len(_highs) < period + 1 or len(_lows) < period + 1:
                                    return 0.0
                                _trs = []
                                for i in range(1, len(_closes)):
                                    h = float(_highs[i])
                                    l = float(_lows[i])
                                    pc = float(_closes[i - 1])
                                    _trs.append(max(h - l, abs(h - pc), abs(l - pc)))
                                _tail = _trs[-period:] if len(_trs) >= period else _trs
                                return (sum(_tail) / len(_tail)) if _tail else 0.0

                            _v3 = _pct(3)
                            _v5 = _pct(5)
                            _v10 = _pct(10)
                            _atr14 = _atr(14)
                            _atr50 = _atr(50)

                            sig["price_velocity_3"] = _v3
                            sig["price_velocity_5"] = _v5
                            sig["price_velocity_10"] = _v10
                            sig["price_acceleration_3_10"] = _v3 - _v10
                            sig["atr_rel"] = (
                                (_atr14 / float(_closes[-1])) if _closes and float(_closes[-1]) > 0 else 0.0
                            )
                            sig["atr_regime"] = (_atr14 / _atr50) if _atr50 > 0 else 0.0

                            if len(_vols) >= 21:
                                _ma20v = sum(_vols[-21:-1]) / 20.0
                                sig["relative_volume"] = (float(_vols[-1]) / _ma20v) if _ma20v > 0 else 0.0
                            else:
                                sig["relative_volume"] = 0.0

                            def _mtf_trend(_tf: str) -> float:
                                try:
                                    _tf_c = (market_data.get(_tf, {}) or {}).get("candles", [])
                                    _tf_close = [
                                        float(c.get("close"))
                                        for c in _tf_c
                                        if isinstance(c, dict) and c.get("close") is not None
                                    ]
                                    if len(_tf_close) < 50:
                                        return 0.0
                                    _s20 = sum(_tf_close[-20:]) / 20.0
                                    _s50 = sum(_tf_close[-50:]) / 50.0
                                    if _s20 > _s50:
                                        return 1.0
                                    if _s20 < _s50:
                                        return -1.0
                                    return 0.0
                                except Exception:
                                    return 0.0

                            sig["mtf_4h_trend"] = _mtf_trend("4h")
                            sig["mtf_1d_trend"] = _mtf_trend("1d")
                        except Exception:
                            pass

                        # Order-block proximity enrichment (best-effort)
                        if "is_near_order_block" not in sig:
                            try:
                                sig["is_near_order_block"] = _detect_order_blocks(candles)
                            except Exception:
                                sig["is_near_order_block"] = False

                        # Add data freshness to signal
                        sig["data_age_seconds"] = tf_data.get("data_age_seconds", None)

                        sig.setdefault("close_price", ind.get("close_price", last_close or 0))

                        # Keep the canonical numeric ADX separate from descriptive
                        # strength labels such as weak/moderate/strong.
                        _numeric_adx = _safe_float(
                            sig.get("adx") if sig.get("adx") is not None else ind.get("adx"),
                            0.0,
                        )
                        if _numeric_adx > 0:
                            sig["adx"] = _numeric_adx

                        # Repair a missing ATR from the same point-in-time OHLC
                        # already used by this candidate. Existing positive ATR is
                        # never overwritten.
                        _canonical_atr = _safe_float(
                            sig.get("atr") if sig.get("atr") is not None else ind.get("atr"),
                            0.0,
                        )
                        if _canonical_atr <= 0 and isinstance(candles, list) and len(candles) >= 15:
                            try:
                                _trs: list[float] = []
                                for _idx in range(max(1, len(candles) - 14), len(candles)):
                                    _row = candles[_idx]
                                    _prev = candles[_idx - 1]
                                    _high = float(_row.get("high"))
                                    _low = float(_row.get("low"))
                                    _prev_close = float(_prev.get("close"))
                                    _trs.append(
                                        max(
                                            _high - _low,
                                            abs(_high - _prev_close),
                                            abs(_low - _prev_close),
                                        )
                                    )
                                if _trs:
                                    _canonical_atr = sum(_trs) / len(_trs)
                            except Exception:
                                _canonical_atr = 0.0
                        if _canonical_atr > 0:
                            sig["atr"] = _canonical_atr
                            _close_for_atr = _safe_float(sig.get("close_price"), 0.0)
                            if _close_for_atr > 0 and _safe_float(sig.get("atr_rel"), 0.0) <= 0:
                                sig["atr_rel"] = _canonical_atr / _close_for_atr

                        # score
                        score = 0
                        try:
                            score = float(score_signal(sig)) if score_signal else 0
                        except Exception as _score_err:
                            # 11 Nov 2026: 104 candidates scored 0.0 with no reason; a scorer
                            # exception was silently a zero. Name it and log it.
                            score = 0
                            sig["score_rejection"] = f"scoring_error:{type(_score_err).__name__}"
                            logger.warning("[engine] score_signal failed asset=%s strategy=%s error=%s: %s",
                                           sig.get("asset"), sig.get("strategy_name"), type(_score_err).__name__,
                                           str(_score_err)[:200])
                        # Approved adaptive profiles may apply only a bounded multiplier.
                        # Research/shadow profiles resolve to 1.0 and cannot affect delivery.
                        _adaptive_multiplier = _safe_float(sig.get("adaptive_score_multiplier"), 1.0)
                        _adaptive_multiplier = max(0.70, min(1.25, _adaptive_multiplier))
                        sig["base_score_before_adaptive"] = score
                        score = max(0.0, min(100.0, score * _adaptive_multiplier))
                        # Per-asset strategy scorecard learned from every tracked issued
                        # and shadow outcome (services/strategy_scorecard.py). Bounded,
                        # evidence-gated, and only changes the score in apply mode.
                        try:
                            from services.strategy_scorecard import scorecard_adjustment

                            _scorecard = scorecard_adjustment(sig, asset)
                            sig["strategy_scorecard"] = {
                                "mode": _scorecard.get("mode"),
                                "scope": _scorecard.get("scope"),
                                "multiplier": _scorecard.get("multiplier"),
                                "reason": _scorecard.get("reason"),
                                "n": int(((_scorecard.get("cell") or {}).get("n")) or 0),
                                "win_rate": (_scorecard.get("cell") or {}).get("win_rate"),
                                "avg_r": (_scorecard.get("cell") or {}).get("avg_r"),
                                "applied": bool(_scorecard.get("applied")),
                            }
                            if _scorecard.get("applied"):
                                sig["score_before_strategy_scorecard"] = score
                                score = max(0.0, min(100.0, score * float(_scorecard["multiplier"])))
                        except Exception as _scorecard_err:
                            logger.debug("[engine] strategy scorecard unavailable: %s", _scorecard_err)
                        sig["score"] = score
                        sig.setdefault("confidence", min(1.0, score / 100.0))

                        # track highest scored candidate even if it doesn't pass final gates
                        try:
                            if max_candidate_score is None or score > max_candidate_score:
                                max_candidate_score = score
                        except Exception as e:
                            logger.debug(f"[engine] Failed to update max candidate score: {e}")
                            pass

                        # Advanced filters need complete indicator context. The old
                        # call omitted ATR%, EMA values and the trading session, which
                        # made the chop filter treat every candidate as zero-volatility.
                        sig.setdefault("symbol", sig.get("asset") or asset)
                        _filter_price = _safe_float(sig.get("entry") or sig.get("close_price"), 0.0)
                        _filter_atr = _safe_float(sig.get("atr"), 0.0)
                        _filter_atr_pct = (_filter_atr / _filter_price * 100.0) if _filter_price > 0 else 0.0
                        try:
                            _filter_session = str(
                                sig.get("session")
                                or sig.get("market_session")
                                or signal_context.detect_trading_session()
                                or "UNKNOWN"
                            ).upper()
                        except Exception:
                            _filter_session = "UNKNOWN"
                        market_filter_data = {
                            "price": _filter_price,
                            "atr": _filter_atr,
                            "atr_pct": _filter_atr_pct,
                            "ema_20": _safe_float(ind.get("ema_20") or ind.get("ema20"), 0.0),
                            "ema_50": _safe_float(ind.get("ema_50") or ind.get("ema50"), 0.0),
                            "candles": candles,
                            "adx": _safe_float(sig.get("adx"), 30.0),
                        }
                        passed_filters, rejections = advanced_filters.run_all_filters(
                            sig, market_filter_data, _filter_session
                        )
                        if not passed_filters:
                            sig["rejection_reason"] = ";".join([str(r) for r in rejections or []])
                            pipeline_stats["advanced_filter_failed"] += 1
                            _bump_cycle_reason(pipeline_stats, "advanced_filter_reasons", sig["rejection_reason"])
                            _record_gate_failure(asset, "structure", sig["rejection_reason"])
                            if _staging_quality_advisory_enabled():
                                _append_staging_advisory(sig, "advanced_filters", sig["rejection_reason"])
                                _bump_cycle_reason(
                                    pipeline_stats, "staging_advisory_reasons", f"advanced:{sig['rejection_reason']}"
                                )
                            else:
                                _increment_engine_veto("microstructure")
                                _post_ml_reject(sig, "advanced_filters", sig["rejection_reason"])
                                _log_decision(
                                    "skipped",
                                    sig,
                                    reason=sig["rejection_reason"],
                                    meta={
                                        "advanced_filter_rejections": list(rejections or []),
                                        "strategy_name": sig.get("strategy_name"),
                                        "strategy_group": sig.get("strategy_group"),
                                        "range_friendly_strategy": bool(advanced_filters.is_range_friendly_signal(sig)),
                                        "regime": sig.get("regime"),
                                        "adx": sig.get("adx"),
                                        "atr": sig.get("atr"),
                                        "atr_rel": sig.get("atr_rel"),
                                    },
                                )
                                continue

                        # calculate stops / tps if missing (ATR-based fallback)
                        entry = sig.get("entry", sig.get("close_price", 0))
                        sl = sig.get("stop_loss") or sig.get("stop")
                        tp = sig.get("take_profit") or sig.get("targets")
                        atr_val = float(sig.get("atr") or 0)
                        try:
                            entry_f = float(entry)
                        except Exception:
                            entry_f = 0.0
                        if (not sl or sl == entry) and atr_val > 0 and entry_f > 0:
                            direction = (sig.get("direction") or "long").lower()
                            if direction == "long":
                                sl = entry_f - 2 * atr_val
                            else:
                                sl = entry_f + 2 * atr_val
                        if (not tp or tp == entry) and atr_val > 0 and entry_f > 0 and sl and sl != entry:
                            rr = float(os.getenv("DEFAULT_RR", "2.0"))
                            try:
                                slf = float(sl)
                                if sig.get("direction", "long").lower() == "long":
                                    tp = entry_f + abs(entry_f - slf) * rr
                                else:
                                    tp = entry_f - abs(entry_f - slf) * rr
                            except Exception as e:
                                logger.debug(f"[engine] Failed to compute take profit level: {e}")
                                pass

                        # Dynamic stop/target widening in high-volatility regimes.
                        try:
                            _atr_regime = float(sig.get("atr_regime") or 0.0)
                            _vol_widen_thr = float(os.getenv("VOLATILITY_WIDEN_ATR_MULT", "3.0") or 3.0)
                            if _atr_regime >= _vol_widen_thr and entry_f > 0 and sl:
                                _sl_mult = float(os.getenv("VOLATILITY_WIDEN_SL_MULT", "1.25") or 1.25)
                                _tp_mult = float(os.getenv("VOLATILITY_WIDEN_TP_MULT", "1.15") or 1.15)
                                _dir = str(sig.get("direction") or "long").lower()
                                _slf = float(sl)
                                _risk = abs(entry_f - _slf)
                                if _risk > 0:
                                    if _dir == "long":
                                        sl = entry_f - (_risk * _sl_mult)
                                    else:
                                        sl = entry_f + (_risk * _sl_mult)

                                if isinstance(tp, (list, tuple)):
                                    _tp_new = []
                                    for _tpv in tp:
                                        try:
                                            _tpf = float(_tpv)
                                            _dist = abs(_tpf - entry_f)
                                            if _dir == "long":
                                                _tp_new.append(entry_f + (_dist * _tp_mult))
                                            else:
                                                _tp_new.append(entry_f - (_dist * _tp_mult))
                                        except Exception:
                                            continue
                                    if _tp_new:
                                        tp = _tp_new
                                elif tp is not None:
                                    _tpf = float(tp)
                                    _dist = abs(_tpf - entry_f)
                                    tp = (
                                        (entry_f + (_dist * _tp_mult))
                                        if _dir == "long"
                                        else (entry_f - (_dist * _tp_mult))
                                    )
                        except Exception:
                            pass
                        # Normalize take_profit: list-of-dicts (StrategySignal) → list of price floats
                        if isinstance(tp, (list, tuple)):
                            _tp_normalized = []
                            for _tp_item in tp:
                                try:
                                    if isinstance(_tp_item, dict):
                                        _p = _tp_item.get("price") or _tp_item.get("tp") or _tp_item.get("target")
                                        if _p is not None:
                                            _tp_normalized.append(float(_p))
                                    else:
                                        _tp_normalized.append(float(_tp_item))
                                except (TypeError, ValueError):
                                    pass
                            if _tp_normalized:
                                tp = [p for p in _tp_normalized if p > 0]

                        # Sanity-check TP ordering vs entry/SL/direction.
                        # Long:  SL < entry < TP1 <= TP2 <= TP3
                        # Short: SL > entry > TP1 >= TP2 >= TP3
                        try:
                            _dir = str(sig.get("direction") or "long").lower().strip()
                            _entry = float(entry_f)
                            _sl = float(sl) if sl is not None else 0.0
                            _tp_list: list[float] = []
                            if isinstance(tp, (list, tuple)):
                                _tp_list = [float(x) for x in tp if x is not None]
                            elif tp is not None:
                                _tp_list = [float(tp)]

                            if _tp_list and _entry > 0 and _sl > 0:
                                if _dir == "long":
                                    _tp_list = sorted([x for x in _tp_list if x > _entry])
                                    if not (_sl < _entry):
                                        _tp_list = []
                                else:
                                    _tp_list = sorted([x for x in _tp_list if x < _entry], reverse=True)
                                    if not (_sl > _entry):
                                        _tp_list = []

                            tp = _tp_list if len(_tp_list) > 1 else (_tp_list[0] if _tp_list else None)
                        except Exception:
                            pass

                        if not tp:
                            sig["rejection_reason"] = "invalid_tp_structure"
                            pipeline_stats["invalid_tp"] += 1
                            _bump_cycle_reason(pipeline_stats, "invalid_tp_reasons", sig["rejection_reason"])
                            _increment_engine_veto("other")
                            _record_gate_failure(asset, "structure", sig["rejection_reason"])
                            _post_ml_reject(sig, "trade_geometry", sig["rejection_reason"])
                            _log_decision("skipped", sig, reason=sig["rejection_reason"])
                            continue

                        sig["stop_loss"] = sl
                        sig["take_profit"] = tp

                        # Lessons from every resolved trade (ml/trade_review.py, 23 Nov 2026): a context
                        # that loses money with high confidence in this asset class rejects the setup.
                        # Tighten-only; the setup is still tracked, so the lesson drops out if it stops
                        # being true. LESSON_GATE_ENABLED=0 turns it off.
                        if _env_bool("LESSON_GATE_ENABLED", True):
                            try:
                                from ml.trade_review import harmful_lesson, load_snapshot_sync

                                _tp_first = tp[0] if isinstance(tp, (list, tuple)) else tp
                                _lesson = harmful_lesson(load_snapshot_sync(), {
                                    **sig, "asset": asset, "entry": sig.get("entry"), "stop_loss": sl,
                                    "take_profit": _tp_first, "created_at": now_utc_naive(),
                                })
                            except Exception:
                                _lesson = None
                            if _lesson:
                                sig["rejection_reason"] = (
                                    f"lesson {_lesson['factor']}={_lesson['value']} "
                                    f"({_lesson['mean_r']:+.2f}R over {_lesson['trades']})"
                                )[:128]
                                _increment_engine_veto("other")
                                _record_gate_failure(asset, "lesson", sig["rejection_reason"])
                                _post_ml_reject(sig, "lesson", sig["rejection_reason"])
                                _log_decision("skipped", sig, reason=sig["rejection_reason"],
                                              meta={"lesson": {k: _lesson.get(k) for k in (
                                                  "asset_class", "factor", "value", "trades", "mean_r", "q")}})
                                continue

                        # VOTE research committee (committee/, 7 Dec 2026): shadow by default, the 12 votes
                        # are attached to the signal and counted per role; COMMITTEE_MODE=enforce lets a
                        # committee rejection skip the setup (still tracked). Never raises.
                        try:
                            from committee.signalrank_adapter import blocks as _committee_blocks, review as _committee_review

                            _tp_first_c = tp[0] if isinstance(tp, (list, tuple)) else tp
                            _committee = _committee_review({**sig, "stop_loss": sl, "take_profit": _tp_first_c},
                                                           asset, market_data)
                            if _committee is not None and isinstance(sig, dict):
                                sig["committee"] = {"approved": _committee.approved,
                                                    "approvals": _committee.approvals,
                                                    "veto_reason": _committee.veto_reason}
                            if _committee_blocks(_committee):
                                sig["rejection_reason"] = (f"committee {_committee.approvals}/12"
                                                           + (f" veto: {_committee.veto_reason}" if _committee.veto else ""))[:128]
                                _increment_engine_veto("other")
                                _record_gate_failure(asset, "committee", sig["rejection_reason"])
                                _post_ml_reject(sig, "committee", sig["rejection_reason"])
                                _log_decision("skipped", sig, reason=sig["rejection_reason"],
                                              meta={"committee": _committee.to_json()})
                                continue
                        except Exception:
                            pass

                        # Trader-intent profile shaping: scalp/day/swing/position
                        # signals get realistic ATR-based targets, expiry, and a
                        # time-to-target score before production quality gates run.
                        try:
                            if _env_bool("TRADE_PROFILE_ENGINE_ENABLED", True):
                                from services.trade_profiles import apply_trade_profile_to_signal

                                sig = apply_trade_profile_to_signal(sig)
                        except Exception as _profile_err:
                            logger.debug(f"[engine] trade profile shaping failed: {_profile_err}")

                        # Market intelligence + multi-timeframe consensus + opportunity rank.
                        # This classifies cases like 5m SELL inside 1h BUY as a pullback/counter-trend
                        # setup instead of a plain directional signal.
                        try:
                            if _env_bool("SIGNAL_INTELLIGENCE_ENGINE_ENABLED", True):
                                from services.trading_intelligence import enrich_signal_intelligence

                                sig = enrich_signal_intelligence(
                                    sig,
                                    market_data=market_data if isinstance(market_data, dict) else {},
                                    candles=candles if isinstance(candles, list) else [],
                                )
                            if not bool(sig.get("trading_allowed", True)) and _env_bool(
                                "MARKET_INTELLIGENCE_HARD_BLOCK_ENABLED", False
                            ):
                                sig["rejection_reason"] = "market_intelligence_block"
                                pipeline_stats["quality_rejected"] += 1
                                _bump_cycle_reason(pipeline_stats, "quality_rejected_reasons", sig["rejection_reason"])
                                _rejection_bucket = _increment_quality_rejection_stat(sig["rejection_reason"])
                                _record_gate_failure(asset, "market_intelligence", sig["rejection_reason"])
                                _post_ml_reject(sig, "market_intelligence", sig["rejection_reason"])
                                _log_decision(
                                    "skipped",
                                    sig,
                                    reason=sig["rejection_reason"],
                                    meta={
                                        "asset_health_score": sig.get("asset_health_score"),
                                        "market_session": sig.get("market_session"),
                                        "rejection_bucket": _rejection_bucket,
                                    },
                                )
                                continue
                        except Exception as _intel_err:
                            logger.debug(f"[engine] signal intelligence enrichment failed: {_intel_err}")

                        # Ultra quality must run only after executable levels and
                        # regime/session metadata exist. The previous order ran it
                        # before ATR stop/target construction, producing artificial
                        # R:R=0.00 rejections for otherwise high-scoring candidates.
                        sig.setdefault("entry", entry_f)
                        sig.setdefault("stop", sl)
                        sig.setdefault("targets", tp)
                        sig["regime"] = str(regime or "UNKNOWN")
                        if sig.get("adx") is None:
                            sig["adx"] = _safe_float(ind.get("adx"), market_filter_data.get("adx", 0.0))
                        sig.setdefault("adx_trend", ind.get("adx_trend"))
                        sig.setdefault("volume_ratio", sig.get("relative_volume") or ind.get("volume_ratio") or 0.0)
                        sig.setdefault("volatility", abs(_safe_float(sig.get("atr_rel"), 0.0)))
                        try:
                            sig.setdefault(
                                "session",
                                sig.get("market_session") or signal_context.detect_trading_session(),
                            )
                        except Exception:
                            sig.setdefault("session", "UNKNOWN")

                        _range_friendly_strategy = False
                        try:
                            _range_friendly_strategy = bool(advanced_filters.is_range_friendly_signal(sig))
                        except Exception:
                            _range_friendly_strategy = False

                        if _env_bool("ULTRA_QUALITY_ENABLED", False) and _range_friendly_strategy:
                            # UltraQualityFilter is intentionally trend-only
                            # (TRENDING + ADX floor). Applying it to explicit
                            # range/reversion/stat-arb strategies is a regime
                            # contradiction, not added safety. Those setups
                            # remain subject to canonical score, geometry,
                            # R:R, confluence, ML, AI, freshness, segment and
                            # range-ADX quality gates below.
                            sig["ultra_quality_scope"] = "not_applicable_range_strategy"
                            sig["ultra_quality_score"] = None
                        elif _env_bool("ULTRA_QUALITY_ENABLED", False):
                            sig["ultra_quality_scope"] = "trend_quality"
                            should_trade, rejection, qscore = ultra_quality.apply_ultra_filter(sig)
                            sig["ultra_quality_score"] = float(qscore or 0.0)
                            if not should_trade:
                                ultra_reason = f"ultra:{rejection}"
                                # The Ultra floor (80) applies to every candidate (owner, 11 Nov 2026),
                                # including ML-advisory ones; only starvation recovery keeps
                                # Ultra advisory.
                                if bool(sig.get("ml_recovery_mode")) and str(
                                    sig.get("ml_recovery_reason") or ""
                                ) == "serving_model_starvation":
                                    # Starvation recovery is explicitly PAPER ONLY. It already
                                    # passed a bounded structural score, confluence, raw-model
                                    # and challenger contract. Ultra remains useful evidence, but
                                    # must not make that recovery contract self-contradictory.
                                    # The canonical production quality gate below still enforces
                                    # executable geometry, R:R, stop width, confluence, ADX,
                                    # current-market/MTF and AI review constraints.
                                    sig["ml_recovery_ultra_advisory"] = ultra_reason
                                    advisories = sig.setdefault("post_ml_advisories", [])
                                    if isinstance(advisories, list):
                                        advisories.append({"gate": "ultra", "reason": ultra_reason})
                                    pipeline_stats["ml_recovery_ultra_advisory"] = (
                                        int(pipeline_stats.get("ml_recovery_ultra_advisory") or 0) + 1
                                    )
                                    logger.warning(
                                        "[engine_ml_recovery] ultra_advisory asset=%s reason=%s "
                                        "paper_only=1 canonical_quality_continues=1",
                                        sig.get("asset"),
                                        ultra_reason,
                                    )
                                else:
                                    sig["rejection_reason"] = ultra_reason
                                    pipeline_stats["quality_rejected"] += 1
                                    _bump_cycle_reason(
                                        pipeline_stats, "quality_rejected_reasons", sig["rejection_reason"]
                                    )
                                    _record_gate_failure(asset, "ultra", sig["rejection_reason"])
                                    if _staging_quality_advisory_enabled():
                                        _append_staging_advisory(sig, "ultra", sig["rejection_reason"])
                                        _bump_cycle_reason(
                                            pipeline_stats, "staging_advisory_reasons", sig["rejection_reason"]
                                        )
                                    else:
                                        _increment_engine_veto("other")
                                        _post_ml_reject(sig, "ultra_quality", sig["rejection_reason"])
                                        _log_decision("skipped", sig, reason=sig["rejection_reason"])
                                        continue

                        # ML-driven dynamic risk sizing hint (for formatters/executors).
                        try:
                            _mlp = float(sig.get("ml_probability") or 0.0)
                            if _mlp >= float(os.getenv("ML_HIGH_CONFIDENCE", "0.75") or 0.75):
                                _risk_pct = float(os.getenv("ML_RISK_HIGH_PCT", "2.0") or 2.0)
                            elif _mlp >= float(os.getenv("ML_MEDIUM_CONFIDENCE", "0.50") or 0.50):
                                _risk_pct = float(os.getenv("ML_RISK_MEDIUM_PCT", "1.0") or 1.0)
                            else:
                                _risk_pct = float(os.getenv("ML_RISK_LOW_PCT", "0.5") or 0.5)
                            sig["risk_pct"] = max(0.1, min(_risk_pct, 5.0))

                            try:
                                from engine.signal_calculations import calculate_position_size

                                _pos = calculate_position_size(
                                    sig,
                                    account_balance=float(os.getenv("DEFAULT_ACCOUNT_BALANCE", "10000") or 10000),
                                    risk_pct=float(sig["risk_pct"]),
                                )
                                if _pos is not None:
                                    sig["position_size"] = float(_pos)
                            except Exception:
                                pass
                        except Exception:
                            pass

                        quality_ok, quality_reason = _production_quality_gate(sig)
                        if not quality_ok:
                            sig["rejection_reason"] = quality_reason
                            pipeline_stats["quality_rejected"] += 1
                            _bump_cycle_reason(pipeline_stats, "quality_rejected_reasons", quality_reason)
                            _quality_cls = _asset_class_key(str(sig.get("asset") or asset))
                            pipeline_stats[f"quality_rejected_{_quality_cls}"] = (
                                int(pipeline_stats.get(f"quality_rejected_{_quality_cls}", 0) or 0) + 1
                            )
                            _record_gate_failure(asset, "quality", quality_reason)
                            if _staging_quality_advisory_enabled():
                                _append_staging_advisory(sig, "production_quality", quality_reason)
                                _bump_cycle_reason(
                                    pipeline_stats, "staging_advisory_reasons", f"quality:{quality_reason}"
                                )
                            else:
                                _rejection_bucket = _increment_quality_rejection_stat(quality_reason)
                                _post_ml_reject(sig, "production_quality", quality_reason)
                                _log_decision(
                                    "skipped",
                                    sig,
                                    reason=quality_reason,
                                    meta={
                                        "score": _signal_display_score(sig),
                                        "rr": _signal_roi_score(sig),
                                        "ml_probability": sig.get("ml_probability"),
                                        "asset_class": _asset_class_key(str(sig.get("asset") or asset)),
                                        "rejection_bucket": _rejection_bucket,
                                    },
                                )
                                continue

                        # Final gates: score + expectancy
                        live_exp = float(sig.get("live_expectancy", 0.0) or 0.0)
                        if live_exp < 0.0:
                            # Down-weight underperforming setups first; hard-block can be re-enabled by env.
                            decay_floor = max(0.35, min(_env_float("EXPECTANCY_NEGATIVE_DECAY_FLOOR", 0.60), 1.0))
                            decay_span = max(0.01, _env_float("EXPECTANCY_NEGATIVE_DECAY_SPAN", 0.30))
                            severity = min(1.0, abs(live_exp) / decay_span)
                            mult = 1.0 - ((1.0 - decay_floor) * severity)
                            sig["expectancy_weight"] = float(mult)
                            sig["score"] = float(sig.get("score") or 0.0) * float(mult)
                            try:
                                sig["confidence"] = max(
                                    0.01, min(1.0, float(sig.get("confidence") or 0.0) * float(mult))
                                )
                            except Exception:
                                pass

                        min_score_threshold = _current_min_score_threshold()
                        from core.signal_quality_gate import score_floor_advisory

                        if sig.get("score", 0) < min_score_threshold and score_floor_advisory():
                            sig["score_floor_advisory"] = f"score {sig.get('score', 0)} < {min_score_threshold}"
                        elif sig.get("score", 0) < min_score_threshold:
                            sig["rejection_reason"] = f"score {sig.get('score', 0)} < {min_score_threshold}"
                            pipeline_stats["score_rejected"] += 1
                            _bump_cycle_reason(pipeline_stats, "score_rejected_reasons", sig["rejection_reason"])
                            _record_gate_failure(asset, "score", sig["rejection_reason"])
                            _increment_engine_veto("score")
                            _post_ml_reject(sig, "score", sig["rejection_reason"])
                            _log_decision(
                                "skipped", sig, reason=sig["rejection_reason"], meta={"score": sig.get("score")}
                            )
                            continue

                        # Optional hard block remains available via env toggle.
                        if _env_bool("EXPECTANCY_HARD_BLOCK_ENABLED", False) and live_exp < 0.0:
                            sig["rejection_reason"] = f"low expectancy {live_exp:.3f}"
                            _bump_cycle_reason(pipeline_stats, "score_rejected_reasons", sig["rejection_reason"])
                            _increment_engine_veto("score")
                            _record_gate_failure(asset, "expectancy", sig["rejection_reason"])
                            _post_ml_reject(sig, "expectancy", sig["rejection_reason"])
                            _log_decision("skipped", sig, reason=sig["rejection_reason"])
                            continue

                        # Attach regime + timeframe-aware expiration so higher-timeframe
                        # setups are not invalidated too early.
                        sig["regime"] = regime
                        if not sig.get("expires_at"):
                            _sig_tf = str(sig.get("timeframe") or "1h").strip().lower()
                            _expiry_candles = max(1, _env_int("SIGNAL_EXPIRY_CANDLES", 2))
                            try:
                                sig["expires_at"] = signal_context.calculate_signal_expiration(
                                    _sig_tf,
                                    candles_validity=_expiry_candles,
                                )
                            except Exception:
                                from datetime import timedelta as _timedelta

                                _fallback_minutes = {
                                    "1m": 30,
                                    "3m": 60,
                                    "5m": 90,
                                    "15m": 180,
                                    "30m": 360,
                                    "1h": 720,
                                    "4h": 2880,
                                    "1d": 4320,
                                }.get(_sig_tf, 720)
                                sig["expires_at"] = now_utc_naive() + _timedelta(minutes=_fallback_minutes)

                        try:
                            gemini_ok, gemini_score, gemini_reason = run_sync(
                                _gemini_review_signal(
                                    sig,
                                    candles if isinstance(candles, list) else [],
                                    float(sig.get("news_sentiment") or 0.0)
                                    if sig.get("news_sentiment") is not None
                                    else None,
                                ),
                                timeout=max(
                                    3.0,
                                    _env_float(
                                        "AI_SIGNAL_REVIEW_SYNC_TIMEOUT_SEC",
                                        _env_float("GEMINI_SIGNAL_REVIEW_SYNC_TIMEOUT_SEC", 6.0),
                                    ),
                                ),
                            )
                            ai_provider = str(sig.get("ai_review_provider") or "").strip().lower()
                            if not ai_provider:
                                _reason_text = str(gemini_reason or "")
                                if "provider=openai" in _reason_text:
                                    ai_provider = "openai"
                                elif "provider=gemini" in _reason_text:
                                    ai_provider = "gemini"
                                elif "provider=consensus" in _reason_text:
                                    ai_provider = "consensus"
                                else:
                                    ai_provider = "local"
                            sig["ai_review_provider"] = ai_provider
                            if sig.get("ai_review_score") is None:
                                sig["ai_review_score"] = gemini_score
                            if not sig.get("ai_review_reason"):
                                sig["ai_review_reason"] = gemini_reason
                            # Compatibility aliases for existing formatters/quality gates.
                            sig["gemini_review_score"] = gemini_score
                            sig["gemini_review_reason"] = gemini_reason
                            if not gemini_ok:
                                sig["rejection_reason"] = f"ai:{ai_provider}:{gemini_reason}"
                                _record_gate_failure(asset, "gemini", sig["rejection_reason"])
                                if _staging_quality_advisory_enabled():
                                    _append_staging_advisory(sig, "gemini", sig["rejection_reason"])
                                    _bump_cycle_reason(
                                        pipeline_stats, "staging_advisory_reasons", sig["rejection_reason"]
                                    )
                                else:
                                    _rejection_bucket = _increment_quality_rejection_stat(sig["rejection_reason"])
                                    _post_ml_reject(sig, "ai_review", sig["rejection_reason"])
                                    _log_decision(
                                        "skipped",
                                        sig,
                                        reason=sig["rejection_reason"],
                                        meta={
                                            "gemini_score": gemini_score,
                                            "rejection_bucket": _rejection_bucket,
                                        },
                                    )
                                    continue
                        except Exception:
                            pass

                        from core.signal_quality_gate import evaluate_signal_quality
                        from data.pair_discovery import asset_discovery_provenance

                        sig["asset_discovery_provider"] = asset_discovery_provenance(str(sig.get("asset") or asset))
                        _quality_decision = evaluate_signal_quality(sig, execution=False)
                        sig["quality_gate_version"] = _quality_decision.version
                        sig["quality_gate_passed"] = bool(_quality_decision.ok)
                        sig["thesis_fingerprint"] = _quality_decision.thesis_fingerprint
                        sig["quality_tp1_rr"] = _quality_decision.tp1_rr
                        sig["quality_final_rr"] = _quality_decision.final_rr
                        if not _quality_decision.ok:
                            sig["rejection_reason"] = "quality_gate:" + ",".join(_quality_decision.reasons)
                            _record_gate_failure(asset, "production_quality", sig["rejection_reason"])
                            _post_ml_reject(sig, "canonical_quality", sig["rejection_reason"])
                            _log_decision(
                                "skipped",
                                sig,
                                reason=sig["rejection_reason"],
                                meta={
                                    "quality_gate_version": _quality_decision.version,
                                    "tp1_rr": _quality_decision.tp1_rr,
                                    "final_rr": _quality_decision.final_rr,
                                    "thesis_fingerprint": _quality_decision.thesis_fingerprint,
                                },
                            )
                            continue
                        try:
                            # TP2/TP3 are added only after every gate passed, so no
                            # gate ever measures them (9 Nov 2026 no-signal day).
                            from services.trade_profiles import apply_target_ladder

                            apply_target_ladder(sig)
                        except Exception as _ladder_exc:
                            logger.debug("[engine] target ladder skipped: %s", _ladder_exc)
                        sig["post_ml_stage"] = "accepted"
                        final_signals.append(sig)
                    except Exception as _post_ml_exc:
                        try:
                            _post_ml_reject(sig, "exception", type(_post_ml_exc).__name__)
                        except Exception:
                            pass
                        logger.exception("scoring/filtering failed for signal")
                        pipeline_stats["scoring_exception"] += 1
                        _increment_engine_veto("other")

                collapsed_signals = _collapse_signal_variants(final_signals)
                dropped_variants = max(0, len(final_signals) - len(collapsed_signals))
                if dropped_variants:
                    logger.info(f"[engine] collapsed {dropped_variants} lower-ROI signal variants before storage")
                final_signals = collapsed_signals

                pipeline_stats["final_signals"] += len(final_signals)
                if not final_signals:
                    # ML starvation recovery can intentionally admit a bounded
                    # paper-only candidate into the post-ML quality pipeline. If
                    # that candidate is subsequently rejected, make the exact
                    # downstream gate visible in Railway logs instead of leaving
                    # operators with ml_passed>0 / final_signals=0 and no reason.
                    post_ml_reasons = Counter(post_ml_rejections)
                    recovery_candidates = sum(
                        1 for _post_ml_sig in risk_passed if bool(_post_ml_sig.get("ml_recovery_mode"))
                    )
                    if not post_ml_reasons:
                        for _post_ml_sig in risk_passed:
                            _post_ml_stage = str(
                                _post_ml_sig.get("post_ml_rejection_stage")
                                or _post_ml_sig.get("post_ml_stage")
                                or "post_ml"
                            )[:48]
                            _post_ml_reason = str(
                                _post_ml_sig.get("post_ml_rejection_reason")
                                or _post_ml_sig.get("final_rejection_reason")
                                or _post_ml_sig.get("rejection_reason")
                                or "post_ml_unclassified"
                            )[:180]
                            post_ml_reasons[f"{_post_ml_stage}:{_post_ml_reason}"] += 1
                    alignment_samples = [
                        {
                            "strategy_score": _post_ml_sig.get("ml_feature_strategy_score"),
                            "preview_score": _post_ml_sig.get("ml_feature_preview_score"),
                            "gap": _post_ml_sig.get("ml_feature_score_gap"),
                            "raw": _post_ml_sig.get("ml_probability_raw"),
                            "calibrated": _post_ml_sig.get("ml_probability"),
                            "stage": _post_ml_sig.get("post_ml_rejection_stage"),
                        }
                        for _post_ml_sig in risk_passed[:3]
                    ]
                    logger.warning(
                        "[engine_post_ml_funnel] asset=%s cycle=%s ml_passed=%s "
                        "recovery_candidates=%s final_signals=0 reasons=%s "
                        "alignment=%s",
                        asset,
                        cycle_no,
                        len(risk_passed),
                        recovery_candidates,
                        dict(post_ml_reasons.most_common(8)),
                        alignment_samples,
                    )
                    pipeline_stats["post_ml_rejected"] = int(pipeline_stats.get("post_ml_rejected") or 0) + len(
                        risk_passed
                    )
                    for _reason, _count in post_ml_reasons.items():
                        pipeline_stats.setdefault("post_ml_rejection_reasons", Counter())[_reason] += int(_count)
                    # Avoid a critical cooldown query when nothing can be stored.
                    _maybe_log_heatmap(asset, cycle_no, 0)
                    continue
                # store final_signals
                from datetime import timedelta as _timedelta  # ensure available in this scope

                # Global kill-switch gate: block persistence / dispatch at the final stage.
                try:
                    from engine.signal_controller import SignalController as _SignalController

                    if _SignalController().is_kill_switch_enabled():
                        logger.warning(
                            "CRITICAL: Global Kill-Switch is ACTIVE. Blocking signal delivery for asset=%s cycle=%s",
                            asset,
                            cycle_no,
                        )
                        pipeline_stats["skipped_kill_switch"] = int(
                            pipeline_stats.get("skipped_kill_switch", 0) or 0
                        ) + len(final_signals)
                        continue
                except Exception as kill_switch_error:
                    logger.error(
                        "[engine] kill-switch final gate unavailable; blocking candidate batch: %s",
                        kill_switch_error,
                        exc_info=True,
                    )
                    pipeline_stats["skipped_kill_switch_error"] = int(
                        pipeline_stats.get("skipped_kill_switch_error", 0) or 0
                    ) + len(final_signals)
                    continue

                # ── Batch DB cooldown check (P11) ────────────────────────────────────────
                # One query for all (asset, timeframe) pairs in this batch instead of
                # one query per signal inside the loop.  Builds a set of "cooled-down"
                # keys so the loop only does an O(1) set-lookup per signal.
                _cd_mins = max(1, _env_int("SIGNAL_COOLDOWN_MINUTES", 30))
                _cd_cutoff = now_utc_naive() - _timedelta(minutes=_cd_mins)
                _asset_cd_hours = max(1, _env_int("ASSET_REPEAT_LOCK_HOURS", 4))
                _asset_cd_cutoff = now_utc_naive() - _timedelta(hours=_asset_cd_hours)
                _cooled_down_pairs: set[str] = set()
                _cooled_down_assets: set[str] = set()
                try:
                    from db.session import get_session as _get_s_cd
                    from db.models import Signal as _SigModel
                    from sqlalchemy import select as _sel_cd, or_ as _or_cd, exists as _exists_cd

                    async def _batch_cooldown_check() -> tuple[set[str], set[str]]:
                        now_cd = now_utc_naive()
                        base_filters = [
                            _SigModel.expired.is_(False),
                            _SigModel.archived.is_(False),
                        ]
                        # Do not let rows whose expires_at has passed keep blocking new
                        # signals forever if the expiration job has not archived them yet.
                        if _env_bool("ACTIVE_SIGNAL_COOLDOWN_IGNORE_EXPIRED_BY_TIME", True):
                            base_filters.append(_or_cd(_SigModel.expires_at.is_(None), _SigModel.expires_at >= now_cd))

                        # Production-safe default: only DELIVERED signals block repeats.
                        # Undelivered/reserved/formatter_failed/stale rows should not starve
                        # the engine and produce final_signals>0 but stored=0 forever.
                        if _env_bool("ASSET_REPEAT_LOCK_REQUIRE_DELIVERED", True):
                            from db.models import SignalDelivery as _SigDelivery

                            delivered_exists = _exists_cd().where(
                                _SigDelivery.signal_id == _SigModel.signal_id,
                                _SigDelivery.sent_ok.is_(True),
                                _SigDelivery.delivery_state.in_(
                                    (
                                        "sent",
                                        "delivered",
                                        "confirmed",
                                        "SENT",
                                        "CONFIRMED",
                                        "RECONCILED",
                                    )
                                ),
                            )
                            base_filters.append(delivered_exists)

                        from db.priority import DBPriority as _CooldownPriority

                        async with _get_s_cd(
                            priority=_CooldownPriority.CRITICAL,
                            label="engine_delivery_cooldown_read",
                        ) as _cs:
                            rows = (
                                await _cs.execute(
                                    _sel_cd(_SigModel.asset, _SigModel.timeframe)
                                    .where(
                                        _SigModel.created_at >= _cd_cutoff,
                                        *base_filters,
                                    )
                                    .distinct()
                                )
                            ).fetchall()
                            asset_rows = (
                                await _cs.execute(
                                    _sel_cd(_SigModel.asset)
                                    .where(
                                        _SigModel.created_at >= _asset_cd_cutoff,
                                        *base_filters,
                                    )
                                    .distinct()
                                )
                            ).fetchall()
                            return (
                                {f"{r[0]}_{r[1]}" for r in rows},
                                {str(r[0] or "").upper().strip() for r in asset_rows if r[0]},
                            )

                    _cooled_down_pairs, _cooled_down_assets = run_sync(
                        _batch_cooldown_check(),
                        timeout=max(5.0, _env_float("COOLDOWN_PREFLIGHT_TIMEOUT_SECONDS", 15.0)),
                    )
                    logger.info(
                        "[engine] cooldown precheck pairs=%s assets=%s require_delivered=%s asset_lock_h=%s",
                        len(_cooled_down_pairs),
                        len(_cooled_down_assets),
                        _env_bool("ASSET_REPEAT_LOCK_REQUIRE_DELIVERED", True),
                        _asset_cd_hours,
                    )
                except Exception as _bcd_err:
                    logger.warning("[engine] batch cooldown pre-check failed: %s", _bcd_err)
                    if _env_bool("COOLDOWN_PREFLIGHT_FAIL_OPEN", False):
                        logger.error(
                            "[engine] unsafe COOLDOWN_PREFLIGHT_FAIL_OPEN override is enabled; "
                            "continuing without durable cooldown evidence"
                        )
                        _cooled_down_pairs, _cooled_down_assets = set(), set()
                    else:
                        pipeline_stats["skipped_cooldown_preflight_error"] = int(
                            pipeline_stats.get("skipped_cooldown_preflight_error", 0) or 0
                        ) + len(final_signals)
                        continue

                stored_signals: list[dict] = []
                for sig in final_signals:
                    try:
                        _asset_name = str(sig.get("asset") or sig.get("symbol") or "").upper().strip()
                        _asset_cls = _asset_class_key(_asset_name)
                        if int(open_counts_by_asset.get(_asset_name, 0)) >= int(open_limit_per_asset):
                            pipeline_stats["skipped_open_limit_asset"] += 1
                            logger.info(
                                f"[engine] open-limit(asset): skipping {_asset_name} "
                                f"count={open_counts_by_asset.get(_asset_name, 0)} limit={open_limit_per_asset}"
                            )
                            continue
                        if int(open_counts_by_class.get(_asset_cls, 0)) >= int(open_limit_per_class):
                            pipeline_stats["skipped_open_limit_class"] += 1
                            logger.info(
                                f"[engine] open-limit(class): skipping {_asset_name} class={_asset_cls} "
                                f"count={open_counts_by_class.get(_asset_cls, 0)} limit={open_limit_per_class}"
                            )
                            continue

                        _asset_tf_key = f"{sig.get('asset')}_{sig.get('timeframe')}"

                        # Fix 2: cycle-level dedup (same asset+TF already queued this batch)
                        if _asset_tf_key in _cycle_cooldown:
                            pipeline_stats["skipped_cycle_cooldown"] += 1
                            logger.info(f"[engine] cooldown(cycle): skipping duplicate {_asset_tf_key}")
                            continue
                        if _asset_name in _cycle_asset_cooldown:
                            pipeline_stats["skipped_cycle_asset_cooldown"] += 1
                            logger.info(
                                f"[engine] cooldown(cycle-asset): skipping duplicate/opposite {_asset_name} "
                                f"tf={sig.get('timeframe')} dir={sig.get('direction')}"
                            )
                            continue

                        # DB cooldown — use pre-computed batch result (O(1) lookup)
                        if _asset_tf_key in _cooled_down_pairs:
                            pipeline_stats["skipped_db_cooldown"] += 1
                            logger.info(f"[engine] cooldown(db): active signal exists for {_asset_tf_key}, skipping")
                            continue
                        if _asset_name in _cooled_down_assets:
                            pipeline_stats["skipped_db_asset_cooldown"] += 1
                            logger.info(
                                f"[engine] cooldown(db-asset): active signal exists for {_asset_name}, skipping"
                            )
                            continue

                        # Segment history is advisory background analytics.  A busy
                        # two-connection staging pool must not be misreported as a
                        # signal-storage failure or starve otherwise valid candidates.
                        try:
                            _segment_ok, _segment_reason = run_sync(
                                _segment_quarantine_gate(sig),
                                timeout=max(1.0, _env_float("SEGMENT_QUARANTINE_TIMEOUT_SECONDS", 4.0)),
                            )
                        except TimeoutError:
                            # The evidence filter is the guard while ML or the score floor is advisory.
                            _segment_ok = not _evidence_filter_required()
                            _segment_reason = "segment_quarantine_deferred:timeout"
                            logger.info("[segment_quarantine] timeout asset=%s allowed=%s", _asset_name, _segment_ok)
                        except Exception as _segment_exc:
                            if _evidence_filter_required() or _env_bool("SEGMENT_QUARANTINE_FAIL_CLOSED", False):
                                _segment_ok, _segment_reason = (
                                    False,
                                    f"segment_quarantine_error:{type(_segment_exc).__name__}",
                                )
                            else:
                                _segment_ok, _segment_reason = (
                                    True,
                                    f"segment_quarantine_deferred:{type(_segment_exc).__name__}",
                                )
                                logger.info(
                                    "[segment_quarantine] deferred asset=%s reason=%s",
                                    _asset_name,
                                    type(_segment_exc).__name__,
                                )
                        if not _segment_ok:
                            pipeline_stats["skipped_segment_quarantine"] += 1
                            logger.info(f"[engine] {_segment_reason}; skipping {_asset_name}")
                            continue

                        # ── Confluence Engine enrichment ───────────────────────────────────
                        try:
                            from engine.confluence_engine import run_confluence_engine

                            _tf_key = sig.get("timeframe") or (list(market_data.keys())[0] if market_data else None)
                            _tf_data = market_data.get(_tf_key, {}) if _tf_key else {}
                            _candles = _tf_data.get("candles", []) if isinstance(_tf_data, dict) else []
                            if _candles:
                                _conf_result = run_confluence_engine(_candles)
                                sig["confluence_vote_count"] = _conf_result["score"]
                                sig["confluence_total"] = _conf_result["total"]
                                sig["confluence_direction"] = _conf_result["direction"]
                                sig["confluence_drivers"] = _conf_result["drivers"]
                                sig["long_votes"] = _conf_result["long_votes"]
                                sig["short_votes"] = _conf_result["short_votes"]
                                # Gate: skip if confluence direction contradicts the signal only when explicitly enabled.
                                # By default this is advisory so a single directional disagreement does not starve signals.
                                _conf_dir = _conf_result["direction"]
                                _sig_dir = str(sig.get("direction") or "LONG").upper()
                                _norm_sdir = "LONG" if _sig_dir in ("LONG", "BUY") else "SHORT"
                                _conf_hard_block = _env_bool("CONFLUENCE_DIRECTION_HARD_BLOCK_ENABLED", False)
                                if _conf_dir != "NEUTRAL" and _conf_dir != _norm_sdir:
                                    logger.info(
                                        f"[engine] confluence mismatch: signal={_norm_sdir} "
                                        f"confluence={_conf_dir} ({_conf_result['score']}/{_conf_result['total']}) "
                                        f"— {'skipping' if _conf_hard_block else 'allowing'} {sig.get('asset')}"
                                    )
                                    if _conf_hard_block:
                                        pipeline_stats["skipped_confluence_block"] += 1
                                        continue
                        except Exception as _ce:
                            logger.debug(f"[engine] confluence engine error: {_ce}")

                        # ── Duplicate Trade Check (FIX 2) ─────────────────────────────────────────
                        # Prevent "Over-Trading" bug - skip if we already have an active trade on this asset
                        # This fixes the issue where the bot opens multiple trades on ETHUSDT in minutes
                        try:
                            _dup_check_enabled = _env_bool("DUPLICATE_TRADE_CHECK_ENABLED", True)
                            if _dup_check_enabled:
                                # Get active positions from Redis state
                                _active_trades = state.get_active_trades_sync() or {}
                                _active_assets = [
                                    str(payload.get("symbol") or payload.get("asset") or "").upper().strip()
                                    for payload in _active_trades.values()
                                ]
                                if _asset_name in _active_assets:
                                    pipeline_stats["skipped_duplicate_trade"] = (
                                        int(pipeline_stats.get("skipped_duplicate_trade", 0) or 0) + 1
                                    )
                                    logger.info(
                                        f"[engine] duplicate_trade: skipping {_asset_name} (already in an active trade)"
                                    )
                                    _log_decision("skipped", sig, reason="duplicate_active_trade")
                                    continue
                        except Exception as _dup_err:
                            logger.warning("[engine] duplicate trade check failed; blocking candidate: %s", _dup_err)
                            pipeline_stats["skipped_duplicate_trade_error"] = (
                                int(pipeline_stats.get("skipped_duplicate_trade_error", 0) or 0) + 1
                            )
                            _log_decision(
                                "skipped",
                                sig,
                                reason="active_trade_state_unavailable",
                                meta={"error_type": type(_dup_err).__name__},
                            )
                            continue

                        # ── Portfolio Exposure Manager Check ─────────────────────────────
                        # NEW: Check portfolio exposure limits before storing.
                        # This prevents over-exposure on correlated assets (e.g., 9 crypto shorts at once)
                        try:
                            _exp_enabled = _env_bool("PORTFOLIO_EXPOSURE_ENABLED", True)
                            if _exp_enabled:
                                _direction = str(sig.get("direction") or "long").lower().strip()
                                # Use helper to get asset class
                                _sig_asset_cls = _asset_class_key(_asset_name)
                                # FIX: Use run_sync to call async function from sync context
                                # A timeout raises into the fail-closed handler below.
                                _is_allowed = run_sync(
                                    exposure_manager.is_trade_allowed(
                                        None,  # Session will be created inside if needed
                                        _sig_asset_cls,
                                        _direction,
                                    ),
                                    timeout=_db_call_timeout(),
                                )
                                if not _is_allowed:
                                    pipeline_stats["skipped_portfolio_exposure"] = (
                                        int(pipeline_stats.get("skipped_portfolio_exposure", 0) or 0) + 1
                                    )
                                    logger.info(
                                        f"[engine] portfolio_exposure: skipping {_asset_name} "
                                        f"class={_sig_asset_cls} direction={_direction} "
                                        "(exposure limit reached)"
                                    )
                                    _log_decision("skipped", sig, reason="portfolio_exposure_limit")
                                    continue
                        except Exception as _pex:
                            logger.warning("[engine] portfolio exposure check failed: %s", _pex)
                            if _env_bool("PORTFOLIO_EXPOSURE_FAIL_CLOSED", True):
                                pipeline_stats["skipped_portfolio_exposure_error"] = (
                                    int(pipeline_stats.get("skipped_portfolio_exposure_error", 0) or 0) + 1
                                )
                                _log_decision(
                                    "skipped",
                                    sig,
                                    reason="portfolio_exposure_unavailable",
                                    meta={"error_type": type(_pex).__name__},
                                )
                                continue

                        # ── Geometry pre-storage guard (staging certification) ────────
                        # Zero-risk geometry (Entry == Stop == Target) must never be
                        # persisted: reject with an auditable reason before storage.
                        try:
                            from core.geometry_calculation import validate_trade_geometry

                            _g_ok, _g_reason = validate_trade_geometry(sig)
                            if not _g_ok:
                                pipeline_stats["skipped_invalid_geometry"] = (
                                    int(pipeline_stats.get("skipped_invalid_geometry", 0) or 0) + 1
                                )
                                sig["final_rejection_stage"] = "geometry_validation"
                                sig["final_rejection_reason"] = _g_reason
                                _log_decision("skipped", sig, reason=_g_reason)
                                continue
                        except Exception as _g_exc:  # noqa: BLE001 - guard must stay up
                            logger.debug("geometry pre-storage guard unavailable: %s", _g_exc)

                        # Stamp created_at
                        # store_signal_compat sets it on the DB row but doesn't write it back
                        # to the dict; without this every is_signal_fresh() call returns False.
                        sig.setdefault("created_at", now_utc_naive())
                        _resolved_score = _signal_display_score(sig)
                        if _resolved_score > 0:
                            sig["score"] = _resolved_score
                        logger.info(
                            f"[engine] storing signal: {sig.get('asset')} tf={sig.get('timeframe')} score={sig.get('score')} confluence={sig.get('confluence_vote_count', '?')}/{sig.get('confluence_total', 15)}"
                        )
                        stored_signal_id = store_signal_compat(sig)
                        if stored_signal_id:
                            sig["signal_id"] = str(stored_signal_id)
                            _log_decision(
                                "issued",
                                sig,
                                reason="stored_for_delivery",
                                # score_components: kept for "why this rank" on the site (10 Nov 2026).
                                meta={"asset_class": _asset_class_key(sig.get("asset") or asset),
                                      "score_components": sig.get("score_components")},
                            )
                            try:
                                if _env_bool("TRADING_LEDGER_ENABLED", True):

                                    async def _record_generated_event() -> None:
                                        from db.session import get_session
                                        from services.trading_ledger import record_signal_generated_event

                                        from db.priority import DBPriority

                                        async with get_session(
                                            priority=DBPriority.CRITICAL,
                                            label="signal_generated_ledger_write",
                                        ) as _ledger_session:
                                            await record_signal_generated_event(
                                                _ledger_session,
                                                sig,
                                                str(stored_signal_id),
                                            )
                                            await _ledger_session.commit()

                                    run_sync(_record_generated_event(), timeout=10.0)
                            except Exception as _ledger_err:
                                logger.debug(f"[ledger] SignalGenerated append failed: {_ledger_err}")
                            if _asset_name:
                                open_counts_by_asset[_asset_name] = int(open_counts_by_asset.get(_asset_name, 0) + 1)
                                open_counts_by_class[_asset_cls] = int(open_counts_by_class.get(_asset_cls, 0) + 1)
                            scored_signals_all.append(sig)
                            stored_signals.append(sig)
                            _cycle_cooldown.add(_asset_tf_key)
                            _cycle_asset_cooldown.add(_asset_name)
                            pipeline_stats["stored"] += 1
                            pipeline_stats["signal_created"] = int(pipeline_stats.get("signal_created", 0) or 0) + 1
                        else:
                            pipeline_stats["store_failed"] += 1
                    except Exception as e:
                        # Phase 19: an active-thesis dedup or a constraint race
                        # is a normal deduplication outcome, not a storage
                        # failure. Reuse the existing signal and never log it
                        # as a stack-trace error or count it under store_failed.
                        storage_outcome = classify_signal_store_error(e)
                        if storage_outcome in ("signal_reused", "signal_duplicate_blocked"):
                            pipeline_stats[storage_outcome] = int(pipeline_stats.get(storage_outcome, 0) or 0) + 1
                            logger.info(
                                "[engine] %s asset=%s direction=%s timeframe=%s score=%s fingerprint=%s (expected dedup, not a storage failure)",
                                storage_outcome,
                                sig.get("asset") or sig.get("symbol"),
                                sig.get("direction"),
                                sig.get("timeframe"),
                                sig.get("score"),
                                sig.get("fingerprint") or sig.get("signal_fingerprint"),
                            )
                        else:
                            pipeline_stats["store_failed"] += 1
                            pipeline_stats["signal_storage_unexpected_failure"] = (
                                int(pipeline_stats.get("signal_storage_unexpected_failure", 0) or 0) + 1
                            )
                            try:
                                _tp = sig.get("take_profit") or sig.get("targets") or []
                                _tp1 = _tp[0] if isinstance(_tp, (list, tuple)) and _tp else sig.get("tp1")
                            except Exception:
                                _tp1 = sig.get("tp1")
                            logger.exception(
                                "store_signal failed asset=%s direction=%s timeframe=%s score=%s fingerprint=%s entry=%s stop_loss=%s tp1=%s exception_type=%s message=%s",
                                sig.get("asset") or sig.get("symbol"),
                                sig.get("direction"),
                                sig.get("timeframe"),
                                sig.get("score"),
                                sig.get("fingerprint") or sig.get("signal_fingerprint"),
                                sig.get("entry"),
                                sig.get("stop_loss") or sig.get("stop"),
                                _tp1,
                                type(e).__name__,
                                str(e),
                            )

                # Always emit gate telemetry after each asset. Previously this
                # call lived inside the storage-exception branch, so a clean
                # zero-candidate run produced no explanation at all.
                _maybe_log_heatmap(asset, cycle_no, len(final_signals))

                # Legacy in-memory trade tracking used to mark a signal as
                # "open" immediately after storage.  That polluted portfolio
                # exposure and outcomes before Telegram delivery proof or entry
                # touch.  The proof-backed worker owns live lifecycle tracking.
                closed_trades = []
                if _env_bool("LEGACY_TRADE_TRACKER_ENABLED", False):
                    from core.trade_tracker import add_trade, update_trade_outcomes

                    for sig in stored_signals:
                        try:
                            add_trade(sig)
                        except Exception:
                            logger.exception("Failed to add trade for legacy tracking")
                    try:
                        closed_trades = update_trade_outcomes()
                    except Exception:
                        logger.exception("Legacy trade outcome update failed")
                else:
                    logger.debug("[lifecycle] legacy trade tracker disabled; awaiting delivery proof and entry touch")

                # Legacy outcome notifications remain available only when the
                # tracker is explicitly enabled.
                try:
                    if closed_trades:
                        logger.info(
                            f"[engine] {len(closed_trades)} trades closed: {[(t.symbol, t.outcome) for t in closed_trades]}"
                        )

                        # Notify users about trade outcomes
                        async def notify_users_about_outcomes():
                            """Send outcome notifications to users who received the signal."""
                            try:
                                from db.session import get_session
                                from db.models import SignalDelivery, User
                                from sqlalchemy import select
                                from db.pg_features import upsert_outcome

                                async with get_session() as session:
                                    for trade in closed_trades:
                                        try:
                                            # Persist outcome so Telegram outcome jobs can track + notify reliably.
                                            try:
                                                _sig_id = str(getattr(trade, "signal_id", "") or "")
                                                if _sig_id:
                                                    _raw_outcome = str(getattr(trade, "outcome", "") or "").lower()
                                                    _status = (
                                                        "tp"
                                                        if _raw_outcome.startswith("tp")
                                                        else (
                                                            "sl" if _raw_outcome == "sl" else _raw_outcome or "invalid"
                                                        )
                                                    )
                                                    _entry_t = getattr(trade, "entry_time", None)
                                                    _exit_t = getattr(trade, "exit_time", None)
                                                    _r = getattr(trade, "r_multiple", None)
                                                    _pct = getattr(trade, "pnl_pct", None)
                                                    _close_px = getattr(trade, "exit_price", None)
                                                    if _close_px is None:
                                                        _close_px = getattr(trade, "close_price", None)
                                                    await upsert_outcome(
                                                        session,
                                                        signal_id=_sig_id,
                                                        status=_status,
                                                        r_multiple=float(_r) if _r is not None else None,
                                                        percent=float(_pct) if _pct is not None else None,
                                                        opened_at=_entry_t,
                                                        closed_at=_exit_t,
                                                        meta={"close_price": _close_px}
                                                        if _close_px is not None
                                                        else None,
                                                    )
                                                    await session.commit()
                                            except Exception as _oc_persist_err:
                                                logger.debug(
                                                    f"Failed to persist outcome for signal {getattr(trade, 'signal_id', None)}: {_oc_persist_err}"
                                                )

                                            # Find users who received this signal
                                            result = await session.execute(
                                                select(SignalDelivery.user_id).where(
                                                    SignalDelivery.signal_id == trade.signal_id
                                                )
                                            )
                                            user_ids = [row[0] for row in result.fetchall()]
                                            # All recipients in one query, not one per user (28 Dec 2026).
                                            _recipients = {
                                                int(_uid): (_tg, _tier) for _uid, _tg, _tier in (
                                                    await session.execute(
                                                        select(User.id, User.telegram_user_id, User.tier).where(
                                                            User.id.in_(user_ids)
                                                        )
                                                    )
                                                ).all()
                                            } if user_ids else {}

                                            # Get user telegram IDs and send notifications
                                            for uid in user_ids:
                                                try:
                                                    user_row = _recipients.get(int(uid))
                                                    if user_row:
                                                        telegram_id, tier = user_row
                                                        # Format outcome message
                                                        emoji = (
                                                            "✅"
                                                            if trade.outcome in ("TP", "tp")
                                                            else "🛑"
                                                            if trade.outcome in ("SL", "sl")
                                                            else "⚠️"
                                                        )
                                                        r_str = (
                                                            f"{trade.r_multiple:.2f}R"
                                                            if hasattr(trade, "r_multiple") and trade.r_multiple
                                                            else ""
                                                        )
                                                        entry_val = getattr(trade, "entry_price", None)
                                                        if entry_val is None:
                                                            entry_val = getattr(trade, "entry", None)
                                                        close_val = getattr(trade, "exit_price", None)
                                                        if close_val is None:
                                                            close_val = getattr(trade, "close_price", None)
                                                        msg = (
                                                            f"{emoji} Signal Outcome\n\n"
                                                            f"Asset: {trade.symbol}\n"
                                                            f"Direction: {trade.direction.upper()}\n"
                                                            f"Outcome: {trade.outcome}\n"
                                                            f"R-Multiple: {r_str}\n"
                                                            f"Entry: {entry_val if entry_val is not None else 'N/A'}\n"
                                                            f"Close: {close_val if close_val is not None else 'N/A'}\n\n"
                                                            f"Ref: {trade.signal_id}"
                                                        )
                                                        try:
                                                            from signalrank_telegram.bot import application

                                                            if application and application.bot:
                                                                await application.bot.send_message(
                                                                    chat_id=telegram_id, text=msg
                                                                )
                                                        except Exception as e:
                                                            logger.debug(
                                                                f"Failed to send outcome notification to user {uid}: {e}"
                                                            )
                                                except Exception as e:
                                                    logger.debug(
                                                        f"Failed to process user {uid} for outcome notification: {e}"
                                                    )
                                        except Exception as e:
                                            logger.debug(
                                                f"Failed to notify users about outcome for signal {trade.signal_id}: {e}"
                                            )
                            except Exception as e:
                                logger.warning(f"Failed to send outcome notifications: {e}")

                        # main_loop is synchronous; run coroutine safely via run_sync.
                        try:
                            from utils.async_runner import run_sync as _run_sync
                            import asyncio as _asyncio

                            async def _notify_with_timeout() -> None:
                                await _asyncio.wait_for(notify_users_about_outcomes(), timeout=30.0)

                            # The outer bound also covers a cancellation that cannot complete.
                            _run_sync(_notify_with_timeout(), timeout=45.0)
                        except Exception:
                            pass

                except Exception:
                    logger.exception("Failed to update trade outcomes")

            except Exception:
                logger.exception(f"[engine] pipeline error for asset={asset}")
                continue
            finally:
                try:
                    _progress_score = _diagnostic_score(max_candidate_score)
                    _progress_absent_reason = (
                        _infer_max_score_absent_reason(pipeline_stats, market_fetch_error)
                        if max_candidate_score is None
                        else ""
                    )
                    logger.info(
                        "[engine] cycle_progress cycle=%s status=in_progress processed=%s/%s "
                        "market_data_assets=%s strategy_signals=%s strict_candidates=%s ml_passed=%s "
                        "ml_raw_max=%s ml_calibrated_max=%s ml_threshold_raw=%s max_score_pre_threshold=%s "
                        "final_signals=%s stored=%s max_score_absent_reason=%s",
                        cycle_no,
                        _asset_index,
                        cycle_assets,
                        usable_market_data_assets,
                        pipeline_stats.get("strategy_signals", 0),
                        pipeline_stats.get("strict_candidates", 0),
                        pipeline_stats.get("ml_passed", 0),
                        pipeline_stats.get("ml_raw_probability_max"),
                        pipeline_stats.get("ml_calibrated_probability_max"),
                        pipeline_stats.get("ml_threshold_raw"),
                        _progress_score,
                        pipeline_stats.get("final_signals", 0),
                        pipeline_stats.get("stored", 0),
                        _progress_absent_reason or "none",
                    )
                    _cycle_state.update(
                        {
                            "status": "pipeline_in_progress",
                            "assets_processed": int(_asset_index),
                            "market_data_assets": int(usable_market_data_assets),
                            "strategy_signals": int(pipeline_stats.get("strategy_signals", 0) or 0),
                            "strict_candidates": int(pipeline_stats.get("strict_candidates", 0) or 0),
                            "ml_passed": int(pipeline_stats.get("ml_passed", 0) or 0),
                            "ml_raw_probability_max": pipeline_stats.get("ml_raw_probability_max"),
                            "ml_calibrated_probability_max": pipeline_stats.get("ml_calibrated_probability_max"),
                            "ml_threshold_raw": pipeline_stats.get("ml_threshold_raw"),
                            "max_score_pre_threshold": _progress_score,
                            "final_signals": int(pipeline_stats.get("final_signals", 0) or 0),
                            "stored": int(pipeline_stats.get("stored", 0) or 0),
                            "max_score_absent_reason": _progress_absent_reason or None,
                        }
                    )
                    _publish_engine_cycle_state(_cycle_state)
                except Exception:
                    logger.debug("[engine] cycle progress checkpoint failed", exc_info=True)

        # DELIVERY PHASE
        delivery_mgr = TierDeliveryManager()

        if not scored_signals_all:
            logger.info("[delivery_skipped] reason=no_candidates candidate_count=0")
            _cycle_queue.mark_done(assets, signals_generated=0)
            if _env_bool("ENGINE_CYCLE_LOG", True):
                logger.info(f"[engine] batch_complete {_cycle_queue.round_progress} signals_this_batch=0 dispatched=0")
            # A batch without candidates used to start the next one at once, so
            # with providers failing fast the engine scanned every few seconds
            # (owner decision, 3 Nov 2026). Pause before the next batch.
            time.sleep(_empty_batch_sleep_seconds(cycle_sleep_seconds))
            continue

        try:
            user_ids = list(get_all_user_ids_compat() or [])
        except Exception:
            user_ids = []

        # ensure owners/admins included
        for _oid in OWNER_IDS or []:
            try:
                oid = int(_oid)
                if oid not in user_ids:
                    user_ids.append(oid)
            except Exception as e:
                logger.debug(f"[engine] Failed to parse user ID from OWNER_TELEGRAM_ID: {e}")
                pass
        for _aid in ADMIN_IDS or []:
            try:
                aid = int(_aid)
                if aid not in user_ids:
                    user_ids.append(aid)
            except Exception as e:
                logger.debug(f"[engine] Failed to parse user ID from ADMIN_IDS: {e}")
                pass

        # Deterministic delivery order is safety-critical. The primary owner
        # must not sit behind arbitrary database row order while a fresh
        # opportunity decays. A staging allowlist can restrict proof traffic
        # to a known Telegram ID without changing tier/profile logic.
        def _parse_delivery_ids(raw: str) -> list[int]:
            parsed: list[int] = []
            for part in str(raw or "").replace(";", ",").split(","):
                try:
                    value = int(part.strip())
                except (TypeError, ValueError):
                    continue
                if value > 0 and value not in parsed:
                    parsed.append(value)
            return parsed

        _allowlist = _parse_delivery_ids(os.getenv("DELIVERY_AUDIENCE_ALLOWLIST", ""))

        if str(os.getenv("APP_ENV", "") or "").strip().lower() == "production" and not _env_bool(
            "DELIVERY_AUDIENCE_RESTRICTION_MODE", False
        ):
            if _allowlist:
                logger.info(
                    "[delivery_audience] production allowlist is diagnostic-only; ordinary recipients remain enabled"
                )
            _allowlist = []
        if _allowlist:
            _allowed = set(_allowlist)
            user_ids = [int(uid) for uid in user_ids if int(uid) in _allowed]
            logger.info(
                "[engine] delivery audience allowlist active requested=%s matched=%s",
                len(_allowlist),
                len(user_ids),
            )

        _primary_ids = _parse_delivery_ids(os.getenv("OWNER_TELEGRAM_ID", ""))
        _primary = _primary_ids[0] if _primary_ids else None
        _deduped_ids: list[int] = []
        for _uid in user_ids:
            try:
                _uid_int = int(_uid)
            except (TypeError, ValueError):
                continue
            if _uid_int not in _deduped_ids:
                _deduped_ids.append(_uid_int)
        if _primary in _deduped_ids:
            _deduped_ids.remove(_primary)
            _deduped_ids.insert(0, _primary)
        user_ids = _deduped_ids

        logger.info(
            "[engine] delivery audience size=%s primary_owner_first=%s allowlist=%s",
            len(user_ids),
            bool(_primary and user_ids and user_ids[0] == _primary),
            bool(_allowlist),
        )
        if not user_ids:
            logger.warning("[engine] delivery audience is empty; no users eligible for dispatch")

        async def filter_non_duplicate_signals(user_id: int, signals: List[Dict]) -> List[Dict]:
            """
            Filter out signals that were already sent to this user.

            Prevents sending the same signal multiple times to the user.
            Uses SignalDelivery table to check (user_id, signal_id) pairs.

            Args:
                user_id: User ID
                signals: List of signal dicts to filter
                session: DB session

            Returns:
                List of signals that haven't been sent to this user yet
            """
            if not signals:
                return []

            signal_ids = [
                str(sig.get("signal_id") or sig.get("id") or "").strip()
                for sig in (signals or [])
                if (sig.get("signal_id") or sig.get("id"))
            ]
            if not signal_ids:
                return list(signals or [])

            try:
                from db.session import get_session, is_db_configured

                if not is_db_configured():
                    raise RuntimeError("DB not configured")
                from db.models import SignalDelivery, User
                from sqlalchemy import select

                async with get_session(
                    priority="interactive",
                    label="delivery_duplicate_filter",
                    timeout_seconds=max(3.0, _env_float("DELIVERY_DEDUP_TIMEOUT_SECONDS", 12.0)),
                ) as session:
                    user_row = (
                        await session.execute(select(User.id).where(User.telegram_user_id == int(user_id)).limit(1))
                    ).first()
                    if not user_row:
                        return list(signals or [])
                    result = await session.execute(
                        select(SignalDelivery.signal_id).where(
                            SignalDelivery.user_id == int(user_row[0]),
                            SignalDelivery.signal_id.in_(signal_ids),
                        )
                    )
                    already_sent = {str(row[0]) for row in (result.fetchall() or []) if row and row[0]}

                if already_sent:
                    new_signals = [
                        s for s in signals if str(s.get("signal_id") or s.get("id") or "").strip() not in already_sent
                    ]
                else:
                    new_signals = list(signals or [])

                if len(new_signals) < len(signals):
                    logger.info(
                        "[engine] Filtered duplicate signals for user %s: %s -> %s (skipped %s duplicates)",
                        user_id,
                        len(signals),
                        len(new_signals),
                        len(signals) - len(new_signals),
                    )
                return new_signals
            except Exception as e:
                logger.warning(f"[engine] Failed to filter duplicates for user {user_id}: {e}")
                # Redis fallback: use best-effort in-memory/redis delivery cache.
                try:
                    from core.redis_state import get_delivered_signals_sync

                    delivered = await asyncio.to_thread(get_delivered_signals_sync, int(user_id))
                    delivered = {str(x) for x in (delivered or set()) if x}
                    if delivered:
                        return [
                            s
                            for s in (signals or [])
                            if str(s.get("signal_id") or s.get("id") or "").strip() not in delivered
                        ]
                except Exception as redis_err:
                    logger.debug("[engine] Redis fallback dedupe failed for user %s: %s", user_id, redis_err)
                # Delivery idempotency is safety-critical. If both durable and
                # cache checks are unavailable, block this user's batch and let
                # the next cycle/reconciliation retry it.
                logger.error(
                    "[engine] duplicate evidence unavailable for user %s; blocking delivery batch",
                    user_id,
                )
                return []

        async def deliver_all(
            scored_signals_all=tuple(dict(signal) for signal in scored_signals_all),
            user_ids=tuple(user_ids),
            pipeline_stats=pipeline_stats,
        ):
            # The scanner continues while this coroutine runs. Bind this
            # cycle's payload and telemetry before its next loop iteration.
            dispatched_count = 0
            skipped_daily_limit = 0
            skipped_no_eligible_signals = 0
            users_seen = 0
            delivery_skip_reasons = pipeline_stats.setdefault("delivery_skip_reasons", {})

            def _delivery_skip(reason: Any, amount: int = 1) -> None:
                key = _compact_reason(reason, max_len=72)
                delivery_skip_reasons[key] = int(delivery_skip_reasons.get(key, 0) or 0) + max(1, int(amount or 1))

            # session management adapted to your codebase
            try:
                from db.session import get_session
            except Exception:
                get_session = None

            # Pre-filter stale signals ONCE before the per-user loop.
            # Without this, each stale signal gets logged N times (once per user).
            # P7: Batch-fetch live prices for all unique assets in one concurrent
            # gather instead of one blocking HTTP call per signal.
            _live_price_cache: dict[str, float | None] = {}
            _live_quote_cache: dict[str, Any] = {}
            try:
                from engine.delivery_freshness import fetch_trusted_live_quote

                _unique_assets = list(
                    {str(_s.get("asset") or "").upper() for _s in scored_signals_all if _s.get("asset")}
                )
                if _unique_assets:
                    _price_tasks = [
                        asyncio.wait_for(
                            fetch_trusted_live_quote(_a),
                            timeout=max(1.0, _env_float("FINAL_SEND_LIVE_PRICE_TIMEOUT_SECONDS", 4.0) + 1.0),
                        )
                        for _a in _unique_assets
                    ]
                    _price_results = await asyncio.gather(*_price_tasks, return_exceptions=True)
                    for _a, _quote in zip(_unique_assets, _price_results):
                        _mid = getattr(_quote, "mid", None)
                        if _mid is not None and float(_mid) > 0:
                            _live_price_cache[_a] = float(_mid)
                            _live_quote_cache[_a] = _quote
                        else:
                            _live_price_cache[_a] = None
                            if isinstance(_quote, Exception):
                                logger.debug("[engine] trusted quote prefetch failed for %s: %s", _a, _quote)
                    logger.info(
                        "[engine] batch trusted-quote prefetch: assets=%d cached=%d",
                        len(_unique_assets),
                        sum(1 for v in _live_price_cache.values() if v is not None),
                    )
            except Exception as _pf_err:
                logger.debug("[engine] trusted quote prefetch failed, continuing fail-closed: %s", _pf_err)

            _fresh_scored_signals: list = []
            try:
                from engine.delivery_prefilter import analytical_age_expired, prefilter_delivery_candidate

                for _sig in scored_signals_all:
                    try:
                        _asset_key = str(_sig.get("asset") or "").upper()
                        _cached_px = _live_price_cache.get(_asset_key)
                        _result = await prefilter_delivery_candidate(_sig, _live_quote_cache.get(_asset_key))
                        _fresh, _reason, _price = _result.ok, _result.reason, _result.live_price
                        if _fresh:
                            # Store the confirmed live price so downstream steps
                            # (dispatch_signals / _check_entry_status) can reuse
                            # it without making another HTTP call.
                            if _price and _price > 0:
                                _sig["current_price"] = _price
                            elif _cached_px and _cached_px > 0:
                                _sig["current_price"] = _cached_px
                            _quote = _live_quote_cache.get(str(_sig.get("asset") or "").upper())
                            if _quote is not None:
                                _sig["pre_delivery_quote_provider"] = getattr(_quote, "provider", None)
                                _sig["pre_delivery_quote_request_id"] = getattr(_quote, "request_id", None)
                                _sig["pre_delivery_quote_source_age_ms"] = getattr(_quote, "source_age_ms", None)
                            _fresh_scored_signals.append(_sig)
                        else:
                            _delivery_skip(f"shared_prefilter:{_reason}")
                            logger.info(
                                f"[engine] Stale signal dropped — {_sig.get('asset')} "
                                f"{_sig.get('timeframe')}: {_reason}"
                            )
                            # Never rebase only entry/SL/TP while preserving an old
                            # score and strategy decision.  Record the blocked
                            # opportunity for shadow learning, then expire it.
                            try:
                                from engine.rejection_learning import schedule_rejected_signal_learning

                                _asset_key = str(_sig.get("asset") or "").upper()
                                schedule_rejected_signal_learning(
                                    _sig,
                                    reason=str(_reason),
                                    rejection_type="stale_pre_delivery",
                                    live_price=float(_price or 0.0) or None,
                                    quote=_live_quote_cache.get(_asset_key),
                                    extra_features={"delivery_stage": "engine_prefilter"},
                                )
                            except Exception as _learn_err:
                                logger.debug("[rejection_learning] schedule failed: %s", _learn_err)
                            logger.info(
                                "[engine] stale candidate retained for shadow learning only asset=%s tf=%s",
                                _sig.get("asset"),
                                _sig.get("timeframe"),
                            )
                            # Only analytical age expiry changes the signal. A
                            # temporary quote failure or delivery expiry leaves
                            # monitoring and outcome authority intact.
                            try:
                                _sig_id = _sig.get("signal_id") or _sig.get("id")
                                if _sig_id and get_session is not None and analytical_age_expired(_reason):
                                    from db.pg_features import expire_signal
                                    async with get_session() as _es:
                                        await expire_signal(_es, str(_sig_id))
                                        await _es.commit()
                            except Exception as _exp_err:
                                logger.debug(f"[engine] Could not update DB for dropped signal: {_exp_err}")
                    except Exception as _prefilter_err:
                        _delivery_skip("shared_prefilter:error")
                        logger.warning("[engine] shared delivery prefilter failed closed error_type=%s", type(_prefilter_err).__name__)
            except Exception as _prefilter_err:
                _delivery_skip("shared_prefilter:unavailable", len(scored_signals_all))
                logger.warning("[engine] shared delivery prefilter unavailable error_type=%s", type(_prefilter_err).__name__)
                _fresh_scored_signals = []

            if not _fresh_scored_signals:
                logger.info("[engine] delivery skipped before audience lookup: no qualified opportunities reasons=%s", delivery_skip_reasons)
                return 0

            # Correlation governance: keep only the strongest signal per
            # correlation cluster/timeframe to reduce compounding exposure.
            try:
                _corr_enabled = _env_bool("FEATURE_SIGNAL_CORRELATION_FILTER_ENABLED", True)
                _corr_mode = (
                    str(os.getenv("CORRELATION_FILTER_MODE", "best_per_cluster") or "best_per_cluster").strip().lower()
                )
                if _corr_enabled and _corr_mode == "best_per_cluster":
                    from engine.correlation_filter import select_best_per_cluster

                    _before = len(_fresh_scored_signals)
                    _fresh_scored_signals = select_best_per_cluster(_fresh_scored_signals)
                    _after = len(_fresh_scored_signals)
                    if _after < _before:
                        logger.info("[engine] correlation filter reduced signals: before=%s after=%s", _before, _after)
            except Exception as _corr_err:
                logger.debug("[engine] correlation filter skipped: %s", _corr_err)

            for user_id in user_ids:
                try:
                    users_seen += 1
                    from signalrank_telegram.access import resolve_user_tier

                    user_tier = "free"
                    try:
                        user_tier = resolve_user_tier(user_id).lower()
                    except Exception as e:
                        logger.debug(f"[engine] Failed to resolve user tier for user {user_id}: {e}")
                        user_tier = "free"

                    # One authoritative account gate is shared with retries
                    # and notification senders. It never requires owner approval.
                    from db.session import get_session as _get_auth_session
                    from services.delivery_authorization import authorize_signal_delivery

                    async with _get_auth_session(
                        priority="interactive",
                        label="delivery_authorization",
                        timeout_seconds=max(3.0, _env_float("DELIVERY_AUTH_TIMEOUT_SECONDS", 12.0)),
                    ) as _auth_session:
                        _authorization = await authorize_signal_delivery(
                            _auth_session,
                            telegram_user_id=int(user_id),
                            enforce_daily_limit=False,
                        )
                    if not _authorization.allowed:
                        logger.info(
                            "[delivery_authorization_denied] user=%s code=%s",
                            user_id,
                            _authorization.code,
                        )
                        _delivery_skip(f"authorization:{_authorization.code.lower()}")
                        continue
                    user_tier = _authorization.tier

                    # Check daily limit
                    from core.tier_constants import TIER_DAILY_LIMITS
                    from db.session import get_session as _get_limit_session
                    from db.pg_features import count_signals_sent_today

                    signals_sent_today = 0
                    try:
                        async with _get_limit_session(
                            priority="interactive",
                            label="delivery_daily_limit",
                            timeout_seconds=max(3.0, _env_float("DELIVERY_DAILY_LIMIT_TIMEOUT_SECONDS", 12.0)),
                        ) as _ls:
                            signals_sent_today = int(await count_signals_sent_today(_ls, int(user_id)))
                            await _ls.commit()
                    except Exception as _dl_err:
                        logger.warning(
                            "[engine] DB daily-limit count failed for user=%s: %s",
                            user_id,
                            _dl_err,
                        )
                        from core.env import runtime_environment_name as _runtime_environment_name

                        _limit_fail_closed = _env_bool(
                            "DELIVERY_LIMIT_FAIL_CLOSED",
                            _runtime_environment_name("dev") == "production",
                        )
                        if _limit_fail_closed:
                            _delivery_skip("daily_limit_unavailable")
                            continue
                        signals_sent_today = 0

                    daily_limit = TIER_DAILY_LIMITS.get(
                        user_tier,
                        TIER_DAILY_LIMITS.get("free", 3),
                    )

                    if signals_sent_today >= daily_limit:
                        logger.info(f"[engine] daily limit reached for user={user_id} tier={user_tier}")
                        skipped_daily_limit += 1
                        _delivery_skip("daily_limit")
                        continue

                    user_trade_prefs = None
                    try:
                        from services.user_intelligence import (
                            get_user_trading_preferences as _get_user_trading_preferences,
                        )

                        async with _get_limit_session(
                            priority="interactive",
                            label="delivery_profile_load",
                            timeout_seconds=max(3.0, _env_float("DELIVERY_PROFILE_TIMEOUT_SECONDS", 12.0)),
                        ) as _profile_session:
                            user_trade_prefs = await _get_user_trading_preferences(
                                _profile_session,
                                int(user_id),
                            )
                        logger.info(
                            "[engine_profile_load] user=%s tier=%s profile=%s risk=%s assets=%s preferred=%s blocked=%s sessions=%s execution=%s",
                            user_id,
                            user_tier,
                            getattr(user_trade_prefs, "trade_profile", "all"),
                            getattr(user_trade_prefs, "risk_profile", "balanced"),
                            ",".join(getattr(user_trade_prefs, "asset_classes", ()) or ()),
                            ",".join(getattr(user_trade_prefs, "preferred_assets", ()) or ()),
                            ",".join(getattr(user_trade_prefs, "blocked_assets", ()) or ()),
                            ",".join(getattr(user_trade_prefs, "sessions", ()) or ()),
                            getattr(user_trade_prefs, "execution_mode", "manual"),
                        )
                    except Exception as _profile_err:
                        logger.warning(
                            "[engine] trading preference lookup failed user=%s: %s",
                            user_id,
                            _profile_err,
                        )
                        from core.env import runtime_environment_name as _runtime_environment_name

                        _profile_fail_closed = _env_bool(
                            "PROFILE_POLICY_FAIL_CLOSED",
                            _runtime_environment_name("dev") == "production",
                        )
                        if _profile_fail_closed:
                            _delivery_skip("profile_policy_unavailable")
                            continue

                    # A user's explicit daily cap can only tighten the tier cap.
                    # It may never expand entitlements supplied by the billing tier.
                    if (
                        user_trade_prefs is not None
                        and getattr(user_trade_prefs, "max_signals_per_day", None) is not None
                    ):
                        try:
                            preference_limit = max(0, int(user_trade_prefs.max_signals_per_day))
                            daily_limit = min(int(daily_limit), preference_limit)
                        except Exception:
                            pass
                    if signals_sent_today >= int(daily_limit):
                        logger.info(
                            "[engine] personalized daily limit reached user=%s tier=%s limit=%s",
                            user_id,
                            user_tier,
                            daily_limit,
                        )
                        skipped_daily_limit += 1
                        _delivery_skip("personalized_daily_limit")
                        continue

                    if user_trade_prefs is not None:
                        profile_daily_limit = getattr(user_trade_prefs, "max_signals_per_day", None)
                        if profile_daily_limit not in (None, 0):
                            daily_limit = min(int(daily_limit), max(1, int(profile_daily_limit)))
                        if signals_sent_today >= daily_limit:
                            logger.info(
                                "[engine] profile daily limit reached user=%s sent=%s limit=%s",
                                user_id,
                                signals_sent_today,
                                daily_limit,
                            )
                            skipped_daily_limit += 1
                            _delivery_skip("profile_daily_limit")
                            continue

                    user_signals = []
                    for _source_sig in _fresh_scored_signals:
                        # Per-user copies prevent one user's profile metadata or
                        # price adjustment from leaking into another user's batch.
                        sig = dict(_source_sig or {})
                        if signals_sent_today + len(user_signals) >= daily_limit:
                            break

                        try:
                            from engine.price_validator import (
                                is_signal_fresh,
                                validate_price_drift,
                                check_sl_tp_hit,
                            )

                            # Check signal freshness
                            is_fresh, fresh_reason = is_signal_fresh(sig)
                            if not is_fresh:
                                _delivery_skip(f"freshness:{fresh_reason}")
                                logger.info(f"[engine] Skipping stale signal for {sig.get('asset')}: {fresh_reason}")
                                continue

                            # Use pre-fetched cycle cache only (no blocking HTTP calls here)
                            asset = sig.get("asset")
                            current_price = _live_price_cache.get(str(asset or ""))
                            if current_price is None:
                                try:
                                    current_price = (
                                        float(sig.get("current_price"))
                                        if sig.get("current_price") is not None
                                        else None
                                    )
                                except Exception:
                                    current_price = None

                            if current_price is None:
                                logger.debug(f"[engine] No cached current price for {asset}, using signal as-is")
                            else:
                                current_price = float(current_price)
                                # Check if SL/TP already hit
                                should_skip, skip_reason = check_sl_tp_hit(sig, current_price)
                                if should_skip:
                                    _delivery_skip(f"opportunity_consumed:{skip_reason}")
                                    logger.info(f"[engine] Skipping signal for {asset}: {skip_reason}")
                                    continue

                                # Validate price drift and update if needed
                                is_valid, drift_reason, updated_sig = validate_price_drift(sig, current_price)
                                if updated_sig:
                                    logger.info(f"[engine] Updated signal prices for {asset}: {drift_reason}")
                                    sig = updated_sig
                                    sig["price_updated"] = True
                                else:
                                    sig["price_updated"] = False
                                    if not is_valid:
                                        _delivery_skip(f"price_drift:{drift_reason}")
                                        logger.info(
                                            "[engine] price-drift skip user=%s asset=%s reason=%s",
                                            user_id,
                                            asset,
                                            drift_reason,
                                        )
                                        continue
                                sig["current_price"] = current_price
                        except Exception as e:
                            _delivery_skip("price_validation_error")
                            logger.warning(f"[engine] Price validation failed for signal: {e}")
                            from core.env import runtime_environment_name as _runtime_environment_name

                            if _env_bool(
                                "DELIVERY_PRICE_VALIDATION_FAIL_CLOSED",
                                _runtime_environment_name("dev") == "production",
                            ):
                                continue
                            # Non-production operators may explicitly allow diagnostic
                            # delivery even when live price validation is unavailable.

                        # Match the candidate to the user's trader profile before calling
                        # Telegram dispatch. PAPER/QA ML-recovery observations are an
                        # operator diagnostic stream, so an actual OWNER/ADMIN recipient
                        # must not lose that evidence merely because their personal
                        # day/swing/scalp profile excludes the candidate timeframe.
                        _operator_recovery = False
                        try:
                            from signalrank_telegram.tier_delivery import (
                                operator_recovery_observation as _operator_recovery_observation,
                            )

                            _operator_recovery = _operator_recovery_observation(
                                sig,
                                user_tier,
                                telegram_user_id=int(user_id),
                            )
                        except Exception:
                            _operator_recovery = False

                        if user_trade_prefs is not None and not _operator_recovery:
                            try:
                                from services.trade_profiles import infer_trade_profile as _infer_trade_profile
                                from services.user_intelligence import (
                                    signal_matches_preferences as _signal_matches_preferences,
                                )

                                pref_ok, pref_reason = _signal_matches_preferences(sig, user_trade_prefs)
                                if not pref_ok:
                                    _delivery_skip(f"profile:{pref_reason}")
                                    logger.info(
                                        "[engine] profile/preference skip user=%s profile=%s asset=%s tf=%s signal_profile=%s reason=%s",
                                        user_id,
                                        getattr(user_trade_prefs, "trade_profile", "all"),
                                        sig.get("asset"),
                                        sig.get("timeframe"),
                                        _infer_trade_profile(sig),
                                        pref_reason,
                                    )
                                    continue
                                from services.user_intelligence import (
                                    personalize_signal_for_preferences as _personalize_signal,
                                )

                                sig = _personalize_signal(sig, user_trade_prefs)
                            except Exception as _pref_err:
                                logger.warning(
                                    "[engine] preference filter failed user=%s asset=%s err=%s",
                                    user_id,
                                    sig.get("asset"),
                                    _pref_err,
                                )
                                from core.env import runtime_environment_name as _runtime_environment_name

                                if _env_bool(
                                    "PROFILE_POLICY_FAIL_CLOSED",
                                    _runtime_environment_name("dev") == "production",
                                ):
                                    _delivery_skip("profile_filter_error")
                                    continue

                        if _operator_recovery:
                            sig["delivery_profile_verified"] = True
                            sig["delivery_user_profile"] = "operator_recovery"
                            sig["delivery_risk_profile"] = str(
                                getattr(user_trade_prefs, "risk_profile", "balanced")
                                if user_trade_prefs is not None
                                else "balanced"
                            )
                            sig["delivery_execution_mode"] = "paper"
                            logger.info(
                                "[engine] operator recovery profile bypass user=%s tier=%s asset=%s tf=%s",
                                user_id,
                                user_tier,
                                sig.get("asset"),
                                sig.get("timeframe"),
                            )

                        # Robust eligibility check with logging
                        try:
                            delivery_score = _signal_display_score(sig)
                            eligible = delivery_mgr.should_send_signal(user_tier, delivery_score, user_id=user_id)
                            logger.info(
                                "[engine] eligibility user=%s tier=%s score=%s eligible=%s profile=%s asset=%s tf=%s",
                                user_id,
                                user_tier,
                                delivery_score,
                                eligible,
                                getattr(user_trade_prefs, "trade_profile", "all")
                                if user_trade_prefs is not None
                                else "all",
                                sig.get("asset"),
                                sig.get("timeframe"),
                            )
                            if eligible:
                                if user_trade_prefs is not None and not _operator_recovery:
                                    try:
                                        sig["delivery_user_profile"] = str(
                                            getattr(user_trade_prefs, "trade_profile", "all") or "all"
                                        )
                                        sig["delivery_risk_profile"] = str(
                                            getattr(user_trade_prefs, "risk_profile", "balanced") or "balanced"
                                        )
                                        sig["delivery_execution_mode"] = str(
                                            getattr(user_trade_prefs, "execution_mode", "manual") or "manual"
                                        )
                                        sig["delivery_asset_classes"] = tuple(
                                            getattr(user_trade_prefs, "asset_classes", ()) or ()
                                        )
                                        sig["delivery_preferred_assets"] = tuple(
                                            getattr(user_trade_prefs, "preferred_assets", ()) or ()
                                        )
                                        sig["delivery_blocked_assets"] = tuple(
                                            getattr(user_trade_prefs, "blocked_assets", ()) or ()
                                        )
                                        sig["delivery_preferred_timeframes"] = tuple(
                                            getattr(user_trade_prefs, "preferred_timeframes", ()) or ()
                                        )
                                        sig["delivery_preferred_strategies"] = tuple(
                                            getattr(user_trade_prefs, "preferred_strategies", ()) or ()
                                        )
                                        sig["delivery_sessions"] = tuple(
                                            getattr(user_trade_prefs, "sessions", ()) or ()
                                        )
                                        sig["delivery_notification_style"] = str(
                                            getattr(user_trade_prefs, "notification_style", "normal") or "normal"
                                        )
                                        sig["delivery_profile_verified"] = True
                                    except Exception:
                                        pass
                                user_signals.append(sig)
                            else:
                                _delivery_skip(f"score_gate:{user_tier}")
                        except Exception as e:
                            _delivery_skip("eligibility_error")
                            logger.warning(f"[engine] Failed to check signal eligibility for user {user_id}: {e}")
                            pass

                    # ── Dispatch block (OUTSIDE the per-signal loop) ───────────────────
                    # Collect ALL eligible signals first, then dispatch once per user.
                    # Previously this block was inside the for-sig loop which caused:
                    #   1. dispatch called once per eligible signal (not once per user)
                    #   2. daily-limit counter never updated between dispatches
                    #   3. `continue` skipped to next sig instead of next user
                    if not user_signals:
                        skipped_no_eligible_signals += 1
                        _delivery_skip("user_no_candidates_after_filters")
                        continue

                    # Filter out signals already sent to this user (prevent duplicates)
                    user_signals = await filter_non_duplicate_signals(user_id, user_signals)
                    user_signals.sort(
                        key=lambda item: float(
                            item.get("personalized_rank_score")
                            or item.get("score_calibrated")
                            or item.get("score_final")
                            or item.get("score")
                            or 0.0
                        ),
                        reverse=True,
                    )
                    remaining_profile_capacity = max(0, int(daily_limit) - int(signals_sent_today))
                    if remaining_profile_capacity:
                        user_signals = user_signals[:remaining_profile_capacity]
                    else:
                        user_signals = []
                    if not user_signals:
                        logger.debug(f"[engine] All signals already sent to user {user_id}, skipping dispatch")
                        skipped_no_eligible_signals += 1
                        _delivery_skip("already_delivered")
                        continue

                    if DRY_RUN:
                        for msg in user_signals:
                            print(f"[DRY RUN][{user_tier}] {msg}")
                        dispatched_count += 1
                    else:
                        # Delivery must never hold the engine hostage. A single
                        # slow Telegram/API/DB path used to keep deliver_all()
                        # blocked until DELIVER_ALL_TIMEOUT_SECONDS, which made
                        # signals stale and caused later store_signal calls to
                        # time out. Keep dispatch per-user bounded and continue.
                        try:
                            _user_timeout = float(_env_float("DELIVERY_USER_TIMEOUT_SECONDS", 20.0))
                        except Exception:
                            _user_timeout = 20.0
                        try:
                            # Import lazily so the market engine remains usable in
                            # diagnostics/tests even when Telegram scheduler extras are absent.
                            from signalrank_telegram.bot import dispatch_signals_async

                            # Canonical dispatch contract: sent_count = await dispatch_signals_async
                            sent_count = await asyncio.wait_for(
                                dispatch_signals_async(user_signals, user_id=user_id),
                                timeout=max(3.0, float(_user_timeout)),
                            )
                        except asyncio.TimeoutError:
                            sent_count = 0
                            logger.warning(
                                "[engine] dispatch user timeout user=%s tier=%s candidates=%s timeout=%.1fs",
                                user_id,
                                user_tier,
                                len(user_signals),
                                max(3.0, float(_user_timeout)),
                            )
                            _delivery_skip("dispatch_user_timeout")
                        except Exception as _dispatch_err:
                            sent_count = 0
                            logger.warning(
                                "[engine] dispatch user failed user=%s tier=%s candidates=%s err=%s",
                                user_id,
                                user_tier,
                                len(user_signals),
                                _dispatch_err,
                            )
                            _delivery_skip("dispatch_user_error")
                        sent_count = int(sent_count or 0)
                        if sent_count > 0:
                            dispatched_count += 1
                        else:
                            logger.info(
                                "[engine] dispatch produced no Telegram sends user=%s tier=%s candidates=%s profile=%s",
                                user_id,
                                user_tier,
                                len(user_signals),
                                getattr(user_trade_prefs, "trade_profile", "unknown")
                                if user_trade_prefs is not None
                                else "unknown",
                            )
                            skipped_no_eligible_signals += 1
                            _delivery_skip("dispatch_returned_zero")
                except Exception:
                    _delivery_skip("per_user_exception")
                    logger.exception("deliver_all per-user failed")
            logger.info(
                "[engine] delivery summary: users_seen=%s users_dispatched=%s skipped_daily_limit=%s skipped_no_eligible=%s reasons=%s",
                users_seen,
                dispatched_count,
                skipped_daily_limit,
                skipped_no_eligible_signals,
                dict(sorted(delivery_skip_reasons.items(), key=lambda item: int(item[1]), reverse=True)[:12]),
            )
            return dispatched_count

        try:
            # Scale-safe delivery mode. The engine's job is to find/store fresh
            # opportunities. Telegram fanout is network-bound and must not hold
            # the scanner hostage, especially as users grow. In background mode,
            # deliver_all is submitted to the shared async worker loop and this
            # engine cycle continues immediately. Disable only for local debugging.
            if _env_bool("ENGINE_DELIVERY_ASYNC_FANOUT", True):
                try:
                    from utils.async_runner import submit_background_coro

                    try:
                        from core.redis_state import state as _delivery_state

                        _lock_key = "engine_delivery_fanout:active"
                        _lock_ttl = max(120, int(_env_float("ENGINE_DELIVERY_FANOUT_LOCK_SECONDS", 600)))
                        if _delivery_state.cache_get_sync(_lock_key):
                            dispatched = 0
                            logger.info(
                                "[engine] delivery fanout already active; skip scheduling candidates=%s",
                                len(scored_signals_all or []),
                            )
                        else:
                            _lock_token = uuid.uuid4().hex
                            _delivery_state.cache_set_sync(_lock_key, _lock_token, ex=_lock_ttl)

                            async def _deliver_all_with_lock_release(
                                _deliver=deliver_all,
                                _delivery_state=_delivery_state,
                                _lock_key=_lock_key,
                                _lock_token=_lock_token,
                            ):
                                try:
                                    return await _deliver()
                                finally:
                                    try:
                                        released = await _delivery_state.cache_delete_if_value(_lock_key, _lock_token)
                                        logger.info("[engine] delivery fanout lock released=%s", released)
                                    except Exception as _release_err:
                                        logger.warning("[engine] delivery fanout lock release failed: %s", _release_err)

                            submit_background_coro(_deliver_all_with_lock_release(), label="engine_deliver_all")
                            dispatched = 0
                            try:
                                _redis_diag = _delivery_state.redis_diagnostics_sync()
                            except Exception as _redis_diag_err:
                                _redis_diag = {"error": str(_redis_diag_err)}
                            logger.info(
                                "[engine] delivery fanout scheduled background=true candidates=%s ttl=%ss redis_source=%s separate_delivery=%s connected=%s",
                                len(scored_signals_all or []),
                                _lock_ttl,
                                _redis_diag.get("active_source") or _redis_diag.get("connected_source"),
                                _redis_diag.get("using_separate_delivery_redis"),
                                _redis_diag.get("connected"),
                            )
                    except Exception:
                        submit_background_coro(deliver_all(), label="engine_deliver_all")
                        dispatched = 0
                        logger.info(
                            "[engine] delivery fanout scheduled background=true candidates=%s",
                            len(scored_signals_all or []),
                        )
                except Exception:
                    logger.exception("deliver_all background scheduling failed; falling back to bounded sync")
                    dispatched = run_sync(
                        deliver_all(), timeout=float(_env_float("DELIVER_ALL_TIMEOUT_SECONDS", 120.0))
                    )
            else:
                # Debug/single-user mode only. For production scale keep async fanout enabled.
                dispatched = run_sync(deliver_all(), timeout=float(_env_float("DELIVER_ALL_TIMEOUT_SECONDS", 120.0)))
        except Exception:
            logger.exception("deliver_all failed")
            dispatched = 0

        # Record this batch as processed and update round stats.
        _cycle_queue.mark_done(assets, signals_generated=len(scored_signals_all))
        if _env_bool("ENGINE_CYCLE_LOG", True):
            logger.info(
                f"[engine] batch_complete {_cycle_queue.round_progress} "
                f"signals_this_batch={len(scored_signals_all)} dispatched={dispatched}"
            )
        if cycle_no % 10 == 0:
            try:
                signal_analytics.flush()
            except Exception:
                logger.exception("analytics flush failed")

        # Automated analyst: trigger Gemini audit when many strict candidates were rejected
        try:
            if str(os.getenv("AUTO_ANALYST_ENABLED", "1")).strip().lower() in {"1", "true", "yes"}:
                try:
                    sc_count = int(pipeline_stats.get("strict_candidates", 0) or 0)
                    fs_count = int(pipeline_stats.get("final_signals", 0) or 0)
                    if sc_count > 0 and sc_count > fs_count:
                        try:
                            from services.automated_analyst import run_automated_audit

                            # Best-effort synchronous call with timeout so the engine isn't blocked long
                            try:
                                run_sync(run_automated_audit(cycle_no, sc_count, fs_count), timeout=60.0)
                            except Exception:
                                # swallow - non-critical
                                logger.debug("[engine] automated analyst call failed or timed out", exc_info=True)
                        except Exception:
                            logger.debug("[engine] failed to import automated_analyst", exc_info=True)
                except Exception:
                    logger.debug("[engine] automated analyst check failed", exc_info=True)
        except Exception:
            pass

        try:
            pipeline_stats["quality_rejected_top"] = _top_cycle_reasons(pipeline_stats, "quality_rejected_reasons")
            pipeline_stats["advanced_filter_top"] = _top_cycle_reasons(pipeline_stats, "advanced_filter_reasons")
            pipeline_stats["risk_failed_top"] = _top_cycle_reasons(pipeline_stats, "risk_failed_reasons")
            pipeline_stats["score_rejected_top"] = _top_cycle_reasons(pipeline_stats, "score_rejected_reasons")
            pipeline_stats["invalid_tp_top"] = _top_cycle_reasons(pipeline_stats, "invalid_tp_reasons")
            pipeline_stats["market_data_failure_top"] = _top_cycle_reasons(
                pipeline_stats, "market_data_failure_reasons"
            )
            if int(pipeline_stats.get("quality_rejected") or 0) or int(
                pipeline_stats.get("advanced_filter_failed") or 0
            ):
                logger.info(
                    "[engine][final_gate_audit] cycle=%s quality=%s advanced=%s risk=%s score=%s invalid_tp=%s data=%s",
                    cycle_no,
                    pipeline_stats.get("quality_rejected_top"),
                    pipeline_stats.get("advanced_filter_top"),
                    pipeline_stats.get("risk_failed_top"),
                    pipeline_stats.get("score_rejected_top"),
                    pipeline_stats.get("invalid_tp_top"),
                    pipeline_stats.get("market_data_failure_top"),
                )
        except Exception:
            logger.debug("[engine] final gate audit summary failed", exc_info=True)

        # cycle logging
        if _env_bool("ENGINE_CYCLE_LOG", True):
            try:
                top_score_raw = max((_signal_display_score(s) for s in scored_signals_all), default=None)
                if top_score_raw is None:
                    top_score_raw = max_candidate_score
                top_score = _diagnostic_score(top_score_raw)
                max_candidate_score_display = _diagnostic_score(max_candidate_score)
                score_absent_reason = (
                    _infer_max_score_absent_reason(pipeline_stats, market_fetch_error) if top_score_raw is None else ""
                )
                if _env_bool("ENGINE_PIPELINE_DEBUG", True):
                    stats_str = " ".join([f"{k}={v}" for k, v in pipeline_stats.items()])
                else:
                    stats_str = ""
                if score_absent_reason:
                    stats_str = f"{stats_str} max_score_absent_reason={score_absent_reason}".strip()
                print(
                    f"[engine] cycle={cycle_no} status=completed assets={cycle_assets} generated_signals={len(scored_signals_all)} "
                    f"max_score={top_score} max_score_pre_threshold={max_candidate_score_display} "
                    f"max_score_raw={top_score_raw} max_score_raw_pre_threshold={max_candidate_score} {stats_str}",
                    flush=True,
                )
            except Exception as e:
                logger.debug(f"[engine] Failed to print analytics stats: {e}")
                pass

        # ── Anti-stagnation: stamp last_analyzed_at for managed assets ────────
        # Only DB-pinned assets need the timestamp; env/discovered assets are
        # excluded so the managed_assets table stays minimal.
        try:
            _cycle_top_raw = max((_signal_display_score(s) for s in scored_signals_all), default=None)
            if _cycle_top_raw is None:
                _cycle_top_raw = max_candidate_score
            _score_absent_reason = (
                _infer_max_score_absent_reason(pipeline_stats, market_fetch_error) if _cycle_top_raw is None else ""
            )
            _cycle_state.update(
                {
                    "status": "completed",
                    "completed_at": datetime.now(timezone.utc).isoformat(),
                    "duration_ms": int((time.monotonic() - cycle_started_monotonic) * 1000),
                    "generated_signals": int(len(scored_signals_all or [])),
                    "dispatched": int(dispatched or 0),
                    "max_score": _diagnostic_score(_cycle_top_raw),
                    "max_score_raw": _cycle_top_raw,
                    "max_score_pre_threshold": _diagnostic_score(max_candidate_score),
                    "max_score_raw_pre_threshold": max_candidate_score,
                    "max_score_absent_reason": _score_absent_reason,
                    "pipeline_stats": dict(pipeline_stats or {}),
                }
            )
            _publish_engine_cycle_state(_cycle_state)
        except Exception:
            logger.debug("[engine] failed to publish completed cycle state", exc_info=True)

        _managed_set = set(_managed_assets)
        _batch_managed = [a for a in assets if a in _managed_set]
        if _batch_managed:
            try:
                from db.session import get_session as _get_session
                from db.pg_features import update_managed_asset_last_analyzed as _stamp
                from utils.async_runner import run_sync as _rs

                async def _do_stamp():
                    async with _get_session() as _s:
                        await _stamp(_s, _batch_managed)
                        await _s.commit()

                _rs(_do_stamp())
            except Exception:
                pass

        # ── Auto-discovery persistence: promote high-ROI / high-score assets ───
        # Keeps strong discovered symbols in managed_assets so they continue to be
        # analyzed in future cycles even when short-term trending APIs fluctuate.
        if _env_bool("AUTO_PROMOTE_HIGH_ROI_ASSETS", True):
            try:
                _min_score = _env_float("AUTO_MANAGED_ASSET_MIN_SCORE", 88.0)
                _min_rr = _env_float("AUTO_MANAGED_ASSET_MIN_RR", 1.8)
                _max_add_per_cycle = max(1, _env_int("AUTO_MANAGED_ASSET_MAX_PER_CYCLE", 3))

                _candidates: list[str] = []
                for _sig in scored_signals_all:
                    try:
                        _score = _signal_display_score(_sig)
                        _rr = _signal_roi_score(_sig)
                        _asset = _normalize_asset_symbol(str(_sig.get("asset") or "").upper())
                        if not _asset:
                            continue
                        if _score < _min_score or _rr < _min_rr:
                            continue
                        _candidates.append(_asset)
                    except Exception:
                        continue

                _candidates = _dedupe_preserve_order(_candidates)[:_max_add_per_cycle]
                if _candidates:
                    from db.session import get_session as _get_session
                    from db.pg_features import add_managed_asset as _add_managed_asset
                    from utils.async_runner import run_sync as _rs

                    async def _promote() -> int:
                        added = 0
                        async with _get_session() as _s:
                            for _sym in _candidates:
                                _atype = (
                                    "crypto"
                                    if is_crypto(_sym)
                                    else "fx"
                                    if is_fx(_sym)
                                    else "index"
                                    if is_index(_sym)
                                    else "commodity"
                                    if is_commodity(_sym)
                                    else "stock"
                                )
                                await _add_managed_asset(
                                    _s,
                                    symbol=_sym,
                                    asset_type=_atype,
                                    added_by=None,
                                    note="auto-promoted by engine (high score/ROI)",
                                )
                                added += 1
                            await _s.commit()
                        return added

                    _added = int(_rs(_promote()) or 0)
                    if _added:
                        logger.info("[engine] auto-promoted managed assets: %s", ",".join(_candidates[:_added]))
            except Exception as _promote_err:
                logger.debug("[engine] auto-promotion skipped: %s", _promote_err)

        # Avoid forced GC here; it surfaces asyncpg/SQLAlchemy finalizers while
        # connections are still in-flight and adds noisy SAWarnings in production.
        if _env_bool("ENGINE_FORCE_GC", False):
            try:
                import gc as _gc

                _gc.collect()
            except Exception:
                pass

        time.sleep(max(5, cycle_sleep_seconds))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    main_loop(DRY_RUN=(_env_bool("DRY_RUN", True)))
