"""Analytics and learning worker role.

Owns shadow outcomes and bounded all-asset candle collection.  It intentionally
does not own Telegram delivery or live outcome computation.
"""
from __future__ import annotations
import asyncio
import logging
import os
logger=logging.getLogger(__name__)

def _enabled(name: str, default: bool=True) -> bool:
    raw=os.getenv(name); return default if raw is None else raw.strip().lower() in {"1","true","yes","on"}


def _production_runtime() -> bool:
    from core.env import runtime_environment_name

    return runtime_environment_name("") == "production"


def _automatic_retrain_enabled(reason: str) -> bool:
    """Require explicit double opt-in for event-triggered production retraining."""
    normalized = str(reason or "").strip().lower()
    if normalized == "feature_drift":
        enabled = _enabled("ML_DRIFT_RETRAIN_ON_DETECT", False)
        production_gate = "ML_PRODUCTION_DRIFT_RETRAIN_ENABLED"
    elif normalized == "prediction_starvation":
        enabled = _enabled("ML_STARVATION_RETRAIN_ON_DETECT", False)
        production_gate = "ML_PRODUCTION_STARVATION_RETRAIN_ENABLED"
    else:
        return False
    if not enabled:
        return False
    return not _production_runtime() or _enabled(production_gate, False)


_ML_TRAIN_LOCK=asyncio.Lock()


ML_FORCE_TRAIN_KEY = "signalrankai:ml:train:force_request"  # set by the owner's /ml_retrain


async def _run_ml_training_serialized(*, reason: str, lookback_days: int | None=None) -> bool:
    """Serialize analytics-owned training and suppress redundant drift retrains."""
    retrain_reason=str(reason or "").strip().lower()
    if not _enabled("ANALYTICS_ML_TRAIN_ENABLED", True):
        logger.info(
            "[analytics_ml_train] reason=%s status=disabled_by_master_switch",
            reason,
        )
        return False
    from core.redis_state import state
    min_gap_seconds=max(
        300,
        int(os.getenv("ML_RETRAIN_MIN_GAP_SECONDS", "3600") or 3600),
    )
    if retrain_reason in {"feature_drift", "prediction_starvation"}:
        try:
            last_completed=float(
                state.get_sync("signalrankai:ml:train:last_completed_epoch") or 0.0
            )
        except Exception:
            last_completed=0.0
        age=max(0.0, __import__("time").time()-last_completed) if last_completed else None
        if age is not None and age < float(min_gap_seconds):
            logger.info(
                "[analytics_ml_train] reason=%s status=cooldown age_seconds=%.1f min_gap_seconds=%s",
                reason,
                age,
                min_gap_seconds,
            )
            return False
    if _ML_TRAIN_LOCK.locked():
        logger.info("[analytics_ml_train] reason=%s status=waiting_for_existing_training", reason)
    async with _ML_TRAIN_LOCK:
        # Re-check after waiting for an existing training run: that run may have
        # just completed successfully while this drift-triggered request waited.
        if retrain_reason in {"feature_drift", "prediction_starvation"}:
            try:
                last_completed=float(
                    state.get_sync("signalrankai:ml:train:last_completed_epoch") or 0.0
                )
            except Exception:
                last_completed=0.0
            age=max(0.0, __import__("time").time()-last_completed) if last_completed else None
            if age is not None and age < float(min_gap_seconds):
                logger.info(
                    "[analytics_ml_train] reason=%s status=cooldown_after_wait age_seconds=%.1f min_gap_seconds=%s",
                    reason,
                    age,
                    min_gap_seconds,
                )
                return False
        lease_seconds=max(900, int(os.getenv("ML_TRAIN_LEASE_SECONDS", "1800") or 1800))
        state.set_sync("signalrankai:ml:drift:retrain_running", "1", ex=lease_seconds)
        try:
            from ml import train_model as ml_train
            ok=await ml_train.main(lookback_days=lookback_days)
            if ok:
                state.set_sync(
                    "signalrankai:ml:train:last_completed_epoch",
                    str(__import__("time").time()),
                    ex=max(86400, min_gap_seconds * 4),
                )
            logger.info(
                "[analytics_ml_train] reason=%s status=%s lookback_days=%s",
                reason,
                "success" if ok else "skipped_or_failed",
                lookback_days if lookback_days is not None else "default",
            )
            return bool(ok)
        except Exception as exc:
            logger.exception(
                "[analytics_ml_train] reason=%s status=failed error=%s",
                reason,
                type(exc).__name__,
            )
            return False
        finally:
            # Do not use a pre-existing Redis value as an ownership primitive:
            # an interrupted/replaced container can leave a stale value behind.
            # One analytics replica plus this process mutex is the current
            # certified ownership model.
            state.set_sync("signalrankai:ml:drift:retrain_running", "0", ex=300)


