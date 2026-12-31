import os
import logging

logger = logging.getLogger(__name__)


def _env_bool(name: str, default: bool) -> bool:
    try:
        raw = (os.getenv(name) or str(default)).strip().lower()
        return raw in {"1", "true", "yes", "on"}
    except Exception:
        return default


from .trend import trend_strategies
from .momentum import momentum_strategies
from .volatility import volatility_strategies
from .structure import structure_strategy
from .imp import institutional_momentum_pulse_strategies
from .liquidity_sweep import liquidity_sweep_strategies
from .fibonacci_confluence import fibonacci_confluence_strategies
from .zone_rejection import EXEC_ORDER as _ZONE_EXEC_ORDER, zone_rejection_strategies


# Import fallback strategies - these run when main strategies produce no signals
try:
    from .fallback import fallback_strategies

    FALLBACK_AVAILABLE = True
except ImportError:
    FALLBACK_AVAILABLE = False
    fallback_strategies = None
    logger.debug("Fallback strategies not available")


# Optional TradingView integration
try:
    from .tradingview import tradingview_strategies

    TRADINGVIEW_AVAILABLE = True
except ImportError:
    TRADINGVIEW_AVAILABLE = False
    tradingview_strategies = None


def _certified_strategy_market_data(asset, asset_class, market_data):
    """Return only candle timeframes that passed the shared quality contract."""
    from market.data_quality_certification import certify_market_candles

    certified = {key: value for key, value in (market_data or {}).items() if str(key).startswith("_")}
    for timeframe, data in (market_data or {}).items():
        if str(timeframe).startswith("_") or not isinstance(data, dict):
            continue
        if "indicators" not in data or "candles" not in data:
            continue
        try:
            quality = certify_market_candles(
                data.get("candles") or [],
                asset_class=asset_class,
                timeframe=timeframe,
                provider=str(data.get("source") or data.get("provider") or "unknown"),
                symbol=str(asset or ""),
                data_age_seconds=data.get("data_age_seconds"),
                metadata=data.get("metadata") or {},
            )
        except (TypeError, ValueError) as exc:
            logger.warning(
                "[market_data_quarantine] asset=%s timeframe=%s certification_error=%s",
                asset,
                timeframe,
                exc,
            )
            continue
        data["data_quality_certification"] = quality.as_dict()
        if not quality.usable:
            logger.warning(
                "[market_data_quarantine] asset=%s class=%s timeframe=%s provider=%s reasons=%s",
                asset,
                quality.asset_class,
                timeframe,
                data.get("source") or data.get("provider") or "unknown",
                list(quality.reasons),
            )
            continue
        certified[timeframe] = data
    return certified


def _saveable_market_data(certified, raw):
    """What the candle store may keep: certified charts, plus real candles refused only for holes.

    Those were never saved, so the stored gold, silver and oil charts stopped on 24 Dec 2026.
    """
    out = dict(certified)
    for timeframe, data in (raw or {}).items():
        if timeframe in out or not isinstance(data, dict):
            continue
        reasons = (data.get("data_quality_certification") or {}).get("reasons") or ()
        if reasons and all(str(reason).startswith(("unexpected_session_gaps", "minor_session_gaps")) for reason in reasons):
            out[timeframe] = data
    return out


