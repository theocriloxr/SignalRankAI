#
# SignalRankAI Async Worker Entrypoint
#
# This module manages all background processing: market data polling, strategy execution,
# ML retraining, and outcome tracking. All features are controlled by config toggles.
# Each background task is launched as an async coroutine and is gracefully cancelled on shutdown.
#
# Example config toggles: config.MARKET_MONITOR_ENABLED, config.CRYPTO_WS_ENABLED, config.ML_TRAIN_ENABLED
#
import asyncio
import json
from utils.async_runner import run_sync
import contextlib
import logging
import os
from config import config
import signal
import threading
import time

from core.redis_state import state
from db.session import get_session, run_with_db_retry, is_db_configured, is_transient_db_error
from db.repository import expire_subscriptions

logger = logging.getLogger(__name__)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return bool(default)
    return raw.strip().lower() in {"1", "true", "yes", "on", "y"}


def _env_bool_any(names: tuple[str, ...], default: bool = False) -> bool:
    for name in names:
        raw = os.getenv(name)
        if raw is not None:
            return raw.strip().lower() in {"1", "true", "yes", "on", "y"}
    return bool(default)


def _env_float(name: str, default: float, minimum: float = 0.0) -> float:
    try:
        return max(minimum, float((os.getenv(name) or str(default)).strip()))
    except Exception:
        return float(default)


def _is_railway_runtime() -> bool:
    markers = (
        "RAILWAY_SERVICE_NAME",
        "RAILWAY_ENVIRONMENT",
        "RAILWAY_ENVIRONMENT_NAME",
        "RAILWAY_PROJECT_ID",
        "RAILWAY_SERVICE_ID",
        "RAILWAY_DEPLOYMENT_ID",
        "RAILWAY_REPLICA_ID",
    )
    return any(bool((os.getenv(name) or "").strip()) for name in markers)


def _analytics_work_allowed_in_worker() -> bool:
    """Prevent accidental analytics ownership in the monolith/worker role."""
    run_mode = str(os.getenv("RUN_MODE") or "all").strip().lower()
    if run_mode == "analytics":
        return True
    return _env_bool_any(("ALLOW_ANALYTICS_IN_WORKER", "ALLOW_ML_TRAIN_IN_MONOLITH"), False)