async def _openai_startup_probe() -> None:
    """Secret-safe, opt-in proof that the configured OpenAI Responses API works."""
    if not _enabled("OPENAI_STARTUP_PROBE_ENABLED", False):
        return
    try:
        from services.openai_ai import provider_status, test_connection
        status=provider_status()
        if not status.get("configured") or not status.get("available"):
            logger.error(
                "[openai_startup_probe] status=FAIL reason=not_available configured=%s enabled=%s",
                bool(status.get("configured")),
                bool(status.get("enabled")),
            )
            return
        result=await test_connection()
        if bool(result.get("connected")):
            logger.info(
                "[openai_startup_probe] status=PASS provider=openai model=%s latency_ms=%s",
                result.get("model") or status.get("signal_model") or "unknown",
                result.get("latency_ms") if result.get("latency_ms") is not None else "unknown",
            )
        else:
            logger.error(
                "[openai_startup_probe] status=FAIL provider=openai reason=%s",
                str(result.get("error") or "connectivity_probe_failed")[:120],
            )
    except Exception as exc:
        logger.error(
            "[openai_startup_probe] status=FAIL provider=openai error_type=%s",
            type(exc).__name__,
        )


async def _ml_drift_loop(stop: asyncio.Event) -> None:
    """Observe independent feature drift and model-output starvation health."""
    from core.redis_state import state
    from ml.drift_monitor import detect_feature_drift, detect_prediction_starvation
    from ml.live_drift import (
        load_durable_feature_baseline,
        load_live_feature_samples,
        load_live_prediction_samples,
    )

    interval=max(900, int(os.getenv("ML_DRIFT_CHECK_INTERVAL_SECONDS", "3600") or 3600))
    delay=max(0.0, float(os.getenv("ML_DRIFT_STARTUP_DELAY_SECONDS", "180") or 180))
    if delay > 0:
        try:
            await asyncio.wait_for(stop.wait(), timeout=delay)
            return
        except asyncio.TimeoutError:
            pass

    while not stop.is_set():
        feature_result = {
            "actionable": False,
            "drift_detected": False,
            "psi_scores": {},
            "reason": "not_evaluated",
        }
        prediction_result = {
            "actionable": False,
            "starvation_detected": False,
            "samples": 0,
            "reason": "not_evaluated",
        }
        try:
            # Prediction health is independent of PSI baseline availability.
            # This prevents a missing feature baseline from masking a serving
            # model that rejects every live candidate.
            try:
                predictions=load_live_prediction_samples()
                prediction_result=detect_prediction_starvation(
                    list(predictions or []),
                    minimum_samples=max(
                        10,
                        int(os.getenv("ML_STARVATION_MIN_LIVE_SAMPLES", "50") or 50),
                    ),
                    minimum_pass_rate=max(
                        0.0,
                        min(
                            1.0,
                            float(os.getenv("ML_STARVATION_MIN_PASS_RATE", "0.01") or 0.01),
                        ),
                    ),
                )
            except Exception as exc:
                prediction_result={
                    "actionable": False,
                    "starvation_detected": False,
                    "samples": 0,
                    "reason": f"prediction_health_error:{type(exc).__name__}",
                }

            # PSI remains useful but must not gate prediction-health evaluation.
            try:
                baseline=await load_durable_feature_baseline()
                live=load_live_feature_samples()
                if baseline and live:
                    feature_result=detect_feature_drift(
                        baseline_features=dict(baseline),
                        live_features=dict(live),
                        psi_threshold=float(os.getenv("ML_DRIFT_PSI_THRESHOLD", "0.25") or 0.25),
                        minimum_samples=max(
                            10,
                            int(os.getenv("ML_DRIFT_MIN_LIVE_SAMPLES", "50") or 50),
                        ),
                        minimum_features=max(
                            1,
                            int(os.getenv("ML_DRIFT_MIN_EVALUATED_FEATURES", "5") or 5),
                        ),
                    )
                else:
                    feature_result={
                        "actionable": False,
                        "drift_detected": False,
                        "psi_scores": {},
                        "reason": "baseline_or_live_features_unavailable",
                    }
            except Exception as exc:
                feature_result={
                    "actionable": False,
                    "drift_detected": False,
                    "psi_scores": {},
                    "reason": f"feature_health_error:{type(exc).__name__}",
                }

            logger.info(
                "[analytics_ml_drift] feature_actionable=%s feature_drift=%s feature_reason=%s "
                "prediction_actionable=%s prediction_starvation=%s samples=%s pass_rate=%s "
                "raw_max=%s threshold_min=%s prediction_reason=%s",
                feature_result.get("actionable"),
                feature_result.get("drift_detected"),
                feature_result.get("reason"),
                prediction_result.get("actionable"),
                prediction_result.get("starvation_detected"),
                prediction_result.get("samples"),
                prediction_result.get("pass_rate"),
                prediction_result.get("raw_max"),
                prediction_result.get("threshold_min"),
                prediction_result.get("reason"),
            )

            feature_drift=bool(feature_result.get("drift_detected"))
            starvation=bool(prediction_result.get("starvation_detected"))
            ttl=max(1800, interval * 2)
            state.set_sync(
                "signalrankai:ml:drift:mode",
                "penalize" if feature_drift else "normal",
                ex=ttl,
            )
            try:
                severity=(
                    max(float(v) for v in (feature_result.get("psi_scores") or {}).values())
                    if feature_drift
                    else 0.0
                )
            except Exception:
                severity=(
                    float(os.getenv("ML_DRIFT_PSI_THRESHOLD", "0.25") or 0.25)
                    if feature_drift
                    else 0.0
                )
            state.set_sync(
                "signalrankai:ml:drift:severity",
                f"{severity:.6f}",
                ex=ttl,
            )
            starvation_mode_key="signalrankai:ml:starvation:mode"
            starvation_summary_key="signalrankai:ml:starvation:summary"
            starvation_check_key="signalrankai:ml:starvation:last_check"
            prediction_json=__import__("json").dumps(
                prediction_result,
                separators=(",", ":"),
                default=str,
            )
            # Always publish the newest diagnostic check separately, but never
            # erase a still-valid actionable starvation verdict merely because
            # this fresh analytics process has not rebuilt its local prediction
            # sample window yet. The actionable summary keeps its original TTL
            # and therefore expires naturally if no later evidence confirms it.
            state.set_sync(starvation_check_key, prediction_json, ex=ttl)
            prediction_actionable=bool(prediction_result.get("actionable"))
            preserve_prior_actionable=False
            if not prediction_actionable:
                try:
                    prior_raw=state.get_sync(starvation_summary_key)
                    prior=(
                        __import__("json").loads(prior_raw)
                        if isinstance(prior_raw, str) and prior_raw.strip()
                        else {}
                    )
                    preserve_prior_actionable=bool(
                        isinstance(prior, dict)
                        and prior.get("actionable")
                    )
                except Exception:
                    preserve_prior_actionable=False

            if prediction_actionable or not preserve_prior_actionable:
                state.set_sync(
                    starvation_mode_key,
                    "detected" if starvation else "normal",
                    ex=ttl,
                )
                state.set_sync(
                    starvation_summary_key,
                    prediction_json,
                    ex=ttl,
                )
            else:
                logger.info(
                    "[analytics_ml_prediction_health] status=preserved_prior_actionable_summary "
                    "current_samples=%s current_reason=%s",
                    prediction_result.get("samples"),
                    prediction_result.get("reason"),
                )
            if starvation:
                logger.warning(
                    "[analytics_ml_prediction_starvation] %s",
                    prediction_result,
                )

            active_reason=(
                "feature_drift"
                if feature_drift
                else "prediction_starvation"
                if starvation
                else ""
            )
            should_retrain=bool(
                active_reason
                and _automatic_retrain_enabled(active_reason)
            )
            if active_reason and not should_retrain:
                logger.info(
                    "[analytics_ml_auto_retrain] reason=%s status=monitor_only production=%s",
                    active_reason,
                    _production_runtime(),
                )
            if should_retrain and active_reason:
                key=f"signalrankai:ml:{active_reason}:consecutive"
                prior=int(state.get_sync(key) or 0)
                consecutive=prior+1
                state.set_sync(key, str(consecutive), ex=max(1800, interval * 4))
                required=max(
                    1,
                    int(os.getenv("ML_DRIFT_REQUIRED_CONSECUTIVE_CHECKS", "2") or 2),
                )
                if consecutive >= required:
                    ok=await _run_ml_training_serialized(
                        reason=active_reason,
                        lookback_days=max(
                            1,
                            int(os.getenv("ML_DRIFT_RETRAIN_LOOKBACK_DAYS", "90") or 90),
                        ),
                    )
                    logger.info(
                        "[analytics_ml_drift_retrain] reason=%s status=%s",
                        active_reason,
                        "success" if ok else "skipped_or_failed",
                    )
            else:
                if not feature_drift:
                    state.set_sync(
                        "signalrankai:ml:feature_drift:consecutive",
                        "0",
                        ex=max(600, interval),
                    )
                if not starvation:
                    state.set_sync(
                        "signalrankai:ml:prediction_starvation:consecutive",
                        "0",
                        ex=max(600, interval),
                    )
        except Exception as exc:
            logger.exception(
                "[analytics_ml_drift] cycle_failed error=%s",
                type(exc).__name__,
            )

        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass

async def _news_evidence_loop(stop: asyncio.Event) -> None:
    """Recompute news-window verdicts from tracked outcomes (core/news_evidence.py)."""
    import os

    interval = max(300.0, float(os.getenv("NEWS_LEARNING_REFRESH_SECONDS", "3600") or 3600))
    try:
        await asyncio.wait_for(stop.wait(), timeout=120.0)
    except asyncio.TimeoutError:
        pass
    while not stop.is_set():
        try:
            from core import news_evidence

            if news_evidence.mode() != "off":
                await news_evidence.refresh()
        except Exception as exc:
            logger.warning("[news_evidence] refresh_failed error=%s", type(exc).__name__)
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval)
        except asyncio.TimeoutError:
            pass

async def run_async(stop_event: asyncio.Event | None=None) -> None:
    stop=stop_event or asyncio.Event()
    tasks=[]
    shadow=None
    expectancy_shadow=None
    news_shadow=None
    beyond_limit_shadow=None
    stop_task=None
    try:
        from engine.adaptive.lifecycle import adaptive_learning_loop, profile_health_loop
        health_task=asyncio.create_task(profile_health_loop(stop), name="adaptive-health")
        tasks.append(health_task)
        if _enabled("ADAPTIVE_LEARNING_WORKER_ENABLED", True):
            tasks.append(asyncio.create_task(adaptive_learning_loop(stop), name="adaptive-learning"))
        if _enabled("OPENAI_STARTUP_PROBE_ENABLED", False):
            tasks.append(asyncio.create_task(_openai_startup_probe(), name="openai-startup-probe"))
        if _enabled("SHADOW_TRACKING_ENABLED", True):
            from engine.shadow_outcome_worker import shadow_outcome_worker
            shadow=shadow_outcome_worker
            await shadow.start()
        if _enabled("EXPECTANCY_SHADOW_TRACKING_ENABLED", True) and _enabled("SHADOW_TRACKING_ENABLED", True):
            # Candidates refused only for missing expectancy evidence must also be
            # followed forward, or that evidence never forms (handoff 1 Nov 2026).
            from engine.shadow_outcome_worker import expectancy_shadow_worker
            await expectancy_shadow_worker.start()
            expectancy_shadow = expectancy_shadow_worker
        if _enabled("NEWS_SHADOW_TRACKING_ENABLED", True) and _enabled("SHADOW_TRACKING_ENABLED", True):
            # Setups refused inside a news window are followed to outcome and learnt from
            # (core/news_evidence.py); the learner recomputes its verdicts hourly.
            from engine.shadow_outcome_worker import news_shadow_worker
            await news_shadow_worker.start()
            news_shadow = news_shadow_worker
            tasks.append(asyncio.create_task(_news_evidence_loop(stop), name="news-evidence"))
        if _enabled("BEYOND_LIMIT_TRACKING_ENABLED", True) and _enabled("SHADOW_TRACKING_ENABLED", True):
            # Signals that ended at a time limit, followed to stop/target (engine/beyond_limit.py).
            from engine.shadow_outcome_worker import beyond_limit_shadow_worker
            await beyond_limit_shadow_worker.start()
            beyond_limit_shadow = beyond_limit_shadow_worker
        if _enabled("WEEKLY_SCORECARD_ENABLED", True):
            # Honest weekly scorecard to every channel (services/weekly_scorecard.py).
            from services.weekly_scorecard import weekly_scorecard_loop
            tasks.append(asyncio.create_task(weekly_scorecard_loop(stop), name="weekly-scorecard"))
        if _enabled("RANK_ALERTS_ENABLED", True):
            # Rank flips/upgrades/downgrades on open signals (services/rank_alerts.py).
            from services.rank_alerts import rank_alerts_loop
            tasks.append(asyncio.create_task(rank_alerts_loop(stop), name="rank-alerts"))
        if _enabled("ASSET_CLASS_BACKFILL_ENABLED", True):
            # Resumes the stored-class correction until done (services/asset_class_backfill.py).
            from services.asset_class_backfill import asset_class_backfill_loop

            async def _class_backfill_idle(stop_event: asyncio.Event) -> None:
                await asset_class_backfill_loop(stop_event)
                await stop_event.wait()  # a returned task reads as a crash to the supervisor
            tasks.append(asyncio.create_task(_class_backfill_idle(stop), name="asset-class-backfill"))
        if _enabled("TRADE_IDEAS_ENABLED", True):
            # Track users' submitted trade ideas and tell them how each ended (services/trade_ideas.py).
            from services.trade_ideas import trade_ideas_loop
            tasks.append(asyncio.create_task(trade_ideas_loop(stop), name="trade-ideas"))
        if _enabled("TRADE_REVIEW_ENABLED", True):
            # Why each resolved trade worked or failed, and the lessons across all of them (ml/trade_review.py).
            from ml.trade_review import trade_review_loop
            tasks.append(asyncio.create_task(trade_review_loop(stop), name="trade-review"))
        if _enabled("DAILY_TEASER_ENABLED", True):
            # Daily top-3 per asset class, no levels (services/daily_teaser.py).
            from services.daily_teaser import daily_teaser_loop
            tasks.append(asyncio.create_task(daily_teaser_loop(stop), name="daily-teaser"))
        if _enabled("POST_DEPLOY_MAINTENANCE_ENABLED", True):
            # Ledger refresh after audited outcome corrections and the one-off
            # stale-tick label correction (services/post_deploy_maintenance.py).
            from services.post_deploy_maintenance import post_deploy_maintenance
            tasks.append(asyncio.create_task(post_deploy_maintenance(stop), name="post-deploy-maintenance"))
        if _enabled("ENABLE_NEWS_SYNC", True):
            # Keeps past economic releases for the model and research. Nothing started this
            # worker before 30 Dec 2026, so the table was empty (worker/news_sync_worker.py).
            from worker.news_sync_worker import start_news_sync_worker
            tasks.append(asyncio.create_task(start_news_sync_worker(), name="news-sync"))
        if _enabled("STRATEGY_SCORECARD_ENABLED", True):
            from services.strategy_scorecard import strategy_scorecard_loop
            tasks.append(asyncio.create_task(strategy_scorecard_loop(stop), name="strategy-scorecard"))
        if _enabled("STRATEGY_DISCOVERY_ENABLED", True):
            from ml.strategy_discovery import strategy_discovery_loop
            tasks.append(asyncio.create_task(strategy_discovery_loop(stop), name="strategy-discovery"))
        if _enabled("ASSET_LEARNING_ENABLED", True):
            from worker.asset_learning_worker import asset_learning_worker
            tasks.append(asyncio.create_task(asset_learning_worker.run(stop),name="asset-learning"))
        if _enabled("DYNAMIC_INSTRUMENT_DISCOVERY_ENABLED", True):
            from services.instrument_catalogue_refresh import instrument_catalogue_refresh_loop
            tasks.append(
                asyncio.create_task(
                    instrument_catalogue_refresh_loop(stop),
                    name="instrument-catalogue-refresh",
                )
            )
        if _enabled("ML_DRIFT_MONITOR_ENABLED", False):
            tasks.append(asyncio.create_task(_ml_drift_loop(stop),name="analytics-ml-drift"))
        if _enabled("ANALYTICS_ML_TRAIN_ENABLED", True):
            async def _wait_or_owner_request(seconds: float) -> str:
                """Sleep up to ``seconds``; return early on an owner /ml_retrain request (10 Nov 2026)."""
                from core.redis_state import state
                deadline=__import__("time").monotonic()+float(seconds)
                while not stop.is_set():
                    try:
                        if state.get_sync(ML_FORCE_TRAIN_KEY):
                            state.set_sync(ML_FORCE_TRAIN_KEY, "", ex=1)
                            return "owner_request"
                    except Exception:
                        pass
                    left=deadline-__import__("time").monotonic()
                    if left <= 0:
                        return "scheduled"
                    try:
                        await asyncio.wait_for(stop.wait(), timeout=min(60.0, left))
                    except asyncio.TimeoutError:
                        continue
                return "stopped"

            async def _ml_loop() -> None:
                delay=max(60, int(os.getenv("ANALYTICS_ML_TRAIN_STARTUP_DELAY_SECONDS", "900") or 900))
                interval=max(3600, int(os.getenv("ML_TRAIN_INTERVAL_SECONDS", "86400") or 86400))
                why=await _wait_or_owner_request(delay)
                if why == "stopped":
                    return
                while not stop.is_set():
                    try:  # hold the serving model's probabilities to its live results (ml/live_reliability.py)
                        from db.session import get_session as _session
                        from engine.ml import get_model_integrity_status
                        from ml.live_reliability import refresh as _refresh_reliability
                        _key=str((await asyncio.to_thread(get_model_integrity_status)).get("trained_at") or "")
                        await asyncio.wait_for(_refresh_reliability(_key, lambda: _session(
                            priority="analytics", label="ml_live_reliability", timeout_seconds=60,
                            drop_if_busy=False)), timeout=600)
                    except Exception as exc:
                        logger.warning("[ml_live_reliability] refresh failed error=%s", type(exc).__name__)
                    ok=await _run_ml_training_serialized(
                        reason=why,
                        lookback_days=max(
                            1,
                            int(os.getenv("ML_TRAIN_LOOKBACK_DAYS", "90") or 90),
                        ),
                    )
                    logger.info("[analytics] ml_train reason=%s status=%s", why, "success" if ok else "skipped_or_failed")
                    why=await _wait_or_owner_request(interval)
                    if why == "stopped":
                        return
            tasks.append(asyncio.create_task(_ml_loop(),name="analytics-ml-train"))
        if _enabled("LEARNING_HISTORY_RETENTION_ENABLED", False):
            from db.storage_maintenance import learning_history_maintenance_loop
            tasks.append(
                asyncio.create_task(
                    learning_history_maintenance_loop(),
                    name="learning-history-retention",
                )
            )
        if _enabled("REPLAY_SHADOW_ENABLED", True):
            from services.replay_shadow import replay_shadow_loop
            tasks.append(asyncio.create_task(replay_shadow_loop(stop), name="replay-shadow"))
        if _enabled("GATE_SCORECARD_ENABLED", True):
            from services.gate_scorecard import gate_scorecard_loop
            tasks.append(asyncio.create_task(gate_scorecard_loop(stop), name="gate-scorecard"))
        if _enabled("CLAUDE_BRIEF_ENABLED", True):
            from services.claude_brief import claude_brief_loop
            tasks.append(asyncio.create_task(claude_brief_loop(stop), name="claude-brief"))
        if _enabled("DAILY_PICK_ENABLED", True):
            from services.daily_pick import daily_pick_loop
            tasks.append(asyncio.create_task(daily_pick_loop(stop), name="daily-pick"))
        if _enabled("TREND_BOOK_ENABLED", True):
            from services.trend_book import trend_book_loop
            tasks.append(asyncio.create_task(trend_book_loop(stop), name="trend-book"))
        if _enabled("CLAUDE_RESEARCH_ENABLED", True):
            from services.claude_research import claude_research_loop
            tasks.append(asyncio.create_task(claude_research_loop(stop), name="claude-research"))
        if _enabled("CONTINUOUS_IMPROVEMENT_REVIEW_ENABLED", True):
            from services.continuous_improvement.scheduler import continuous_improvement_loop
            tasks.append(
                asyncio.create_task(
                    continuous_improvement_loop(stop),
                    name="continuous-improvement-review",
                )
            )
        logger.info("[analytics] started shadow=%s tasks=%s",bool(shadow),[task.get_name() for task in tasks])
        stop_task=asyncio.create_task(stop.wait(), name="analytics-stop")
        supervised=[task for task in tasks if task.get_name() != "openai-startup-probe"]
        done,_=await asyncio.wait([stop_task, *supervised], return_when=asyncio.FIRST_COMPLETED)
        if not stop.is_set():
            for task in sorted(done, key=lambda item: item.get_name()):
                if task is stop_task:
                    continue
                if task.cancelled():
                    raise RuntimeError(f"analytics_task_cancelled_unexpectedly:{task.get_name()}")
                raise RuntimeError(f"analytics_task_stopped_unexpectedly:{task.get_name()}") from task.exception()
    finally:
        stop.set()
        cleanup=[*tasks, *([stop_task] if stop_task is not None else [])]
        for task in cleanup:
            task.cancel()
        await asyncio.gather(*cleanup, return_exceptions=True)
        if shadow is not None:
            await shadow.stop()
        if expectancy_shadow is not None:
            await expectancy_shadow.stop()
        if news_shadow is not None:
            await news_shadow.stop()
        if beyond_limit_shadow is not None:
            await beyond_limit_shadow.stop()

def run() -> None: asyncio.run(run_async())
start=run
__all__=["run","run_async","start"]