def run_all_strategies(asset, market_data, regime, strategy_weights=None, regime_strategies=None):
    signals = []
    from services.asset_registry import classify_asset
    from .capabilities import supported_groups

    asset_class = classify_asset(asset)
    fetched_market_data = market_data
    market_data = _certified_strategy_market_data(asset, asset_class, market_data)
    if not any(
        isinstance(value, dict) and value.get("candles")
        for key, value in market_data.items()
        if not str(key).startswith("_")
    ):
        logger.warning("[strategies] asset=%s skipped=no_certified_market_data", asset)
        return []

    # Multi-timeframe bias: get higher timeframe (HTF) bias for each asset
    def get_htf_bias(market_data):
        # Use 4h or 1d as HTF, fallback to None
        for tf in ["1d", "4h"]:
            if tf in market_data and "indicators" in market_data[tf]:
                ind = market_data[tf]["indicators"]
                # Example: use EMA or trend indicator for bias
                if ind.get("ema_fast", 0) > ind.get("ema_slow", 0):
                    return "BUY"
                elif ind.get("ema_fast", 0) < ind.get("ema_slow", 0):
                    return "SELL"
        return None

    htf_bias = get_htf_bias(market_data)

    # Normalize htf_bias to the direction labels used across the codebase
    # (strategies now emit 'LONG'/'SHORT'; htf_bias came from old 'BUY'/'SELL' EMA check)
    if htf_bias == "BUY":
        htf_bias = "LONG"
    elif htf_bias == "SELL":
        htf_bias = "SHORT"

    run_all = _env_bool("RUN_ALL_STRATEGIES", True)
    use_fallback = _env_bool("USE_FALLBACK_STRATEGIES", True)
    imp_enabled = _env_bool("IMP_STRATEGY_ENABLED", True)
    imp_only_mode = _env_bool("IMP_ONLY_MODE", False)
    from .stock import stock_strategies

    # Direction normalization: strategies may emit 'BUY'/'SELL' (old) or
    # 'LONG'/'SHORT' (new). Normalize to 'LONG'/'SHORT'.
    _DIR_MAP = {"BUY": "LONG", "SELL": "SHORT", "LONG": "LONG", "SHORT": "SHORT"}

    if imp_enabled:
        try:
            for sig in institutional_momentum_pulse_strategies(asset, market_data):
                sig["direction"] = _DIR_MAP.get(
                    str(sig.get("direction", "") or "").upper(), sig.get("direction", "LONG")
                )
                sig["weight"] = (
                    strategy_weights.get(sig.get("strategy_name", "Institutional Momentum Pulse"), 1)
                    if strategy_weights
                    else 1
                )
                signals.append(sig)
        except Exception as e:
            try:
                logging.getLogger(__name__).error(f"IMP strategy error: {e}")
            except Exception:
                pass

    if imp_only_mode:
        return signals

    for timeframe, data in market_data.items():
        if not isinstance(data, dict):
            continue
        if "indicators" not in data or "candles" not in data:
            continue

        # Only allow lower timeframe trades in direction of HTF bias
        # TEMPORARILY relaxed - was causing signals to be filtered when HTF bias doesn't match
        # if timeframe in ["5m", "15m", "1h"] and htf_bias:
        #     allowed_direction = htf_bias
        # else:
        allowed_direction = None

        # Determine which groups to run.
        # Default: run ALL strategy groups, then let consensus + scoring pick the winner.
        if run_all:
            groups = ["trend", "momentum", "volatility", "structure", "liquidity", "fibonacci", "zones", "stock",
                      "tradingview"]
        else:
            groups = []
            if regime_strategies and regime in regime_strategies:
                groups = regime_strategies[regime]
            else:
                if regime == "TRENDING":
                    groups = ["trend", "structure", "liquidity", "zones", "fibonacci", "tradingview"]
                elif regime == "RANGING":
                    groups = ["momentum", "structure", "liquidity", "zones", "tradingview"]
                elif regime == "VOLATILE":
                    groups = ["volatility", "liquidity", "zones", "fibonacci", "tradingview"]
                else:
                    groups = ["structure", "liquidity", "zones", "fibonacci", "tradingview"]

        def _add(sig):
            """Normalize direction, apply HTF filter and weight, then append."""
            sig["direction"] = _DIR_MAP.get(str(sig.get("direction", "") or "").upper(), sig.get("direction", "LONG"))
            if allowed_direction and sig.get("direction") != allowed_direction:
                return
            if not strategy_weights or strategy_weights.get(sig.get("strategy", sig.get("name", "")), 1) > 0:
                sig["weight"] = (
                    strategy_weights.get(sig.get("strategy", sig.get("name", "")), 1) if strategy_weights else 1
                )
                signals.append(sig)

        def _run_group(group_name, producer):
            try:
                for sig in producer() or []:
                    _add(sig)
            except Exception as exc:
                logger.warning(
                    "[strategies] group failed asset=%s timeframe=%s group=%s error=%s",
                    asset,
                    timeframe,
                    group_name,
                    exc,
                    exc_info=True,
                )

        # Enforce the explicit strategy × class × timeframe × regime matrix.
        # Unsupported groups are never invoked and therefore cannot leak
        # stock assumptions into crypto (or any other class).
        groups = supported_groups(groups, asset_class, timeframe, regime)

        # Run main strategy groups
        if "trend" in groups:
            _run_group("trend", lambda: trend_strategies(asset, timeframe, data))
        if "stock" in groups:
            _run_group("stock", lambda: stock_strategies(asset, timeframe, data))
        if "momentum" in groups:
            _run_group("momentum", lambda: momentum_strategies(asset, timeframe, data))
        if "volatility" in groups:
            _run_group("volatility", lambda: volatility_strategies(asset, timeframe, data))
        if "structure" in groups:
            _run_group("structure", lambda: structure_strategy(asset, timeframe, data))
        if "liquidity" in groups:
            _run_group("liquidity", lambda: liquidity_sweep_strategies(asset, market_data))
        if "fibonacci" in groups:
            _run_group("fibonacci", lambda: fibonacci_confluence_strategies(asset, market_data))
        # Multi-timeframe like fibonacci, but evaluated once per asset on its execution timeframe
        # so the loop over timeframes cannot emit the same order-block entry twice.
        zone_exec_tf = next((tf for tf in _ZONE_EXEC_ORDER if tf in market_data), None)
        if "zones" in groups and timeframe == zone_exec_tf:
            _run_group("zones", lambda: zone_rejection_strategies(asset, market_data))
        if "tradingview" in groups and TRADINGVIEW_AVAILABLE:
            _run_group("tradingview", lambda: tradingview_strategies(asset, timeframe, data))
        # Rules discovered per asset from long price history (ml/strategy_discovery.py).
        # Shadow mode records them for forward tracking and returns nothing here.
        if _env_bool("DISCOVERED_STRATEGIES_ENABLED", True):
            from .discovered import discovered_candidates

            _run_group("discovered", lambda: discovered_candidates(asset, timeframe, data))
        # Chart-structure setups from the owner's strategy deck (zone flip retest,
        # trendline break-retest, channel break). Shadow by default: recorded for
        # forward tracking, never delivered until STRUCTURE_SETUPS_MODE=live.
        from .structure_setups import structure_setup_candidates

        _run_group("structure_setups", lambda: structure_setup_candidates(asset, timeframe, data))
        # Post-release range breakout after high-impact news (strategies/news_setups.py).
        from .news_setups import news_setup_candidates

        _run_group("news_setups", lambda: news_setup_candidates(asset, timeframe, data))

    # Queue canonical candle snapshots for asynchronous sequence learning.
    if _env_bool("ADAPTIVE_CANDLE_CAPTURE_ENABLED", True):
        try:
            from engine.adaptive.candle_store import enqueue_market_snapshot

            enqueue_market_snapshot(asset, _saveable_market_data(market_data, fetched_market_data))
        except Exception as exc:
            logger.debug("[adaptive_candles] enqueue skipped asset=%s error=%s", asset, exc)

    # === ADAPTIVE ASSET-SPECIFIC STRATEGY INTELLIGENCE ===
    # Pure deterministic evaluation only. Research/shadow profiles are neutral;
    # only explicitly approved/canary profiles may apply bounded weighting.
    if _env_bool("ADAPTIVE_STRATEGY_ENGINE_ENABLED", True):
        try:
            from engine.adaptive.runtime import get_adaptive_strategy_service

            adaptive_service = get_adaptive_strategy_service()
            adaptive_assessment = adaptive_service.evaluate(asset, market_data, regime)
            signals = adaptive_service.apply_to_signals(signals, adaptive_assessment)
            adaptive_candidates = adaptive_service.signal_candidates(adaptive_assessment)
            existing_fingerprints = {
                str(sig.get("adaptive_evidence", [{}])[0].get("duplicate_fingerprint") or "")
                for sig in signals
                if isinstance(sig, dict) and sig.get("adaptive_evidence")
            }
            for candidate in adaptive_candidates:
                candidate_fp = str((candidate.get("adaptive_evidence") or [{}])[0].get("duplicate_fingerprint") or "")
                if candidate_fp and candidate_fp in existing_fingerprints:
                    continue
                signals.append(candidate)
                if candidate_fp:
                    existing_fingerprints.add(candidate_fp)
            logger.info(
                "[adaptive] asset=%s mode=%s profile=%s evidence=%s candidates=%s conflicts=%s quality=%.3f",
                asset,
                adaptive_assessment.runtime_mode,
                adaptive_assessment.profile.profile_id,
                len(adaptive_assessment.evidence),
                len(adaptive_candidates),
                list(adaptive_assessment.conflicts),
                adaptive_assessment.data_quality_score,
            )
        except Exception as exc:
            logger.warning("[adaptive] evaluation failed asset=%s error=%s", asset, exc, exc_info=True)

    # === FALLBACK STRATEGIES ===
    # If no signals generated from main strategies and fallback is enabled, try fallback strategies
    # This ensures the engine produces signals even when market conditions don't align with strict strategies
    if use_fallback and FALLBACK_AVAILABLE and not signals:
        logger.debug(f"[strategies] No main strategy signals for {asset}, running fallback strategies")
        try:
            # Get a single timeframe data for fallback (use first available)
            tf_data = None
            fallback_timeframe = None
            for tf in ["1h", "4h", "1d"]:
                if tf in market_data:
                    tf_data = market_data[tf]
                    fallback_timeframe = tf
                    break

            if tf_data is None:
                # Use first available timeframe
                for tf, candidate_data in market_data.items():
                    if str(tf).startswith("_") or not isinstance(candidate_data, dict):
                        continue
                    tf_data = candidate_data
                    fallback_timeframe = tf
                    break

            if tf_data and isinstance(tf_data, dict):
                fallback_sigs = fallback_strategies(asset, fallback_timeframe or "1h", tf_data)
                for sig in fallback_sigs:
                    sig["direction"] = _DIR_MAP.get(
                        str(sig.get("direction", "") or "").upper(), sig.get("direction", "LONG")
                    )
                    sig["is_fallback"] = True  # Mark as fallback
                    signals.append(sig)

                if fallback_sigs:
                    logger.info(f"[strategies] Fallback generated {len(fallback_sigs)} signals for {asset}")
        except Exception as e:
            logger.debug(f"[strategies] Fallback strategies error: {e}")
            pass

    # Attach one consistent, auditable candlestick interpretation to every
    # strategy family. This is evidence enrichment; optional score/gate policy
    # is centralized in engine.scoring so individual strategies cannot quietly
    # redefine what a wick, close or confirmation means.
    if _env_bool("CANDLE_EVIDENCE_ENABLED", True):
        try:
            from core.candle_evidence import attach_candle_evidence

            evidence_counts = {"supportive": 0, "mixed": 0, "conflicting": 0}
            for sig in signals:
                signal_tf = str(sig.get("timeframe") or "")
                tf_data = market_data.get(signal_tf, {}) if signal_tf else {}
                candles = tf_data.get("candles", []) if isinstance(tf_data, dict) else []
                if not candles:
                    continue
                attach_candle_evidence(sig, candles)
                alignment = str(sig.get("candle_evidence_alignment") or "mixed")
                evidence_counts[alignment] = evidence_counts.get(alignment, 0) + 1
            if signals:
                logger.debug(
                    "[candle_evidence] asset=%s signals=%s supportive=%s mixed=%s conflicting=%s",
                    asset,
                    len(signals),
                    evidence_counts.get("supportive", 0),
                    evidence_counts.get("mixed", 0),
                    evidence_counts.get("conflicting", 0),
                )
        except Exception as exc:
            logger.warning("[candle_evidence] enrichment failed asset=%s error=%s", asset, exc, exc_info=True)

    return signals