class Worker:
    """Async worker process skeleton.

    Responsibilities (to be implemented incrementally):
    - Poll market data / consume WS ticks
    - Run strategy engine
    - Call engine.signal_controller.SignalController to approve + persist + dispatch
    - Run outcome tracking loop
    """

    def __init__(self) -> None:
        self._stop = asyncio.Event()
        self.dry_run = config.DRY_RUN

    def request_stop(self) -> None:
        self._stop.set()

    def _log_task_result(self, name: str, task: asyncio.Task) -> None:
        try:
            if task.cancelled():
                logger.info("[worker] task cancelled: %s", name)
                return
            exc = task.exception()
            if exc is not None:
                if type(exc).__name__ == "AnalyticsWorkDeferred":
                    logger.info(
                        "[worker] task deferred by DB admission: %s err=%s",
                        name,
                        exc,
                    )
                else:
                    logger.error(
                        "[worker] task crashed: %s err=%s",
                        name,
                        exc,
                        exc_info=(type(exc), exc, exc.__traceback__),
                    )
        except Exception as inspect_exc:
            logger.warning("[worker] could not inspect task state for %s: %s", name, inspect_exc)

    def _spawn_task(self, name: str, coro) -> asyncio.Task:
        task = asyncio.create_task(coro)
        task.add_done_callback(lambda t, _name=name: self._log_task_result(_name, t))
        return task

    async def run(self) -> None:
        heartbeat_interval_s = max(60, int(os.getenv("WORKER_HEARTBEAT_INTERVAL_SECONDS", "300") or 300))
        managed_tasks: dict[str, dict[str, object]] = {}
        running_on_railway = _is_railway_runtime()
        task_stagger_s = _env_float(
            "WORKER_TASK_START_STAGGER_SECONDS",
            3.0 if running_on_railway else 0.0,
            minimum=0.0,
        )
        restart_base_s = _env_float("WORKER_TASK_RESTART_BASE_SECONDS", 5.0, minimum=1.0)
        restart_db_base_s = _env_float(
            "WORKER_TASK_DB_RESTART_BASE_SECONDS",
            60.0 if running_on_railway else 15.0,
            minimum=5.0,
        )
        restart_max_s = _env_float("WORKER_TASK_RESTART_MAX_SECONDS", 300.0, minimum=restart_base_s)

        async def _delayed_start(name: str, factory, delay_s: float):
            if delay_s > 0:
                logger.info("[worker] task %s scheduled after %.1fs startup stagger", name, delay_s)
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=delay_s)
                    return
                except asyncio.TimeoutError:
                    pass
            return await factory()

        def _register_task(name: str, factory, restart_on_failure: bool = True) -> None:
            try:
                delay_s = task_stagger_s * len(managed_tasks)
                task = self._spawn_task(name, _delayed_start(name, factory, delay_s))
                managed_tasks[name] = {
                    "task": task,
                    "factory": factory,
                    "restart": bool(restart_on_failure),
                    "restart_count": 0,
                    "next_restart_at": 0.0,
                    "restart_pending": False,
                }
                logger.info("[worker] task started: %s", name)
            except Exception as exc:
                logger.error("[worker] failed to start task %s: %s", name, exc, exc_info=True)

        _register_task("expiry_loop", lambda: self._expiry_loop(), restart_on_failure=True)
        if _env_bool("ECOSYSTEM_BOOTSTRAP_ON_START", True):
            _register_task(
                "ecosystem_bootstrap",
                lambda: self._ecosystem_bootstrap_once(),
                restart_on_failure=False,
            )
        # Provider-catalogue persistence is analytics/maintenance work. In a
        # decomposed deployment it must not occupy the delivery/outcome worker's
        # tiny DB budget for minutes at a time. Monolith deployments may retain
        # it, or operators can explicitly opt the worker back in.
        _discovery_default = not _env_bool("DECOMPOSED_TOPOLOGY_ENABLED", False)
        if _env_bool("DYNAMIC_INSTRUMENT_DISCOVERY_ENABLED", _discovery_default):
            _register_task(
                "instrument_discovery",
                lambda: self._instrument_discovery_loop(),
                restart_on_failure=True,
            )
        else:
            logger.info("[worker] DynamicInstrumentDiscovery disabled for decomposed worker")
        if _env_bool("DECISION_LOG_RETRY_ENABLED", True):
            _register_task("decision_log_retry", lambda: self._decision_log_retry_loop(), restart_on_failure=True)
        if _env_bool("EVENT_OUTBOX_RELAY_ENABLED", True):
            _register_task("event_outbox_relay", lambda: self._event_outbox_relay_loop(), restart_on_failure=True)
        if _env_bool("WEBHOOK_DELIVERY_ENABLED", True):
            _register_task("webhook_delivery", lambda: self._webhook_delivery_loop(), restart_on_failure=True)

        if _env_bool("EMAIL_DELIVERY_ENABLED", True):
            _register_task("email_delivery", lambda: self._email_delivery_loop(), restart_on_failure=True)

        if _env_bool("NOTIFICATION_CHANNELS_ENABLED", True):
            # Email and app (push) copies of inbox notifications, per tier (8 Nov 2026).
            _register_task("notification_channels", lambda: self._notification_channels_loop(),
                           restart_on_failure=True)
        if _env_bool("WEB_SIGNAL_FANOUT_ENABLED", True):
            _register_task(
                "web_signal_fanout",
                lambda: self._web_signal_fanout_loop(),
                restart_on_failure=True,
            )
            logger.info("[worker] WebSignalFanout started")

        # Start real-time TP/SL outcome tracker — this is the core monitoring loop
        # that detects when signals hit their targets and notifies users.
        # Default to ON in all deployments so every generated signal is tracked.
        # Override with WORKER_OUTCOME_TRACKER_ENABLED=0 to explicitly disable.
        _enable_worker_tracker = _env_bool_any(
            ("WORKER_OUTCOME_TRACKER_ENABLED", "REALTIME_OUTCOME_TRACKER_ENABLED"), True
        )
        if _enable_worker_tracker:
            try:
                from engine.realtime_outcome_tracker import outcome_tracker

                _register_task(
                    "outcome_tracker", lambda: self._outcome_tracker_loop(outcome_tracker), restart_on_failure=True
                )
                logger.info("[worker] RealtimeOutcomeTracker started")
            except Exception as e:
                logger.warning("[worker] Failed to start outcome tracker: %s", e)

        # Canonical delivery-to-outcome projection reconciliation belongs to
        # the background worker, not the Telegram front door. This guarantees
        # proof-backed deliveries receive a durable pending/terminal outcome
        # row without adding database sweeps to interactive webhook latency.
        if _env_bool("OUTCOME_RECONCILIATION_ENABLED", True):
            _register_task(
                "outcome_reconciliation",
                lambda: self._outcome_reconciliation_loop(),
                restart_on_failure=True,
            )
            logger.info("[worker] OutcomeReconciliation started")
        # Start shadow outcome tracker for ML-rejected signals
        # Shadow outcome tracking is an operational reliability loop, not an
        # analytics/training workload. Its explicit flag must therefore have
        # the same meaning in monolith and decomposed worker deployments.
        _enable_shadow = _env_bool_any(
            ("SHADOW_OUTCOME_TRACKER_ENABLED", "WORKER_SHADOW_TRACKER_ENABLED"),
            True,
        )
        if _enable_shadow:
            try:
                from engine.shadow_outcome_worker import shadow_outcome_worker

                _register_task(
                    "shadow_outcome_tracker",
                    lambda: self._shadow_outcome_tracker_loop(shadow_outcome_worker),
                    restart_on_failure=True,
                )
                logger.info("[worker] ShadowOutcomeTracker started")
            except Exception as e:
                logger.warning("[worker] Failed to start shadow outcome tracker: %s", e)
            # Candidates refused only for missing expectancy evidence (engine/expectancy_shadow.py).
            if _env_bool_any(("EXPECTANCY_SHADOW_TRACKING_ENABLED",), True):
                try:
                    from engine.shadow_outcome_worker import expectancy_shadow_worker

                    _register_task(
                        "expectancy_shadow_tracker",
                        lambda: self._shadow_outcome_tracker_loop(expectancy_shadow_worker),
                        restart_on_failure=True,
                    )
                    logger.info("[worker] ExpectancyShadowTracker started")
                except Exception as e:
                    logger.warning("[worker] Failed to start expectancy shadow tracker: %s", e)
            if _env_bool_any(("NEWS_SHADOW_TRACKING_ENABLED",), True):
                try:
                    from engine.shadow_outcome_worker import news_shadow_worker

                    _register_task(
                        "news_shadow_tracker",
                        lambda: self._shadow_outcome_tracker_loop(news_shadow_worker),
                        restart_on_failure=True,
                    )
                    logger.info("[worker] NewsShadowTracker started")
                except Exception as e:
                    logger.warning("[worker] Failed to start news shadow tracker: %s", e)
            if _env_bool_any(("BEYOND_LIMIT_TRACKING_ENABLED",), True):
                try:
                    from engine.shadow_outcome_worker import beyond_limit_shadow_worker

                    _register_task(
                        "beyond_limit_shadow_tracker",
                        lambda: self._shadow_outcome_tracker_loop(beyond_limit_shadow_worker),
                        restart_on_failure=True,
                    )
                    logger.info("[worker] BeyondLimitShadowTracker started")
                except Exception as e:
                    logger.warning("[worker] Failed to start beyond-limit shadow tracker: %s", e)
        else:
            logger.info("[worker] ShadowOutcomeTracker disabled for this worker instance")

        # Evidence snapshot for the engine's setup filter (services/segment_evidence.py).
        if _env_bool("SEGMENT_QUARANTINE_ENABLED", True):
            _register_task("segment_evidence", lambda: self._segment_evidence_loop(), restart_on_failure=True)

        # Owner alerts for a silent engine and old queue items (observability/owner_alerts.py).
        if _env_bool("OWNER_ALERTS_ENABLED", True):
            _register_task("owner_alerts", lambda: self._owner_alerts_loop(), restart_on_failure=True)

        # Start market monitor for NO TRADE alerts
        if config.MARKET_MONITOR_ENABLED:
            try:
                from worker.market_monitor import start_market_monitor

                _register_task("market_monitor", lambda: start_market_monitor(), restart_on_failure=True)
            except Exception as e:
                logger.warning("[worker] Failed to start market monitor: %s", e)

        # Admin engine pulse (hourly) for owner/admin channels
        _enable_pulse = str(os.getenv("WORKER_ENGINE_PULSE_ENABLED", "1")).strip().lower() in {"1", "true", "yes", "on"}
        if _enable_pulse:
            try:
                from engine.admin_pulse import start_pulse_loop

                _register_task("engine_pulse", lambda: start_pulse_loop(), restart_on_failure=True)
                logger.info("[worker] EnginePulse started")
            except Exception as e:
                logger.warning("[worker] Failed to start EnginePulse: %s", e)

        if config.CRYPTO_WS_ENABLED:
            try:
                from data.ws_ingest import run_ws_ingestor

                _register_task("ws_ingestor", lambda: run_ws_ingestor(self._stop), restart_on_failure=True)
                logger.info(
                    "[worker] WebSocket ingestor enabled master=%s crypto=%s",
                    getattr(config, "WS_INGEST_ENABLED", False),
                    config.CRYPTO_WS_ENABLED,
                )
            except Exception:
                logger.exception("[worker] Failed to start WS ingestor")
        else:
            logger.info(
                "[worker] WebSocket ingestor disabled master=%s crypto=%s; REST remains authoritative",
                getattr(config, "WS_INGEST_ENABLED", False),
                config.CRYPTO_WS_ENABLED,
            )

        # Health surveillance runs even when analytics/research is disabled.
        from engine.adaptive.lifecycle import profile_health_loop
        _register_task("adaptive_health", lambda: profile_health_loop(self._stop), restart_on_failure=True)

        # Adaptive strategy learning is analytics-only and produces SHADOW candidates.
        if _analytics_work_allowed_in_worker() and _env_bool("ADAPTIVE_LEARNING_WORKER_ENABLED", True):
            try:
                _register_task("adaptive_learning", lambda: self._adaptive_learning_loop(), restart_on_failure=True)
                logger.info("[worker] AdaptiveStrategyLearning started")
            except Exception as e:
                logger.warning("[worker] Failed to start adaptive learning loop: %s", e)

        if _env_bool("ADAPTIVE_CANDLE_CAPTURE_ENABLED", True):
            try:
                from engine.adaptive.candle_store import candle_capture_loop

                _register_task(
                    "adaptive_candle_capture", lambda: candle_capture_loop(self._stop), restart_on_failure=True
                )
                logger.info("[worker] AdaptiveCandleCapture started")
            except Exception as e:
                logger.warning("[worker] Failed to start adaptive candle capture: %s", e)

        if _env_bool("BYBIT_EXECUTION_ENABLED", False) and _env_bool("BYBIT_RECONCILIATION_ENABLED", False):
            try:
                from services.bybit_reconciler import bybit_reconciliation_loop

                _register_task(
                    "bybit_reconciliation",
                    lambda: bybit_reconciliation_loop(self._stop),
                    restart_on_failure=True,
                )
                logger.info("[worker] BybitExecutionReconciliation started")
            except Exception as e:
                logger.warning("[worker] Failed to start Bybit reconciliation: %s", e)

        if _env_bool("MT5_RECONCILIATION_ENABLED", True) and bool(
            str(os.getenv("META_API_TOKEN") or os.getenv("METAAPI_TOKEN") or "").strip()
        ):
            try:
                from services.mt5_reconciler import mt5_reconciliation_loop

                _register_task(
                    "mt5_reconciliation",
                    lambda: mt5_reconciliation_loop(self._stop),
                    restart_on_failure=True,
                )
                logger.info("[worker] MT5ExecutionReconciliation started")
            except Exception as e:
                logger.warning("[worker] Failed to start MT5 reconciliation: %s", e)
        else:
            logger.info("[worker] MT5ExecutionReconciliation disabled by configuration")

        if _env_bool("PAYMENTS_ENABLED", False) and _env_bool("PAYSTACK_WEBHOOK_RECOVERY_ENABLED", True):
            try:
                from payments.paystack_events import (
                    paystack_recovery_configuration,
                    paystack_webhook_recovery_loop,
                )

                recovery_ready, recovery_reason = paystack_recovery_configuration()
                if recovery_ready:
                    _register_task(
                        "paystack_webhook_recovery",
                        lambda: paystack_webhook_recovery_loop(self._stop),
                        restart_on_failure=True,
                    )
                    logger.info("[worker] PaystackWebhookRecovery started")
                else:
                    logger.warning(
                        "[worker] PaystackWebhookRecovery disabled reason=%s",
                        recovery_reason,
                    )
            except Exception as e:
                logger.warning("[worker] Failed to start Paystack webhook recovery: %s", e)

        # Per-user paper trading consumes Telegram-confirmed deliveries only.
        # It never routes to a broker and remains isolated from real execution state.
        if _env_bool("PAPER_TRADING_ENABLED", True):
            try:
                from core.paper_trading_service import paper_trading_service

                _register_task(
                    "paper_trading",
                    lambda: paper_trading_service.loop(self._stop),
                    restart_on_failure=True,
                )
                logger.info("[worker] PaperTradingWorker started")
            except Exception as e:
                logger.warning("[worker] Failed to start paper trading worker: %s", e)

        # ML daily retrain loop (optional) — uses BACKGROUND priority for DB work.
        if config.ML_TRAIN_ENABLED and _analytics_work_allowed_in_worker():
            try:
                _register_task("ml_train_loop", lambda: self._ml_train_loop(), restart_on_failure=True)
            except Exception as e:
                logger.warning("[worker] Failed to start ML train loop: %s", e)

        # Data drift monitor belongs to the analytics role and is opt-in here.
        if _analytics_work_allowed_in_worker() and str(os.getenv("ML_DRIFT_MONITOR_ENABLED", "0")).strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }:
            try:
                _register_task("drift_monitor", lambda: self._drift_monitor_loop(), restart_on_failure=True)
            except Exception as e:
                logger.warning("[worker] Failed to start drift monitor loop: %s", e)
        if _analytics_work_allowed_in_worker() and _env_bool("CONTINUOUS_IMPROVEMENT_REVIEW_ENABLED", True):
            try:
                from services.continuous_improvement.scheduler import continuous_improvement_loop

                _register_task(
                    "continuous_improvement_review",
                    lambda: continuous_improvement_loop(self._stop),
                    restart_on_failure=True,
                )
                logger.info("[worker] ContinuousImprovementReview started in analytics ownership lane")
            except Exception as e:
                logger.warning("[worker] Failed to start continuous-improvement review loop: %s", e)
        import time

        last_heartbeat = time.time()
        try:
            while not self._stop.is_set():
                await asyncio.sleep(1.0)
                now_mono = time.monotonic()
                for name, spec in list(managed_tasks.items()):
                    task = spec.get("task")
                    if not isinstance(task, asyncio.Task):
                        continue
                    if not task.done():
                        continue

                    restart = bool(spec.get("restart", False))
                    if restart and not self._stop.is_set():
                        try:
                            exc: BaseException | None = None
                            task_cancelled = task.cancelled()
                            if not task_cancelled:
                                with contextlib.suppress(Exception):
                                    exc = task.exception()

                            # Normal completion without exception: task finished cleanly.
                            # Do NOT restart tasks that completed without errors.
                            # Only restart tasks that crashed with an exception.
                            if exc is None and not task_cancelled:
                                logger.info(
                                    "[worker] task %s completed normally; no restart scheduled",
                                    name,
                                )
                                spec["restart"] = False
                                continue

                            if not bool(spec.get("restart_pending", False)):
                                restart_count = int(spec.get("restart_count", 0) or 0) + 1
                                spec["restart_count"] = restart_count
                                if exc is not None and is_transient_db_error(exc):
                                    delay_s = min(restart_max_s, restart_db_base_s * (2 ** min(restart_count - 1, 4)))
                                else:
                                    delay_s = min(restart_max_s, restart_base_s * (2 ** min(restart_count - 1, 4)))
                                spec["next_restart_at"] = now_mono + delay_s
                                spec["restart_pending"] = True
                                logger.warning(
                                    "[worker] task %s ended with error; restart scheduled in %.1fs (attempt=%s db_error=%s)",
                                    name,
                                    delay_s,
                                    restart_count,
                                    bool(exc is not None and is_transient_db_error(exc)),
                                )
                                continue
                            if now_mono < float(spec.get("next_restart_at", 0.0) or 0.0):
                                continue
                            factory = spec.get("factory")
                            if factory is None:
                                continue
                            logger.warning("[worker] restarting crashed task: %s", name)
                            new_task = self._spawn_task(name, factory())
                            spec["task"] = new_task
                            spec["restart_pending"] = False
                        except Exception as exc:
                            logger.error("[worker] failed to restart task %s: %s", name, exc, exc_info=True)

                now = time.time()
                if now - last_heartbeat > heartbeat_interval_s:
                    logger.debug("[worker] heartbeat: running (interval=%ss)", heartbeat_interval_s)
                    last_heartbeat = now
        finally:
            if "outcome_tracker" in managed_tasks:
                try:
                    from engine.realtime_outcome_tracker import outcome_tracker

                    await outcome_tracker.stop()
                except Exception:
                    pass

            for name, spec in list(managed_tasks.items()):
                task = spec.get("task")
                if not isinstance(task, asyncio.Task):
                    continue
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
                logger.info("[worker] task stopped: %s", name)

    async def _ecosystem_bootstrap_once(self) -> None:
        """Seed catalogue/model/strategy metadata without one long DB session hold."""
        if not is_db_configured():
            logger.info("[ecosystem_bootstrap] skipped database_not_configured")
            return
        from db.ecosystem_bootstrap import (
            CATALOGUE_VERSION,
            seed_ml_governance,
            seed_strategy_registry,
            seed_subscription_catalogue,
        )

        phase_timeout = max(
            8.0,
            _env_float("WORKER_BOOTSTRAP_PHASE_TIMEOUT_SECONDS", 20.0, minimum=8.0),
        )
        result = {"catalogue_version": CATALOGUE_VERSION}
        phases = (
            ("subscriptions", seed_subscription_catalogue),
            ("ml", seed_ml_governance),
            ("strategies", seed_strategy_registry),
        )
        for phase_name, operation in phases:
            async with get_session(
                priority="background",
                label=f"worker.ecosystem_bootstrap.{phase_name}",
                timeout_seconds=min(
                    12.0,
                    max(
                        3.0,
                        _env_float(
                            "WORKER_BOOTSTRAP_DB_ADMISSION_TIMEOUT_SECONDS",
                            8.0,
                            minimum=3.0,
                        ),
                    ),
                ),
                drop_if_busy=False,
            ) as session:
                phase_result = await asyncio.wait_for(
                    operation(session),
                    timeout=phase_timeout,
                )
                await session.commit()
                result[phase_name] = phase_result
        logger.info("[ecosystem_bootstrap] completed result=%s", result)

    async def _instrument_discovery_loop(self) -> None:
        """Persist public provider listings without holding DB sessions over I/O."""
        interval = max(300.0, _env_float("DYNAMIC_UNIVERSE_REFRESH_SECONDS", 900.0, minimum=300.0))
        top = max(10, int(os.getenv("INSTRUMENT_DISCOVERY_TOP", "150") or 150))
        while not self._stop.is_set():
            provider_rows: dict[str, list[dict]] = {}
            provider_results: dict[str, dict] = {}
            try:
                from data.connectors.coingecko_adapter import discover_instruments as coingecko_discover
                from data.connectors.defillama_adapter import discover_instruments as defillama_discover
                from data.instrument_discovery import DynamicInstrumentRegistry
                from db.ecosystem_bootstrap import persist_instrument_registry, record_discovery_run

                providers = {
                    "coingecko": coingecko_discover,
                    "defillama": defillama_discover,
                }
                registry = DynamicInstrumentRegistry()
                for provider, discover in providers.items():
                    try:
                        rows = await asyncio.wait_for(
                            asyncio.to_thread(discover, top=top),
                            timeout=max(
                                5.0, _env_float("INSTRUMENT_DISCOVERY_PROVIDER_TIMEOUT_SECONDS", 20.0, minimum=5.0)
                            ),
                        )
                        payload = list(rows or [])
                        provider_rows[provider] = payload
                        provider_results[provider] = registry.ingest(provider, payload).to_dict()
                    except Exception as exc:
                        provider_results[provider] = {
                            "provider": provider,
                            "state": "failed",
                            "reason": f"{type(exc).__name__}:{str(exc)[:160]}",
                        }
                if is_db_configured():
                    async with get_session(
                        priority="background",
                        label="worker.instrument_discovery.persist",
                        timeout_seconds=max(
                            15.0,
                            _env_float("INSTRUMENT_DISCOVERY_DB_TIMEOUT_SECONDS", 60.0, minimum=15.0),
                        ),
                        drop_if_busy=False,
                    ) as session:
                        persisted = await persist_instrument_registry(session, registry, provider_rows=provider_rows)
                        for provider, result in provider_results.items():
                            await record_discovery_run(session, provider, result)
                        await session.commit()
                    logger.info(
                        "[instrument_discovery] providers=%s persisted=%s",
                        provider_results,
                        persisted,
                    )
            except Exception as exc:
                logger.warning("[instrument_discovery] cycle failed err=%s", exc, exc_info=True)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    async def _webhook_delivery_loop(self) -> None:
        from services.platform.webhooks import deliver_webhook_batch

        interval = max(2.0, _env_float("WEBHOOK_DELIVERY_INTERVAL_SECONDS", 5.0, minimum=1.0))
        while not self._stop.is_set():
            try:
                result = await deliver_webhook_batch()
                if int(result.get("claimed") or 0):
                    logger.info("[webhook_delivery] %s", result)
            except Exception as exc:
                logger.warning("[webhook_delivery] cycle failed: %s", exc)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    def _kick(self, name: str) -> None:
        """Wake a delivery loop now instead of at its next poll (9 Nov 2026 cross-channel lag)."""
        kicks = self.__dict__.setdefault("_kicks", {})
        event = kicks.get(name)
        if event is None:
            event = kicks[name] = asyncio.Event()
        event.set()

    async def _wait_or_kick(self, name: str, timeout: float) -> None:
        kicks = self.__dict__.setdefault("_kicks", {})
        event = kicks.get(name)
        if event is None:
            event = kicks[name] = asyncio.Event()
        stop_task = asyncio.ensure_future(self._stop.wait())
        kick_task = asyncio.ensure_future(event.wait())
        try:
            await asyncio.wait({stop_task, kick_task}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in (stop_task, kick_task):
                if not task.done():
                    task.cancel()
            event.clear()

    async def _email_delivery_loop(self) -> None:
        from services.platform.email_delivery import deliver_email_outbox_batch

        interval = max(2.0, _env_float("EMAIL_DELIVERY_INTERVAL_SECONDS", 5.0, minimum=2.0))
        while not self._stop.is_set():
            try:
                result = await deliver_email_outbox_batch()
                if int(result.get("claimed") or 0):
                    logger.info("[email_delivery] %s", result)
            except Exception as exc:
                logger.warning("[email_delivery] cycle failed: %s", type(exc).__name__)
            await self._wait_or_kick("email", interval)

    async def _notification_channels_loop(self) -> None:
        from services.notification_channels import dispatch_once

        interval = max(2.0, _env_float("NOTIFICATION_CHANNELS_INTERVAL_SECONDS", 5.0, minimum=2.0))
        while not self._stop.is_set():
            try:
                result = await dispatch_once()
                if int(result.get("events") or 0):
                    logger.info("[notification_channels] %s", result)
                if int(result.get("email_queued") or 0):
                    self._kick("email")  # send the queued emails now, not at the next poll
            except Exception as exc:
                logger.warning("[notification_channels] cycle failed: %s", type(exc).__name__)
            await self._wait_or_kick("channels", interval)

    async def _web_signal_fanout_loop(self) -> None:
        """Deliver freshly generated, fully gated signals to the web channel."""
        interval = max(
            5.0,
            _env_float("WEB_SIGNAL_FANOUT_INTERVAL_SECONDS", 5.0, minimum=2.0),
        )
        initial_delay = _env_float(
            "WEB_SIGNAL_FANOUT_STARTUP_DELAY_SECONDS",
            15.0 if _is_railway_runtime() else 0.0,
            minimum=0.0,
        )
        if initial_delay > 0:
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=initial_delay)
                return
            except asyncio.TimeoutError:
                pass

        while not self._stop.is_set():
            sleep_for = interval
            try:
                from db.session import (
                    AnalyticsWorkDeferred,
                    DatabaseWorkDeferred,
                    NoncriticalWriteDropped,
                )
                from services.platform.signal_delivery import deliver_recent_web_signals

                result = await deliver_recent_web_signals()
                if int(result.get("delivered") or 0) or int(result.get("quote_failures") or 0):
                    logger.info("[web_signal_fanout] %s", result)
                if int(result.get("delivered") or 0):
                    self._kick("channels")  # push/email for the new signal now
            except (NoncriticalWriteDropped, AnalyticsWorkDeferred, DatabaseWorkDeferred) as exc:
                sleep_for = min(
                    interval,
                    max(
                        2.0,
                        _env_float(
                            "WEB_SIGNAL_FANOUT_DB_BUSY_RETRY_SECONDS",
                            3.0,
                            minimum=2.0,
                        ),
                    ),
                )
                logger.info(
                    "[web_signal_fanout] deferred reason=db_capacity retry_in_s=%.1f err=%s",
                    sleep_for,
                    type(exc).__name__,
                )
            except TimeoutError:
                sleep_for = min(
                    interval,
                    max(
                        2.0,
                        _env_float(
                            "WEB_SIGNAL_FANOUT_DB_BUSY_RETRY_SECONDS",
                            3.0,
                            minimum=2.0,
                        ),
                    ),
                )
                logger.info(
                    "[web_signal_fanout] deferred reason=db_wait_timeout retry_in_s=%.1f",
                    sleep_for,
                )
            except Exception as exc:
                logger.warning(
                    "[web_signal_fanout] cycle failed err=%s",
                    type(exc).__name__,
                    exc_info=True,
                )
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=sleep_for)
            except asyncio.TimeoutError:
                pass

    async def _expiry_loop(self) -> None:
        # Runs periodically; safe no-op when DATABASE_URL not configured.
        while not self._stop.is_set():
            try:
                if is_db_configured():

                    async def _do_expire() -> None:
                        from db.priority import DBPriority
                        from db.session import NoncriticalWriteDropped

                        try:
                            async with get_session(
                                priority=DBPriority.BACKGROUND, label="subscription_expiry"
                            ) as session:
                                _ = await expire_subscriptions(session)
                                await session.commit()
                        except NoncriticalWriteDropped:
                            logger.info(
                                "[db_background_deferred] task=subscription_expiry reason=foreground_reserved retry_in_s=3600"
                            )

                    await run_with_db_retry(_do_expire)
            except Exception:
                logger.exception("[worker] subscription expiry loop iteration failed")
            await asyncio.sleep(3600)

    async def _decision_log_retry_loop(self) -> None:
        """Flush annotations deferred while the foreground DB lane was reserved."""
        interval = max(5.0, _env_float("DECISION_LOG_RETRY_INTERVAL_SECONDS", 30.0, minimum=5.0))
        batch_size = max(1, int(os.getenv("DECISION_LOG_RETRY_BATCH_SIZE", "100") or 100))
        while not self._stop.is_set():
            try:
                from db.repository import flush_decision_log_retry_queue

                flushed = await flush_decision_log_retry_queue(batch_size)
                if flushed:
                    logger.info("[worker] decision log retry flushed=%s", flushed)
            except Exception as exc:
                logger.debug("[worker] decision log retry deferred: %s", exc)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    async def _event_outbox_relay_loop(self) -> None:
        """Replay PostgreSQL-fallback events after the Redis transport recovers."""
        from core.event_bus import publish_outbox_entry
        from core.transactional_outbox import (
            IdempotentInbox,
            OutboxRelay,
            PostgresTransactionalOutbox,
        )

        interval = max(1.0, _env_float("EVENT_OUTBOX_RELAY_INTERVAL_SECONDS", 2.0, minimum=1.0))
        batch_size = max(1, min(100, int(os.getenv("EVENT_OUTBOX_RELAY_BATCH_SIZE", "20") or 20)))
        max_attempts = max(1, min(20, int(os.getenv("EVENT_OUTBOX_MAX_ATTEMPTS", "8") or 8)))
        outbox = PostgresTransactionalOutbox(
            lease_seconds=max(15, int(os.getenv("EVENT_OUTBOX_CLAIM_LEASE_SECONDS", "60") or 60))
        )
        inbox = IdempotentInbox(ttl_seconds=30 * 24 * 3600)
        relay = OutboxRelay(
            outbox=outbox,
            inbox=inbox,
            processor=publish_outbox_entry,
            batch_size=batch_size,
            budget=max(batch_size, batch_size * 5),
            max_attempts=max_attempts,
        )
        while not self._stop.is_set():
            try:
                processed = await relay.run_once()
                if processed:
                    logger.info(
                        "[event_outbox_relay] examined=%s processed=%s failed=%s dead_lettered=%s depth=%s",
                        processed,
                        relay.metrics["processed"],
                        relay.metrics["failed"],
                        relay.metrics["dead_lettered"],
                        await outbox.depth(),
                    )
            except Exception as exc:
                logger.info(
                    "[event_outbox_relay] deferred error_type=%s detail=%s",
                    type(exc).__name__,
                    str(exc)[:240],
                )
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    async def _outcome_reconciliation_loop(self) -> None:
        """Continuously close proof-delivery gaps under one cluster lease."""
        interval = max(
            60.0,
            _env_float("OUTCOME_RECONCILIATION_INTERVAL_SECONDS", 300.0, minimum=60.0),
        )
        initial_delay = _env_float(
            "OUTCOME_RECONCILIATION_STARTUP_DELAY_SECONDS",
            30.0 if _is_railway_runtime() else 0.0,
            minimum=0.0,
        )
        if initial_delay > 0:
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=initial_delay)
                return
            except asyncio.TimeoutError:
                pass

        while not self._stop.is_set():
            try:
                from core.job_leases import acquire_scheduler_job_lease
                from services.outcome_reconciliation import (
                    ensure_outcome_projections,
                    repair_outcome_notification_outbox,
                )
                from services.performance_ledger import (
                    reconcile_all_performance_ledgers,
                    repair_partial_exit_outcomes,
                    persist_performance_reconciliation_result,
                )

                with acquire_scheduler_job_lease(
                    "outcome_reconciliation",
                    lease_seconds=max(120, int(interval)),
                ) as lease:
                    if not lease.acquired:
                        logger.info(
                            "[outcome_reconciliation] skipped owner_elsewhere backend=%s scope=%s",
                            lease.backend,
                            lease.scope,
                        )
                    elif is_db_configured():

                        async def _run_phase(label: str, operation, *, budget_seconds: float):
                            from db.priority import DBPriority

                            async with get_session(
                                priority=DBPriority.BACKGROUND,
                                label=label,
                                drop_if_busy=False,
                                timeout_seconds=min(12.0, max(3.0, budget_seconds)),
                            ) as session:
                                result = await asyncio.wait_for(
                                    operation(session),
                                    timeout=max(3.0, budget_seconds),
                                )
                                await session.commit()
                                return result

                        async def _run() -> None:
                            phase_budget = max(
                                8.0,
                                _env_float(
                                    "OUTCOME_RECONCILIATION_PHASE_BUDGET_SECONDS",
                                    30.0,
                                    minimum=8.0,
                                ),
                            )
                            outbox_limit = max(
                                1,
                                min(
                                    100,
                                    int(os.getenv("OUTCOME_OUTBOX_REPAIR_BATCH_LIMIT", "25") or 25),
                                ),
                            )

                            result = await _run_phase(
                                "outcome_reconciliation.projections",
                                lambda session: ensure_outcome_projections(
                                    session,
                                    queue_notifications=False,
                                ),
                                budget_seconds=phase_budget,
                            )
                            # Financial/performance truth is safety-critical and must
                            # not be blocked by a slow notification-repair batch.
                            repaired_partial_exits = await _run_phase(
                                "outcome_reconciliation.partial_exits",
                                repair_partial_exit_outcomes,
                                budget_seconds=phase_budget,
                            )
                            performance_user_limit = max(
                                1,
                                min(
                                    50,
                                    int(
                                        os.getenv(
                                            "OUTCOME_PERFORMANCE_RECONCILIATION_USER_LIMIT",
                                            "2",
                                        )
                                        or 2
                                    ),
                                ),
                            )
                            performance_result = await _run_phase(
                                "outcome_reconciliation.performance",
                                lambda session: reconcile_all_performance_ledgers(
                                    session,
                                    limit_users=performance_user_limit,
                                ),
                                budget_seconds=phase_budget,
                            )
                            await persist_performance_reconciliation_result(
                                performance_result,
                                persist_cursor=True,
                            )

                            outbox_repair = None
                            outbox_error = None
                            try:
                                outbox_repair = await _run_phase(
                                    "outcome_reconciliation.outbox",
                                    lambda session: repair_outcome_notification_outbox(
                                        session,
                                        limit=outbox_limit,
                                    ),
                                    budget_seconds=phase_budget,
                                )
                            except Exception as exc:
                                outbox_error = f"{type(exc).__name__}: {exc}"
                                logger.warning(
                                    "[outcome_reconciliation] notification outbox repair deferred after truth reconciliation: %s",
                                    outbox_error,
                                )

                            logger.info(
                                "[outcome_reconciliation] completed outcome=%s partial_exit_repairs=%s performance=%s outbox=%s outbox_error=%s",
                                result.as_dict(),
                                repaired_partial_exits,
                                performance_result.as_dict(),
                                outbox_repair.as_dict() if outbox_repair is not None else None,
                                outbox_error,
                            )
                            if performance_result.certification_failed:
                                raise RuntimeError(
                                    "performance ledger certification failed: all examined users failed; "
                                    f"reconciliation_id={performance_result.reconciliation_id} "
                                    f"reasons={performance_result.failed_users_by_reason}"
                                )

                        await run_with_db_retry(_run)
            except Exception as exc:
                if type(exc).__name__ == "AnalyticsWorkDeferred":
                    logger.info(
                        "[outcome_reconciliation] deferred reason=db_foreground_pressure detail=%s",
                        exc,
                    )
                else:
                    logger.warning(
                        "[outcome_reconciliation] iteration failed: %s",
                        exc,
                        exc_info=True,
                    )
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

    async def _adaptive_learning_loop(self) -> None:
        """Publish approved profiles and build bounded SHADOW challengers."""
        from engine.adaptive.lifecycle import adaptive_learning_loop
        await adaptive_learning_loop(self._stop)

    async def _ml_train_loop(self) -> None:
        """Periodically retrain the ML model from Postgres outcomes."""
        # Import inside to avoid startup failures if deps missing in minimal envs
        try:
            from ml import train_model as ml_train
        except Exception as exc:  # pragma: no cover
            logger.warning("[worker] ML train loop disabled (import failed): %s", exc)
            return

        interval = max(3600, int(getattr(config, "ML_TRAIN_INTERVAL_SECONDS", 86400) or 86400))
        initial_delay = _env_float(
            "ML_TRAIN_STARTUP_DELAY_SECONDS",
            300.0 if _is_railway_runtime() else 0.0,
            minimum=0.0,
        )
        if initial_delay > 0:
            logger.info("[worker] ML train loop delayed %.1fs to avoid startup DB pressure", initial_delay)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=initial_delay)
                return
            except asyncio.TimeoutError:
                pass

        while not self._stop.is_set():
            try:
                ok = await ml_train.main()
                if ok:
                    logger.info("[worker] ML model retrained successfully")
                else:
                    logger.info("[worker] ML model retrain skipped/failed (insufficient data)")
            except Exception as exc:  # pragma: no cover
                logger.error("[worker] ML train loop error: %s", exc)

            # Sleep until next window or until stop requested
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    async def _drift_retrain_once(self, ml_train_module, lookback_days: int = 7) -> None:
        try:
            logger.warning("[worker] starting drift-triggered ML retrain lookback_days=%s", lookback_days)
            ok = await ml_train_module.main(lookback_days=max(1, int(lookback_days or 7)))
            if ok:
                logger.info("[worker] drift-triggered ML retrain completed successfully")
            else:
                logger.info("[worker] drift-triggered ML retrain skipped/failed")
        except Exception as exc:
            logger.error("[worker] drift-triggered ML retrain error: %s", exc)
        finally:
            try:
                state.set_sync("signalrankai:ml:drift:retrain_running", "0", ex=300)
            except Exception:
                pass

    async def _drift_monitor_loop(self) -> None:
        """Compare live feature distributions against baseline and alert admins on drift."""
        interval = max(900, int(os.getenv("ML_DRIFT_CHECK_INTERVAL_SECONDS", "3600") or 3600))
        psi_threshold = float(os.getenv("ML_DRIFT_PSI_THRESHOLD", "0.25") or 0.25)
        retrain_on_drift = str(os.getenv("ML_DRIFT_RETRAIN_ON_DETECT", "1")).strip().lower() in {
            "1",
            "true",
            "yes",
            "on",
        }
        initial_delay = _env_float(
            "ML_DRIFT_STARTUP_DELAY_SECONDS",
            180.0 if _is_railway_runtime() else 0.0,
            minimum=0.0,
        )
        if initial_delay > 0:
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=initial_delay)
                return
            except asyncio.TimeoutError:
                pass

        while not self._stop.is_set():
            try:
                from ml.drift_monitor import detect_feature_drift, detect_prediction_starvation
                from ml import train_model as ml_train

                baseline_path = os.getenv("ML_BASELINE_FEATURE_STATS_PATH", "ml/baseline_feature_stats.json")
                live_path = os.getenv("ML_LIVE_FEATURE_STATS_PATH", "ml/live_feature_stats.json")

                if os.path.exists(baseline_path) and os.path.exists(live_path):
                    with open(baseline_path, "r", encoding="utf-8") as fb:
                        baseline = json.load(fb) or {}
                    with open(live_path, "r", encoding="utf-8") as fl:
                        live = json.load(fl) or {}
                    drift_source = "files"
                else:
                    from ml.live_drift import (
                        load_durable_feature_baseline,
                        load_live_feature_samples,
                        load_live_prediction_samples,
                    )

                    baseline = await load_durable_feature_baseline()
                    live = load_live_feature_samples()
                    live_predictions = load_live_prediction_samples()
                    drift_source = "durable_champion+redis_live"
                    if not baseline or not live:
                        raise FileNotFoundError("durable baseline/live feature sample not available yet")

                result = detect_feature_drift(
                    baseline_features=dict(baseline),
                    live_features=dict(live),
                    psi_threshold=psi_threshold,
                    minimum_samples=max(10, int(os.getenv("ML_DRIFT_MIN_LIVE_SAMPLES", "50") or 50)),
                    minimum_features=max(1, int(os.getenv("ML_DRIFT_MIN_EVALUATED_FEATURES", "5") or 5)),
                )
                result["source"] = drift_source
                try:
                    from ml.live_drift import load_live_prediction_samples

                    live_predictions = load_live_prediction_samples()
                except Exception:
                    live_predictions = []
                prediction_health = detect_prediction_starvation(
                    list(live_predictions or []),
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
                result["prediction_health"] = prediction_health
                logger.info(
                    "[ml_drift_check] feature_actionable=%s feature_drift=%s prediction_actionable=%s "
                    "prediction_starvation=%s samples=%s pass_rate=%s raw_max=%s threshold_min=%s source=%s",
                    result.get("actionable"),
                    result.get("drift_detected"),
                    prediction_health.get("actionable"),
                    prediction_health.get("starvation_detected"),
                    prediction_health.get("samples"),
                    prediction_health.get("pass_rate"),
                    prediction_health.get("raw_max"),
                    prediction_health.get("threshold_min"),
                    drift_source,
                )
                if bool(prediction_health.get("starvation_detected")):
                    try:
                        ttl = max(1800, interval * 2)
                        state.set_sync("signalrankai:ml:starvation:mode", "detected", ex=ttl)
                        state.set_sync(
                            "signalrankai:ml:starvation:pass_rate",
                            str(prediction_health.get("pass_rate")),
                            ex=ttl,
                        )
                        state.set_sync(
                            "signalrankai:ml:starvation:raw_max",
                            str(prediction_health.get("raw_max")),
                            ex=ttl,
                        )
                        state.set_sync(
                            "signalrankai:ml:starvation:threshold_min",
                            str(prediction_health.get("threshold_min")),
                            ex=ttl,
                        )
                        state.set_sync("signalrankai:ml:starvation:detected_at", str(time.time()), ex=ttl)
                    except Exception:
                        pass
                    logger.warning("[ml_prediction_starvation] %s", prediction_health)
                else:
                    try:
                        state.set_sync("signalrankai:ml:starvation:mode", "normal", ex=max(600, interval))
                    except Exception:
                        pass

                if bool(result.get("drift_detected")):
                    severity = 0.0
                    try:
                        severity = max(float(v) for v in (result.get("psi_scores") or {}).values())
                    except Exception:
                        severity = float(psi_threshold)
                    try:
                        state.set_sync("signalrankai:ml:drift:mode", "penalize", ex=max(1800, interval * 2))
                        state.set_sync("signalrankai:ml:drift:severity", f"{severity:.6f}", ex=max(1800, interval * 2))
                        state.set_sync(
                            "signalrankai:ml:drift:detected_at", str(time.time()), ex=max(1800, interval * 2)
                        )
                    except Exception:
                        pass
                    try:
                        prior_consecutive = int(state.get_sync("signalrankai:ml:drift:consecutive") or 0)
                    except Exception:
                        prior_consecutive = 0
                    consecutive = prior_consecutive + 1
                    try:
                        state.set_sync(
                            "signalrankai:ml:drift:consecutive",
                            str(consecutive),
                            ex=max(1800, interval * 4),
                        )
                    except Exception:
                        pass
                    await self._notify_admin_drift(result)
                    required_consecutive = max(
                        1,
                        int(os.getenv("ML_DRIFT_REQUIRED_CONSECUTIVE_CHECKS", "2") or 2),
                    )
                    if (
                        retrain_on_drift
                        and consecutive >= required_consecutive
                        and str(state.get_sync("signalrankai:ml:drift:retrain_running") or "").strip() != "1"
                    ):
                        try:
                            state.set_sync("signalrankai:ml:drift:retrain_running", "1", ex=max(1800, interval * 2))
                            asyncio.create_task(self._drift_retrain_once(ml_train, lookback_days=7))
                        except Exception as exc:
                            logger.debug("[worker] could not schedule drift retrain: %s", exc)
                else:
                    try:
                        state.set_sync("signalrankai:ml:drift:mode", "normal", ex=max(600, interval))
                        state.set_sync("signalrankai:ml:drift:severity", "0", ex=max(600, interval))
                        state.set_sync("signalrankai:ml:drift:consecutive", "0", ex=max(600, interval))
                    except Exception:
                        pass
            except Exception as exc:
                logger.debug("[worker] drift monitor skipped: %s", exc)

            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    async def _outcome_tracker_loop(self, outcome_tracker) -> None:
        await outcome_tracker.start()
        try:
            while not self._stop.is_set():
                task = getattr(outcome_tracker, "_task", None)
                if isinstance(task, asyncio.Task) and task.done():
                    exc = None
                    try:
                        exc = task.exception()
                    except Exception:
                        exc = None
                    if exc is not None:
                        raise exc
                    break
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    continue
        finally:
            with contextlib.suppress(Exception):
                await outcome_tracker.stop()

    async def _segment_evidence_loop(self) -> None:
        from services.segment_evidence import refresh_once

        try:
            interval = max(60.0, float(os.getenv("SEGMENT_EVIDENCE_REFRESH_SECONDS", "900") or 900))
        except ValueError:
            interval = 900.0
        # 11 Nov 2026: the whole refresh was cancelled at ``interval`` (15 min) on a busy
        # database, every time, so the snapshot never updated. The first (cold) refresh
        # may take long; later ones read only recent hours. A failure retries soon.
        try:
            budget = max(interval, float(os.getenv("SEGMENT_EVIDENCE_REFRESH_BUDGET_SECONDS", "3600") or 3600))
        except ValueError:
            budget = 3600.0
        while not self._stop.is_set():
            wait = interval
            started = time.monotonic()
            try:
                segments = await asyncio.wait_for(refresh_once(), timeout=budget)
                logger.info("[worker] segment evidence refreshed segments=%s elapsed_s=%.1f", segments,
                            time.monotonic() - started)
            except Exception as exc:
                wait = min(interval, 60.0)
                logger.warning("[worker] segment evidence refresh failed: %s: %s (retry in %.0fs)",
                               type(exc).__name__, str(exc)[:200], wait)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=wait)
            except asyncio.TimeoutError:
                continue

    async def _owner_alerts_loop(self) -> None:
        from observability.owner_alerts import run_checks_once

        try:
            interval = max(60.0, float(os.getenv("OWNER_ALERTS_INTERVAL_SECONDS", "120") or 120))
        except ValueError:
            interval = 120.0
        while not self._stop.is_set():
            try:
                await run_checks_once()
            except Exception as exc:
                logger.warning("[worker] owner alert checks failed: %s", type(exc).__name__)
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=interval)
            except asyncio.TimeoutError:
                continue

    async def _shadow_outcome_tracker_loop(self, shadow_outcome_worker) -> None:
        await shadow_outcome_worker.start()
        try:
            while not self._stop.is_set():
                task = getattr(shadow_outcome_worker, "_task", None)
                if isinstance(task, asyncio.Task) and task.done():
                    exc = None
                    try:
                        exc = task.exception()
                    except Exception:
                        exc = None
                    if exc is not None:
                        raise exc
                    break
                try:
                    await asyncio.wait_for(self._stop.wait(), timeout=5.0)
                except asyncio.TimeoutError:
                    continue
        finally:
            with contextlib.suppress(Exception):
                await shadow_outcome_worker.stop()

    async def _notify_admin_drift(self, result: dict) -> None:
        token = (os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
        if not token:
            return

        try:
            import requests
            from config import OWNER_IDS, ADMIN_IDS

            recipients = sorted({int(x) for x in ((OWNER_IDS or set()) | (ADMIN_IDS or set()))})
            if not recipients:
                return

            drifting = list(result.get("drifting_features") or [])
            top = ", ".join(drifting[:8]) if drifting else "unknown"
            from core.health_notifications import claim_health_notification

            claimed, claim_key = await asyncio.to_thread(
                claim_health_notification,
                "ml_drift_detected",
                {
                    "features": sorted(str(name) for name in drifting),
                    "psi_scores": result.get("psi_scores") or {},
                },
                ttl_seconds=max(
                    300,
                    int(os.getenv("ML_DRIFT_NOTIFICATION_DEDUPE_SECONDS", "21600") or 21600),
                ),
            )
            if not claimed:
                logger.info("[drift_notification] duplicate suppressed key=%s", claim_key)
                return
            text = (
                "⚠️ ML Data Drift Detected\n"
                f"Features drifting: {top}\n"
                "Action: trigger retraining with hyperparameter tuning."
            )
            for rid in recipients:
                try:
                    requests.post(
                        f"https://api.telegram.org/bot{token}/sendMessage",
                        json={"chat_id": int(rid), "text": text},
                        timeout=8,
                    )
                except Exception:
                    continue
        except Exception:
            return


async def _amain() -> None:
    worker = Worker()

    loop = asyncio.get_running_loop()

    def _handle_sig(*_: object) -> None:
        worker.request_stop()

    # NOTE: `loop.add_signal_handler` only works in the main thread on Unix.
    # In RUN_MODE=all we run the worker in a background thread, so skip
    # installing signal handlers there.
    if threading.current_thread() is threading.main_thread():
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, _handle_sig)
            except NotImplementedError:
                # Windows event loop may not support add_signal_handler
                pass

    await worker.run()


def main() -> None:
    # Worker is a long-running loop; do not apply run_sync timeout.
    run_sync(_amain(), timeout=None)


if __name__ == "__main__":
    main()
