from typing import Any
from utils.async_runner import run_sync
import threading
from core.redis_state import state, mark_signal_delivered_sync
from core.telemetry import observe_signal_dispatch
from apscheduler.schedulers.background import BackgroundScheduler


async def _handle_unknown_command(update, context):
    """Reply gracefully to unsupported Telegram commands."""
    try:
        if getattr(update, "message", None) is not None:
            await update.message.reply_text("Unknown command. Send /help for available commands.")
    except Exception:
        pass



def _human_utc(value) -> str:
    """'07 Dec 15:38 UTC' from an ISO timestamp; the raw text when it does not parse."""
    try:
        from datetime import datetime as _dt, timezone as _tz

        parsed = _dt.fromisoformat(str(value).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_tz.utc)
        return parsed.astimezone(_tz.utc).strftime("%d %b %H:%M UTC")
    except Exception:
        return str(value)

def _increment_successful_delivery_stat() -> None:
    try:
        from engine.stats_manager import stats as _global_stats
        _global_stats.increment_delivered(1)
    except Exception:
        pass


def is_formatter_failure_terminal(delivery_state: str | None) -> bool:
    return str(delivery_state or "").strip().lower() == "formatter_failed"


def _resend_lock_scope() -> str:
    """Stable resend-lock scope for this deployment.

    Project + environment, never service replica: every replica of the same
    environment shares the lock; different environments never collide.
    Reuses the canonical scheduler scope so the reported identity always
    matches the lease the resend job actually acquires.
    """
    explicit = str(os.getenv("RESEND_JOB_LOCK_SCOPE") or "").strip()
    if explicit:
        return explicit
    from core.job_leases import scheduler_job_scope

    return scheduler_job_scope("resend_unsent_signals")


def _resend_advisory_lock() -> tuple[str, int]:
    """Stable lock identity for the resend job in the active environment.

    Returns ``(scope, advisory_lock_id)``. An explicit RESEND_JOB_LOCK_ID
    override takes precedence for operator-forced isolation.
    """
    explicit_id = str(os.getenv("RESEND_JOB_LOCK_ID") or "").strip()
    if explicit_id:
        return (explicit_id, 0)
    from core.job_leases import lock_id_for_scope

    scope = _resend_lock_scope()
    return (scope, lock_id_for_scope(scope))


def resend_unsent_signals_job():
    """Run bounded resend recovery under one cross-replica owner lease."""
    try:
        from db.session import _get_global_engine
        if _get_global_engine() is None:
            logger.warning("[resend] DB engine not initialised — skipping job")
            return
    except Exception as preflight_error:
        logger.warning("[resend] DB engine pre-flight failed: %s", preflight_error)
        return

    # A budget-exhausted resend cycle must back off instead of waking every
    # scheduler tick and competing with outcome notifications for DB/Telegram
    # capacity. The deadline is shared through Redis when available.
    try:
        backoff_until = float(state.cache_get_sync("resend:budget_backoff_until") or 0)
        if backoff_until > time.time():
            logger.debug(
                "[resend] budget backoff active remaining_s=%.1f",
                backoff_until - time.time(),
            )
            return
    except Exception:
        pass

    from core.job_leases import acquire_scheduler_job_lease
    lease_seconds = max(30, int(os.getenv("RESEND_JOB_LEASE_SECONDS", "45") or 45))
    try:
        _lock_scope, _lock_id = _resend_advisory_lock()
        logger.debug("[resend] advisory lock identity scope=%s lock_id=%s", _lock_scope, _lock_id)
    except Exception:
        logger.debug("[resend] advisory lock identity unavailable", exc_info=True)
    with acquire_scheduler_job_lease("resend_unsent_signals", lease_seconds=lease_seconds) as lease:
        if not lease.acquired:
            logger.info(
                "[resend] standby: active delivery owner holds lease backend=%s scope=%s",
                lease.backend,
                lease.scope,
            )
            return
        try:
            if _env_bool("RESEND_SKIP_WHEN_ENGINE_FANOUT_ACTIVE", False):
                fanout_lock = state.cache_get_sync("engine_delivery_fanout:active")
                if fanout_lock:
                    logger.info("[resend] skipped: engine delivery fanout active")
                    return
        except Exception:
            pass
        try:
            from db.session import critical_db_work_active
            if critical_db_work_active() and _env_bool("RESEND_SKIP_WHEN_CRITICAL_DB_ACTIVE", True):
                logger.info("[resend] deferred: interactive/critical DB work active")
                return
        except Exception:
            pass
        try:
            import asyncio
            job_timeout = max(10.0, float(os.getenv("RESEND_JOB_TIMEOUT_SECONDS", "25") or 25))
            run_sync(asyncio.wait_for(_resend_unsent_signals_async(), timeout=job_timeout))
        except TimeoutError:
            logger.info("[resend] job budget reached; remaining work deferred")
        except Exception:
            logger.exception("[resend] resend_unsent_signals_job failed")


async def _resend_unsent_signals_async():
    """Async core of the resend job \u2014 all deliveries share one event loop / Bot instance."""
    try:
        from db.session import get_session
        from db.pg_features import (
            list_active_signals,
            record_signal_delivery,
            mark_signal_delivery_result,
        )
        from signalrank_telegram.tier_delivery import TierDeliveryManager, operator_recovery_observation
        from db.access import resolve_product_tier
        from .formatter import format_signal, signal_format_diagnostics
        from services.trade_profiles import infer_trade_profile
        from services.user_intelligence import (
            get_user_trading_preferences,
            personalize_signal_for_preferences,
            signal_matches_preferences,
        )
        import asyncio

        delivery_mgr = TierDeliveryManager()
        _job_budget_seconds = max(10.0, float(os.getenv("RESEND_JOB_BUDGET_SECONDS", "20") or 20))
        _job_deadline = time.monotonic() + _job_budget_seconds
        _budget_exhausted = False

        # Fetch user IDs with a direct async call \u2014 avoids calling
        # get_all_user_ids_compat() (which uses run_sync() internally and would
        # spawn a nested thread+event-loop inside the already-running loop).
        from db.pg_features import list_all_user_telegram_ids
        from sqlalchemy import or_, select
        from db.models import Outcome, RuntimeState, SignalDelivery, User
        formatter_failed_signal_ids: set[str] = set()
        terminal_signal_ids: set[str] = set()
        delivery_terminal_signal_ids: set[str] = set()
        db_product_tiers: dict[int, str] = {}
        try:
            async with get_session(priority="background", label="signalrank_telegram_bot") as _bootstrap_session:
                user_ids = await list_all_user_telegram_ids(_bootstrap_session)
                raw_signals = await list_active_signals(_bootstrap_session, max_age_days=1, limit=max(10, int(os.getenv("RESEND_CANDIDATE_QUERY_LIMIT", "50") or 50)))
                failed_rows = await _bootstrap_session.execute(
                    select(SignalDelivery.signal_id).where(
                        SignalDelivery.delivery_state == "formatter_failed"
                    )
                )
                formatter_failed_signal_ids = {
                    str(value) for value in (failed_rows.scalars().all() or []) if value
                }
                _signal_ids = [
                    str(getattr(signal, "signal_id", "") or "")
                    for signal in (raw_signals or [])
                    if getattr(signal, "signal_id", None)
                ]
                if _signal_ids:
                    terminal_rows = await _bootstrap_session.execute(
                        select(Outcome.signal_id, Outcome.status).where(
                            Outcome.signal_id.in_(_signal_ids)
                        )
                    )
                    _terminal_statuses = {"tp", "tp1", "tp2", "tp3", "sl", "invalid", "time_stop"}
                    terminal_signal_ids = {
                        str(signal_id)
                        for signal_id, status in (terminal_rows.all() or [])
                        if str(status or "").strip().lower() in _terminal_statuses
                    }

                    from utils.timeutils import now_utc_naive as _resend_now_utc_naive
                    _resend_terminal_prefix = "resend_terminal:"
                    _resend_terminal_keys = [
                        f"{_resend_terminal_prefix}{signal_id}"
                        for signal_id in _signal_ids
                    ]
                    delivery_terminal_rows = await _bootstrap_session.execute(
                        select(RuntimeState.key).where(
                            RuntimeState.key.in_(_resend_terminal_keys),
                            or_(
                                RuntimeState.expires_at.is_(None),
                                RuntimeState.expires_at > _resend_now_utc_naive(),
                            ),
                        )
                    )
                    delivery_terminal_signal_ids = {
                        str(key)[len(_resend_terminal_prefix):]
                        for key in (delivery_terminal_rows.scalars().all() or [])
                        if str(key or "").startswith(_resend_terminal_prefix)
                    }
                user_rows = (
                    await _bootstrap_session.execute(
                        select(User).where(User.telegram_user_id.in_([int(uid) for uid in (user_ids or [])]))
                    )
                ).scalars().all()
                for user_row in user_rows:
                    db_product_tiers[int(user_row.telegram_user_id)] = await resolve_product_tier(
                        _bootstrap_session,
                        user_row,
                    )
                await _bootstrap_session.commit()
        except Exception as bootstrap_err:
            if type(bootstrap_err).__name__ == "NoncriticalWriteDropped":
                logger.info("[resend] skipped: DB gate busy during bootstrap")
                return
            raise
        # Always include configured owner/admin IDs as a fallback audience,
        # even if user rows are missing in DB due onboarding races.
        try:
            from config import OWNER_IDS, ADMIN_IDS
            _fallback_ids = set(int(x) for x in (OWNER_IDS or set())) | set(int(x) for x in (ADMIN_IDS or set()))
            if _fallback_ids:
                user_ids = list(user_ids or []) + sorted(_fallback_ids)
        except Exception:
            pass
        # Defensive dedupe: malformed joins or legacy rows can surface duplicates.
        try:
            user_ids = sorted({int(uid) for uid in (user_ids or [])})
        except Exception:
            user_ids = list(user_ids or [])

        allowlist_raw = str(os.getenv("DELIVERY_AUDIENCE_ALLOWLIST", "") or "").strip()
        from core.env import runtime_environment_name
        app_env = runtime_environment_name("development")
        restriction_mode = _env_bool("DELIVERY_AUDIENCE_RESTRICTION_MODE", False)
        testing_mode = _env_bool_any(
            ("PUBLIC_TESTING_MODE", "FULL_SYSTEM_STAGING_TEST_MODE", "FULL_SYSTEM_STAGING_TEST_ACTIVE"),
            False,
        )
        allowlist_enforced = restriction_mode or (app_env != "production" and testing_mode)
        allowlist_ids: set[int] = set()
        if allowlist_raw and allowlist_enforced:
            for token in allowlist_raw.replace(";", ",").split(","):
                try:
                    allowlist_ids.add(int(token.strip()))
                except (TypeError, ValueError):
                    continue
            before_count = len(user_ids)
            user_ids = [uid for uid in user_ids if int(uid) in allowlist_ids]
            logger.info(
                "[resend] delivery audience allowlist active requested=%s matched=%s before=%s",
                len(allowlist_ids),
                len(user_ids),
                before_count,
            )
        elif allowlist_raw:
            logger.info(
                "[resend] delivery audience allowlist is diagnostic-only app_env=%s restriction_mode=%s",
                app_env,
                restriction_mode,
            )
        elif allowlist_enforced and _env_bool("RESEND_AUDIENCE_ALLOWLIST_ONLY", False):
            logger.warning("[resend] skipped: RESEND_AUDIENCE_ALLOWLIST_ONLY=1 but DELIVERY_AUDIENCE_ALLOWLIST is empty")
            return

        # Put the primary owner first, then cap work per run. This prevents a
        # stale backlog for secondary admins from starving live callbacks/outcomes.
        primary_owner = None
        try:
            primary_owner_raw = str(os.getenv("TELEGRAM_OWNER_ID", "") or "").strip()
            if primary_owner_raw:
                primary_owner = int(primary_owner_raw)
            elif OWNER_IDS:
                primary_owner = sorted(int(x) for x in OWNER_IDS)[0]
        except Exception:
            primary_owner = None
        if primary_owner in user_ids:
            user_ids = [primary_owner] + [uid for uid in user_ids if uid != primary_owner]
        max_users = max(1, int(os.getenv("RESEND_MAX_USERS_PER_RUN", "6") or 6))
        if len(user_ids) > max_users:
            # Keep the primary owner in every proof run, but rotate the remaining
            # audience deterministically so users beyond the first page are not starved.
            ordered_others = [uid for uid in user_ids if uid != primary_owner]
            owner_slots = 1 if primary_owner in user_ids else 0
            rotating_slots = max(1, max_users - owner_slots)
            interval_seconds = max(15, int(os.getenv("RESEND_UNSENT_INTERVAL_SECONDS", os.getenv("RESEND_INTERVAL_SECONDS", "60")) or 60))
            bucket = int(time.time() // interval_seconds)
            start = (bucket * rotating_slots) % max(1, len(ordered_others))
            rotated = (ordered_others[start:] + ordered_others[:start])[:rotating_slots]
            user_ids = ([primary_owner] if owner_slots else []) + rotated
            logger.info(
                "[resend] audience round_robin total=%s selected=%s start=%s owner_included=%s",
                len(ordered_others) + owner_slots,
                len(user_ids),
                start,
                bool(owner_slots),
            )

        if not user_ids:
            logger.warning("[resend] audience empty after DB, owner/admin, and allowlist filtering")
            return

        # Cache user tiers once per run for consistent routing and diagnostics.
        user_tier_map: dict[int, str] = {}
        tier_counts: dict[str, int] = {}
        include_free_in_resend = str(
            os.getenv("RESEND_INCLUDE_FREE", "1") or "1"
        ).strip().lower() in {"1", "true", "yes", "on"}
        try:
            from config import OWNER_IDS as _OWNER_IDS, ADMIN_IDS as _ADMIN_IDS
            _owner_ids = {int(value) for value in (_OWNER_IDS or set())}
            _admin_ids = {int(value) for value in (_ADMIN_IDS or set())}
        except Exception:
            _owner_ids, _admin_ids = set(), set()
        for _uid in user_ids:
            _uid_int = int(_uid)
            if _uid_int in _owner_ids:
                _tier = "owner"
            elif _uid_int in _admin_ids:
                _tier = "admin"
            else:
                _tier = str(db_product_tiers.get(_uid_int, "free") or "free").lower()
            _tier = _normalized_delivery_tier(_tier)
            user_tier_map[_uid_int] = _tier
            tier_counts[_tier] = int(tier_counts.get(_tier, 0) or 0) + 1
        try:
            logger.info(f"[resend] audience users={len(user_ids)} tiers={tier_counts}")
        except Exception:
            pass

        # The bootstrap DB session is released before formatting and sending.
        if formatter_failed_signal_ids:
            raw_signals = [
                signal for signal in (raw_signals or [])
                if str(getattr(signal, "signal_id", "") or "") not in formatter_failed_signal_ids
            ]
            logger.info("[resend] suppressed formatter_failed signals=%s", len(formatter_failed_signal_ids))

        if delivery_terminal_signal_ids:
            raw_signals = [
                signal for signal in (raw_signals or [])
                if str(getattr(signal, "signal_id", "") or "") not in delivery_terminal_signal_ids
            ]
            logger.info(
                "[resend] suppressed delivery-terminal signals=%s",
                len(delivery_terminal_signal_ids),
            )

        if not raw_signals:
            logger.info("[resend] no active signals found in last 24h")
            return

        resend_min_score = float(os.getenv("RESEND_MIN_SCORE", "75") or 75)
        resend_max_signals = int(os.getenv("RESEND_MAX_SIGNALS", "3") or 3)

        from signalrank_telegram.resend_selection import (
            has_fresh_resend, rank_resend_candidates, resend_payload, take_distinct_fresh_resends,
        )

        # A stale high score must not consume a bucket or a delivery slot ahead
        # of a lower-scored fresh version of the same asset/timeframe.
        signals = rank_resend_candidates(raw_signals, resend_min_score)
        try:
            from engine.delivery_freshness import evaluate_signal_age, evaluate_time_to_telegraph

            # Optional housekeeping cannot consume the send deadline while a
            # fresh opportunity waits. Without fresh work, keep writes bounded.
            housekeeping_slots = 0 if has_fresh_resend(signals) else max(1, resend_max_signals)
            fresh_ranked = []
            for signal_row in signals:
                payload = resend_payload(signal_row)
                sid = str(getattr(signal_row, "signal_id", "") or "")
                age_result = evaluate_signal_age(payload)
                if not age_result.ok:
                    logger.info(
                        "[resend] skipped stale signal=%s asset=%s tf=%s reason=%s age=%.1fm max=%.1fm remaining=%.1f%%",
                        sid,
                        getattr(signal_row, "asset", ""),
                        getattr(signal_row, "timeframe", ""),
                        age_result.reason,
                        float(age_result.age_minutes or 0.0),
                        float(age_result.max_age_minutes or 0.0),
                        float(age_result.opportunity_remaining_pct or 0.0),
                    )
                    if housekeeping_slots <= 0:
                        continue
                    housekeeping_slots -= 1
                    try:
                        async with get_session(
                            priority="background",
                            label="resend.expire_analytically_stale",
                            timeout_seconds=2.0,
                        ) as expire_session:
                            from db.pg_features import expire_signal as _expire
                            await _expire(expire_session, sid)
                            await expire_session.commit()
                    except Exception:
                        pass
                    continue

                queue_result = evaluate_time_to_telegraph(payload)
                if not queue_result.ok:
                    logger.info(
                        "[resend] skipped queue-stale signal=%s asset=%s tf=%s reason=%s queue_age=%.1fs max=%.1fs",
                        sid,
                        getattr(signal_row, "asset", ""),
                        getattr(signal_row, "timeframe", ""),
                        queue_result.reason,
                        float(queue_result.queue_age_seconds or 0.0),
                        float(queue_result.max_queue_age_seconds or 0.0),
                    )
                    # Persist a delivery-terminal marker instead of mutating the
                    # analytical signal/lifecycle. This prevents the same signal
                    # version from being reconsidered every scheduler tick while
                    # monitoring/outcome tracking remains intact.
                    if housekeeping_slots <= 0:
                        continue
                    housekeeping_slots -= 1
                    try:
                        from datetime import timedelta as _resend_timedelta
                        from sqlalchemy.dialects.postgresql import insert as _pg_insert
                        from db.models import RuntimeState as _RuntimeState
                        from utils.timeutils import now_utc_naive as _resend_now_utc_naive

                        _terminal_ttl = max(
                            3600,
                            int(
                                os.getenv(
                                    "RESEND_TERMINAL_TTL_SECONDS",
                                    "172800",
                                )
                                or 172800
                            ),
                        )
                        _terminal_now = _resend_now_utc_naive()
                        _terminal_key = f"resend_terminal:{sid}"[:128]
                        _terminal_value = {
                            "state": "EXPIRED_IN_QUEUE",
                            "reason": str(queue_result.reason or "")[:256],
                            "queue_age_seconds": float(
                                queue_result.queue_age_seconds or 0.0
                            ),
                            "max_queue_age_seconds": float(
                                queue_result.max_queue_age_seconds or 0.0
                            ),
                            "marked_at": _terminal_now.isoformat(),
                            "source": "telegram_resend_freshness",
                        }
                        async with get_session(
                            priority="background",
                            label="resend.mark_delivery_terminal",
                            timeout_seconds=2.0,
                        ) as terminal_session:
                            await terminal_session.execute(
                                _pg_insert(_RuntimeState.__table__)
                                .values(
                                    key=_terminal_key,
                                    value=_terminal_value,
                                    expires_at=(
                                        _terminal_now
                                        + _resend_timedelta(seconds=_terminal_ttl)
                                    ),
                                    updated_at=_terminal_now,
                                )
                                .on_conflict_do_update(
                                    index_elements=[_RuntimeState.key],
                                    set_={
                                        "value": _terminal_value,
                                        "expires_at": (
                                            _terminal_now
                                            + _resend_timedelta(
                                                seconds=_terminal_ttl
                                            )
                                        ),
                                        "updated_at": _terminal_now,
                                    },
                                )
                            )
                            await terminal_session.commit()
                    except Exception as _terminal_err:
                        # Delivery still fails closed for this run even if the
                        # housekeeping marker cannot be persisted.
                        logger.warning(
                            "[resend] delivery-terminal marker persist failed "
                            "signal=%s err=%s",
                            sid,
                            _terminal_err,
                        )
                    continue
                fresh_ranked.append(signal_row)
            signals = take_distinct_fresh_resends(fresh_ranked, resend_max_signals)
        except Exception as _fresh_err:
            logger.warning("[resend] freshness prefilter failed closed: %s", _fresh_err)
            signals = []

        if not signals:
            logger.info(
                "[resend] no signals passed quality filters (min_score=%s, max_signals=%s)",
                resend_min_score,
                resend_max_signals,
            )
            return

        delivered_count = 0
        failed_count = 0
        skipped_eligibility_count = 0
        skipped_already_delivered_count = 0
        skipped_profile_count = 0
        user_prefs_cache = {}

        # Single Bot instance, properly initialised \u2014 avoids shared-httpx-client races
        bot = Bot(token=_require_telegram_token())
        async with bot:
            for sig in signals:
                if time.monotonic() >= _job_deadline:
                    _budget_exhausted = True
                    break
                signal_id = str(getattr(sig, 'signal_id', '') or '')
                if not signal_id:
                    continue

                # Do not resend signals for markets currently closed.
                # Keep the signal active so it can be reconsidered when market re-opens.
                try:
                    from data.fetcher import market_closed_reason
                    _asset = str(getattr(sig, 'asset', '') or '')
                    _closed_reason = market_closed_reason(_asset) if _asset else None
                    if _closed_reason:
                        logger.info(
                            f"[resend] Skipped signal {signal_id} for asset={_asset}: market closed ({_closed_reason})"
                        )
                        continue
                except Exception:
                    pass

                # DB-backed dedupe for this signal (survives process restarts).
                delivered_user_ids: set[int] = set()
                try:
                    from sqlalchemy import select
                    from db.models import SignalDelivery, User
                    async with get_session(
                        priority="background", label="resend.prefetch_delivered", timeout_seconds=2.0
                    ) as _deliv_s:
                        _q = (
                            select(User.telegram_user_id)
                            .join(SignalDelivery, SignalDelivery.user_id == User.id)
                            .where(
                                SignalDelivery.signal_id == signal_id,
                                SignalDelivery.sent_ok.is_(True),
                            )
                        )
                        _rows = await _deliv_s.execute(_q)
                        delivered_user_ids = {
                            int(v)
                            for v in (_rows.scalars().all() or [])
                            if v is not None
                        }
                except Exception as _deliv_err:
                    logger.debug(f"[resend] delivery prefetch failed for {signal_id}: {_deliv_err}")

                # Expire only signals older than 24 hours
                try:
                    from datetime import datetime, timezone, timedelta as _td
                    _created = getattr(sig, 'created_at', None)
                    if _created is not None:
                        if hasattr(_created, 'tzinfo') and _created.tzinfo is None:
                            _created = _created.replace(tzinfo=timezone.utc)
                        _age_min = (datetime.now(timezone.utc) - _created).total_seconds() / 60
                        if _age_min > (24 * 60):
                            # Mark as expired so this signal never re-enters the queue
                            try:
                                async with get_session() as _exp_s:
                                    from db.pg_features import expire_signal as _expire
                                    await _expire(_exp_s, signal_id)
                                    await _exp_s.commit()
                            except Exception:
                                pass
                            logger.info(f"[resend] Signal {signal_id} is {_age_min:.0f}m old \u2014 expired, skipped.")
                            continue
                except Exception as _age_err:
                    logger.debug(f"[resend] age-check failed for {signal_id}: {_age_err}")

                # Skip signals whose terminal outcome was snapshotted during the
                # bootstrap query. Never run a nested event loop from this async job.
                if signal_id in terminal_signal_ids:
                    logger.info("[resend] skipped terminal signal=%s", signal_id)
                    continue

                # Build a plain dict from the ORM row for the formatter
                try:
                    if hasattr(sig, '__table__'):
                        sig_dict = {c.key: getattr(sig, c.key, None) for c in sig.__table__.columns}
                    else:
                        sig_dict = {k: v for k, v in sig.__dict__.items() if not k.startswith('_')}
                except Exception:
                    sig_dict = {}

                for user_id in user_ids:
                    if time.monotonic() >= _job_deadline:
                        _budget_exhausted = True
                        break
                    user_tier = str(user_tier_map.get(int(user_id), "free") or "free").lower()
                    gate_tier = _normalized_delivery_tier(user_tier)
                    try:
                        from services.delivery_authorization import authorize_signal_delivery

                        async with get_session(
                            priority="interactive",
                            label="resend.delivery_authorization",
                            timeout_seconds=5.0,
                        ) as _auth_session:
                            authorization = await authorize_signal_delivery(
                                _auth_session,
                                telegram_user_id=int(user_id),
                                signal=sig_dict,
                                enforce_daily_limit=False,
                            )
                        if not authorization.allowed:
                            skipped_eligibility_count += 1
                            logger.info(
                                "[delivery_authorization_denied] path=resend user=%s signal=%s code=%s",
                                user_id,
                                signal_id,
                                authorization.code,
                            )
                            continue
                        user_tier = authorization.tier
                        gate_tier = _normalized_delivery_tier(user_tier)

                        # Free users are random-realtime routed by dispatch_signals();
                        # skip score-ranked resend flow unless explicitly enabled.
                        if gate_tier == "free" and not include_free_in_resend:
                            skipped_eligibility_count += 1
                            continue

                        if int(user_id) in delivered_user_ids:
                            skipped_already_delivered_count += 1
                            continue

                        delivery_sig_dict = dict(sig_dict or {})
                        _operator_recovery = operator_recovery_observation(
                            sig_dict,
                            gate_tier,
                            telegram_user_id=int(user_id),
                        )
                        if _operator_recovery:
                            logger.info(
                                "[resend] operator recovery profile bypass user=%s tier=%s signal=%s asset=%s tf=%s",
                                user_id,
                                gate_tier,
                                signal_id,
                                sig_dict.get("asset"),
                                sig_dict.get("timeframe"),
                            )
                        else:
                            try:
                                prefs = user_prefs_cache.get(int(user_id))
                                if prefs is None:
                                    async with get_session(
                                        priority="background", label="resend.user_preferences", timeout_seconds=2.0
                                    ) as _pref_session:
                                        prefs = await get_user_trading_preferences(
                                            _pref_session,
                                            int(user_id),
                                        )
                                    user_prefs_cache[int(user_id)] = prefs
                                pref_ok, pref_reason = signal_matches_preferences(sig_dict, prefs)
                                if not pref_ok:
                                    skipped_profile_count += 1
                                    logger.info(
                                        "[resend] profile skip user=%s profile=%s signal=%s asset=%s tf=%s signal_profile=%s reason=%s",
                                        user_id,
                                        getattr(prefs, "trade_profile", "all"),
                                        signal_id,
                                        sig_dict.get("asset"),
                                        sig_dict.get("timeframe"),
                                        infer_trade_profile(sig_dict),
                                        pref_reason,
                                    )
                                    continue
                                delivery_sig_dict = personalize_signal_for_preferences(sig_dict, prefs)
                            except Exception as _profile_err:
                                logger.debug(
                                    "[resend] profile filter failed user=%s signal=%s err=%s",
                                    user_id,
                                    signal_id,
                                    _profile_err,
                                )

                        # Tier, score, and daily-limit gate
                        score = float(getattr(sig, 'score', 0) or 0)
                        # No Redis dependency in resend flow; DB delivery table is the source of truth.
                        if not delivery_mgr.should_send_signal(gate_tier, score, user_id=int(user_id)):
                            skipped_eligibility_count += 1
                            logger.debug(
                                f"[resend] User {user_id} not eligible for signal {signal_id} "
                                f"(tier={gate_tier}/score/limit), skipping."
                            )
                            continue

                        _asset = str(getattr(sig, 'asset', '') or '').upper().strip()
                        if _asset and await _is_asset_delivery_locked(int(user_id), _asset):
                            logger.debug(f"[resend] asset lock user={user_id} asset={_asset} signal={signal_id}")
                            continue

                        # Format and send
                        display_tier = _display_tier_for_delivery(gate_tier)
                        text = format_signal(delivery_sig_dict, user_tier=gate_tier, display_tier=display_tier)
                        if not text or not str(text).strip():
                            diagnostics = signal_format_diagnostics(delivery_sig_dict)
                            logger.error(
                                "[resend] formatter_failed user=%s tier=%s details=%s",
                                user_id, user_tier, diagnostics,
                            )
                            try:
                                async with get_session() as db_session:
                                    reserved = await record_signal_delivery(
                                        db_session,
                                        telegram_user_id=int(user_id),
                                        signal_id=str(signal_id),
                                        tier_at_send=str(gate_tier),
                                    )
                                    if reserved:
                                        await mark_signal_delivery_result(
                                            db_session,
                                            telegram_user_id=int(user_id),
                                            signal_id=str(signal_id),
                                            sent_ok=False,
                                            error=("formatter_missing_required:" + ",".join(
                                                diagnostics.get("missing_required") or []
                                            ))[:1000],
                                            delivery_state="formatter_failed",
                                        )
                                    await db_session.commit()
                            except Exception as formatter_db_err:
                                logger.warning(
                                    "[resend] could not persist formatter_failed signal=%s user=%s err=%s",
                                    signal_id, user_id, formatter_db_err,
                                )
                            continue
                        # Pre-send reservation in DB (attempt tracked even if network fails).
                        reserved = False
                        try:
                            async with get_session(
                                priority="critical", label="resend.reserve_delivery", timeout_seconds=5.0
                            ) as db_session:
                                reserved = await record_signal_delivery(
                                    db_session,
                                    telegram_user_id=int(user_id),
                                    signal_id=str(signal_id),
                                    tier_at_send=str(gate_tier),
                                )
                                await db_session.commit()
                            if not reserved:
                                logger.info(f"[resend] DB deduped before send: signal {signal_id} to user {user_id} (tier={gate_tier})")
                                continue
                        except Exception as db_err:
                            logger.error(f"[resend] DB reserve error: signal {signal_id} to user {user_id}: {db_err}")
                            continue

                        try:
                            delivery_proof = await _deliver_or_update_signal_async(
                                bot=bot,
                                telegram_user_id=int(user_id),
                                signal=dict(delivery_sig_dict or {}),
                                display_tier=str(display_tier),
                            )
                            confirmed = await _mark_delivery_with_telegram_proof(
                                telegram_user_id=int(user_id),
                                signal_id=str(signal_id),
                                proof=delivery_proof,
                                delivery_state="sent" if delivery_proof else "skipped",
                            )
                            if not confirmed:
                                logger.info(
                                    "[resend] delivery not confirmed user=%s signal=%s proof=%s",
                                    user_id,
                                    signal_id,
                                    delivery_proof,
                                )
                                continue
                            _increment_successful_delivery_stat()
                        except Exception as send_err:
                            await _mark_delivery_with_telegram_proof(
                                telegram_user_id=int(user_id),
                                signal_id=str(signal_id),
                                proof=None,
                                error=str(send_err),
                                delivery_state="failed",
                            )
                            raise send_err

                        await asyncio.sleep(max(0.0, float(os.getenv("RESEND_INTER_SEND_DELAY_SECONDS", "0.10") or 0.10)))
                        delivered_count += 1
                        logger.info(f"[resend] Delivered signal {signal_id} to user {user_id} (tier={user_tier})")
                        delivered_user_ids.add(int(user_id))

                    except Exception as send_err:
                        failed_count += 1
                        _err_text = str(send_err or "")
                        if any(token in _err_text.lower() for token in ("bot was blocked", "chat not found", "user is deactivated", "chat not accessible")):
                            logger.info(f"[resend] User {user_id} terminally unreachable ({_err_text[:80]}); marking + suppressing retries for signal {signal_id}")
                            try:
                                from db.staging_remediation import mark_telegram_unreachable

                                await asyncio.to_thread(
                                    mark_telegram_unreachable,
                                    int(user_id),
                                    "telegram_permanent_error",
                                )
                            except Exception:
                                pass
                            try:
                                await _mark_delivery_with_telegram_proof(
                                    telegram_user_id=int(user_id),
                                    signal_id=str(signal_id),
                                    proof=None,
                                    error="telegram_unreachable",
                                    delivery_state="blocked",
                                )
                            except Exception:
                                pass
                        else:
                            logger.error(f"[resend] Failed to deliver signal {signal_id} to user {user_id}: {send_err}")

                # Do NOT expire signals based only on current recipient eligibility.
                # Eligibility can change (new users, upgrades, daily-limit reset), and
                # unresolved signals should remain active until real expiry/outcome rules do it.

        logger.info(
            "[resend] summary: users=%s candidate_signals=%s delivered=%s failed=%s skipped_eligibility=%s skipped_profile=%s skipped_already_delivered=%s",
            len(user_ids),
            len(signals),
            delivered_count,
            failed_count,
            skipped_eligibility_count,
            skipped_profile_count,
            skipped_already_delivered_count,
        )
        if _budget_exhausted:
            backoff_seconds = max(
                60,
                int(os.getenv("RESEND_BUDGET_BACKOFF_SECONDS", "180") or 180),
            )
            try:
                state.cache_set_sync(
                    "resend:budget_backoff_until",
                    str(time.time() + backoff_seconds),
                    ex=backoff_seconds + 30,
                )
            except Exception:
                pass
            logger.info(
                "[resend] remaining work deferred reason=job_budget_exhausted budget_s=%.1f backoff_s=%s",
                _job_budget_seconds,
                backoff_seconds,
            )

    except Exception as e:
        logger.warning(f"[resend] Job inner error: {e}")


import os
from config import config, resolve_database_url
from telegram.ext import Application, CommandHandler, MessageHandler, filters
from signalrank_telegram.httpx_config import httpx_client

from telegram.ext import Defaults
import logging
# Increase Telegram bot request timeout for connection pool exhaustion
TELEGRAM_POOL_TIMEOUT = int(getattr(config, "TELEGRAM_POOL_TIMEOUT", 30))  # seconds, configurable
TELEGRAM_CONNECT_TIMEOUT = int(getattr(config, "TELEGRAM_CONNECT_TIMEOUT", 30))  # seconds, configurable
TELEGRAM_READ_TIMEOUT = int(getattr(config, "TELEGRAM_READ_TIMEOUT", 30))  # seconds, configurable
TELEGRAM_WRITE_TIMEOUT = int(getattr(config, "TELEGRAM_WRITE_TIMEOUT", 30))  # seconds, configurable

# Build the Telegram Application only when a token is provided and not in DRY_RUN.
# DRY_RUN defaults to "0" (disabled) \u2014 signals are sent for real unless you
# explicitly set DRY_RUN=1 in your Railway variables.
_token = getattr(config, 'TELEGRAM_BOT_TOKEN', None)
_dry_run_env = str(os.getenv('DRY_RUN', '0') or '0').strip().lower() in {'1', 'true', 'yes'}
if _token and not _dry_run_env:
    application = Application.builder()
    application = application.token(_token)
    application = application.pool_timeout(TELEGRAM_POOL_TIMEOUT)
    application = application.connect_timeout(TELEGRAM_CONNECT_TIMEOUT)
    application = application.read_timeout(TELEGRAM_READ_TIMEOUT)
    application = application.write_timeout(TELEGRAM_WRITE_TIMEOUT)
    application = application.build()
else:
    # Dummy application for environments without a token or when DRY_RUN is set.
    class _DummyApp:
        def add_handler(self, *a, **k):
            return None

        def run(self, *a, **k):
            return None

    application = _DummyApp()
    # Log a non-blocking warning so operators see why the real bot isn't running
    try:
        _logger = logging.getLogger(__name__)
        if _dry_run_env:
            _logger.warning("TELEGRAM_BOT_TOKEN not used because DRY_RUN is enabled; bot disabled for this process.")
        else:
            _logger.warning("TELEGRAM_BOT_TOKEN not provided; Telegram bot is disabled in this process.")
    except Exception as e:
        _logger.warning(f"[bot] Failed to initialize Telegram bot token: {e}")
        pass
import os
import asyncio
import socket
import logging
import time
import html
from telegram import Bot
from datetime import datetime, timedelta

from core.performance import performance_tracker
from utils.timeutils import now_utc_naive
from db.pg_compat import get_all_user_ids_compat
from signalrank_telegram.access import resolve_user_tier
from .formatter import format_signal

from .commands import (
    start_command,
    help_command,
    about_command,
    faq_command,
    track_record_command,
    disclaimer_command,
    status_command,
    support_command,
    performance_command,
    quality_command,
    gemini_command,
    gemini_review_command,
    ai_status_command,
    ai_test_command,
    ai_improve_command,
    pricing_command,
    upgrade_command,
    policy_command,
    recap_command,
    signals_command,
    proof_command,
    trend_command,
    signal_command,
    outcome_command,
    invite_command,
    stats_command,
    history_command,
    apikey_command,
    simulate_command,
    analyze_command,
    risk_command,
    alerts_command,
    mode_command,
    elite_command,
    early_command,
    report_command,
    language_command,
    timezone_command,
    timezone_location_handler,
    timezone_keep_utc_message_handler,
    travelmode_command,
    settings_command,
    feedback_command,
    notify_command,
    filter_command,
    selfcheck_command,
    ops_health_command,
    system_command,
    db_health_command,
    delivery_debug_command,
    signal_debug_command,
    format_debug_command,
    engine_debug_command,
    why_no_signal_command,
    delivery_eligibility_command,
    ohlc_health_command,
    asset_capability_command,
    asset_class_test_command,
    all_asset_test_status_command,
    owner_test_delivery_command,
    profile_command,
    mission_command,
    myid_command,
    account_command,
    app_command,
    login_code_command,
    link_command,
    devices_command,
    security_command,
    dashboard_command,
    liveprice_command,
    portfolio_command,
    market_command,
    gemini_analyze_command,
    gemini_audit_command,
    codex_audit_command,
    reports_command,
    gemini_predict_command,
    admin_command,
    admin_broadcast_command,
    admin_dashboard,
    force_market_scan_command,
    agree_terms_callback,
    decline_terms_callback,
    vip_waitlist_join_callback,
    blast_terms_command,
    referral_leaderboard_command,
    referral_rewards_command,
    assets_command,
)

# Import admin commands directly from admin_commands module to avoid import conflicts
from .admin_commands import (
    admin_top_assets_command,
    admin_top_strategies_command,
    admin_user_engagement_command,
)

from .owner_commands import (
    unlock,
    dev_pause,
    dev_resume,
    dev_force_signal,
    dev_invalidate,
    owner_users,
    owner_revenue,
    correct_signal,
    provider_status_command,
    qa_report_command,
    broadcast_command,
    performance_rebuild_command,
    stale_tick_relabel_command,
    delivery_latency_command,
    edge_command,
    funnel_command,
    verify_email_campaign_command,
    ml_status_command,
    performance_audit_command,
    outcome_rebuild_command,
    outcome_audit_command,
    dedup_audit_command,
    notification_audit_command,
    paper_audit_command,
    queue_status_command,
    queue_replay_command,
    dead_letter_status_command,
    dead_letter_replay_command,
    ledger_audit_command,
    payment_reconcile_command,
    system_health_command,
    release_status_command,
    ml_candidate_command,
    ml_candidate_promote_command,
    kill_switch_command,
)

from .extended_commands import (
    public_test_status_command,
    release_guard_command,
    automaton_status_command,
    automaton_report_command,
    paper_balance_command,
    paper_positions_command,
    paper_performance_command,
    paper_history_command,
    paper_close_all_command,
    paper_reset_command,
    paper_settings_command,
    paper_status_command,
    paper_activity_command,
    paper_skips_command,
    paper_retry_command,
    receipt_command,
    receipts_command,
    report_issue_command,
    performance_truth_command,
    provider_health_command,
    payment_help_command,
    refund_request_command,
    contact_admin_command,
    tester_feedback_command,
    automaton_pause_command,
    automaton_resume_command,
    automaton_reset_paper_command,
    codexops_command,
)

# Import tier-based notification manager
from core.market_catalog import looks_like_pair
from engine.tier_notifications import TierNotificationManager

# Initialize tier notification manager
_tier_notifier = TierNotificationManager()

# Module-level logger for scheduled jobs and dispatch traces
logger = logging.getLogger(__name__)
_vip_webhook_client = None

TIER_LIMITS = {
    'free': 3,
    'premium': 20,
    'vip': 50,
    'professional': 100,
    'institutional': 100,
    'admin': 100,
    'owner': 100,
}


_LOG_ONCE_KEYS: set[str] = set()


def _log_once(key: str, message: str) -> None:
    if key in _LOG_ONCE_KEYS:
        return
    _LOG_ONCE_KEYS.add(key)
    try:
        print(message, flush=True)
    except Exception as e:
        logger.debug(f"[log_once] Failed to print log message: {e}")
        pass


def _mask_db_url_host(url: str) -> str:
    try:
        from sqlalchemy.engine.url import make_url
        parsed = make_url(url)
        host = str(parsed.host or "").strip()
        port = parsed.port
        db = str(parsed.database or "").strip()
        if not host:
            return "<masked>"
        out = host
        if port:
            out = f"{out}:{port}"
        if db:
            out = f"{out}/{db}"
        return out
    except Exception:
        return "<masked>"


def _normalized_delivery_tier(tier: str | None) -> str:
    from core.tier_policy import normalize_tier
    return normalize_tier(tier).value.lower()


def _display_tier_for_delivery(tier: str | None) -> str:
    """Advanced/operator tiers use the richest signal card without losing routing identity."""
    t = _normalized_delivery_tier(tier)
    return "vip" if t in {"professional", "institutional", "admin", "owner"} else t


def _delivery_score(signal: dict | None) -> float:
    """Resolve calibrated signal score aliases used by engine/ranking paths."""
    if not isinstance(signal, dict):
        return 0.0
    for primary_key in ("score", "score_calibrated", "score_final"):
        try:
            numeric = float(signal.get(primary_key))
        except Exception:
            continue
        if numeric > 0:
            return max(0.0, min(numeric, 100.0))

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
        if numeric > best:
            best = numeric
    return max(0.0, min(best, 100.0))




async def _send_message_async(
    bot: Bot,
    chat_id: int,
    text: str,
    parse_mode: str | None = None,
    telemetry_started_at: float | None = None,
    telemetry_tier: str | None = None,
    telemetry_regime: str | None = None,
    reply_markup: Any = None,
) -> object:
    # Global fix: escape text for Markdown/MarkdownV2 parse modes
    try:
        if parse_mode and parse_mode.lower().startswith("markdown"):
            from telegram.helpers import escape_markdown
            version = 2 if "v2" in parse_mode.lower() else 1
            text = escape_markdown(str(text), version=version)
        msg = await _telegram_send_message_guarded(
            bot,
            chat_id=chat_id,
            text=text,
            parse_mode=parse_mode,
            reply_markup=reply_markup,
        )
        if telemetry_started_at is not None:
            observe_signal_dispatch(
                max(0.0, time.perf_counter() - float(telemetry_started_at)),
                tier=str(telemetry_tier or "unknown"),
                regime=telemetry_regime,
                status="ok",
            )
        return msg
    except Exception:
        if telemetry_started_at is not None:
            observe_signal_dispatch(
                max(0.0, time.perf_counter() - float(telemetry_started_at)),
                tier=str(telemetry_tier or "unknown"),
                regime=telemetry_regime,
                status="error",
            )
        raise


_TG_SEND_LOCKS: dict[tuple[int, int], object] = {}
_TG_GLOBAL_SEND_LOCKS: dict[int, object] = {}
_TG_NEXT_SEND_AT: dict[int, float] = {}
_TG_SEND_LOCKS_GUARD = threading.Lock()


def _telegram_chat_lock(chat_id: int):
    import asyncio

    loop_id = id(asyncio.get_running_loop())
    key = (loop_id, int(chat_id))
    with _TG_SEND_LOCKS_GUARD:
        lock = _TG_SEND_LOCKS.get(key)
        if lock is None:
            lock = asyncio.Lock()
            _TG_SEND_LOCKS[key] = lock
        return lock


def _telegram_global_lock():
    import asyncio

    loop_id = id(asyncio.get_running_loop())
    with _TG_SEND_LOCKS_GUARD:
        lock = _TG_GLOBAL_SEND_LOCKS.get(loop_id)
        if lock is None:
            lock = asyncio.Lock()
            _TG_GLOBAL_SEND_LOCKS[loop_id] = lock
            _TG_NEXT_SEND_AT[loop_id] = 0.0
        return lock, loop_id


def _env_float_local(name: str, default: float) -> float:
    try:
        return float((os.getenv(name) or str(default)).strip())
    except Exception:
        return float(default)


def _env_true_local(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return bool(default)
    return str(raw).strip().lower() in {"1", "true", "yes", "on", "y"}


def _staging_freshness_advisory_allowed(telegram_user_id: int) -> bool:
    if not _env_true_local("FULL_SYSTEM_STAGING_TEST_ACTIVE", False):
        return False
    if not _env_true_local("STAGING_DELIVERY_FRESHNESS_ADVISORY", False):
        return False
    raw = (
        os.getenv("FULL_SYSTEM_TEST_USER_IDS")
        or os.getenv("DELIVERY_AUDIENCE_ALLOWLIST")
        or ""
    )
    allowed: set[int] = set()
    for token in str(raw).replace(";", ",").split(","):
        try:
            allowed.add(int(token.strip()))
        except (TypeError, ValueError):
            continue
    return int(telegram_user_id) in allowed


def _mark_staging_freshness_advisory(signal: dict, reason: str, freshness=None) -> dict:
    signal["staging_test_only"] = True
    signal["staging_freshness_advisory"] = True
    signal["staging_freshness_reason"] = str(reason or "freshness_gate_failed")[:240]
    signal["live_execution_blocked"] = True
    signal["execution_eligible"] = False
    signal["exclude_from_production_performance"] = True
    if freshness is not None:
        live_price = getattr(freshness, "live_price", None)
        if live_price is not None:
            try:
                signal["current_price"] = float(live_price)
            except Exception:
                pass
        signal["opportunity_remaining_pct"] = getattr(freshness, "opportunity_remaining_pct", None)
    return signal


async def _telegram_send_message_guarded(bot: Bot, *, chat_id: int, text: str, **kwargs):
    """Send one Telegram message with per-chat serialization and RetryAfter backoff."""
    import asyncio
    import os
    from telegram.error import RetryAfter
    from signalrank_telegram.message_style import clean_message_text

    try:
        global_delay = float((os.getenv("TELEGRAM_GLOBAL_SEND_DELAY_SECONDS") or "0.08").strip())
    except Exception:
        global_delay = 0.08
    try:
        max_retry_after = float((os.getenv("TELEGRAM_RETRY_AFTER_MAX_SECONDS") or "180").strip())
    except Exception:
        max_retry_after = 180.0
    try:
        max_attempts = max(1, int((os.getenv("TELEGRAM_SEND_MAX_ATTEMPTS") or "2").strip()))
    except Exception:
        max_attempts = 2

    lock = _telegram_chat_lock(int(chat_id))
    async with lock:
        attempt = 0
        while True:
            attempt += 1
            try:
                # Process-wide pacing: a plain per-coroutine sleep still allows bursts
                # when many user-delivery tasks run concurrently. This shared lock
                # enforces an actual bot-wide send interval while preserving per-chat
                # serialization above. Increase TELEGRAM_BROADCAST_RPS only when paid
                # broadcasts or multiple shards are configured.
                try:
                    configured_rps = float((os.getenv("TELEGRAM_BROADCAST_RPS") or "0").strip() or 0)
                except Exception:
                    configured_rps = 0.0
                if configured_rps > 0:
                    min_interval = 1.0 / max(1.0, configured_rps)
                else:
                    min_interval = max(0.0, float(global_delay or 0.0))
                if min_interval > 0:
                    global_lock, loop_id = _telegram_global_lock()
                    async with global_lock:
                        now = asyncio.get_running_loop().time()
                        next_at = float(_TG_NEXT_SEND_AT.get(loop_id, 0.0) or 0.0)
                        if next_at > now:
                            await asyncio.sleep(max(0.0, next_at - now))
                        _TG_NEXT_SEND_AT[loop_id] = asyncio.get_running_loop().time() + min_interval

                send_timeout = max(3.0, _env_float_local("TELEGRAM_SEND_TIMEOUT_SECONDS", 10.0))
                send_kwargs = dict(kwargs or {})
                rich_message = send_kwargs.pop("rich_message", None)
                if _env_true_local("TELEGRAM_ALLOW_PAID_BROADCAST", False):
                    send_kwargs.setdefault("allow_paid_broadcast", True)
                clean_text = clean_message_text(str(text))
                send_started = time.perf_counter()
                if _delivery_trace_enabled():
                    logger.info(
                        "[telegram_send_start] chat=%s attempt=%s/%s text_len=%s timeout=%.1fs rps=%.2f paid=%s reply_markup=%s",
                        chat_id, attempt, max_attempts, len(clean_text), send_timeout, configured_rps,
                        bool(send_kwargs.get("allow_paid_broadcast")), bool(send_kwargs.get("reply_markup")),
                    )
                try:
                    if rich_message is not None:
                        try:
                            from signalrank_telegram.rich_messages import rich_messages_enabled, send_rich_message_raw
                            if not rich_messages_enabled():
                                rich_message = None
                            else:
                                msg = await asyncio.wait_for(
                                    send_rich_message_raw(
                                        bot,
                                        chat_id=int(chat_id),
                                        rich_html=str(rich_message),
                                        timeout=send_timeout,
                                        **send_kwargs,
                                    ),
                                    timeout=send_timeout + 1.0,
                                )
                                if _delivery_success_trace_enabled():
                                    logger.info(
                                        "[telegram_rich_send_ok] chat=%s message_id=%s attempt=%s elapsed_ms=%s paid=%s",
                                        chat_id, getattr(msg, "message_id", None), attempt,
                                        int((time.perf_counter() - send_started) * 1000),
                                        bool(send_kwargs.get("allow_paid_broadcast")),
                                    )
                                return msg
                        except Exception as rich_err:
                            from delivery.service import (
                                TelegramDeliveryAmbiguous,
                                is_ambiguous_send_error,
                            )
                            if is_ambiguous_send_error(rich_err):
                                raise TelegramDeliveryAmbiguous(
                                    f"rich send outcome unknown: {type(rich_err).__name__}"
                                ) from rich_err
                            logger.warning(
                                "[telegram_rich_send_fallback] chat=%s err=%s falling_back_to_send_message",
                                chat_id, rich_err,
                            )

                    msg = await asyncio.wait_for(
                        bot.send_message(chat_id=int(chat_id), text=clean_text, **send_kwargs),
                        timeout=send_timeout,
                    )
                    if _delivery_success_trace_enabled():
                        logger.info(
                            "[telegram_send_ok] chat=%s message_id=%s attempt=%s elapsed_ms=%s paid=%s",
                            chat_id, getattr(msg, "message_id", None), attempt,
                            int((time.perf_counter() - send_started) * 1000),
                            bool(send_kwargs.get("allow_paid_broadcast")),
                        )
                    return msg
                except TypeError as _type_err:
                    # Older python-telegram-bot versions may not yet expose the
                    # Bot API paid-broadcast argument. Retry without it instead
                    # of dropping the message.
                    if "allow_paid_broadcast" in send_kwargs:
                        logger.warning(
                            "[telegram_send_paid_arg_unsupported] chat=%s retrying_without_paid_broadcast err=%s",
                            chat_id, _type_err,
                        )
                        send_kwargs.pop("allow_paid_broadcast", None)
                        msg = await asyncio.wait_for(
                            bot.send_message(chat_id=int(chat_id), text=clean_text, **send_kwargs),
                            timeout=send_timeout,
                        )
                        if _delivery_success_trace_enabled():
                            logger.info(
                                "[telegram_send_ok] chat=%s message_id=%s attempt=%s elapsed_ms=%s paid=false",
                                chat_id, getattr(msg, "message_id", None), attempt,
                                int((time.perf_counter() - send_started) * 1000),
                            )
                        return msg
                    raise _type_err
            except asyncio.TimeoutError as exc:
                logger.warning(
                    "[telegram_send_timeout] chat=%s attempt=%s/%s timeout=%.1fs text_len=%s",
                    chat_id, attempt, max_attempts, send_timeout, len(str(text or "")),
                )
                from delivery.service import TelegramDeliveryAmbiguous
                raise TelegramDeliveryAmbiguous(
                    f"Bot API timeout chat={chat_id} attempt={attempt}"
                ) from exc
            except RetryAfter as exc:
                retry_after = min(max_retry_after, float(getattr(exc, "retry_after", 1.0) or 1.0))
                logger.warning(
                    "[telegram] flood control chat=%s retry_after=%.1fs attempt=%s/%s",
                    chat_id,
                    retry_after,
                    attempt,
                    max_attempts,
                )
                if attempt >= max_attempts:
                    raise
                await asyncio.sleep(max(1.0, retry_after) + 0.5)
            except Exception as exc:
                from delivery.service import TelegramDeliveryAmbiguous, is_ambiguous_send_error
                if is_ambiguous_send_error(exc):
                    if isinstance(exc, TelegramDeliveryAmbiguous):
                        raise
                    raise TelegramDeliveryAmbiguous(
                        f"Bot API network outcome unknown: {type(exc).__name__}"
                    ) from exc
                from signalrank_telegram.telegram_errors import permanent_telegram_send_error

                permanent_reason = permanent_telegram_send_error(exc)
                if permanent_reason:
                    logger.info(
                        "[telegram_unreachable] chat=%s reason=%s retry_suppressed=true err_type=%s",
                        chat_id,
                        permanent_reason,
                        type(exc).__name__,
                    )
                    try:
                        from db.staging_remediation import mark_telegram_unreachable

                        await asyncio.wait_for(
                            asyncio.to_thread(
                                mark_telegram_unreachable,
                                int(chat_id),
                                permanent_reason,
                            ),
                            timeout=3.0,
                        )
                    except Exception as remediation_exc:
                        logger.warning(
                            "[telegram_unreachable_persist_failed] chat=%s reason=%s err_type=%s",
                            chat_id,
                            permanent_reason,
                            type(remediation_exc).__name__,
                        )
                    raise
                logger.warning(
                    "[telegram_send_error] chat=%s attempt=%s/%s err_type=%s err=%s",
                    chat_id, attempt, max_attempts, type(exc).__name__, exc,
                )
                if attempt >= max_attempts:
                    raise
                await asyncio.sleep(0.5)


def _safe_float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except Exception:
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)) or default)
    except Exception:
        return int(default)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return bool(default)
    return str(raw).strip().lower() in {"1", "true", "yes", "on", "y"}


def _env_bool_any(names: tuple[str, ...], default: bool = False) -> bool:
    for name in names:
        raw = os.getenv(name)
        if raw is not None:
            return str(raw).strip().lower() in {"1", "true", "yes", "on", "y"}
    return bool(default)


def _delivery_trace_enabled() -> bool:
    return _env_true_local("DELIVERY_TRACE_ENABLED", True)


def _delivery_success_trace_enabled() -> bool:
    # Success logs are enabled by default while we prove the production path.
    # For high-volume 100k fanout, set TELEGRAM_SEND_SUCCESS_LOG_ENABLED=0
    # after verification to reduce log volume.
    return _env_true_local("TELEGRAM_SEND_SUCCESS_LOG_ENABLED", True)


def _first_take_profit(signal: dict | None) -> float | None:
    if not isinstance(signal, dict):
        return None
    raw_tp = signal.get("take_profit") or signal.get("tp_levels") or signal.get("targets")
    if isinstance(raw_tp, (list, tuple)):
        for item in raw_tp:
            try:
                candidate = item.get("price") if isinstance(item, dict) else item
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


def _signal_roi_score(signal: dict) -> float:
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
    target = _first_take_profit(signal)
    if entry <= 0 or stop <= 0 or target is None:
        return 0.0
    risk = abs(entry - stop)
    if risk <= 0:
        return 0.0
    return abs(target - entry) / risk


def _signal_variant_key(signal: dict) -> tuple[str, str]:
    asset = str(signal.get("asset") or signal.get("symbol") or "").upper().strip()
    direction = str(signal.get("direction") or signal.get("side") or "long").lower().strip()
    return asset, direction


def _collapse_signal_variants(signals_list: list[dict]) -> list[dict]:
    best_by_key: dict[tuple[str, str], dict] = {}
    for signal in signals_list or []:
        key = _signal_variant_key(signal)
        incumbent = best_by_key.get(key)
        if incumbent is None:
            best_by_key[key] = signal
            continue
        candidate_rank = (
            _signal_roi_score(signal),
            _delivery_score(signal),
            _safe_float(signal.get("ml_probability")),
        )
        incumbent_rank = (
            _signal_roi_score(incumbent),
            _delivery_score(incumbent),
            _safe_float(incumbent.get("ml_probability")),
        )
        if candidate_rank > incumbent_rank:
            best_by_key[key] = signal
    collapsed = list(best_by_key.values())
    collapsed.sort(
        key=lambda signal: (
            _signal_roi_score(signal),
            _delivery_score(signal),
            _safe_float(signal.get("ml_probability")),
        ),
        reverse=True,
    )
    return collapsed


def _signal_news_score(signal: dict | None) -> float:
    if not isinstance(signal, dict):
        return 0.0
    candidates = (
        signal.get("news_score"),
        signal.get("news_sentiment"),
        signal.get("sentiment_score"),
        signal.get("news_bias"),
    )
    for value in candidates:
        try:
            score = float(value)
            if abs(score) <= 1.0:
                score *= 100.0
            return score
        except Exception:
            continue
    return 0.0


def _build_update_reason(old_signal: dict | None, new_signal: dict | None) -> str | None:
    if not isinstance(old_signal, dict) or not isinstance(new_signal, dict):
        return None

    min_roi_delta = float(os.getenv("SIGNAL_UPDATE_MIN_ROI_DELTA", "0.10") or 0.10)
    min_rr_delta = float(os.getenv("SIGNAL_UPDATE_MIN_RR_DELTA", "0.10") or 0.10)
    min_ml_delta = float(os.getenv("SIGNAL_UPDATE_MIN_ML_DELTA", "0.02") or 0.02)
    min_news_delta = float(os.getenv("SIGNAL_UPDATE_MIN_NEWS_DELTA", "5") or 5.0)

    old_roi = _signal_roi_score(old_signal)
    new_roi = _signal_roi_score(new_signal)
    old_rr = _safe_float(old_signal.get("rr_ratio") or old_signal.get("rr_estimate") or old_signal.get("risk_reward"))
    new_rr = _safe_float(new_signal.get("rr_ratio") or new_signal.get("rr_estimate") or new_signal.get("risk_reward"))
    if old_rr <= 0:
        old_rr = old_roi
    if new_rr <= 0:
        new_rr = new_roi

    old_ml = _safe_float(old_signal.get("ml_probability"))
    new_ml = _safe_float(new_signal.get("ml_probability"))
    old_news = _signal_news_score(old_signal)
    new_news = _signal_news_score(new_signal)

    reasons: list[str] = []
    if (new_roi - old_roi) >= min_roi_delta:
        reasons.append(f"ROI improved {old_roi:.2f}\u2192{new_roi:.2f}")
    if (new_rr - old_rr) >= min_rr_delta:
        reasons.append(f"R:R improved {old_rr:.2f}\u2192{new_rr:.2f}")
    if (new_ml - old_ml) >= min_ml_delta:
        reasons.append(f"ML confidence improved {old_ml * 100:.0f}%\u2192{new_ml * 100:.0f}%")
    if (new_news - old_news) >= min_news_delta and new_news >= old_news:
        reasons.append("news backdrop is more favorable")

    if not reasons:
        return None

    if (new_roi + 1e-9) < old_roi:
        return None
    if (new_rr + 1e-9) < old_rr:
        return None
    if new_news < old_news:
        return None

    return "; ".join(reasons[:3])


async def _is_asset_delivery_locked(
    telegram_user_id: int,
    asset: str,
    lock_hours: int | None = None,
    *,
    current_signal_id: str | None = None,
    session=None,
) -> bool:
    """Return whether this user should be blocked from another signal for `asset`.

    Production note: the dispatch path reserves a SignalDelivery row before the
    Telegram send. Without excluding the current signal / ignoring unsent rows,
    that reservation can lock itself and produce `Creating new delivery` followed
    by `skipped duplicate asset due to lock`, which means no Telegram message is
    actually sent. These env guards keep the anti-spam lock useful without
    blocking owner verification or the same in-flight delivery.
    """
    try:
        from datetime import datetime, timedelta
        from sqlalchemy import and_, func, not_, or_, select
        from db.session import get_session
        from db.models import Outcome, Signal, SignalDelivery, User
        from services.asset_position_manager import get_user_asset_position_state

        def _env_true(name: str, default: str = "0") -> bool:
            return str(os.getenv(name, default) or default).strip().lower() in {"1", "true", "yes", "on"}

        symbol = str(asset or "").upper().strip()
        if not symbol:
            return False

        # The product cooldown applies to every recipient, including owners and
        # administrators. Product delivery paths never bypass this guard; explicit
        # diagnostics must use isolated test helpers that do not create delivery
        # proof, performance, paper, copy, or live-execution evidence.
        if lock_hours is None:
            from services.asset_repeat_policy import get_asset_repeat_lock_hours
            hours = float(get_asset_repeat_lock_hours())
        else:
            hours = max(0.0, float(lock_hours))
        if hours <= 0:
            return False
        cutoff = now_utc_naive() - timedelta(hours=hours)

        require_sent_ok = _env_true("DELIVERY_ASSET_LOCK_REQUIRE_SENT_OK", "1")
        ignore_unsent = _env_true("DELIVERY_ASSET_LOCK_IGNORE_UNSENT", "1")
        stale_minutes = int(os.getenv("DELIVERY_ASSET_LOCK_IGNORE_STALE_MINUTES", "180") or 180)
        stale_cutoff = now_utc_naive() - timedelta(minutes=max(1, stale_minutes))
        current_signal_id = str(current_signal_id or "").strip() or None

        async def _check_with_session(db_session) -> bool:
            user = (
                await db_session.execute(
                    select(User).where(User.telegram_user_id == int(telegram_user_id)).limit(1)
                )
            ).scalar_one_or_none()
            if user is None:
                await db_session.commit()
                return False

            try:
                # Skip the heavier position-manager lock while doing sent-ok-only
                # delivery lock verification. Otherwise stale undelivered active
                # positions can still block the first real Telegram send.
                if not require_sent_ok:
                    state_row = await get_user_asset_position_state(
                        db_session,
                        telegram_user_id=int(telegram_user_id),
                        asset=symbol,
                        cooldown_hours=float(hours),
                        unresolved_block_hours=float(os.getenv("DELIVERY_UNRESOLVED_BLOCK_HOURS", "168") or 168),
                    )
                    if state_row.is_locked:
                        await db_session.commit()
                        return True
            except Exception:
                pass

            filters = [
                SignalDelivery.user_id == user.id,
                SignalDelivery.delivered_at >= cutoff,
                func.upper(Signal.asset) == symbol,
                Signal.archived == False,
                Signal.expired == False,
            ]
            if current_signal_id:
                filters.append(Signal.signal_id != current_signal_id)
            # The product repeat lock is proof-backed.  Reserved, uncertain and
            # failed rows are reconciled by the in-flight delivery state machine
            # and must not consume the user's same-asset cooldown.
            filters.append(SignalDelivery.sent_ok.is_(True))

            locked_count = (
                await db_session.execute(
                    select(func.count(SignalDelivery.id))
                    .select_from(SignalDelivery)
                    .join(Signal, Signal.signal_id == SignalDelivery.signal_id)
                    .outerjoin(Outcome, Outcome.signal_id == Signal.signal_id)
                    .where(*filters)
                )
            ).scalar_one()
            await db_session.commit()
            locked = int(locked_count or 0) > 0
            if locked:
                logger.info(
                    f"[asset_lock] locked user={telegram_user_id} asset={symbol} count={int(locked_count or 0)} "
                    f"require_sent_ok={require_sent_ok} ignore_unsent={ignore_unsent} signal={current_signal_id or ''}"
                )
            return locked

        if session is not None:
            return await _check_with_session(session)
        async with get_session(priority="interactive", label="delivery_asset_lock") as db_session:
            return await _check_with_session(db_session)
    except Exception as exc:
        logger.warning("[asset_lock] check failed user=%s asset=%s error=%s", telegram_user_id, asset, exc)
        runtime_env = str(
            os.getenv("RAILWAY_ENVIRONMENT_NAME") or os.getenv("RAILWAY_ENVIRONMENT")
            or os.getenv("APP_ENV") or "development"
        ).strip().lower()
        # Duplicate prevention fails closed in production. A database outage must
        # not turn into repeated paid or copy-trade exposure.
        return runtime_env in {"production", "prod"}


async def _load_signal_payload(signal_id: str, telegram_user_id: int | None = None) -> dict | None:
    """Resolve a full or shortened signal reference and return its canonical payload.

    Non-owner users may only resolve signals with a Telegram-confirmed delivery
    to their own account. This makes monitoring safe for multiple users while
    allowing old buttons that contain shortened references to continue working.
    """
    try:
        import json
        from db.session import get_session
        from db.models import Signal, SignalDelivery, User
        from sqlalchemy import select

        ref = str(signal_id or "").strip()
        if not ref:
            return None

        async with get_session(priority="interactive", label="signal_payload_lookup") as session:
            from db.signal_reference import SignalReferenceError, resolve_signal_reference

            privileged = False
            try:
                from config import OWNER_IDS, ADMIN_IDS
                privileged = int(telegram_user_id or 0) in {
                    *(int(value) for value in (OWNER_IDS or set())),
                    *(int(value) for value in (ADMIN_IDS or set())),
                }
            except Exception:
                privileged = False
            try:
                resolved = await resolve_signal_reference(
                    session,
                    ref,
                    telegram_user_id=telegram_user_id,
                    require_delivery_proof=bool(telegram_user_id is not None and not privileged),
                )
            except SignalReferenceError as exc:
                logger.info("[signal_payload] reference rejected ref=%s error=%s", ref, type(exc).__name__)
                await session.commit()
                return None
            signal_row = resolved.signal

            canonical_id = str(getattr(signal_row, "signal_id", ref))
            if telegram_user_id is not None:
                privileged = False
                try:
                    from config import OWNER_IDS, ADMIN_IDS
                    privileged = int(telegram_user_id) in {
                        *(int(value) for value in (OWNER_IDS or set())),
                        *(int(value) for value in (ADMIN_IDS or set())),
                    }
                except Exception:
                    privileged = False

                if not privileged:
                    delivery_id = (
                        await session.execute(
                            select(SignalDelivery.id)
                            .join(User, User.id == SignalDelivery.user_id)
                            .where(
                                User.telegram_user_id == int(telegram_user_id),
                                SignalDelivery.signal_id == canonical_id,
                                SignalDelivery.sent_ok.is_(True),
                                SignalDelivery.telegram_chat_id.is_not(None),
                                SignalDelivery.telegram_message_id.is_not(None),
                            )
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if delivery_id is None:
                        logger.info(
                            "[signal_payload] denied undelivered signal user=%s ref=%s canonical=%s",
                            telegram_user_id,
                            ref,
                            canonical_id,
                        )
                        await session.commit()
                        return None
            await session.commit()

        take_profit = getattr(signal_row, "take_profit", None)
        if isinstance(take_profit, str):
            try:
                take_profit = json.loads(take_profit)
            except Exception:
                pass

        return {
            "signal_id": canonical_id,
            "display_id": getattr(signal_row, "display_id", None),
            "asset": getattr(signal_row, "asset", ""),
            "timeframe": getattr(signal_row, "timeframe", ""),
            "direction": getattr(signal_row, "direction", ""),
            "entry": getattr(signal_row, "entry", None),
            "stop_loss": getattr(signal_row, "stop_loss", None),
            "take_profit": take_profit,
            "score": getattr(signal_row, "score", None),
            "rr_ratio": getattr(signal_row, "rr_estimate", None),
            "regime": getattr(signal_row, "regime", None),
            "ml_probability": getattr(signal_row, "ml_probability", None),
            "ml_probability_raw": getattr(signal_row, "ml_probability_raw", None),
            "ml_probability_calibrated": getattr(signal_row, "ml_probability_calibrated", None),
            "ml_calibration_version": getattr(signal_row, "ml_calibration_version", None),
            "ml_calibration_validated": getattr(signal_row, "ml_calibration_validated", False),
            "ml_calibration_validation_rows": getattr(signal_row, "ml_calibration_validation_rows", None),
            "ml_calibration_brier": getattr(signal_row, "ml_calibration_brier", None),
            "ml_calibration_ece": getattr(signal_row, "ml_calibration_ece", None),
            "quality_gate_version": getattr(signal_row, "quality_gate_version", None),
            "quality_gate_passed": getattr(signal_row, "quality_gate_passed", False),
            "thesis_fingerprint": getattr(signal_row, "thesis_fingerprint", None),
            "asset_discovery_provider": getattr(signal_row, "asset_discovery_provider", None),
            "asset_class": getattr(signal_row, "asset_class", None),
            "strategy": getattr(signal_row, "strategy_name", None),
            "strategy_name": getattr(signal_row, "strategy_name", None),
            "expires_at": getattr(signal_row, "expires_at", None),
            "created_at": getattr(signal_row, "created_at", None),
            "expired": getattr(signal_row, "expired", False),
        }
    except TimeoutError as exc:
        # Admission timeouts mean the database is busy, not that the signal or
        # its delivery proof is absent. Let interactive callers surface the
        # existing temporary-failure response instead of a false "not found".
        logger.warning("[signal_payload] lookup timed out ref=%s err=%s", signal_id, exc)
        raise
    except Exception as exc:
        logger.debug(f"[signal_payload] failed to load {signal_id}: {exc}")
        return None


async def _render_signal_card_for_user(
    signal_ref: str,
    *,
    telegram_user_id: int,
) -> tuple[dict, str, object] | None:
    """Build a fresh authorized signal card for inline-button navigation.

    Do not depend on the original Telegram message remaining editable or even
    existing.  The database delivery proof authorizes the lookup, while the
    latest formatter and keyboard are rebuilt for the current release.
    """
    payload = await _load_signal_payload(
        str(signal_ref),
        telegram_user_id=int(telegram_user_id),
    )
    if not payload:
        return None

    try:
        from signalrank_telegram.access import resolve_user_tier
        tier = str(resolve_user_tier(int(telegram_user_id)) or "free").lower()
    except Exception:
        tier = "free"

    from signalrank_telegram.formatter import format_signal, format_signal_free_limited

    display_tier = _display_tier_for_delivery(tier)
    text = format_signal(payload, user_tier=tier, display_tier=display_tier)
    if not text or not str(text).strip():
        text = format_signal_free_limited(payload)
    banner = await _load_signal_status_banner(str(payload.get("signal_id") or signal_ref))
    if banner:
        text = f"{banner}\n\n{text}"
    counts = await _load_signal_engagement_counts(str(payload.get("signal_id") or signal_ref))
    keyboard = _build_signal_keyboard(
        str(payload.get("signal_id") or signal_ref),
        signal=payload,
        counts=counts,
    )
    return payload, str(text), keyboard


async def _load_signal_status_banner(signal_id: str) -> str | None:
    """What has already happened to a delivered signal (see signal_status_banner)."""
    try:
        from core.signal_lifecycle import highest_tp_for_state
        from db.models import Outcome, SignalLifecycle
        from db.session import get_session
        from signalrank_telegram.signal_status_banner import signal_status_banner
        from sqlalchemy import select

        async with get_session(priority="interactive", label="signal_status_banner", timeout_seconds=5) as session:
            lifecycle = (await session.execute(
                select(SignalLifecycle).where(SignalLifecycle.signal_id == str(signal_id))
            )).scalars().first()
            outcome = (await session.execute(
                select(Outcome).where(Outcome.signal_id == str(signal_id))
            )).scalars().first()
        if lifecycle is None:
            return None
        state = str(getattr(lifecycle, "state", "") or "")
        realized = getattr(outcome, "r_multiple", None) if getattr(lifecycle, "closed_at", None) else None
        return signal_status_banner(state, highest_tp=highest_tp_for_state(state), realized_r=realized)
    except Exception as exc:
        logger.debug("[open_signal] status banner unavailable signal=%s err=%s", str(signal_id)[:12], exc)
        return None


async def _send_signal_card_for_user(
    bot: Bot,
    *,
    chat_id: int,
    telegram_user_id: int,
    signal_ref: str,
    reply_to_message_id: int | None = None,
) -> object | None:
    """Send a new, fully interactive signal card for a confirmed recipient."""
    rendered = await _render_signal_card_for_user(
        str(signal_ref),
        telegram_user_id=int(telegram_user_id),
    )
    if rendered is None:
        return None
    payload, text, keyboard = rendered
    kwargs: dict = {
        "parse_mode": "HTML",
        "reply_markup": keyboard,
        "disable_notification": False,
    }
    if reply_to_message_id:
        kwargs["reply_to_message_id"] = int(reply_to_message_id)
        kwargs["allow_sending_without_reply"] = True
    message = await _telegram_send_message_guarded(
        bot,
        chat_id=int(chat_id),
        text=str(text),
        **kwargs,
    )
    logger.info(
        "[open_signal_send_ok] user=%s signal=%s chat_id=%s message_id=%s",
        telegram_user_id,
        str(payload.get("signal_id") or signal_ref),
        chat_id,
        getattr(message, "message_id", None),
    )
    return message


async def _load_signal_engagement_counts(signal_id: str) -> dict[str, int]:
    counts = {"taking_it": 0, "watching": 0}
    try:
        from db.session import get_session
        from db.models import SignalEngagement
        from sqlalchemy import func, select

        async with get_session() as session:
            rows = await session.execute(
                select(SignalEngagement.reaction, func.count(SignalEngagement.id))
                .where(SignalEngagement.signal_id == str(signal_id))
                .group_by(SignalEngagement.reaction)
            )
            await session.commit()
        for reaction, count in rows.all():
            counts[str(reaction)] = int(count or 0)
    except Exception as exc:
        logger.debug(f"[engagement] count load failed for {signal_id}: {exc}")
    return counts


_TELEGRAM_CALLBACK_DATA_MAX_BYTES = 64


def _compact_signal_callback_id(signal_id: object) -> str:
    """Return a Telegram callback-safe signal id/reference."""
    raw = str(signal_id or "").strip()
    if not raw:
        return ""
    return raw[:36]


def _signal_callback_data(prefix: str, signal_id: object, suffix: str = "") -> str:
    payload = _compact_signal_callback_id(signal_id)
    data = f"{prefix}{payload}{suffix}"
    while payload and len(data.encode("utf-8")) > _TELEGRAM_CALLBACK_DATA_MAX_BYTES:
        payload = payload[:-1]
        data = f"{prefix}{payload}{suffix}"
    return data


def _build_signal_keyboard(signal_id: str, signal: dict | None = None, counts: dict[str, int] | None = None):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    counts = counts or {}
    taking_it = int(counts.get("taking_it", 0) or 0)
    watching = int(counts.get("watching", 0) or 0)
    callback_signal_id = _compact_signal_callback_id((signal or {}).get("signal_id") or signal_id)
    rows = [[
        InlineKeyboardButton(
            f"\U0001F525 Taking It ({taking_it})",
            callback_data=_signal_callback_data("signal_reaction_", callback_signal_id, "|taking_it"),
        ),
        InlineKeyboardButton(
            f"\U0001F440 Watching ({watching})",
            callback_data=_signal_callback_data("signal_reaction_", callback_signal_id, "|watching"),
        ),
    ]]

    # Always include compact callback payload so button remains available
    # even when detailed numeric payload would exceed Telegram's 64-byte limit.
    if callback_signal_id:
        rows.append([
            InlineKeyboardButton("\u26A1 Take Trade", callback_data=_signal_callback_data("mt5_trade_", callback_signal_id))
        ])

    rows.append([
        InlineKeyboardButton("\U0001F4C8 Monitor", callback_data=_signal_callback_data("monitor_signal_", callback_signal_id)),
        InlineKeyboardButton("\U0001F50D Check Outcome", callback_data=_signal_callback_data("check_outcome_", callback_signal_id)),
    ])
    rows.append([
        InlineKeyboardButton("\U0001F4CB Open Signal", callback_data=_signal_callback_data("open_signal_", callback_signal_id)),
    ])
    return InlineKeyboardMarkup(rows)


def _build_monitor_keyboard(signal_id: str):
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    callback_signal_id = _compact_signal_callback_id(signal_id)

    return InlineKeyboardMarkup([
        [
            InlineKeyboardButton("\U0001F504 Refresh", callback_data=_signal_callback_data("monitor_signal_", callback_signal_id)),
            InlineKeyboardButton("\U0001F50D Check Outcome", callback_data=_signal_callback_data("check_outcome_", callback_signal_id)),
        ],
        [
            InlineKeyboardButton("\U0001F4CB Open Signal", callback_data=_signal_callback_data("open_signal_", callback_signal_id)),
        ],
    ])


def _build_signal_message_link(chat_id: int, message_id: int) -> str:
    chat_str = str(int(chat_id))
    if chat_str.startswith("-100"):
        return f"https://t.me/c/{chat_str[4:]}/{int(message_id)}"
    return f"tg://openmessage?chat_id={int(chat_id)}&message_id={int(message_id)}"


async def _find_editable_signal_message(telegram_user_id: int, incoming_signal: dict) -> dict | None:
    """Find latest active same-asset/same-direction message eligible for in-place update.

    Do not update if previous signal is stale and has more than 5 newer signals after it.
    """
    try:
        from sqlalchemy import and_, desc, func, select
        from db.session import get_session
        from db.models import ActiveSignalMessage, Signal, SignalDelivery
        from db.pg_features import get_or_create_user
        from engine.price_validator import is_signal_stale

        asset = str(incoming_signal.get("asset") or "").upper().strip()
        direction = str(incoming_signal.get("direction") or "").lower().strip()
        if not asset or not direction:
            return None

        async with get_session(priority="interactive", label="delivery_edit_lookup") as session:
            user = await get_or_create_user(session, telegram_user_id=int(telegram_user_id))

            base = (
                await session.execute(
                    select(ActiveSignalMessage, Signal, SignalDelivery.delivered_at)
                    .join(Signal, Signal.signal_id == ActiveSignalMessage.signal_id)
                    .outerjoin(
                        SignalDelivery,
                        and_(
                            SignalDelivery.user_id == ActiveSignalMessage.user_id,
                            SignalDelivery.signal_id == ActiveSignalMessage.signal_id,
                        ),
                    )
                    .where(
                        ActiveSignalMessage.user_id == user.id,
                        ActiveSignalMessage.is_active.is_(True),
                        Signal.asset == asset,
                        Signal.direction == direction,
                    )
                    .order_by(desc(Signal.created_at))
                    .limit(1)
                )
            ).first()

            if not base:
                await session.commit()
                return None

            active_msg, signal_row, delivered_at = base
            signal_snapshot = {
                "asset": signal_row.asset,
                "direction": signal_row.direction,
                "entry": signal_row.entry,
                "stop_loss": signal_row.stop_loss,
                "take_profit": signal_row.take_profit,
                "created_at": signal_row.created_at,
                "expires_at": signal_row.expires_at,
                "expired": bool(signal_row.expired),
            }
            stale = bool(signal_row.expired) or bool(is_signal_stale(signal_snapshot))

            newer_count = (
                await session.execute(
                    select(func.count(SignalDelivery.id))
                    .join(Signal, Signal.signal_id == SignalDelivery.signal_id)
                    .where(
                        SignalDelivery.user_id == user.id,
                        Signal.created_at > signal_row.created_at,
                    )
                )
            ).scalar_one()

            await session.commit()

            if stale and int(newer_count or 0) > 5:
                return None

            return {
                "user_id": int(user.id),
                "old_signal_id": str(signal_row.signal_id),
                "chat_id": int(active_msg.chat_id),
                "message_id": int(active_msg.message_id),
                "stale": stale,
                "newer_count": int(newer_count or 0),
                "delivered_at": delivered_at,
            }
    except Exception as exc:
        logger.debug(f"[signal_update] find editable failed: {exc}")
        return None


async def _mark_signal_message_updated(user_id: int, old_signal_id: str, new_signal_id: str) -> None:
    """Repoint active message row to the latest signal id after an in-place edit."""
    try:
        from sqlalchemy import update
        from db.session import get_session
        from db.models import ActiveSignalMessage

        async with get_session() as session:
            await session.execute(
                update(ActiveSignalMessage)
                .where(
                    ActiveSignalMessage.user_id == int(user_id),
                    ActiveSignalMessage.signal_id == str(old_signal_id),
                )
                .values(signal_id=str(new_signal_id), is_active=True)
            )
            await session.commit()
    except Exception as exc:
        logger.debug(f"[signal_update] map update failed: {exc}")


async def _persist_delivery_phase(
    *,
    telegram_user_id: int,
    signal_id: str,
    delivery_state: str,
    error: str | None = None,
) -> bool:
    """Durably advance the existing reservation before Telegram I/O."""
    if not str(signal_id or "").strip():
        return False
    try:
        from db.pg_features import mark_signal_delivery_state
        from db.priority import DBPriority
        from db.session import get_session

        phase_timeout = max(3.0, _env_float_local("DELIVERY_PHASE_TIMEOUT_SECONDS", 15.0))

        async def _write() -> bool:
            async with get_session(
                priority=DBPriority.INTERACTIVE,
                label=f"delivery_phase.{str(delivery_state).lower()}",
                timeout_seconds=phase_timeout,
            ) as session:
                advanced = await mark_signal_delivery_state(
                    session,
                    telegram_user_id=int(telegram_user_id),
                    signal_id=str(signal_id),
                    delivery_state=str(delivery_state),
                    error=error,
                )
                if advanced:
                    await session.commit()
                else:
                    await session.rollback()
                return bool(advanced)

        return bool(
            await asyncio.wait_for(
                _write(),
                timeout=phase_timeout + 1.0,
            )
        )
    except Exception as exc:
        logger.warning(
            "[delivery_phase_write_failed] user=%s signal=%s state=%s err=%s",
            telegram_user_id,
            signal_id,
            delivery_state,
            repr(exc),
        )
        return False


def _delivery_signal_snapshot(signal: dict) -> dict[str, Any]:
    """Return the immutable, JSON-safe signal view actually sent to the user."""

    def _safe(value: Any) -> Any:
        if value is None or isinstance(value, (str, int, float, bool)):
            return value
        if hasattr(value, "isoformat"):
            try:
                return value.isoformat()
            except Exception:
                pass
        if isinstance(value, (list, tuple)):
            return [_safe(item) for item in value]
        if isinstance(value, dict):
            return {str(key): _safe(item) for key, item in value.items()}
        return str(value)

    generated_at = signal.get("generated_at") or signal.get("created_at")
    snapshot = {
        "signal_id": signal.get("signal_id") or signal.get("id"),
        "display_id": signal.get("display_id"),
        "asset": signal.get("asset") or signal.get("symbol"),
        "asset_class": signal.get("asset_class"),
        "timeframe": signal.get("timeframe"),
        "direction": signal.get("direction"),
        "entry": signal.get("entry"),
        "stop_loss": signal.get("stop_loss"),
        "take_profit": signal.get("take_profit"),
        "take_profits": signal.get("take_profits"),
        "tp1": signal.get("tp1"),
        "tp2": signal.get("tp2"),
        "tp3": signal.get("tp3"),
        "score": signal.get("score"),
        "strategy_name": signal.get("strategy_name") or signal.get("strategy"),
        "regime": signal.get("regime") or signal.get("market_regime"),
        "generated_at": generated_at,
        "expires_at": signal.get("expires_at"),
        "ml_recovery_mode": signal.get("ml_recovery_mode"),
        "ml_recovery_reason": signal.get("ml_recovery_reason"),
        "score_floor_advisory": signal.get("score_floor_advisory"),
    }
    return {key: _safe(value) for key, value in snapshot.items() if value is not None}


async def _stash_telegram_delivery_receipt(
    *,
    telegram_user_id: int,
    signal: dict,
    mode: str,
    chat_id: int,
    message_id: int,
    replaces_signal_id: str | None = None,
) -> dict:
    """Create the common rich/plain/edit proof and immediately stash its ack."""
    from delivery.receipts import DeliveryReceipt, receipt_store
    from delivery.service import DeliveryOperation

    signal_id = str(signal.get("signal_id") or signal.get("id") or "").strip()
    operation = DeliveryOperation(
        user_id=int(telegram_user_id),
        signal_id=signal_id,
        channel_id=int(chat_id),
        signal_version=str(signal.get("delivery_signal_version") or "1"),
        delivery_kind=str(signal.get("delivery_kind") or "signal"),
    )
    receipt = DeliveryReceipt.accepted(
        operation,
        message_id=int(message_id),
        mode=str(mode or "sent"),
        replaces_signal_id=replaces_signal_id,
        signal_snapshot=_delivery_signal_snapshot(signal),
    )
    stashed = await receipt_store.stash(receipt)
    proof = {
        "mode": str(mode or "sent"),
        "chat_id": int(chat_id),
        "message_id": int(message_id),
        "delivery_receipt": receipt.as_dict(),
        "receipt_stashed": bool(stashed),
        "signal_snapshot": dict(receipt.signal_snapshot or {}),
    }
    if _env_true_local("VIP_WEBHOOK_DISPATCH_ENABLED", False):
        task = asyncio.create_task(
            _dispatch_vip_signal_webhook_after_receipt(
                telegram_user_id=int(telegram_user_id),
                signal=dict(signal or {}),
            ),
            name=f"vip-webhook-{signal_id[:12]}",
        )
        task.add_done_callback(_consume_telegram_task_result)
    return proof


async def _deliver_or_update_signal_async(
    bot: Bot,
    telegram_user_id: int,
    signal: dict,
    display_tier: str,
) -> dict | None:
    """Prefer editing existing active message over sending a near-duplicate new one."""
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    signal_id = str(signal.get("signal_id") or "").strip()
    asset_for_log = str(signal.get("asset") or signal.get("symbol") or "").upper().strip()
    tf_for_log = str(signal.get("timeframe") or "").strip()
    if _delivery_trace_enabled():
        logger.info(
            "[delivery_attempt_start] user=%s signal=%s asset=%s tf=%s display_tier=%s profile=%s",
            telegram_user_id, signal_id or signal.get("id"), asset_for_log, tf_for_log, display_tier,
            signal.get("delivery_user_profile") or signal.get("trade_profile") or "unknown",
        )
    if not await _persist_delivery_phase(
        telegram_user_id=int(telegram_user_id),
        signal_id=signal_id,
        delivery_state="VALIDATING",
    ):
        logger.warning(
            "[delivery] blocked because validation phase was not durable user=%s signal=%s",
            telegram_user_id,
            signal_id,
        )
        return None
    try:
        from db.models import User
        from db.session import get_session
        from sqlalchemy import select
        from datetime import timezone

        async with get_session(priority="background", label="signalrank_telegram_bot") as _tz_session:
            _tz_user = (await _tz_session.execute(
                select(User).where(User.telegram_user_id == int(telegram_user_id))
            )).scalar_one_or_none()
        signal["display_timezone"] = getattr(_tz_user, "timezone", None)
        signal["display_telegram_user_id"] = int(telegram_user_id)
        signal["delivered_at"] = datetime.now(timezone.utc)
        try:
            from signalrank_telegram.timezones import travel_timezone_refresh_due
            if _tz_user is not None and travel_timezone_refresh_due(_tz_user):
                reminder_key = f"travel_timezone_prompted:{int(telegram_user_id)}"
                already_prompted = await state.cache_get(reminder_key)
                if not already_prompted:
                    from signalrank_telegram.commands import _timezone_location_keyboard
                    await _telegram_send_message_guarded(
                        bot,
                        chat_id=int(telegram_user_id),
                        text=(
                            f"Travel mode is on. Your saved timezone is "
                            f"{getattr(_tz_user, 'timezone', None) or 'UTC'}. "
                            "If you changed location, update it below."
                        ),
                        reply_markup=_timezone_location_keyboard(),
                    )
                    await state.cache_set(reminder_key, "1", ex=14 * 24 * 3600)
        except Exception as _travel_prompt_error:
            logger.debug("[timezone] travel reminder skipped: %s", _travel_prompt_error)
    except Exception:
        signal.setdefault("display_timezone", None)
        signal.setdefault("display_telegram_user_id", int(telegram_user_id))
    try:
        from engine.delivery_freshness import validate_delivery_freshness

        try:
            freshness = await asyncio.wait_for(
                validate_delivery_freshness(
                    signal,
                    user_profile=signal.get("delivery_user_profile") or signal.get("trade_profile"),
                    final_send=True,
                    delivery_tier=display_tier,
                ),
                timeout=max(1.0, _env_float_local("DELIVERY_FRESHNESS_TIMEOUT_SECONDS", 6.0)),
            )
        except asyncio.TimeoutError:
            if _staging_freshness_advisory_allowed(int(telegram_user_id)):
                freshness = None
                _mark_staging_freshness_advisory(signal, "final_validation_timeout")
                logger.warning(
                    "[delivery] staging final freshness timeout retained user=%s signal=%s asset=%s live_execution_blocked=1",
                    telegram_user_id, signal_id or signal.get("id"), signal.get("asset") or signal.get("symbol"),
                )
            else:
                logger.info(
                    "[delivery] blocked final validation timeout user=%s signal=%s asset=%s tier=%s",
                    telegram_user_id,
                    signal_id or signal.get("id"),
                    signal.get("asset") or signal.get("symbol"),
                    display_tier,
                )
                await _persist_delivery_phase(
                    telegram_user_id=int(telegram_user_id),
                    signal_id=signal_id,
                    delivery_state="BLOCKED",
                    error="final_validation_timeout",
                )
                return None
        if freshness is not None:
            if not freshness.ok:
                if _staging_freshness_advisory_allowed(int(telegram_user_id)):
                    _mark_staging_freshness_advisory(signal, freshness.reason, freshness)
                    logger.warning(
                        "[delivery] staging freshness advisory retained user=%s signal=%s asset=%s tf=%s reason=%s live_execution_blocked=1",
                        telegram_user_id, signal_id or signal.get("id"), signal.get("asset") or signal.get("symbol"),
                        signal.get("timeframe"), freshness.reason,
                    )
                else:
                    logger.info(
                        "[delivery] blocked stale signal user=%s signal=%s asset=%s tf=%s reason=%s age=%.1fm max=%.1fm remaining=%.1f%%",
                        telegram_user_id,
                        signal_id or signal.get("id"),
                        signal.get("asset") or signal.get("symbol"),
                        signal.get("timeframe"),
                        freshness.reason,
                        float(freshness.age_minutes or 0.0),
                        float(freshness.max_age_minutes or 0.0),
                        float(freshness.opportunity_remaining_pct or 0.0),
                    )
                    await _persist_delivery_phase(
                        telegram_user_id=int(telegram_user_id),
                        signal_id=signal_id,
                        delivery_state="BLOCKED",
                        error=str(getattr(freshness, "reason", None) or "final_validation_blocked"),
                    )
                    return None
            if freshness.live_price is not None:
                signal["current_price"] = float(freshness.live_price)
                signal["opportunity_remaining_pct"] = freshness.opportunity_remaining_pct
            signal["live_validation"] = {
                "state": getattr(freshness, "state", "LIVE_CHECK_PASSED"),
                "policy_version": getattr(freshness, "policy_version", None),
                "quote_provider": getattr(freshness, "quote_provider", None),
                "quote_request_id": getattr(freshness, "quote_request_id", None),
                "quote_kind": getattr(freshness, "quote_kind", None),
                "quote_source_timestamp": getattr(freshness, "quote_source_timestamp", None),
                "quote_source_age_seconds": getattr(freshness, "quote_source_age_seconds", None),
                "rules": list(getattr(freshness, "rule_results", ()) or ()),
            }
    except Exception as exc:
        if _staging_freshness_advisory_allowed(int(telegram_user_id)):
            _mark_staging_freshness_advisory(signal, f"final_validation_error:{type(exc).__name__}")
            logger.warning(
                "[delivery] staging final validation error retained user=%s signal=%s tier=%s err=%s live_execution_blocked=1",
                telegram_user_id, signal_id, display_tier, exc,
            )
        else:
            logger.warning(
                "[delivery] blocked final validation error user=%s signal=%s tier=%s err=%s",
                telegram_user_id,
                signal_id,
                display_tier,
                exc,
            )
            await _persist_delivery_phase(
                telegram_user_id=int(telegram_user_id),
                signal_id=signal_id,
                delivery_state="BLOCKED",
                error=f"final_validation_error:{type(exc).__name__}",
            )
            return None

    text = format_signal(signal, display_tier=display_tier)
    if signal.get("staging_test_only"):
        import html as _html
        reason = _html.escape(str(signal.get("staging_freshness_reason") or "freshness advisory"))
        text = (
            "⚠️ <b>TEST ONLY — NOT EXECUTION ELIGIBLE</b>\n"
            f"Freshness advisory: <code>{reason}</code>\n"
            "Live broker execution is blocked for this message.\n\n"
            + str(text or "")
        )
    if not text or not str(text).strip():
        logger.warning(
            "[delivery_format_empty] user=%s signal=%s asset=%s tf=%s display_tier=%s",
            telegram_user_id, signal_id or signal.get("id"), signal.get("asset") or signal.get("symbol"),
            signal.get("timeframe"), display_tier,
        )
        return None
    if _delivery_trace_enabled():
        logger.info(
            "[delivery_format_ok] user=%s signal=%s asset=%s tf=%s text_len=%s",
            telegram_user_id, signal_id or signal.get("id"), signal.get("asset") or signal.get("symbol"),
            signal.get("timeframe"), len(str(text)),
        )

    if signal_id and _env_true_local("DELIVERY_SIGNAL_UPDATE_ENABLED", False):
        editable = await _find_editable_signal_message(int(telegram_user_id), signal)
        if editable is not None:
            try:
                old_payload = await _load_signal_payload(str(editable.get("old_signal_id") or ""))
                update_reason = _build_update_reason(old_payload or {}, signal)
                if not update_reason:
                    logger.debug(
                        f"[signal_update] skipped non-material update user={telegram_user_id} "
                        f"old={editable.get('old_signal_id')} new={signal_id}"
                    )
                    return None

                if not await _persist_delivery_phase(
                    telegram_user_id=int(telegram_user_id),
                    signal_id=signal_id,
                    delivery_state="SENDING",
                ):
                    return None

                counts = await _load_signal_engagement_counts(signal_id)
                keyboard = _build_signal_keyboard(signal_id, signal=signal, counts=counts)
                edited_msg = await asyncio.wait_for(
                    bot.edit_message_text(
                        chat_id=int(editable["chat_id"]),
                        message_id=int(editable["message_id"]),
                        text=text,
                        parse_mode="HTML",
                        reply_markup=keyboard,
                    ),
                    timeout=max(3.0, _env_float_local("TELEGRAM_EDIT_TIMEOUT_SECONDS", 8.0)),
                )

                jump_keyboard = InlineKeyboardMarkup(
                    [[InlineKeyboardButton(
                        "Open updated signal",
                        callback_data=_signal_callback_data("open_signal_", signal_id),
                    )]]
                )
                proof = await _stash_telegram_delivery_receipt(
                    telegram_user_id=int(telegram_user_id),
                    signal=signal,
                    mode="updated",
                    chat_id=int(editable["chat_id"]),
                    message_id=int(editable["message_id"]),
                    replaces_signal_id=str(editable["old_signal_id"]),
                )
                proof["edited_chat_id"] = int(editable["chat_id"])
                proof["edited_message_id"] = int(editable["message_id"])
                proof["edited_old_signal_id"] = str(editable["old_signal_id"])
                notice_task = asyncio.create_task(
                    _telegram_send_message_guarded(
                        bot,
                        chat_id=int(telegram_user_id),
                        text=f"\u267B\uFE0F <b>Signal updated</b> \u2014 {update_reason}.",
                        parse_mode="HTML",
                        reply_markup=jump_keyboard,
                    ),
                    name=f"signal-update-notice-{signal_id[:12]}",
                )
                notice_task.add_done_callback(_consume_telegram_task_result)
                return proof
            except Exception as exc:
                from delivery.service import TelegramDeliveryAmbiguous, is_ambiguous_send_error
                if is_ambiguous_send_error(exc):
                    if isinstance(exc, TelegramDeliveryAmbiguous):
                        raise
                    raise TelegramDeliveryAmbiguous(
                        f"Telegram edit outcome unknown: {type(exc).__name__}"
                    ) from exc
                await _persist_delivery_phase(
                    telegram_user_id=int(telegram_user_id),
                    signal_id=signal_id,
                    delivery_state="FAILED_PRE_SEND",
                    error=f"edit_fallback:{type(exc).__name__}",
                )
                logger.debug(f"[signal_update] edit path failed; fallback to fresh send: {exc}")

    try:
        signal_asset = str(signal.get("asset") or signal.get("symbol") or "").upper().strip()
        if signal_asset:
            _asset_lock_timeout = max(0.5, _env_float_local("DELIVERY_ASSET_LOCK_TIMEOUT_SECONDS", 2.0))
            try:
                _locked = await asyncio.wait_for(
                    _is_asset_delivery_locked(
                        int(telegram_user_id),
                        signal_asset,
                        current_signal_id=signal_id or str(signal.get('id') or ''),
                    ),
                    timeout=_asset_lock_timeout,
                )
            except asyncio.TimeoutError:
                _runtime_env = str(
                    os.getenv("RAILWAY_ENVIRONMENT_NAME") or os.getenv("RAILWAY_ENVIRONMENT")
                    or os.getenv("APP_ENV") or "development"
                ).strip().lower()
                _locked = _runtime_env in {"production", "prod"}
                logger.warning(
                    "[asset_lock] pre-send timeout fail-%s user=%s asset=%s signal=%s timeout=%.1fs",
                    "closed" if _locked else "open",
                    telegram_user_id,
                    signal_asset,
                    signal_id or signal.get('id'),
                    _asset_lock_timeout,
                )
            if _locked:
                logger.info(
                    f"[dispatch] skipped duplicate asset due to lock: user={telegram_user_id} "
                    f"asset={signal_asset} signal={signal_id or signal.get('id')}"
                )
                await _persist_delivery_phase(
                    telegram_user_id=int(telegram_user_id),
                    signal_id=signal_id,
                    delivery_state="BLOCKED",
                    error="asset_delivery_locked",
                )
                return None
    except Exception as exc:
        _runtime_env = str(
            os.getenv("RAILWAY_ENVIRONMENT_NAME") or os.getenv("RAILWAY_ENVIRONMENT")
            or os.getenv("APP_ENV") or "development"
        ).strip().lower()
        logger.warning(f"[asset_lock] pre-send check failed for user={telegram_user_id}: {exc}")
        if _runtime_env in {"production", "prod"}:
            await _persist_delivery_phase(
                telegram_user_id=int(telegram_user_id),
                signal_id=signal_id,
                delivery_state="BLOCKED",
                error="asset_lock_check_failed_closed",
            )
            return None

    send_timeout = max(3.0, _env_float_local("DELIVERY_SEND_TIMEOUT_SECONDS", 12.0))
    if _delivery_trace_enabled():
        logger.info(
            "[delivery_telegram_send_begin] user=%s signal=%s asset=%s tf=%s timeout=%.1fs",
            telegram_user_id, signal_id or signal.get("id"), signal.get("asset") or signal.get("symbol"),
            signal.get("timeframe"), send_timeout,
        )
    if not await _persist_delivery_phase(
        telegram_user_id=int(telegram_user_id),
        signal_id=signal_id,
        delivery_state="SENDING",
    ):
        logger.warning(
            "[delivery] blocked because sending phase was not durable user=%s signal=%s",
            telegram_user_id,
            signal_id,
        )
        return None
    try:
        sent_msg = await asyncio.wait_for(
            _send_signal_with_engagement_async(
                bot,
                chat_id=int(telegram_user_id),
                text=str(text),
                signal_id=signal_id or str(signal.get("id") or ""),
                telegram_user_id=int(telegram_user_id),
                signal=signal,
            ),
            timeout=send_timeout,
        )
    except asyncio.TimeoutError as exc:
        from delivery.service import TelegramDeliveryAmbiguous
        raise TelegramDeliveryAmbiguous(
            f"delivery boundary timeout user={telegram_user_id} signal={signal_id}"
        ) from exc
    proof = await _stash_telegram_delivery_receipt(
        telegram_user_id=int(telegram_user_id),
        signal=signal,
        mode="sent",
        chat_id=int(getattr(getattr(sent_msg, "chat", None), "id", telegram_user_id)),
        message_id=int(getattr(sent_msg, "message_id")),
    )
    logger.info(
        "[delivery_telegram_send_ok] user=%s signal=%s asset=%s tf=%s chat_id=%s message_id=%s",
        telegram_user_id, signal_id or signal.get("id"), signal.get("asset") or signal.get("symbol"),
        signal.get("timeframe"), proof.get("chat_id"), proof.get("message_id"),
    )
    return proof


def _deliver_or_update_signal_sync(
    bot: Bot,
    telegram_user_id: int,
    signal: dict,
    display_tier: str,
) -> bool:
    try:
        ok = bool(
            run_sync(
                _deliver_or_update_signal_async(
                    bot=bot,
                    telegram_user_id=int(telegram_user_id),
                    signal=dict(signal or {}),
                    display_tier=str(display_tier),
                ), timeout=240
            )
        )
        if ok:
            try:
                sig_id = str(signal.get("signal_id") or signal.get("id") or "").strip()
                if sig_id:
                    mark_signal_delivered_sync(int(telegram_user_id), sig_id)
            except Exception as redis_err:
                logger.debug(f"[dispatch] Failed to track signal delivery in Redis: {redis_err}")
        return ok
    except Exception as exc:
        logger.debug(f"[dispatch] deliver_or_update failed: {exc}")
        return False


async def _mark_delivery_with_telegram_proof(
    *,
    telegram_user_id: int,
    signal_id: str,
    proof: dict | None,
    error: str | None = None,
    delivery_state: str | None = None,
) -> bool:
    """Persist Telegram delivery state; success requires a Telegram chat/message ack.

    This path is critical after Telegram already accepted a message: if the DB
    proof write is left pending/unsent, the resend and asset-lock logic can
    become confused. Bound it with its own timeout and use critical session
    priority so proof updates don't sit behind outcome/background work.
    """
    from db.priority import DBPriority
    from db.session import get_session
    from db.pg_features import mark_signal_delivery_result
    from delivery.receipts import DeliveryReceipt, receipt_store
    from delivery.service import DeliveryOperation, canonical_delivery_state

    proof_d = dict(proof or {})
    chat_id = proof_d.get("chat_id")
    message_id = proof_d.get("message_id")
    has_ack = chat_id is not None and message_id is not None
    receipt: DeliveryReceipt | None = None
    if has_ack and not error:
        try:
            receipt_payload = proof_d.get("delivery_receipt")
            if isinstance(receipt_payload, dict):
                receipt = DeliveryReceipt.from_dict(receipt_payload)
            else:
                receipt = DeliveryReceipt.accepted(
                    DeliveryOperation(
                        user_id=int(telegram_user_id),
                        signal_id=str(signal_id),
                        channel_id=int(chat_id),
                    ),
                    message_id=int(message_id),
                    mode=str(proof_d.get("mode") or "sent"),
                )
                proof_d["delivery_receipt"] = receipt.as_dict()
            if not bool(proof_d.get("receipt_stashed")):
                proof_d["receipt_stashed"] = bool(await receipt_store.stash(receipt))
        except Exception as receipt_exc:
            # Proof can still commit directly. If DB also fails, the durable
            # SENDING row prevents a blind duplicate and requires repair.
            proof_d["receipt_stashed"] = False
            logger.warning(
                "[delivery_receipt_prepare_failed] user=%s signal=%s err=%s",
                telegram_user_id,
                signal_id,
                receipt_exc,
            )

    async def _write_proof() -> bool:
        target_state = canonical_delivery_state(
            delivery_state,
            sent_ok=bool(has_ack and not error),
            proof_ok=bool(has_ack),
            error=error,
        )
        proof_timeout = max(3.0, _env_float_local("DELIVERY_PROOF_TIMEOUT_SECONDS", 15.0))
        async with get_session(
            priority=DBPriority.INTERACTIVE,
            label="delivery_proof_write",
            timeout_seconds=proof_timeout,
        ) as db_session:
            ok = await mark_signal_delivery_result(
                db_session,
                telegram_user_id=int(telegram_user_id),
                signal_id=str(signal_id),
                sent_ok=bool(has_ack and not error),
                error=None if has_ack and not error else str(error or "delivery_not_confirmed"),
                telegram_chat_id=int(chat_id) if chat_id is not None else None,
                telegram_message_id=int(message_id) if message_id is not None else None,
                telegram_api_result=proof_d,
                delivery_state=target_state.value,
            )
            await db_session.commit()
            success = bool(ok and has_ack and not error)
            if success and receipt is not None:
                await receipt_store.acknowledge(receipt)
            logger.info(
                "[delivery_proof_write] user=%s signal=%s sent_ok=%s chat_id=%s message_id=%s state=%s error=%s",
                telegram_user_id, signal_id, success, chat_id, message_id,
                target_state.value,
                None if success else str(error or "delivery_not_confirmed"),
            )
            if success:
                try:
                    from signalrank_telegram.command_resilience import command_response_cache

                    command_response_cache.delete_prefix(f"signals:{int(telegram_user_id)}:")
                except Exception:
                    logger.debug(
                        "[signals_cache] invalidation skipped user=%s",
                        telegram_user_id,
                        exc_info=True,
                    )
            return success

    try:
        return bool(await asyncio.wait_for(
            _write_proof(),
            timeout=max(3.0, _env_float_local("DELIVERY_PROOF_TIMEOUT_SECONDS", 15.0)) + 1.0,
        ))
    except asyncio.TimeoutError:
        logger.warning(
            "[delivery] proof write timeout user=%s signal=%s timeout=%.1fs",
            telegram_user_id,
            signal_id,
            max(3.0, _env_float_local("DELIVERY_PROOF_TIMEOUT_SECONDS", 15.0)),
        )
        return False
    except Exception as exc:
        logger.warning(
            "[delivery] proof write failed user=%s signal=%s err=%s",
            telegram_user_id,
            signal_id,
            exc,
        )
        return False



def _auto_execute_signal_if_enabled(
    telegram_user_id: int,
    signal: dict,
    routing_tier: str,
) -> None:
    """Route AUTO users through the canonical fail-closed execution service."""
    try:
        sig_id = str(signal.get("signal_id") or signal.get("id") or "").strip()
        tier = str(routing_tier or "").lower()
        if signal.get("staging_test_only") or signal.get("live_execution_blocked") or signal.get("execution_eligible") is False:
            logger.warning(
                "[autoexec] blocked staging/test-only signal user=%s signal=%s asset=%s reason=%s",
                telegram_user_id, sig_id, signal.get("asset") or signal.get("symbol"),
                signal.get("staging_freshness_reason") or "execution_not_eligible",
            )
            return
        if not sig_id or tier not in {"premium", "vip"}:
            return

        async def _run_auto():
            from db.models import User
            from db.session import get_session
            from services.broker_signal_router import route_signal_to_broker
            from sqlalchemy import select

            async with get_session(label="autoexec.mode", timeout_seconds=5.0) as session:
                configured = (await session.execute(
                    select(User.execution_mode).where(User.telegram_user_id == int(telegram_user_id))
                )).scalar_one_or_none()
            mode = "copy_trade" if str(configured or "").strip().lower() in {"copy", "copy_trade"} else "auto"
            return await route_signal_to_broker(
                dict(signal or {}),
                int(telegram_user_id),
                execution_mode=mode,
            )

        routed = run_sync(_run_auto())
        ok = bool(getattr(routed, "success", False))
        detail = str(
            getattr(routed, "order_id", None)
            or getattr(routed, "error", None)
            or getattr(routed, "message", None)
            or "unknown"
        )
        evidence = dict(getattr(routed, "evidence", None) or {})
        position = dict(evidence.get("position") or {})
        provider = str(getattr(routed, "provider", None) or position.get("provider") or "broker")
        execution_status = str(getattr(routed, "status", None) or position.get("status") or "confirmed")
        bot = Bot(token=_require_telegram_token())
        asset = str(signal.get("asset") or "")
        if ok:
            _send_message_with_retry_sync(
                bot,
                chat_id=int(telegram_user_id),
                text=(
                    "🧾 <b>Execution Receipt (AUTO)</b>\n\n"
                    f"Asset: <b>{asset}</b>\n"
                    f"Provider: <b>{provider.upper()}</b>\n"
                    f"Order: <code>{detail}</code>\n"
                    f"Signal ID: <code>{sig_id}</code>\n"
                    f"Ledger record: <code>{position.get('record_id')}</code>\n"
                    f"Execution state: <b>{execution_status}</b>\n"
                    f"Confirmed deliveries: {int(evidence.get('delivery_count') or 0)}\n"
                    f"Canonical position count: {int(evidence.get('position_count') or 0)}\n\n"
                    "Auto-management: ACTIVE only for the broker order identified above."
                ),
                parse_mode="HTML",
            )
            return

        from signalrank_telegram.execution_messages import execution_failure_html
        setup_key = f"autoexec:setup_missing:{int(telegram_user_id)}"
        should_warn = True
        try:
            if state.get_sync(setup_key):
                should_warn = False
            else:
                state.set_sync(setup_key, "1", ex=21600)
        except Exception:
            pass
        if should_warn:
            _send_message_with_retry_sync(
                bot,
                chat_id=int(telegram_user_id),
                text=execution_failure_html(detail, asset=asset, mode="auto"),
                parse_mode="HTML",
            )
    except Exception as exc:
        logger.debug(f"[autoexec] failed user={telegram_user_id}: {exc}")


async def _build_monitor_snapshot(
    signal_id: str,
    telegram_user_id: int | None = None,
    *,
    signal_payload: dict | None = None,
) -> tuple[str, bool, object | None]:
    """Build a monitor card from a fresh typed quote and durable lifecycle state.

    Do not use ``core.trade_tracker`` here: its legacy cache is suitable for
    best-effort internal tracking but can lag external venues. Interactive
    monitor cards require provider attribution and source-age validation.
    """
    import json
    import time
    from datetime import datetime, timezone

    # The callback has already completed the user-scoped delivery-proof lookup.
    # Reuse it so one click does not compete for the constrained interactive DB
    # lane twice. Scheduler callers can continue to resolve the payload here.
    payload = signal_payload
    if payload is None:
        payload = await _load_signal_payload(signal_id, telegram_user_id=telegram_user_id)
    if not payload:
        return "\u274C <b>Monitor unavailable</b>\nSignal not found.", False, None

    outcome_row = None
    lifecycle_row = None
    monitoring_row = None
    try:
        from db.models import Outcome, SignalLifecycle, User, UserSignalMonitoring
        from db.session import get_session
        from sqlalchemy import select

        async with get_session(
            priority="interactive",
            label="telegram.monitor.lifecycle",
            timeout_seconds=max(
                2.0,
                float(os.getenv("MONITOR_DB_TIMEOUT_SECONDS", "6") or 6),
            ),
        ) as session:
            outcome_row = (
                await session.execute(
                    select(Outcome).where(Outcome.signal_id == str(signal_id)).limit(1)
                )
            ).scalar_one_or_none()
            lifecycle_row = (
                await session.execute(
                    select(SignalLifecycle).where(
                        SignalLifecycle.signal_id == str(signal_id)
                    ).limit(1)
                )
            ).scalar_one_or_none()
            if telegram_user_id is not None:
                monitoring_row = (
                    await session.execute(
                        select(UserSignalMonitoring)
                        .join(User, User.id == UserSignalMonitoring.user_id)
                        .where(
                            User.telegram_user_id == int(telegram_user_id),
                            UserSignalMonitoring.signal_id == str(payload["signal_id"]),
                        ).limit(1)
                    )
                ).scalar_one_or_none()
            await session.commit()
    except Exception as exc:
        logger.debug("[monitor] lifecycle load failed for %s: %s", signal_id, exc)

    asset = str(payload.get("asset") or "?")
    direction = str(payload.get("direction") or "long").lower()
    entry = _safe_float(payload.get("entry"))
    stop_loss = _safe_float(payload.get("stop_loss"))
    take_profit = payload.get("take_profit")
    if isinstance(take_profit, str):
        try:
            take_profit = json.loads(take_profit)
        except Exception:
            pass
    tp_levels = _parse_tp_levels_for_outcome(take_profit)
    tp_levels = sorted(tp_levels, reverse=direction == "short")

    current_price = None
    quote_provider = "unavailable"
    quote_provider_symbol = asset
    quote_age_seconds = None
    quote_trusted = False
    quote_reason = None

    # Prefer the worker's fresh read projection when available.
    try:
        from engine.outcome_snapshots import read_cached_outcome_snapshot

        snapshot = await read_cached_outcome_snapshot(str(signal_id))
        if (
            snapshot is not None
            and snapshot.price is not None
            and snapshot.provider_trusted
            and not snapshot.is_stale(
                max_age_seconds=max(
                    5.0,
                    float(os.getenv("MONITOR_SNAPSHOT_MAX_AGE_SECONDS", "30") or 30),
                )
            )
        ):
            current_price = float(snapshot.price)
            quote_provider = str(snapshot.provider or "outcome_worker")
            quote_provider_symbol = asset
            quote_trusted = True
            try:
                quote_time = datetime.fromisoformat(
                    str(snapshot.quote_time or snapshot.updated_at).replace("Z", "+00:00")
                )
                if quote_time.tzinfo is None:
                    quote_time = quote_time.replace(tzinfo=timezone.utc)
                quote_age_seconds = max(
                    0.0,
                    (datetime.now(timezone.utc) - quote_time).total_seconds(),
                )
            except Exception:
                quote_age_seconds = None
    except Exception as exc:
        logger.debug("[monitor] snapshot read failed for %s: %s", signal_id, exc)

    # Read through to a source-timestamped provider quote if the projection is
    # absent or stale. This is the same typed contract used by final delivery.
    if current_price is None:
        try:
            from data.get_live_price import get_live_price_result
            from data.provider_types import (
                LivePriceFailure,
                LivePriceQuote,
                validate_quote_for_final_delivery,
            )

            result = await get_live_price_result(
                asset,
                timeout=max(
                    1.0,
                    float(os.getenv("MONITOR_LIVE_PRICE_TIMEOUT_SECONDS", "6") or 6),
                ),
            )
            if isinstance(result, LivePriceQuote):
                trust = validate_quote_for_final_delivery(result, market_open=True)
                quote_provider = str(result.provider or "unknown")
                quote_provider_symbol = str(result.provider_symbol or asset)
                quote_reason = None if trust.ok else str(trust.reason or "quote_untrusted")
                quote_trusted = bool(trust.ok)
                if trust.ok:
                    current_price = float(result.price)
                    quote_age_seconds = result.source_age_seconds()
            elif isinstance(result, LivePriceFailure):
                quote_provider = str(result.provider or "all")
                quote_provider_symbol = str(result.provider_symbol or asset)
                quote_reason = str(result.reason or "quote_unavailable")
        except Exception as exc:
            quote_reason = f"quote_fetch_error:{type(exc).__name__}"
            logger.debug("[monitor] typed live quote failed for %s: %s", signal_id, exc)

    pnl_pct = None
    if current_price is not None and entry > 0:
        try:
            if direction == "short":
                pnl_pct = ((entry - float(current_price)) / entry) * 100.0
            else:
                pnl_pct = ((float(current_price) - entry) / entry) * 100.0
        except Exception:
            pnl_pct = None

    highest_tp_hit = 0
    state_value = ""
    observed_high = None
    observed_low = None
    if lifecycle_row is not None:
        state_value = str(getattr(lifecycle_row, "state", "") or "")
        observed_high = _safe_float(getattr(lifecycle_row, "max_price_seen", None), default=0.0) or None
        observed_low = _safe_float(getattr(lifecycle_row, "min_price_seen", None), default=0.0) or None
        for index in (1, 2, 3):
            if getattr(lifecycle_row, f"tp{index}_hit_at", None) is not None:
                highest_tp_hit = max(highest_tp_hit, index)
    if outcome_row is not None:
        outcome_status = str(getattr(outcome_row, "status", "") or "").lower()
        if outcome_status.startswith("tp"):
            try:
                highest_tp_hit = max(highest_tp_hit, int(outcome_status[2:]))
            except Exception:
                pass
        if not state_value:
            state_value = outcome_status

    # The older monitor labelled this field "Highest Target" and printed
    # "None yet", which users reasonably interpreted as a missing highest
    # market price. Track and display the actual best observed price, then
    # report TP progress as a separate field. The outcome worker is the sole
    # owner of durable lifecycle observations; monitor refreshes are a read
    # projection and must not contend on the same lifecycle rows.
    if current_price is not None and quote_trusted:
        observed_high = max(float(observed_high or current_price), float(current_price))
        observed_low = min(float(observed_low or current_price), float(current_price))

    if entry > 0:
        observed_high = max(float(observed_high or entry), float(entry))
        observed_low = min(float(observed_low or entry), float(entry))

    best_price_seen = observed_low if direction == "short" else observed_high
    adverse_price_seen = observed_high if direction == "short" else observed_low

    # Infer reached targets from the best observed price as a defensive read
    # repair.  The canonical tracker still persists the event, but monitor
    # refreshes no longer show "None yet" after price has already crossed TP1.
    if best_price_seen is not None:
        for index, target in enumerate(tp_levels, start=1):
            try:
                reached = (
                    float(best_price_seen) <= float(target)
                    if direction == "short"
                    else float(best_price_seen) >= float(target)
                )
            except Exception:
                reached = False
            if reached:
                highest_tp_hit = max(highest_tp_hit, index)

    if outcome_row is not None and str(getattr(outcome_row, "status", "") or "").lower() not in {"tp1", "tp2"}:
        status = str(getattr(outcome_row, "status", "unknown")).upper()
        status_line = (
            f"\u2705 <b>Outcome:</b> {status}"
            if status.startswith("TP")
            else f"\U0001F6D1 <b>Outcome:</b> {status}"
        )
        is_active = False
    elif payload.get("expired"):
        status_line = "\u23F0 <b>Status:</b> Expired"
        is_active = False
    else:
        readable_state = (state_value or "active").replace("_", " ").title()
        status_line = f"\U0001F7E2 <b>Status:</b> {readable_state}"
        is_active = True

    next_target = (
        tp_levels[highest_tp_hit]
        if highest_tp_hit < len(tp_levels)
        else None
    )

    created_at = payload.get("created_at")
    age_text = "N/A"
    if created_at:
        try:
            created = (
                created_at.replace(tzinfo=timezone.utc)
                if getattr(created_at, "tzinfo", None) is None
                else created_at
            )
            age_minutes = int(
                (datetime.now(timezone.utc) - created).total_seconds() / 60
            )
            age_text = f"{age_minutes}m"
        except Exception:
            pass

    quote_age_text = (
        f"{float(quote_age_seconds):.1f}s"
        if quote_age_seconds is not None
        else "unknown"
    )
    feed_identity = quote_provider
    if quote_provider_symbol and str(quote_provider_symbol).upper() != asset.upper():
        feed_identity = f"{quote_provider} ({quote_provider_symbol})"
    feed_text = (
        f"{feed_identity} • {quote_age_text} old"
        if quote_trusted
        else f"{feed_identity} • unavailable ({quote_reason or 'untrusted'})"
    )
    from core.signal_identity import public_signal_id
    display_id = public_signal_id(payload)
    # Canonical monitor view: the text is derived from the DB lifecycle state
    # (is_active / lifecycle_state) — never independently inferred. A terminal
    # or expired signal must never say "continuing automatically".
    monitoring_status = str(getattr(monitoring_row, "status", "auto_continue") or "auto_continue")
    if monitoring_status == "stopped":
        monitoring_text = f"Stopped at TP{int(getattr(monitoring_row, 'stopped_at_stage', 0) or 0)}"
    elif monitoring_status == "access_revoked":
        monitoring_text = "Stopped because access was revoked"
    elif not is_active:
        monitoring_text = "Completed"
    elif str(state_value or "").upper() in {"PENDING_ENTRY", "PENDING", "WAITING_ENTRY"}:
        monitoring_text = "Waiting for entry"
    else:
        monitoring_text = "Continuing automatically"
    lines = [
        f"\U0001F4C8 <b>Trade Monitor \u2014 {asset}</b>",
        f"\U0001F4CC Signal ID: <code>{display_id}</code>",
        f"\u2022 Your monitoring: <b>{monitoring_text}</b>",
        status_line,
        f"\u2022 Direction: <b>{direction.upper()}</b>",
        f"\u2022 Entry: <b>{entry:.5f}</b>" if entry > 0 else "\u2022 Entry: <b>N/A</b>",
        (
            f"\u2022 Current: <b>{float(current_price):.5f}</b>"
            if current_price is not None
            else "\u2022 Current: <b>Unavailable</b>"
        ),
        f"\u2022 Price feed: <b>{feed_text}</b>",
        f"\u2022 Live P/L: <b>{pnl_pct:+.2f}%</b>" if pnl_pct is not None else "\u2022 Live P/L: <b>N/A</b>",
        f"\u2022 Stop Loss: <b>{stop_loss:.5f}</b>" if stop_loss > 0 else "\u2022 Stop Loss: <b>N/A</b>",
        (
            f"\u2022 {'Lowest' if direction == 'short' else 'Highest'} Price Seen: <b>{float(best_price_seen):.5f}</b>"
            if best_price_seen is not None
            else f"\u2022 {'Lowest' if direction == 'short' else 'Highest'} Price Seen: <b>N/A</b>"
        ),
        (
            f"\u2022 {'Highest' if direction == 'short' else 'Lowest'} Adverse Price Seen: <b>{float(adverse_price_seen):.5f}</b>"
            if adverse_price_seen is not None
            else f"\u2022 {'Highest' if direction == 'short' else 'Lowest'} Adverse Price Seen: <b>N/A</b>"
        ),
        (
            f"\u2022 Highest TP Reached: <b>TP{highest_tp_hit}</b>"
            if highest_tp_hit
            else "\u2022 Highest TP Reached: <b>None yet</b>"
        ),
        (
            f"\u2022 Next Target: <b>{float(next_target):.5f}</b>"
            if next_target is not None
            else "\u2022 Next Target: <b>Completed / N/A</b>"
        ),
        f"\u2022 Age: <b>{age_text}</b>",
        f"\u2022 Updated: <b>{now_utc_naive().strftime('%H:%M:%S UTC')}</b>",
    ]
    return "\n".join(lines), is_active, payload.get("expires_at")


def _parse_tp_levels_for_outcome(tp_raw) -> list[float]:
    import json
    if tp_raw is None:
        return []
    if isinstance(tp_raw, (int, float)):
        return [float(tp_raw)]
    if isinstance(tp_raw, (list, tuple)):
        out = []
        for item in tp_raw:
            try:
                if isinstance(item, dict):
                    candidate = item.get("price") or item.get("tp") or item.get("target")
                else:
                    candidate = item
                out.append(float(candidate))
            except Exception:
                continue
        return [x for x in out if x > 0]
    s = str(tp_raw).strip()
    if not s:
        return []
    try:
        data = json.loads(s)
        return _parse_tp_levels_for_outcome(data)
    except Exception:
        pass
    try:
        return [float(s)]
    except Exception:
        return []


def evaluate_signal_outcome_from_candles(
    *,
    entry: float,
    stop_loss: float,
    tp_levels: list[float],
    direction: str,
    candles: list[dict[str, object]],
) -> dict[str, object]:
    """Pure evaluator used by outcome tracker and integration tests.

    Returns dict with status in {tp1,tp2,tp3,sl,invalidated,missed,None}.
    """
    try:
        d = str(direction or "long").lower().strip()
        if d not in {"long", "short"}:
            return {"status": None, "entry_filled": False, "entry_filled_at": None, "max_tp_hit": 0}

        levels = [float(x) for x in (tp_levels or []) if x is not None]
        if not levels:
            return {"status": None, "entry_filled": False, "entry_filled_at": None, "max_tp_hit": 0}
        levels = sorted(levels) if d == "long" else sorted(levels, reverse=True)

        entry_filled = False
        entry_filled_at = None
        max_tp_hit = 0
        invalidated = False
        status = None

        for c in candles or []:
            try:
                hi = float(c.get("high"))
                lo = float(c.get("low"))
            except Exception:
                continue

            if not entry_filled:
                if (d == "long" and lo <= float(stop_loss)) or (d == "short" and hi >= float(stop_loss)):
                    invalidated = True
                    break
                if lo <= float(entry) <= hi:
                    entry_filled = True
                    entry_filled_at = c.get("timestamp")
                continue

            # The published plan moves the stop to entry once TP1 is reached
            # (as engine.realtime_outcome_tracker does). Until 8 Nov 2026 this
            # scan kept the original stop, so a pullback after TP1 was booked
            # as a full -1R loss instead of a protected exit.
            protected = max_tp_hit >= 1 and (
                (d == "long" and float(entry) > float(stop_loss))
                or (d == "short" and float(entry) < float(stop_loss))
            )
            active_stop = float(entry) if protected else float(stop_loss)
            if d == "long":
                hit_sl = lo <= active_stop
                tp_hit_now = 0
                for idx, tp_price in enumerate(levels, start=1):
                    if hi >= float(tp_price):
                        tp_hit_now = idx
            else:
                hit_sl = hi >= active_stop
                tp_hit_now = 0
                for idx, tp_price in enumerate(levels, start=1):
                    if lo <= float(tp_price):
                        tp_hit_now = idx

            if hit_sl:
                # Stop and a new target in one bar: the order inside the bar is
                # unknown, so the stop wins and the new target is not credited.
                status = "partial_win_be" if protected else "sl"
                break
            if tp_hit_now > max_tp_hit:
                max_tp_hit = tp_hit_now
            if max_tp_hit >= 3:
                # The final target closes the trade; later bars do not change it.
                break

        if status is None and max_tp_hit > 0:
            status = "tp3" if max_tp_hit >= 3 else ("tp2" if max_tp_hit == 2 else "tp1")

        if invalidated:
            status = "invalidated"
        elif (not entry_filled) and status is None:
            status = "missed"

        return {
            "status": status,
            "entry_filled": entry_filled,
            "entry_filled_at": entry_filled_at,
            "max_tp_hit": int(max_tp_hit),
            "tp_levels": levels,
        }
    except Exception:
        return {"status": None, "entry_filled": False, "entry_filled_at": None, "max_tp_hit": 0}


async def _refresh_signal_keyboards_for_all_recipients(signal_id: str, bot_obj) -> None:
    """Update vote counters across all active messages for the signal."""
    try:
        from sqlalchemy import select
        from db.session import get_session
        from db.models import ActiveSignalMessage

        payload = await _load_signal_payload(signal_id)
        counts = await _load_signal_engagement_counts(signal_id)
        keyboard = _build_signal_keyboard(signal_id, signal=payload, counts=counts)

        # Read the targets, then release the session before calling Telegram: one
        # edit per recipient held the only critical DB lane for the whole loop.
        async with get_session() as session:
            targets = (
                await session.execute(
                    select(ActiveSignalMessage.chat_id, ActiveSignalMessage.message_id).where(
                        ActiveSignalMessage.signal_id == str(signal_id),
                        ActiveSignalMessage.is_active.is_(True),
                    )
                )
            ).all()
            await session.rollback()

        for chat_id, message_id in targets:
            try:
                await bot_obj.edit_message_reply_markup(
                    chat_id=int(chat_id),
                    message_id=int(message_id),
                    reply_markup=keyboard,
                )
            except Exception as exc:
                if "message is not modified" not in str(exc).lower():
                    logger.debug(f"[engagement] global keyboard refresh failed: {exc}")
    except Exception as exc:
        logger.debug(f"[engagement] failed to refresh keyboards: {exc}")


async def _refresh_active_signal_messages_on_startup(bot_obj, limit: int = 500) -> None:
    """Best-effort migration: refresh active signal message templates + buttons.

    - Keeps only unresolved signals from last 24h active.
    - Re-renders active messages with current tier template and full keyboard.
    """
    try:
        from datetime import datetime, timezone, timedelta
        from sqlalchemy import select
        from db.session import get_session
        from db.models import ActiveSignalMessage, Signal, User, Outcome
        from signalrank_telegram.access import resolve_user_tier

        now_utc = datetime.now(timezone.utc)
        cutoff = now_utc - timedelta(days=1)
        refreshed = 0
        deactivated = 0

        async with get_session() as session:
            rows = (
                await session.execute(
                    select(ActiveSignalMessage, Signal, User.telegram_user_id)
                    .join(Signal, Signal.signal_id == ActiveSignalMessage.signal_id)
                    .join(User, User.id == ActiveSignalMessage.user_id)
                    .where(ActiveSignalMessage.is_active.is_(True))
                    .order_by(ActiveSignalMessage.created_at.desc())
                    .limit(max(1, int(limit)))
                )
            ).all()

            # One lookup for every listed signal instead of one per message (28 Dec 2026).
            _sids = sorted({str(getattr(r[1], "signal_id", "") or "") for r in rows} - {""})
            with_outcome: set[str] = set()
            if _sids:
                with_outcome = {
                    str(v) for v in (
                        await session.execute(select(Outcome.signal_id).where(Outcome.signal_id.in_(_sids)).distinct())
                    ).scalars().all()
                }

            for msg_row, sig_row, telegram_uid in rows:
                try:
                    sid = str(getattr(sig_row, "signal_id", "") or "")
                    if not sid:
                        msg_row.is_active = False
                        deactivated += 1
                        continue

                    created_at = getattr(sig_row, "created_at", None)
                    if created_at is not None and getattr(created_at, "tzinfo", None) is None:
                        created_at = created_at.replace(tzinfo=timezone.utc)

                    has_outcome = sid in with_outcome

                    if has_outcome or bool(getattr(sig_row, "expired", False)) or (created_at is not None and created_at < cutoff):
                        try:
                            await bot_obj.edit_message_reply_markup(
                                chat_id=int(msg_row.chat_id),
                                message_id=int(msg_row.message_id),
                                reply_markup=None,
                            )
                        except Exception:
                            pass
                        msg_row.is_active = False
                        deactivated += 1
                        continue

                    payload = await _load_signal_payload(sid)
                    if not payload:
                        payload = {
                            "signal_id": sid,
                            "asset": getattr(sig_row, "asset", ""),
                            "timeframe": getattr(sig_row, "timeframe", ""),
                            "direction": getattr(sig_row, "direction", ""),
                            "entry": getattr(sig_row, "entry", None),
                            "stop_loss": getattr(sig_row, "stop_loss", None),
                            "take_profit": getattr(sig_row, "take_profit", None),
                            "score": getattr(sig_row, "score", 0),
                            "rr_ratio": getattr(sig_row, "rr_estimate", None),
                            "regime": getattr(sig_row, "regime", None),
                            "strategy": getattr(sig_row, "strategy_name", None),
                            "created_at": created_at,
                        }

                    user_tier = str(resolve_user_tier(int(telegram_uid)) or "free").lower()
                    display_tier = "vip" if user_tier in ("owner", "admin") else user_tier
                    text = format_signal(payload, user_tier=user_tier, display_tier=display_tier)
                    if not text:
                        continue

                    counts = await _load_signal_engagement_counts(sid)
                    keyboard = _build_signal_keyboard(sid, signal=payload, counts=counts)

                    await bot_obj.edit_message_text(
                        chat_id=int(msg_row.chat_id),
                        message_id=int(msg_row.message_id),
                        text=str(text),
                        parse_mode="HTML",
                        reply_markup=keyboard,
                    )
                    refreshed += 1
                except Exception as exc:
                    if any(
                        token in str(exc).lower()
                        for token in ("message to edit not found", "chat not found", "bot was blocked")
                    ):
                        try:
                            msg_row.is_active = False
                            deactivated += 1
                        except Exception:
                            pass
                    else:
                        logger.debug(f"[refresh_messages] skipped row: {exc}")

            await session.commit()

        logger.info(f"[refresh_messages] startup refresh complete: refreshed={refreshed} deactivated={deactivated}")
    except Exception as exc:
        logger.warning(f"[refresh_messages] startup refresh failed: {exc}")


async def _send_signal_with_engagement_async(
    bot: Bot,
    chat_id: int,
    text: str,
    signal_id: str,
    telegram_user_id: int,
    signal: dict | None = None,
) -> object:
    """Send a signal message with engagement buttons (+ \u26A1 MT5 button for PREMIUM+)
    and save message_id to ActiveSignalMessage for live-edit support."""
    counts = await _load_signal_engagement_counts(str(signal_id))
    keyboard = _build_signal_keyboard(str(signal_id), signal=signal, counts=counts)
    _dispatch_started = time.perf_counter()
    try:
        rich_html = None
        try:
            if signal:
                from signalrank_telegram.rich_messages import build_signal_rich_html, rich_messages_enabled
                if rich_messages_enabled():
                    rich_html = build_signal_rich_html(signal, fallback_text=text)
        except Exception as _rich_build_err:
            logger.debug("[telegram_rich_build_failed] signal=%s err=%s", signal_id, _rich_build_err)
            rich_html = None
        msg = await _telegram_send_message_guarded(
            bot,
            chat_id=chat_id,
            text=text,
            reply_markup=keyboard,
            parse_mode="HTML",
            rich_message=rich_html,
            disable_notification=False,
        )
        try:
            from core.telemetry import observe_signal_dispatch
            observe_signal_dispatch(
                max(0.0, time.perf_counter() - _dispatch_started),
                tier="unknown",
                regime=str((signal or {}).get("regime") or "unknown"),
                status="ok",
            )
        except Exception:
            pass
        logger.info(
            "[send_signal_ok] user=%s signal=%s chat_id=%s message_id=%s text_len=%s",
            telegram_user_id, signal_id, getattr(getattr(msg, "chat", None), "id", chat_id),
            getattr(msg, "message_id", None), len(str(text or "")),
        )
        # No DB or webhook work is permitted between Telegram acceptance and
        # receipt stashing. ActiveSignalMessage is saved atomically with proof.
        return msg
    except Exception as send_exc:
        from delivery.service import TelegramDeliveryAmbiguous, is_ambiguous_send_error
        if is_ambiguous_send_error(send_exc):
            if isinstance(send_exc, TelegramDeliveryAmbiguous):
                raise
            raise TelegramDeliveryAmbiguous(
                f"engagement send outcome unknown: {type(send_exc).__name__}"
            ) from send_exc
        logger.warning(
            "[send_signal] keyboard send failed chat_id=%s user=%s signal_id=%s err=%s",
            chat_id,
            telegram_user_id,
            signal_id,
            send_exc,
        )
        try:
            from core.telemetry import observe_signal_dispatch
            observe_signal_dispatch(
                max(0.0, time.perf_counter() - _dispatch_started),
                tier="unknown",
                regime=str((signal or {}).get("regime") or "unknown"),
                status="fallback",
            )
        except Exception:
            pass
        # Fallback: send without buttons so the signal still reaches the user
        return await _telegram_send_message_guarded(
            bot,
            chat_id=chat_id,
            text=text,
            parse_mode="HTML",
            disable_notification=False,
        )


async def _dispatch_vip_signal_webhook_after_receipt(
    *,
    telegram_user_id: int,
    signal: dict,
) -> None:
    """Best-effort legacy webhook fanout after Telegram proof is recoverable."""
    if not _env_true_local("VIP_WEBHOOK_DISPATCH_ENABLED", False):
        return
    try:
        import httpx
        from sqlalchemy import select

        from db.models import UserWebhook
        from db.pg_features import get_or_create_user
        from db.priority import DBPriority
        from db.session import get_session

        global _vip_webhook_client
        async with get_session(priority=DBPriority.BACKGROUND) as session:
            user = await get_or_create_user(session, telegram_user_id=int(telegram_user_id))
            wh_row = (
                await session.execute(
                    select(UserWebhook).where(
                        UserWebhook.user_id == int(user.id),
                        UserWebhook.is_active.is_(True),
                    )
                )
            ).scalars().first()
        if wh_row is None:
            return
        if _vip_webhook_client is None:
            _vip_webhook_client = httpx.AsyncClient(timeout=8, follow_redirects=False)
        payload = {
            "event": "signal",
            "signal_id": str(signal.get("signal_id") or signal.get("id") or ""),
            "user_id": int(telegram_user_id),
            "asset": signal.get("asset"),
            "timeframe": signal.get("timeframe"),
            "direction": signal.get("direction"),
            "entry": signal.get("entry"),
            "stop_loss": signal.get("stop_loss"),
            "take_profit": signal.get("take_profit"),
            "score": signal.get("score"),
            "ml_probability": signal.get("ml_probability"),
        }
        from services.platform.webhooks import pinned_request, resolve_webhook_destination

        # Re-checked on every send and pinned to the checked address, so a URL
        # saved before validation existed, or a DNS change, can't reach inside.
        try:
            url, addresses = await resolve_webhook_destination(str(wh_row.webhook_url))
        except (ValueError, OSError) as exc:
            logger.warning("[vip_webhook] destination refused user=%s reason=%s", telegram_user_id, exc)
            return
        request_url, extensions, host_header = pinned_request(url, addresses)
        headers = dict(host_header)
        if getattr(wh_row, "secret_token", None):
            headers["X-SignalRank-Signature"] = str(wh_row.secret_token)
        response = await _vip_webhook_client.post(
            request_url,
            json=payload,
            headers=headers,
            extensions=extensions,
        )
        if int(response.status_code) >= 400:
            logger.warning(
                "[vip_webhook] non-2xx user=%s status=%s url=%s",
                telegram_user_id,
                response.status_code,
                wh_row.webhook_url,
            )
    except Exception as exc:
        logger.debug("[vip_webhook] dispatch failed for user=%s: %s", telegram_user_id, exc)


def _send_signal_with_engagement_sync(
    bot: Bot,
    chat_id: int,
    text: str,
    signal_id: str,
    telegram_user_id: int,
    signal: dict | None = None,
) -> object | None:
    """Sync wrapper for _send_signal_with_engagement_async."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return run_sync(_send_signal_with_engagement_async(
            bot, int(chat_id), str(text), str(signal_id), int(telegram_user_id), signal
        ), timeout=240)
    try:
        task = loop.create_task(_send_signal_with_engagement_async(
            bot, int(chat_id), str(text), str(signal_id), int(telegram_user_id), signal
        ))
        task.add_done_callback(_consume_telegram_task_result)
    except Exception as _e:
        logger.debug(f"[send_signal] Failed to schedule engagement send: {_e}")
    return None


def _send_message_sync(
    bot: Bot,
    chat_id: int,
    text: str,
    parse_mode: str | None = None,
    reply_markup: Any = None,
) -> None:
    """Send a Telegram message from sync code.

    python-telegram-bot v20+ uses async methods. The engine and APScheduler jobs
    run in sync contexts, so we bridge with asyncio.
    """

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        run_sync(
            _send_message_async(
                bot,
                int(chat_id),
                str(text),
                parse_mode=parse_mode,
                reply_markup=reply_markup,
            ), timeout=240
        )
        return
    # If we're already in an event loop, schedule it.
    try:
        task = loop.create_task(
            _send_message_async(
                bot,
                int(chat_id),
                str(text),
                parse_mode=parse_mode,
                reply_markup=reply_markup,
            )
        )
        task.add_done_callback(_consume_telegram_task_result)
    except Exception as e:
        logger.debug(f"[send_message] Failed to create async task for message: {e}")
        pass


def _consume_telegram_task_result(task: asyncio.Task) -> None:
    """Own fire-and-forget Telegram tasks so failures are observed and logged."""
    try:
        task.result()
    except asyncio.CancelledError:
        logger.debug("[telegram] background send task cancelled")
    except Exception as exc:
        logger.warning("[telegram] background send failed: %s", exc)


async def _send_message_with_retry(
    bot: Bot,
    chat_id: int,
    text: str,
    parse_mode: str | None = None,
    reply_markup=None,
) -> object:
    """Async send with Telegram flood-control retry and pacing."""
    send_text = str(text)
    if parse_mode and parse_mode.lower().startswith("markdown"):
        from telegram.helpers import escape_markdown
        version = 2 if "v2" in parse_mode.lower() else 1
        send_text = escape_markdown(send_text, version=version)
    return await _telegram_send_message_guarded(
        bot,
        chat_id=int(chat_id),
        text=send_text,
        parse_mode=parse_mode,
        reply_markup=reply_markup,
        disable_notification=False,
    )


def _send_message_with_retry_sync(
    bot: Bot,
    chat_id: int,
    text: str,
    parse_mode: str | None = None,
    reply_markup=None,
) -> object | None:
    """Sync wrapper for _send_message_with_retry, safe in background threads."""
    return run_sync(_send_message_with_retry(
        bot,
        int(chat_id),
        str(text),
        parse_mode=parse_mode,
        reply_markup=reply_markup,
    ), timeout=240)


def _audit_handler(command_name: str, handler):
    async def _inner(update, context):
        import uuid as _uuid
        command_timeout_s = float(os.getenv("COMMAND_HANDLER_TIMEOUT_SECONDS", "60") or 60)
        err_ref = f"ERR-{now_utc_naive().strftime('%Y%m%d-%H%M%S')}-{str(_uuid.uuid4())[:6]}"
        try:
            from signalrank_telegram.command_resilience import acknowledge_command

            await acknowledge_command(update, context)
        except Exception:
            pass
        # Account and operator replies never go to a group (signalrank_telegram/chat_scope.py).
        from signalrank_telegram.chat_scope import PRIVATE_ONLY_REPLY, allowed_in_this_chat

        if not allowed_in_this_chat(str(command_name), update):
            try:
                if getattr(update, "message", None) is not None:
                    await update.message.reply_text(PRIVATE_ONLY_REPLY)
            except Exception:
                pass
            return
        # IMPORTANT: Skip pre-audit for /start.
        # The audit writer creates the user row (via record_bot_event -> get_or_create_user).
        # That would make start_command see the user as "not new" and prevent referral attribution.
        # start_command already handles user creation + start auditing in a single transaction.
        if str(command_name) == "start":
            try:
                return await asyncio.wait_for(handler(update, context), timeout=command_timeout_s)
            except asyncio.TimeoutError:
                logger.warning("[cmd:%s] timed out ref=%s after %ss", command_name, err_ref, command_timeout_s)
                try:
                    if getattr(update, "message", None):
                        await update.message.reply_text(f"That command timed out. Reference: {err_ref}")
                except Exception:
                    pass
                return
            except Exception as exc:
                logger.exception("[cmd:%s] handler failed ref=%s: %s", command_name, err_ref, exc)
                try:
                    if getattr(update, "message", None):
                        await update.message.reply_text(f"The command could not complete right now. Reference: {err_ref}")
                except Exception:
                    pass
                return

        # Canonical server-side command authorization. Telegram command scopes are
        # presentation only; direct command text must be protected independently.
        try:
            if getattr(update, "effective_user", None) is not None:
                from signalrank_telegram.access import resolve_user_tier
                from core.tier_policy import evaluate_command_access, tier_rank
                _uid = int(update.effective_user.id)
                _tier = str(resolve_user_tier(_uid) or "FREE").upper()
                _decision = evaluate_command_access(str(command_name), _tier)
                if not _decision.allowed:
                    if getattr(update, "message", None) is not None:
                        if tier_rank(_decision.required_tier) >= tier_rank("ADMIN"):
                            await update.message.reply_text("This command is not available for your account.")
                        else:
                            await update.message.reply_text(_decision.reason or "Use /upgrade to access this command.")
                    logger.warning(
                        "[command_access] denied command=%s user=%s tier=%s required=%s",
                        command_name, _uid, _tier, _decision.required_tier,
                    )
                    return
        except Exception as _access_exc:
            logger.exception("[command_access] fail-closed command=%s err=%s", command_name, _access_exc)
            try:
                if getattr(update, "message", None) is not None:
                    await update.message.reply_text("This command could not be authorized right now.")
            except Exception:
                pass
            return

        try:
            from db.priority import DBPriority
            from db.session import get_engine_for_event_loop, get_session
            from signalrank_telegram.command_resilience import schedule_background_task
            if getattr(update, "effective_user", None) is not None:
                user_id = int(update.effective_user.id)
                username = None
                try:
                    username = update.effective_user.username
                except Exception:
                    username = None

                meta = {"command": str(command_name)}
                sensitive_commands = {
                    "unlock",
                    "mt5_link",
                    "mt5link",
                    "mt5",
                    "connect_broker",
                    "setwebhook",
                    "apikey",
                    "login_code",
                    "link",
                }
                # Never persist passwords, API credentials, webhook secrets, or
                # one-time authentication material in command audit metadata.
                if str(command_name) not in sensitive_commands:
                    try:
                        meta["args"] = list(getattr(context, "args", None) or [])
                    except Exception:
                        meta["args"] = None
                else:
                    try:
                        meta["arg_count"] = len(list(getattr(context, "args", None) or []))
                    except Exception:
                        meta["arg_count"] = 0
                    meta["args_redacted"] = True

                async def _write_command_audit() -> None:
                    try:
                        if get_engine_for_event_loop() is None:
                            return
                        # Audit is useful but must never delay command replies. During
                        # signal delivery/storage bursts it intentionally fails fast.
                        async with get_session(priority=DBPriority.ANALYTICS) as session:
                            from db.pg_features import record_bot_event

                            await record_bot_event(
                                session,
                                telegram_user_id=user_id,
                                username=username,
                                event_type="command",
                                meta=meta,
                            )
                            await session.commit()
                    except Exception as e:
                        _log_once(
                            "bot_event_audit_failed",
                            f"[bot] bot_events audit skipped/failed: {type(e).__name__}: {e}",
                        )

                audit_timeout = float(os.getenv("BOT_COMMAND_AUDIT_TIMEOUT_SECONDS", "1.0") or 1.0)
                schedule_background_task(
                    asyncio.wait_for(_write_command_audit(), timeout=max(0.1, audit_timeout)),
                    name=f"command-audit:{command_name}:{user_id}",
                )
        except Exception as e:
            _log_once(
                "bot_event_audit_outer_failed",
                f"[bot] bot_events audit skipped/failed: {type(e).__name__}: {e}",
            )
        try:
            return await asyncio.wait_for(handler(update, context), timeout=command_timeout_s)
        except asyncio.TimeoutError:
            logger.warning("[cmd:%s] timed out ref=%s after %ss", command_name, err_ref, command_timeout_s)
            try:
                if getattr(update, "message", None):
                    await update.message.reply_text(
                        f"That command is taking too long right now. Reference: {err_ref}"
                    )
            except Exception:
                pass
            return
        except Exception as _cmd_err:
            # Do not mislabel deterministic SQL/bind defects as connection
            # pressure. v1.2.6 did this for /adaptive_status because every
            # asyncpg ProgrammingError contained the word "asyncpg".
            from signalrank_telegram.error_classification import classify_command_exception

            _failure_class = classify_command_exception(_cmd_err)
            logger.exception(
                "[cmd:%s] handler failed ref=%s class=%s: %s",
                command_name,
                err_ref,
                _failure_class,
                _cmd_err,
            )
            if _failure_class == "db_pressure":
                try:
                    if getattr(update, "message", None):
                        await update.message.reply_text(
                            f"Database connection pressure detected. Please try again shortly. Ref: {err_ref}"
                        )
                except Exception:
                    pass
            elif _failure_class == "db_query":
                try:
                    if getattr(update, "message", None):
                        await update.message.reply_text(
                            f"A database query failed and has been logged for repair. Reference: {err_ref}"
                        )
                except Exception:
                    pass
            else:
                try:
                    if getattr(update, "message", None):
                        await update.message.reply_text(
                            f"The command could not complete right now. Reference: {err_ref}"
                        )
                except Exception:
                    pass

    return _inner


def _require_telegram_token() -> str:
    # Always use centralized config for secrets
    token = getattr(config, 'TELEGRAM_BOT_TOKEN', None)
    if token:
        return token
    raise RuntimeError(
        "TELEGRAM_BOT_TOKEN is not set in config. "
        "Set it as an environment variable or in your .env file."
    )

# Outcome tracking notifications with tier-based formatting
def notify_trade_outcome(user_id, strategy, result, ret):
    bot = Bot(token=_require_telegram_token())
    # result: 'tp', 'partial_tp', 'sl', 'invalid', 'summary', 'free_limited'
    
    # Get user tier for appropriate formatting
    tier_raw = resolve_user_tier(user_id)
    tier = (tier_raw or 'FREE').strip().lower()
    
    # Map tier for notifications
    if tier in ('owner', 'admin'):
        user_tier = 'vip'
    elif tier == 'vip':
        user_tier = 'vip'
    elif tier == 'premium':
        user_tier = 'premium'
    else:
        user_tier = 'free'
    
    # Use tier-based notifier for formatted messages
    try:
        # Multi-TP/Partial Exit Support
        tp_levels = strategy.get('tp_levels') or strategy.get('take_profit') or []
        if isinstance(tp_levels, str):
            import ast
            try:
                tp_levels = ast.literal_eval(tp_levels)
            except Exception:
                tp_levels = []
        if isinstance(tp_levels, (float, int)):
            tp_levels = [tp_levels]

        entry = float(strategy.get('entry', 0))
        direction = str(strategy.get('direction', '')).lower()
        # For each TP, check if it was hit and not yet notified
        trade_id = strategy.get('trade_id')
        notified_tps = set(strategy.get('notified_tps', []))

        # --- Outcome notification and feedback prompt ---
        # After sending outcome notification, prompt for feedback (premium/vip only)
        from db.session import get_session, get_engine_for_event_loop
        from db.pg_features import get_user_performance_30d
        import asyncio
        tier_for_feedback = user_tier
        if get_engine_for_event_loop() is not None and user_tier in ("premium", "vip"):
            async def _notify_and_feedback():
                async with get_session() as session:
                    perf = await get_user_performance_30d(session, int(user_id))
                    # Send tailored follow-up/advisory
                    summary = (
                        f"\n\n\U0001F4C8 30D Performance:\n"
                        f"Signals: {perf['total']} | Win Rate: {perf['win_rate']*100:.1f}% | NetR: {perf['net_r'] or 0:.2f}R\n"
                        f"Profit/Loss: {perf['profit_loss_pct']:.2f}%"
                    ) if perf['total'] else ""
                    # Send feedback prompt
                    feedback_msg = (
                        f"\n\nWe value your feedback!\nReply with /feedback {strategy.get('signal_id','')} <rating 1-5|issue> [comment]"
                    )
                    try:
                        await bot.send_message(chat_id=user_id, text=summary + feedback_msg)
                    except Exception as e:
                        logger.warning(f"[notify] Failed to send feedback message to user {user_id}: {e}")
                        pass
            try:
                run_sync(_notify_and_feedback(), timeout=240)
            except Exception as e:
                logger.warning(f"[notify] Failed to run notify and feedback: {e}")
                pass

        # Determine which TP(s) to notify
        tp_hit = strategy.get('tp_hit')  # e.g., [1,2] if TP1 and TP2 hit
        if tp_hit is None:
            # Fallback: if result == 'tp', treat as full TP3; if 'partial_tp', as TP1
            if result == 'tp':
                tp_hit = [3]
            elif result == 'partial_tp':
                tp_hit = [1]
            else:
                tp_hit = []
        if isinstance(tp_hit, int):
            tp_hit = [tp_hit]

        for tp_level in tp_hit:
            if tp_level in notified_tps:
                continue  # Already notified
            # Calculate profit percentage for this TP
            tp_price = None
            if tp_levels and len(tp_levels) >= tp_level:
                tp_price = float(tp_levels[tp_level-1])
            else:
                tp_price = float(strategy.get(f'tp{tp_level}', 0))
            if entry > 0 and tp_price > 0:
                if direction == 'long':
                    profit_pct = ((tp_price - entry) / entry) * 100
                else:
                    profit_pct = ((entry - tp_price) / entry) * 100
            else:
                profit_pct = float(strategy.get('percent', 0))
            msg = _tier_notifier.format_tp_hit_notification(strategy, user_tier, tp_level, profit_pct)
            # Send notification
            _send_message_sync(bot, chat_id=user_id, text=msg)
            # Mark as notified (update DB or in-memory as needed)
            notified_tps.add(tp_level)
            # Optionally update Trade.partial_exits in DB here

        # SL notification
        if result == 'sl':
            loss_pct = float(strategy.get('percent', 0))
            if loss_pct > 0:
                loss_pct = -loss_pct  # Make it negative
            msg = _tier_notifier.format_sl_hit_notification(strategy, user_tier, loss_pct)
            _send_message_sync(bot, chat_id=user_id, text=msg)

        # Invalidation notification
        if result == 'invalid':
            msg = _tier_notifier.format_signal_update(
                strategy,
                user_tier,
                'invalidated',
                {'reason': strategy.get('reason', 'Market conditions changed')}
            )
            _send_message_sync(bot, chat_id=user_id, text=msg)

        # Free limited notification
        if result == 'free_limited' and user_tier == 'free':
            msg = (
                "\U0001F512 FREE USER (LIMITED OUTCOME MESSAGE)\n"
                "\U0001F4CA SIGNAL UPDATE\n\n"
                "A recent trade reached its target.\n\n"
                "Upgrade to Premium to see:\n"
                "\u2022 Exact entries & exits\n"
                "\u2022 Full performance stats\n"
                "\u2022 Real-time alerts"
            )
            _send_message_sync(bot, chat_id=user_id, text=msg)
        elif result == 'free_limited':
            msg = "\U0001F4CA Trade update."
            _send_message_sync(bot, chat_id=user_id, text=msg)

        if not tp_hit and result not in ('sl', 'invalid', 'free_limited'):
            # Fallback generic notification
            msg = "[Outcome] Trade update."
            _send_message_sync(bot, chat_id=user_id, text=msg)

    except Exception as e:
        # Fallback to old format on error
        def fmt(val, d=2):
            return f"{val:.{d}f}" if isinstance(val, float) else str(val)
        if result == 'tp':
            msg = (
                "\u2705 TAKE PROFIT HIT \u2014 FULL CLOSE\n"
                f"\nAsset: {strategy.get('asset','')}\nTimeframe: {strategy.get('timeframe','')}\nDirection: {strategy.get('direction','').upper()}\n"
                f"\nEntry: {fmt(strategy.get('entry'))}\nExit: {fmt(strategy.get('exit'))}\n"
                f"\nResult: {fmt(strategy.get('r_multiple'))}R ({fmt(strategy.get('percent',0))}%)\nDuration: {strategy.get('duration','')}\nConfidence Score: {fmt(strategy.get('confidence',0))}%\n"
                "\nWell-managed trade \u2714\uFE0F"
            )
            _send_message_sync(bot, chat_id=user_id, text=msg)
        elif result == 'partial_tp':
            msg = (
                "\U0001F7E2 PARTIAL TAKE PROFIT (TP1)\n"
                f"\nAsset: {strategy.get('asset','')}\nTimeframe: {strategy.get('timeframe','')}\nDirection: {strategy.get('direction','').upper()}\n"
                f"\nEntry: {fmt(strategy.get('entry'))}\nTP1: {fmt(strategy.get('tp1'))}\n"
                f"\nPartial Result: {fmt(strategy.get('r_multiple',0))}R\nRemaining Position: Active"
            )
        elif result == 'sl':
            msg = (
                "\u274C STOP LOSS HIT\n"
                f"\nAsset: {strategy.get('asset','')}\nTimeframe: {strategy.get('timeframe','')}\nDirection: {strategy.get('direction','').upper()}\n"
                f"\nEntry: {fmt(strategy.get('entry'))}\nStop Loss: {fmt(strategy.get('stop'))}\n"
                f"\nResult: {fmt(strategy.get('r_multiple',-1))}R ({fmt(strategy.get('percent',0))}%)\nDuration: {strategy.get('duration','')}\n"
                "\nRisk was predefined and controlled."
            )
        elif result == 'invalid':
            msg = (
                "\u26A0\uFE0F SIGNAL INVALIDATED (ADMIN / MARKET EVENT)\n"
                f"\nAsset: {strategy.get('asset','')}\nTimeframe: {strategy.get('timeframe','')}\n"
                f"\nReason: {strategy.get('reason','Unknown')}\nStatus: Closed at market\n\nResult: Flat (0R)"
            )
        elif result == 'free_limited':
            msg = (
                "\U0001F512 FREE USER (LIMITED OUTCOME MESSAGE)\n\U0001F4CA SIGNAL UPDATE\n\nA recent trade reached its target.\n\nUpgrade to Premium to see:\n\u2022 Exact entries & exits\n\u2022 Full performance stats\n\u2022 Real-time alerts"
            )
        else:
            msg = "[Outcome] Trade update."
    
    _send_message_sync(bot, chat_id=user_id, text=msg)

def notify_all_users_trade_outcome(strategy, result, ret, user_ids=None):
    bot = Bot(token=_require_telegram_token())
    if user_ids is None:
        user_ids = get_all_user_ids_compat()
    # Use the same message format as notify_trade_outcome, but for all users
    for uid in user_ids:
        notify_trade_outcome(uid, strategy, result, ret)
        try:
            import asyncio
            run_sync(asyncio.sleep(max(0.0, float(os.getenv("OUTCOME_NOTIFICATION_INTER_SEND_DELAY_SECONDS", "0.05") or 0.05))))
        except Exception:
            pass

def send_performance_summary(user_id):
    bot = Bot(token=_require_telegram_token())
    # Example daily summary message
    stats = performance_tracker.get_stats()
    total = sum(s['trades'] for s in stats.values())
    wins = sum(int(s['win_rate']*s['trades']) for s in stats.values())
    losses = total - wins
    win_rate = (wins/total*100) if total else 0
    net_r = sum(s['avg_return']*s['trades'] for s in stats.values())
    msg = (
        "\U0001F4CA DAILY PERFORMANCE SUMMARY (AUTO)\n\n"
        f"Total Signals: {total}\nWins: {wins}\nLosses: {losses}\nWin Rate: {win_rate:.1f}%\nNet Result: {net_r:.2f}R\n\nConsistency over frequency."
    )
    _send_message_sync(bot, chat_id=user_id, text=msg)

def _format_free_preview(signal):
    # Limited info to drive upgrades (no exact levels)
    return (
        "\U0001F512 FREE USER (LIMITED SIGNAL)\n\n"
        f"Reference: {signal.get('signal_id') or signal.get('id')}\n"
        f"Asset: {signal.get('asset')}\n"
        f"Timeframe: {signal.get('timeframe')}\n"
        f"Direction: {signal.get('direction')}\n\n"
        "Upgrade to Premium to see:\n"
        "\u2022 Exact entry, stop, target\n"
        "\u2022 Real-time alerts\n"
        "\u2022 Full performance tracking"
    )

def _format_free_delayed_digest(items: list) -> str:
    """Format a list of free-tier delayed signal queue items into a Telegram message.

    Each item is a dict with keys: id, signal_id, asset, timeframe, direction, score.
    """
    if not items:
        return "\U0001F4CA No signals available right now."

    lines = [
        f"\U0001F4CA *SignalRankAI \u2014 Daily Signal Digest*",
        f"_{len(items)} signal(s) selected for you today_\n",
    ]
    for i, item in enumerate(items, 1):
        asset     = str(item.get("asset") or "")
        tf        = str(item.get("timeframe") or "")
        direction = str(item.get("direction") or "").upper()
        score     = int(item.get("score") or 0)
        sig_ref   = str(item.get("signal_id") or "")[:8]
        arrow     = "\U0001F4C8" if direction == "LONG" else "\U0001F4C9"
        lines.append(
            f"{i}. {arrow} *{asset}* \u00B7 `{tf}`\n"
            f"   Direction: {direction}\n"
            f"   Ref: `{sig_ref}` \u00B7 Score: {score}/100"
        )

    lines.append(
        "\n\U0001F512 _Upgrade to Premium for exact entry, stop-loss & take-profit levels._\n"
        "Use /upgrade to subscribe."
    )
    return "\n\n".join(lines)


def _is_free_fomo_dispatch_only_enabled() -> bool:
    """When enabled, FREE delivery is unlocked by VIP TP1 events (no random delay queue)."""
    try:
        # Default OFF: free users should receive realtime limited-detail signals.
        raw = str(os.getenv("FREE_FOMO_DISPATCH_ONLY", "0") or "0").strip().lower()
        return raw in {"1", "true", "yes", "on"}
    except Exception:
        return False


# ============================================================================
# APSCHEDULER JOBS REGISTRATION
# ============================================================================
# Register scheduled jobs with the BackgroundScheduler during bot initialization.
# These jobs are added in run_bot() after the application is built.

def _schedule_bot_jobs(scheduler: BackgroundScheduler) -> None:
    """Register all scheduled jobs with the BackgroundScheduler.
    
    This function is called during run_bot() initialization to set up
    recurring jobs for signal distribution and system maintenance.
    
    Note: Functions are referenced directly since they're defined in this same module.
    """
    if scheduler is None:
        return

    try:
        existing_ids = {str(job.id) for job in (scheduler.get_jobs() or [])}
    except Exception:
        existing_ids = set()

    # run_bot() already registers canonical jobs with these IDs. Avoid adding
    # legacy duplicate jobs with alternate IDs/intervals.
    canonical_ids = {
        "resend_unsent_signals_job",
        "distribute_random_signals_to_free_users_job",
        "downgrade_expired_subscriptions_job",
        "auto_delete_old_signals_job",
    }
    if canonical_ids.intersection(existing_ids):
        logger.info(
            "[sched] skipping legacy _schedule_bot_jobs registration; canonical jobs already configured"
        )
        return

    # CRITICAL: FREE signal distribution job - runs every 30 minutes
    # This distributes random signals from the global pool to FREE tier users
    try:
        scheduler.add_job(
            distribute_random_signals_to_free_users_job,
            "interval",
            minutes=30,
            id="free_signal_distribution",
            replace_existing=True,
            max_instances=1,
        )
        logger.info("[sched] Registered: free_signal_distribution (every 30min)")
    except Exception as e:
        logger.warning(f"[sched] Could not add free_signal_distribution job: {e}")
    
    # Resend unsent signals job - runs every 15 minutes
    try:
        scheduler.add_job(
            resend_unsent_signals_job,
            "interval",
            minutes=15,
            id="resend_unsent_signals",
            replace_existing=True,
            max_instances=1,
        )
        logger.info("[sched] Registered: resend_unsent_signals (every 15min)")
    except Exception as e:
        logger.warning(f"[sched] Could not add resend_unsent_signals job: {e}")
    
    # Daily subscription downgrade check - runs at midnight UTC
    try:
        scheduler.add_job(
            downgrade_expired_subscriptions_job,
            "cron",
            hour=0,
            minute=0,
            id="downgrade_expired_subscriptions",
            replace_existing=True,
            max_instances=1,
        )
        logger.info("[sched] Registered: downgrade_expired_subscriptions (daily at midnight UTC)")
    except Exception as e:
        logger.warning(f"[sched] Could not add downgrade_expired_subscriptions job: {e}")
    
    # Weekly old signals cleanup - runs every Sunday at 3am UTC
    try:
        scheduler.add_job(
            auto_delete_old_signals_job,
            "cron",
            day_of_week="sun",
            hour=3,
            minute=0,
            id="auto_delete_old_signals",
            replace_existing=True,
            max_instances=1,
        )
        logger.info("[sched] Registered: auto_delete_old_signals (weekly Sunday 3am UTC)")
    except Exception as e:
        logger.warning(f"[sched] Could not add auto_delete_old_signals job: {e}")
    
    logger.info("[sched] All scheduled jobs registered successfully")


def _format_free_fomo_unlock_message(signal: dict) -> str:
    asset = str(signal.get("asset") or signal.get("symbol") or "MARKET").upper()
    timeframe = str(signal.get("timeframe") or "").lower() or "signal"
    direction = str(signal.get("direction") or "").upper() or "TRADE"
    return (
        "\U0001F525 <b>VIP just hit TP1</b>\n\n"
        f"\U0001F4E3 Momentum alert on <b>{asset}</b> ({timeframe}, {direction}).\n"
        "\U0001F381 We unlocked this setup for FREE users right now.\n\n"
        "Tap below to monitor it live."
    )


def _count_signals_sent_today_sync(telegram_user_id: int) -> int:
    """Count today's delivered signals for a user from Postgres."""
    try:
        from db.session import get_session
        from db.pg_features import count_signals_sent_today

        async def _count() -> int:
            async with get_session() as session:
                v = await count_signals_sent_today(session, int(telegram_user_id))
                await session.commit()
                return int(v or 0)

        return int(run_sync(_count(), timeout=15) or 0)
    except Exception:
        return 0


def _dispatch_free_fomo_unlock_for_signal(signal: dict) -> int:
    """Instant FREE dispatch trigger fired by VIP TP1 events."""
    if not _is_free_fomo_dispatch_only_enabled():
        return 0

    signal_id = str(signal.get("signal_id") or "").strip()
    if not signal_id:
        return 0

    try:
        if state.get_killswitch_sync().enabled:
            return 0
    except Exception:
        pass

    try:
        from db.pg_compat import get_all_user_ids_compat
        from signalrank_telegram.access import resolve_user_tier
        from core.tier_constants import TIER_DAILY_LIMITS

        all_users = list(get_all_user_ids_compat() or [])
        free_users: list[int] = []

        for uid in all_users:
            try:
                uid_i = int(uid)
                if str(resolve_user_tier(uid_i) or "free").lower() != "free":
                    continue
                daily_limit = int(TIER_DAILY_LIMITS.get("free", 3) or 3)
                already_sent = int(_count_signals_sent_today_sync(uid_i) or 0)
                if already_sent >= daily_limit:
                    continue
                free_users.append(uid_i)
            except Exception:
                continue

        if not free_users:
            return 0

        from db.session import get_session

        async def _reserve_recipients() -> list[int]:
            from db.pg_features import record_signal_delivery
            reserved: list[int] = []
            async with get_session() as session:
                for uid in free_users:
                    ok = await record_signal_delivery(
                        session,
                        telegram_user_id=int(uid),
                        signal_id=str(signal_id),
                        tier_at_send="free_fomo",
                    )
                    if ok:
                        reserved.append(int(uid))
                await session.commit()
            return reserved

        recipients = run_sync(_reserve_recipients(), timeout=30)
        if not recipients:
            return 0

        bot = Bot(token=_require_telegram_token())
        unlock_msg = _format_free_fomo_unlock_message(signal)
        async def _dispatch_recipients() -> int:
            confirmed_count = 0
            for uid in recipients:
                try:
                    await _send_message_with_retry(
                        bot,
                        chat_id=int(uid),
                        text=unlock_msg,
                        parse_mode="HTML",
                    )
                    delivery_proof = await _deliver_or_update_signal_async(
                        bot,
                        telegram_user_id=int(uid),
                        signal=dict(signal or {}),
                        display_tier="free",
                    )
                    if await _mark_delivery_with_telegram_proof(
                        telegram_user_id=int(uid),
                        signal_id=str(signal_id),
                        proof=delivery_proof,
                        delivery_state="sent" if delivery_proof else "skipped",
                    ):
                        confirmed_count += 1
                except Exception as exc:
                    await _mark_delivery_with_telegram_proof(
                        telegram_user_id=int(uid),
                        signal_id=str(signal_id),
                        proof=None,
                        error=str(exc),
                        delivery_state="failed",
                    )
                    logger.debug("[fomo_free] send failed user=%s err=%s", uid, exc)
            return confirmed_count

        sent = int(run_sync(_dispatch_recipients(), timeout=600) or 0)
        if sent:
            logger.info(f"[fomo_free] dispatched signal={signal_id[:8]} to free_users={sent}")
        return int(sent)
    except Exception as exc:
        logger.debug(f"[fomo_free] dispatch failed signal={signal_id[:8]} err={exc}")
        return 0


async def dispatch_signals_async(strategy_signals, user_id, regime=None):
    """Dispatch signals to user based on their tier.
    
    Tier-based Limits & Score Filtering:
    - OWNER: VIP-equivalent stream (30/day, same selection as VIP)
    - ADMIN: VIP-equivalent stream (30/day, same selection as VIP)
    - VIP: 30 signals/day (score >= 72 only, real-time)
    - PREMIUM: 10 signals/day (score 55-80, real-time)
    - FREE: 3 random signals/day (no default delay, bot picks any from global pool)
    - EXTRA: 1 signal per purchase (highest scoring available, real-time)
    
    FREE tier: Bot queues ALL generated signals to global pool, then randomly 
    distributes to FREE users (different users get different signals).
    
    EXTRA signals: When FREE users buy extra signals, they get the highest scoring
    ongoing signal that hasn't been sent to them yet.
    
    Outcomes are sent for all delivered signals across supported asset classes,
    regardless of tier.
    """

    tier_raw = resolve_user_tier(user_id)
    tier = (tier_raw or 'FREE').strip().lower()
    routing_tier = _normalized_delivery_tier(tier)
    try:
        from signalrank_telegram.tier_delivery import (
            TierDeliveryManager,
            operator_recovery_observation,
            recovery_delivery_allowed,
        )
        delivery_mgr = TierDeliveryManager()
    except Exception:
        delivery_mgr = None
        recovery_delivery_allowed = None
        operator_recovery_observation = None

    # Free users with paid extra-signal quota receive highest scoring signal
    extra_left = 0
    if tier == 'free':
        try:
            extra_left = int(state.get_extra_signals_left_sync(int(user_id)) or 0)
        except Exception:
            extra_left = 0

    # Global kill-switch (do not dispatch/queue)
    try:
        if state.get_killswitch_sync().enabled:
            return 0
    except Exception as e:
        logger.debug(f"[dispatch] Failed to check killswitch: {e}")
        pass

    # Support passing ranked buckets (vip/premium/free)
    signals_list = []
    if isinstance(strategy_signals, dict):
        vip_list = list(strategy_signals.get('vip', []) or [])
        prem_list = list(strategy_signals.get('premium', []) or [])
        # Keep upstream ranking intent, then apply canonical tier gates below.
        signals_list = (vip_list + prem_list)
    else:
        signals_list = list(strategy_signals or [])
    user_trade_profile = "all"
    try:
        from services.segment_evidence import attach_records

        await attach_records(signals_list)
    except Exception as exc:
        logger.debug("[dispatch] setup record unavailable: %s", type(exc).__name__)

    # Canonical tier quality gate: enforce per-tier score thresholds centrally,
    # independent of caller/source (engine, resend, callbacks, etc.).
    if delivery_mgr is not None:
        gated_signals: list[dict] = []
        for _sig in (signals_list or []):
            try:
                if recovery_delivery_allowed is not None and not recovery_delivery_allowed(
                    _sig,
                    routing_tier,
                    telegram_user_id=int(user_id),
                ):
                    logger.info(
                        "[dispatch] recovery audience skip user=%s tier=%s signal=%s",
                        user_id,
                        routing_tier,
                        _sig.get("signal_id") or _sig.get("id") or "pending",
                    )
                    continue
                if not delivery_mgr.asset_class_allowed(routing_tier, _sig):
                    logger.info(
                        "[dispatch] plan excludes asset class user=%s tier=%s asset=%s",
                        user_id, routing_tier, _sig.get("asset") or _sig.get("symbol"),
                    )
                    continue
                _score = _delivery_score(_sig)
                if delivery_mgr.should_send_signal(routing_tier, _score, user_id=None):
                    gated_signals.append(_sig)
            except Exception:
                continue
        signals_list = gated_signals

    # --- USER PREFERENCES FILTERING ---
    try:
        from .user_prefs import user_prefs_store
        prefs = user_prefs_store.get_prefs(user_id)
        assets = set([a.upper() for a in prefs.get('assets', set())]) if prefs.get('assets') else None
        timeframes = set([tf.lower() for tf in prefs.get('timeframes', set())]) if prefs.get('timeframes') else None
        strategies = set([s.lower() for s in prefs.get('strategies', set())]) if prefs.get('strategies') else None
        if assets or timeframes or strategies:
            filtered = []
            for sig in signals_list:
                if (
                    operator_recovery_observation is not None
                    and operator_recovery_observation(
                        sig,
                        routing_tier,
                        telegram_user_id=int(user_id),
                    )
                ):
                    filtered.append(sig)
                    continue
                asset_ok = True
                tf_ok = True
                strat_ok = True
                if assets:
                    asset = str(sig.get('asset') or sig.get('symbol') or '').upper()
                    asset_ok = asset in assets
                if timeframes:
                    tf = str(sig.get('timeframe') or '').lower()
                    tf_ok = tf in timeframes
                if strategies:
                    strat = str(sig.get('strategy_name') or sig.get('strategy') or '').lower()
                    strat_ok = strat in strategies
                if asset_ok and tf_ok and strat_ok:
                    filtered.append(sig)
            signals_list = filtered
    except Exception as e:
        _log_once('user_prefs_filter_error', f'[dispatch] User prefs filter error: {e}')

    # --- PERSONALIZED TRADING INTELLIGENCE FILTERING ---
    # Engine-originated batches have already been filtered against this exact
    # user's DB-backed profile. Re-reading the same profile during fanout added
    # several seconds per user and allowed otherwise-fresh signals to expire.
    # Resend/manual paths do not carry the proof flag and still load from DB.
    _profile_preverified = bool(
        signals_list
        and all(bool(_sig.get("delivery_profile_verified")) for _sig in signals_list)
    )
    try:
        from services.user_intelligence import get_user_trading_preferences, signal_matches_preferences
        from services.opportunity_engine import rank_opportunities
        if _profile_preverified:
            _prefs = None
            user_trade_profile = str(signals_list[0].get("delivery_user_profile") or "all")
            _risk_profile = str(signals_list[0].get("delivery_risk_profile") or "balanced")
            _execution_mode = str(signals_list[0].get("delivery_execution_mode") or "manual")
            logger.info(
                "[profile_apply] user=%s tier=%s trade_profile=%s risk=%s asset_classes=%s preferred=%s blocked=%s sessions=%s notification=%s execution=%s candidates_before=%s source=engine_verified",
                user_id, routing_tier, user_trade_profile, _risk_profile,
                ",".join(signals_list[0].get("delivery_asset_classes") or ()),
                ",".join(signals_list[0].get("delivery_preferred_assets") or ()),
                ",".join(signals_list[0].get("delivery_blocked_assets") or ()),
                ",".join(signals_list[0].get("delivery_sessions") or ()),
                str(signals_list[0].get("delivery_notification_style") or "normal"),
                _execution_mode, len(signals_list),
            )
            before_profile_count = len(signals_list)
            # The engine applied signal_matches_preferences before attaching the
            # proof marker. Do not repeat rank/filter DB work here.
            dropped_profile_count = 0
            logger.info(
                "[profile_apply_result] user=%s profile=%s candidates_after=%s dropped=%s source=engine_verified",
                user_id, user_trade_profile, len(signals_list), dropped_profile_count,
            )
        else:
            from db.session import get_session as _profile_get_session

            async def _load_delivery_prefs():
                async with _profile_get_session(priority="background", label="delivery_profile_lookup") as _profile_session:
                    return await get_user_trading_preferences(_profile_session, int(user_id))

            _prefs = await asyncio.wait_for(
                _load_delivery_prefs(),
                timeout=max(1.0, _env_float_local("DELIVERY_PREFS_TIMEOUT_SECONDS", 3.0)),
            )
            user_trade_profile = str(getattr(_prefs, "trade_profile", "all") or "all")
            logger.info(
                "[profile_apply] user=%s tier=%s trade_profile=%s risk=%s asset_classes=%s preferred=%s blocked=%s sessions=%s notification=%s execution=%s candidates_before=%s",
                user_id, routing_tier, user_trade_profile, getattr(_prefs, "risk_profile", "unknown"),
                ",".join(getattr(_prefs, "asset_classes", ()) or ()),
                ",".join(getattr(_prefs, "preferred_assets", ()) or ()),
                ",".join(getattr(_prefs, "blocked_assets", ()) or ()),
                ",".join(getattr(_prefs, "sessions", ()) or ()),
                getattr(_prefs, "notification_style", "unknown"), getattr(_prefs, "execution_mode", "unknown"),
                len(signals_list),
            )
            before_profile_count = len(signals_list)
            _filtered_signals = []
            for sig in signals_list:
                if (
                    operator_recovery_observation is not None
                    and operator_recovery_observation(
                        sig,
                        routing_tier,
                        telegram_user_id=int(user_id),
                    )
                ):
                    _filtered_signals.append(sig)
                    continue
                ok, reason = signal_matches_preferences(sig, _prefs)
                if ok:
                    _filtered_signals.append(sig)
                else:
                    logger.debug("[dispatch] user=%s personalized_filter_drop reason=%s asset=%s", user_id, reason, sig.get("asset"))
            signals_list = rank_opportunities(_filtered_signals, _prefs)
            for _sig in signals_list:
                try:
                    _sig["delivery_user_profile"] = user_trade_profile
                    _sig["delivery_risk_profile"] = str(getattr(_prefs, "risk_profile", "balanced") or "balanced")
                    _sig["delivery_execution_mode"] = str(getattr(_prefs, "execution_mode", "manual") or "manual")
                except Exception:
                    pass
            dropped_profile_count = max(0, before_profile_count - len(signals_list))
            logger.info(
                "[profile_apply_result] user=%s profile=%s candidates_after=%s dropped=%s",
                user_id, user_trade_profile, len(signals_list), dropped_profile_count,
            )
            if dropped_profile_count:
                logger.info(
                    "[dispatch] user=%s profile=%s risk=%s dropped=%s nonmatching_signals",
                    user_id,
                    _prefs.trade_profile,
                    _prefs.risk_profile,
                    dropped_profile_count,
                )
    except Exception as e:
        _log_once('trade_profile_filter_error', f'[dispatch] Trading preference filter error: {e}')

    if not signals_list:
        logger.info(
            "[dispatch] no deliverable signals after profile/preferences user=%s profile=%s tier=%s",
            user_id,
            user_trade_profile,
            routing_tier,
        )
        return 0

    # --- FRESHNESS FILTERING ---
    # Final freshness gate before reservation/delivery. This enforces hard age
    # limits by timeframe/profile, opportunity decay, price drift, and TP/SL
    # already-hit checks.
    try:
        from engine.delivery_freshness import validate_delivery_freshness

        fresh_signals = []
        for sig in signals_list:
            try:
                _cached_price = sig.get("current_price")
                _cached_price = float(_cached_price) if _cached_price is not None else None
            except Exception:
                _cached_price = None

            freshness = await validate_delivery_freshness(
                sig,
                user_profile=user_trade_profile,
                cached_live_price=_cached_price,
            )
            if not freshness.ok:
                sig_id = sig.get('signal_id') or sig.get('id', 'unknown')
                asset = sig.get('asset', 'unknown')
                if _staging_freshness_advisory_allowed(int(user_id)):
                    _mark_staging_freshness_advisory(sig, freshness.reason, freshness)
                    fresh_signals.append(sig)
                    logger.warning(
                        "[dispatch] staging freshness advisory retained signal=%s user=%s asset=%s tf=%s reason=%s live_execution_blocked=1",
                        sig_id, user_id, asset, sig.get("timeframe"), freshness.reason,
                    )
                else:
                    logger.info(
                        "[dispatch] filtered stale signal=%s user=%s asset=%s tf=%s reason=%s age=%.1fm max=%.1fm remaining=%.1f%%",
                        sig_id,
                        user_id,
                        asset,
                        sig.get("timeframe"),
                        freshness.reason,
                        float(freshness.age_minutes or 0.0),
                        float(freshness.max_age_minutes or 0.0),
                        float(freshness.opportunity_remaining_pct or 0.0),
                    )
            else:
                if freshness.live_price is not None:
                    sig["current_price"] = float(freshness.live_price)
                sig["opportunity_remaining_pct"] = freshness.opportunity_remaining_pct
                fresh_signals.append(sig)
        
        signals_list = fresh_signals
        
        if not signals_list:
            logger.info(f"[dispatch] All signals filtered as stale for user {user_id}")
            return 0
    except Exception as e:
        logger.warning(f"[dispatch] Freshness filtering failed for user {user_id}: {e}")
        # Continue with unfiltered signals on error

    try:
        original_count = len(signals_list)
        signals_list = _collapse_signal_variants(signals_list)
        dropped_count = max(0, original_count - len(signals_list))
        if dropped_count:
            logger.info(f"[dispatch] user={user_id} dropped {dropped_count} lower-ROI duplicate signal variants")
    except Exception as e:
        logger.debug(f"[dispatch] signal collapse failed for user {user_id}: {e}")

    # Entry validation: check that current price is within entry zone (\u00B13%)
    # Add entry_status flag to track if entry has been hit or is pending
    def _check_entry_status(signal: dict) -> tuple[bool, str]:
        """
        Check if entry is valid and return (allow: bool, status: str).
        Status: "AT_ENTRY" (within \u00B13%), "PENDING_ENTRY" (outside \u00B13%), "UNKNOWN"

        Uses signal["current_price"] when already enriched by a prior
        enrich_signal_with_live_price() / stale-validator step to avoid a
        blocking HTTP call from within the dispatch path.
        """
        try:
            asset = str(signal.get("asset") or "").upper()
            entry = float(signal.get("entry") or 0.0)
            if not asset or entry <= 0:
                return True, "UNKNOWN"

            # Prefer the cached price already attached to the signal dict.
            # This is set by:
            #   - engine/core.py deliver_all() after batch price fetch (P7)
            #   - engine/price_validator.enrich_signal_with_live_price()
            cached = signal.get("current_price") or signal.get("live_price")
            if cached:
                try:
                    price = float(cached)
                    if price > 0:
                        price_distance_pct = abs(price - entry) / entry * 100.0
                        return True, "AT_ENTRY" if price_distance_pct <= 3.0 else "PENDING_ENTRY"
                except Exception:
                    pass

            # Do not perform blocking network calls in this synchronous dispatch path.
            # If no cached price is available, keep status as UNKNOWN.
            try:
                is_crypto = asset.endswith(("USDT", "USDC", "BTC", "ETH", "BNB"))
                if not is_crypto:
                    return True, "UNKNOWN"
                return True, "UNKNOWN"
            except Exception:
                return True, "UNKNOWN"
        except Exception:
            return True, "UNKNOWN"

    # Add entry_status flag to all signals
    try:
        for signal in signals_list:
            allow, status = _check_entry_status(signal)
            signal["entry_status"] = status
            signal["current_price_pct"] = None  # Will be populated on display
    except Exception as e:
        _log_once(
            "entry_status_error",
            f"[dispatch] Entry status error: {e}",
        )

    if not signals_list:
        return 0

    # Dispatch diagnostics (debug-level only)
    try:
        logger.debug(f"[dispatch] User {user_id} tier={tier} signals_list={len(signals_list)}")
        for sig in signals_list:
            logger.debug(f"[dispatch] Preparing to send signal: {sig.get('asset')} {sig.get('timeframe')} score={sig.get('score')} id={sig.get('signal_id', 'n/a')}")
    except Exception as e:
        logger.debug(f"[dispatch] Error in debug logging: {e}")

    # Postgres-backed delivery dedup + history (preferred)
    try:
        from db.session import get_engine_for_event_loop, get_session
        engine = get_engine_for_event_loop()

        if engine is not None:
            effective_tier = routing_tier
            display_tier = _display_tier_for_delivery(tier)
            
            if tier == 'free' and extra_left > 0:
                effective_tier = 'premium'
                display_tier = 'premium'


            if effective_tier in ('premium', 'vip', 'professional', 'institutional', 'admin', 'owner'):
                bot = Bot(token=_require_telegram_token())
                limit = TIER_LIMITS.get(routing_tier, 0)
                if tier == 'free' and extra_left > 0:
                    limit = min(int(max(1, extra_left)), len(signals_list))

                async def _reserve() -> list[dict]:
                    from db.pg_features import get_or_create_signal, record_signal_delivery
                    from db.pg_features import count_signals_sent_today
                    from core.tier_constants import TIER_DAILY_LIMITS

                    to_send: list[dict] = []
                    async with get_session(
                        priority="interactive",
                        label="delivery_reserve",
                        timeout_seconds=max(3.0, _env_float_local("DELIVERY_RESERVE_TIMEOUT_SECONDS", 15.0)),
                    ) as session:
                        daily_limit = TIER_DAILY_LIMITS.get(
                            str(effective_tier),
                            TIER_DAILY_LIMITS.get("free", 3),
                        )
                        already_sent_today = int(
                            await count_signals_sent_today(session, int(user_id))
                        )
                        for signal in signals_list[: max(0, int(limit))]:
                            if daily_limit != float('inf') and (already_sent_today + len(to_send)) >= int(daily_limit):
                                break
                            try:
                                _score = _delivery_score(signal)
                                if delivery_mgr is not None and not delivery_mgr.should_send_signal(
                                    str(effective_tier),
                                    _score,
                                    user_id=None,
                                ):
                                    continue
                            except Exception:
                                continue
                            if await _is_asset_delivery_locked(
                                int(user_id),
                                str(signal.get('asset') or signal.get('symbol') or ''),
                                current_signal_id=str(signal.get('signal_id') or signal.get('id') or ''),
                                session=session,
                            ):
                                logger.debug(
                                    f"[dispatch] asset lock skip user={user_id} "
                                    f"asset={signal.get('asset') or signal.get('symbol')}"
                                )
                                continue
                            try:
                                s = await get_or_create_signal(session, signal)
                            except Exception as _dedup_exc:
                                try:
                                    from db.pg_features import SignalDedupBlocked as _SDB
                                    if isinstance(_dedup_exc, _SDB):
                                        logger.info(
                                            "[delivery_reserve] dedup blocked reason=%s asset=%s -- skip delivery",
                                            getattr(_dedup_exc, "reason", str(_dedup_exc)),
                                            signal.get("asset"),
                                        )
                                        continue
                                except Exception:
                                    pass
                                raise
                            logger.debug(f"[db] Attempting to record delivery: user={user_id} signal_id={s.signal_id} tier={effective_tier}")
                            ok = await record_signal_delivery(
                                session,
                                telegram_user_id=int(user_id),
                                signal_id=str(s.signal_id),
                                tier_at_send=str(effective_tier),
                            )
                            logger.debug(f"[db] record_signal_delivery result: {ok}")
                            if not ok:
                                continue
                            payload = dict(signal)
                            payload["signal_id"] = str(s.signal_id)
                            payload.setdefault("asset", s.asset)
                            payload.setdefault("timeframe", s.timeframe)
                            payload.setdefault("direction", s.direction)
                            payload.setdefault("entry", s.entry)
                            payload.setdefault("stop_loss", s.stop_loss)
                            payload.setdefault("take_profit", s.take_profit)
                            payload.setdefault("rr_ratio", s.rr_estimate)
                            payload.setdefault("score", s.score)
                            payload.setdefault("regime", s.regime)
                            payload["delivery_user_profile"] = user_trade_profile
                            payload["delivery_tier"] = str(effective_tier)
                            logger.info(
                                "[delivery_reserve_ok] user=%s signal=%s asset=%s tf=%s tier=%s profile=%s",
                                user_id, s.signal_id, s.asset, s.timeframe, effective_tier, user_trade_profile,
                            )
                            to_send.append(payload)
                        await session.commit()
                    return to_send

                try:
                    reserved = await asyncio.wait_for(
                        _reserve(),
                        timeout=max(2.0, _env_float_local("DELIVERY_RESERVE_TIMEOUT_SECONDS", 15.0)),
                    )
                    reserve_failed = False
                except Exception as e:
                    reserved = []
                    reserve_failed = True
                    logger.debug(f"[db] dispatch reserve failed (falling back to direct send): {type(e).__name__}: {e}")

                if not reserved and not reserve_failed:
                    logger.warning(
                        "[dispatch] reservation returned no signals for user=%s tier=%s; falling back to direct send",
                        user_id,
                        routing_tier,
                    )
                    reserve_failed = True

                logger.debug(f"[dispatch] user={user_id} tier={tier} effective_tier={effective_tier} signals={len(signals_list)} limit={int(limit)} reserved={len(reserved)} reserve_failed={int(reserve_failed)}")

                if reserve_failed:
                    async def _reserve_one(_signal: dict) -> dict | None:
                        from db.pg_features import get_or_create_signal, record_signal_delivery

                        async with get_session(
                            priority="interactive",
                            label="delivery_reserve_one",
                            timeout_seconds=max(3.0, _env_float_local("DELIVERY_RESERVE_ONE_TIMEOUT_SECONDS", 15.0)),
                        ) as session:
                            try:
                                s = await get_or_create_signal(session, _signal)
                            except Exception as _dedup_exc:
                                try:
                                    from db.pg_features import SignalDedupBlocked as _SDB
                                    if isinstance(_dedup_exc, _SDB):
                                        logger.info(
                                            "[delivery_reserve_one] dedup blocked reason=%s asset=%s -- skip",
                                            getattr(_dedup_exc, "reason", str(_dedup_exc)),
                                            _signal.get("asset"),
                                        )
                                        await session.rollback()
                                        return None
                                except Exception:
                                    pass
                                raise
                            ok = await record_signal_delivery(
                                session,
                                telegram_user_id=int(user_id),
                                signal_id=str(s.signal_id),
                                tier_at_send=str(effective_tier),
                            )
                            if not ok:
                                await session.rollback()
                                return None

                            payload = dict(_signal)
                            payload["signal_id"] = str(s.signal_id)
                            payload.setdefault("asset", s.asset)
                            payload.setdefault("timeframe", s.timeframe)
                            payload.setdefault("direction", s.direction)
                            payload.setdefault("entry", s.entry)
                            payload.setdefault("stop_loss", s.stop_loss)
                            payload.setdefault("take_profit", s.take_profit)
                            payload.setdefault("rr_ratio", s.rr_estimate)
                            payload.setdefault("score", s.score)
                            payload.setdefault("regime", s.regime)
                            await session.commit()
                            return payload

                    sent = 0
                    for signal in signals_list:
                        if sent >= int(limit):
                            break
                        reserved_signal = None
                        try:
                            reserved_signal = await asyncio.wait_for(
                                _reserve_one(signal),
                                timeout=max(2.0, _env_float_local("DELIVERY_RESERVE_ONE_TIMEOUT_SECONDS", 15.0)),
                            )
                            if not reserved_signal:
                                logger.debug(
                                    "[dispatch] Fallback dedupe skip: user=%s signal=%s",
                                    user_id,
                                    signal.get('signal_id', 'n/a'),
                                )
                                continue

                            logger.debug(f"[dispatch] Fallback direct send: user={user_id} signal={signal.get('asset')} id={signal.get('signal_id', 'n/a')}")
                            delivery_proof = await _deliver_or_update_signal_async(
                                bot,
                                telegram_user_id=int(user_id),
                                signal=reserved_signal,
                                display_tier=display_tier,
                            )
                            if await _mark_delivery_with_telegram_proof(
                                telegram_user_id=int(user_id),
                                signal_id=str(reserved_signal.get("signal_id") or ""),
                                proof=delivery_proof,
                                delivery_state="sent" if delivery_proof else "skipped",
                            ):
                                sent += 1
                                logger.info(
                                    "[dispatch_sent_ok] user=%s signal=%s asset=%s tf=%s tier=%s profile=%s sent_count=%s",
                                    user_id, reserved_signal.get("signal_id"), reserved_signal.get("asset"),
                                    reserved_signal.get("timeframe"), effective_tier, user_trade_profile, sent,
                                )
                                try:
                                    _auto_execute_signal_if_enabled(
                                        telegram_user_id=int(user_id),
                                        signal=dict(reserved_signal or {}),
                                        routing_tier=str(effective_tier),
                                    )
                                except Exception:
                                    pass
                                _increment_successful_delivery_stat()
                            else:
                                try:
                                    from db.pg_features import mark_signal_delivery_result
                                    async with get_session(priority="interactive", label="delivery_failure_write") as session:
                                        await mark_signal_delivery_result(
                                            session,
                                            telegram_user_id=int(user_id),
                                            signal_id=str(reserved_signal.get("signal_id") or ""),
                                            sent_ok=False,
                                            error="deliver_or_update_returned_false",
                                        )
                                        await session.commit()
                                except Exception:
                                    pass
                            if tier == 'free' and extra_left > 0:
                                try:
                                    state.consume_extra_signals_sync(int(user_id), 1)
                                except Exception as e:
                                    logger.debug(f"[dispatch] Failed to consume extra signal for user {user_id}: {e}")
                                    pass
                        except Exception as e:
                            try:
                                if reserved_signal:
                                    from db.pg_features import mark_signal_delivery_result
                                    async with get_session(priority="interactive", label="delivery_failure_write") as session:
                                        await mark_signal_delivery_result(
                                            session,
                                            telegram_user_id=int(user_id),
                                            signal_id=str(reserved_signal.get("signal_id") or ""),
                                            sent_ok=False,
                                            error=str(e),
                                        )
                                        await session.commit()
                            except Exception:
                                pass
                            logger.debug(f"[dispatch] Exception in fallback send: {e}")
                            continue
                    return int(sent)

                sent = 0
                for signal in reserved:
                    try:
                        logger.debug(f"[dispatch] Sending reserved signal: user={user_id} signal={signal.get('asset')} id={signal.get('signal_id', 'n/a')}")
                        delivery_proof = await _deliver_or_update_signal_async(
                            bot,
                            telegram_user_id=int(user_id),
                            signal=signal,
                            display_tier=display_tier,
                        )
                        if await _mark_delivery_with_telegram_proof(
                            telegram_user_id=int(user_id),
                            signal_id=str(signal.get("signal_id") or ""),
                            proof=delivery_proof,
                            delivery_state="sent" if delivery_proof else "skipped",
                        ):
                            sent += 1
                            logger.info(
                                "[dispatch_sent_ok] user=%s signal=%s asset=%s tf=%s tier=%s profile=%s sent_count=%s",
                                user_id, signal.get("signal_id"), signal.get("asset"), signal.get("timeframe"),
                                effective_tier, user_trade_profile, sent,
                            )
                            try:
                                _auto_execute_signal_if_enabled(
                                    telegram_user_id=int(user_id),
                                    signal=dict(signal or {}),
                                    routing_tier=str(effective_tier),
                                )
                            except Exception:
                                pass
                            _increment_successful_delivery_stat()
                        else:
                            try:
                                from db.pg_features import mark_signal_delivery_result
                                async with get_session(priority="interactive", label="delivery_failure_write") as session:
                                    await mark_signal_delivery_result(
                                        session,
                                        telegram_user_id=int(user_id),
                                        signal_id=str(signal.get("signal_id") or ""),
                                        sent_ok=False,
                                        error="deliver_or_update_returned_false",
                                    )
                                    await session.commit()
                            except Exception:
                                pass
                        if tier == 'free' and extra_left > 0:
                            try:
                                state.consume_extra_signals_sync(int(user_id), 1)
                            except Exception as e:
                                logger.debug(f"[dispatch] Failed to consume extra signal for user {user_id}: {e}")
                                pass
                    except Exception as e:
                        try:
                            from db.pg_features import mark_signal_delivery_result
                            async with get_session() as session:
                                await mark_signal_delivery_result(
                                    session,
                                    telegram_user_id=int(user_id),
                                    signal_id=str(signal.get("signal_id") or ""),
                                    sent_ok=False,
                                    error=str(e),
                                )
                                await session.commit()
                        except Exception:
                            pass
                        logger.debug(f"[dispatch] Exception in reserved send: {e}")
                        continue
                return int(sent)

            # FREE with extra signals: send highest scoring available signal immediately
            if tier == 'free' and extra_left > 0:
                bot = Bot(token=_require_telegram_token())
                
                async def _get_best_signal():
                    from db.pg_features import get_highest_scoring_available_signal_for_user, record_signal_delivery
                    sent_count = 0
                    pending: list[tuple[str, dict]] = []
                    async with get_session() as session:
                        for _ in range(min(extra_left, len(signals_list))):
                            best_sig = await get_highest_scoring_available_signal_for_user(
                                session, int(user_id)
                            )
                            if not best_sig:
                                break
                            try:
                                _best_score = float(getattr(best_sig, 'score', 0) or 0)
                                if delivery_mgr is not None and not delivery_mgr.should_send_signal(
                                    'premium',
                                    _best_score,
                                    user_id=int(user_id),
                                ):
                                    continue
                            except Exception:
                                continue
                            
                            # Record delivery
                            ok = await record_signal_delivery(
                                session,
                                telegram_user_id=int(user_id),
                                signal_id=str(best_sig.signal_id),
                                tier_at_send='premium',  # Extra signals get premium formatting
                            )
                            if ok:
                                # Build signal dict for formatting with all VIP fields
                                import json
                                tp_parsed = best_sig.take_profit
                                try:
                                    # Parse JSON-encoded TP list
                                    if isinstance(best_sig.take_profit, str):
                                        tp_parsed = json.loads(best_sig.take_profit)
                                except Exception as e:
                                    logger.debug(f"[dispatch] Failed to parse TP levels: {e}")
                                    pass
                                
                                sig_dict = {
                                    "signal_id": best_sig.signal_id,
                                    "asset": best_sig.asset,
                                    "timeframe": best_sig.timeframe,
                                    "direction": best_sig.direction,
                                    "entry": best_sig.entry,
                                    "stop_loss": best_sig.stop_loss,
                                    "take_profit": tp_parsed,
                                    "rr_ratio": best_sig.rr_estimate,
                                    "score": best_sig.score,
                                    "regime": getattr(best_sig, 'regime', 'NEUTRAL'),
                                    # VIP-specific fields
                                    "session": getattr(best_sig, 'session', ''),
                                    "market_regime": getattr(best_sig, 'regime', ''),
                                    "confluence": getattr(best_sig, 'confluence', None),
                                    "htf_bias": getattr(best_sig, 'htf_bias', None),
                                    "risk_reward": best_sig.rr_estimate,
                                    "invalidation": getattr(best_sig, 'invalidation', None),
                                    "trade_logic": getattr(best_sig, 'trade_logic', None),
                                    "strategy": best_sig.strategy_name,
                                    # Final-send freshness needs the stored age and profile; without them
                                    # every pool delivery was blocked as missing_created_at.
                                    "created_at": best_sig.created_at,
                                    "expires_at": getattr(best_sig, "expires_at", None),
                                    "trade_profile": getattr(best_sig, "trade_profile", None),
                                }
                                pending.append((str(best_sig.signal_id), sig_dict))
                        await session.commit()

                    # Send only after releasing the reservation session: delivery opens
                    # its own sessions, which waited on this one (one critical lane).
                    # Determine display tier: VIP for owner/admin, PREMIUM otherwise
                    signal_display_tier = 'vip' if tier in ('owner', 'admin') else 'premium'
                    for pending_id, sig_dict in pending:
                        try:
                            delivery_proof = await _deliver_or_update_signal_async(
                                bot,
                                telegram_user_id=int(user_id),
                                signal=sig_dict,
                                display_tier=signal_display_tier,
                            )
                            if await _mark_delivery_with_telegram_proof(
                                telegram_user_id=int(user_id),
                                signal_id=pending_id,
                                proof=delivery_proof,
                                delivery_state="sent" if delivery_proof else "skipped",
                            ):
                                sent_count += 1
                                state.consume_extra_signals_sync(int(user_id), 1)
                        except Exception as e:
                            await _mark_delivery_with_telegram_proof(
                                telegram_user_id=int(user_id),
                                signal_id=pending_id,
                                proof=None,
                                error=str(e),
                                delivery_state="failed",
                            )
                            logger.warning(f"[dispatch] Failed to send extra signal to user {user_id}: {e}")
                    return sent_count
                
                try:
                    await _get_best_signal()
                except Exception as e:
                    _log_once(
                        "extra_signal_failed",
                        f"[bot] extra signal delivery failed: {type(e).__name__}: {e}",
                    )

            # FREE users: send completely random signals at random times (bot decides when)
            # Bot picks ANY signals at random - different users get different random signals
            # Bot also decides WHEN to send: randomly picks times during day to check and send signals
            async def _send_random_signals_immediately() -> None:
                from db.pg_features import (
                    get_random_available_signals_for_free_user, 
                    record_signal_delivery,
                    get_user_next_signal_time,
                    set_user_next_signal_time
                )
                from db.models import User
                from sqlalchemy import select
                import random
                from datetime import datetime, timedelta
                from typing import Awaitable, Callable, cast
                from sqlalchemy.ext.asyncio import AsyncSession

                SetUserNextSignalTime = Callable[[AsyncSession, int, int, datetime], Awaitable[None]]
                set_user_next_signal_time_typed: SetUserNextSignalTime = cast(
                    SetUserNextSignalTime, set_user_next_signal_time
                )

                bot = Bot(token=_require_telegram_token())
                
                async with get_session() as session:
                    # Get user
                    res_user = await session.execute(
                        select(User).where(User.telegram_user_id == int(user_id))
                    )
                    user = res_user.scalar_one_or_none()
                    if not user:
                        return 0
                    
                    # Check how many signals user already received today from DB
                    from core.tier_constants import TIER_DAILY_LIMITS
                    from db.pg_features import count_signals_sent_today
                    
                    signals_sent_today = int(
                        await count_signals_sent_today(session, int(user_id))
                    )
                    
                    # Use resolved tier from function entry to avoid sync lookup in async path.
                    user_tier_actual = str(tier or "free").lower()
                    
                    # Get tier limit from constants
                    daily_limit = TIER_DAILY_LIMITS.get(
                        user_tier_actual,
                        TIER_DAILY_LIMITS.get("free", 3),
                    )
                    remaining = max(0, daily_limit - signals_sent_today) if daily_limit != float('inf') else 999
                    
                    if remaining <= 0:
                        logger.info(f"[bot] daily limit reached for user={user_id} tier={user_tier_actual} sent={signals_sent_today}")
                        return 0  # Already hit daily limit
                    
                    # Get one random available signal at a time to avoid burst delivery.
                    available_signals = await get_random_available_signals_for_free_user(
                        session, int(user_id), limit=1
                    )
                    
                    if not available_signals:
                        return 0  # No signals available
                    
                    sent_count = 0
                    pending: list[tuple[str, dict]] = []
                    # Reserve each signal; sending happens after the session closes.
                    for sig in available_signals:
                        try:
                            _free_score = float(getattr(sig, 'score', 0) or 0)
                            if delivery_mgr is not None and not delivery_mgr.should_send_signal(
                                'free',
                                _free_score,
                                user_id=int(user_id),
                            ):
                                continue
                        except Exception:
                            continue
                        # Record delivery
                        ok = await record_signal_delivery(
                            session,
                            telegram_user_id=int(user_id),
                            signal_id=str(sig.signal_id),
                            tier_at_send='free',
                        )
                        
                        if ok:
                            # Build signal dict with all VIP fields
                            import json
                            tp_parsed = sig.take_profit
                            try:
                                # Parse JSON-encoded TP list
                                if isinstance(sig.take_profit, str):
                                    tp_parsed = json.loads(sig.take_profit)
                            except Exception as e:
                                logger.debug(f"[dispatch] Failed to parse TP levels: {e}")
                                pass
                            
                            sig_dict = {
                                "signal_id": sig.signal_id,
                                "asset": sig.asset,
                                "timeframe": sig.timeframe,
                                "direction": sig.direction,
                                "entry": sig.entry,
                                "stop_loss": sig.stop_loss,
                                "take_profit": tp_parsed,
                                "rr_ratio": sig.rr_estimate,
                                "score": sig.score,
                                "regime": getattr(sig, 'regime', 'NEUTRAL'),
                                # VIP-specific fields
                                "session": getattr(sig, 'session', ''),
                                "market_regime": getattr(sig, 'regime', ''),
                                "confluence": getattr(sig, 'confluence', None),
                                "htf_bias": getattr(sig, 'htf_bias', None),
                                "risk_reward": sig.rr_estimate,
                                "invalidation": getattr(sig, 'invalidation', None),
                                "trade_logic": getattr(sig, 'trade_logic', None),
                                "strategy": sig.strategy_name,
                                # Final-send freshness needs the stored age and profile; without them
                                # every pool delivery was blocked as missing_created_at.
                                "created_at": sig.created_at,
                                "expires_at": getattr(sig, "expires_at", None),
                                "trade_profile": getattr(sig, "trade_profile", None),
                            }
                            pending.append((str(sig.signal_id), sig_dict))
                    
                    await session.commit()

                # Send only after releasing the reservation session: delivery opens
                # its own sessions, which waited on this one (one critical lane).
                # Determine display tier: VIP for owner/admin, FREE for others
                signal_display_tier = 'vip' if tier in ('owner', 'admin') else 'free'
                for pending_id, sig_dict in pending:
                    try:
                        delivery_proof = await _deliver_or_update_signal_async(
                            bot,
                            telegram_user_id=int(user_id),
                            signal=sig_dict,
                            display_tier=signal_display_tier,
                        )
                        if not await _mark_delivery_with_telegram_proof(
                            telegram_user_id=int(user_id),
                            signal_id=pending_id,
                            proof=delivery_proof,
                            delivery_state="sent" if delivery_proof else "skipped",
                        ):
                            continue
                        sent_count += 1
                    except Exception as e:
                        await _mark_delivery_with_telegram_proof(
                            telegram_user_id=int(user_id),
                            signal_id=pending_id,
                            proof=None,
                            error=str(e),
                            delivery_state="failed",
                        )
                        logger.debug(f"[dispatch] Failed to deliver free signal: {e}")
                return sent_count

            # In production, FREE delivery should be driven by queued scheduler jobs
            # (distribute_random_signals_to_free_users_job + resend job) to keep timing
            # randomized and prevent burst/spam behavior from engine dispatch loops.
            if str(os.getenv("FREE_DIRECT_DISPATCH", "1")).strip().lower() in {"1", "true", "yes"}:
                try:
                    return int(await _send_random_signals_immediately() or 0)
                except Exception as e:
                    _log_once(
                        "free_random_send_failed",
                        f"[bot] free random signal delivery failed: {type(e).__name__}: {e}",
                    )
            return 0
    except Exception as e:
        _log_once(
            "dispatch_pg_path_failed",
            f"[bot] dispatch postgres path failed: {type(e).__name__}: {e}",
        )

    if routing_tier in ('premium', 'vip'):
        logger.error(
            "[dispatch] suppressed untracked premium/vip fallback user=%s tier=%s; "
            "the PostgreSQL reservation path must recover before delivery",
            user_id,
            routing_tier,
        )
        return 0

    # FREE: queue delayed summary (legacy mode).
    # Default is FOMO unlock dispatch on VIP TP1 events.
    try:
        if _is_free_fomo_dispatch_only_enabled():
            logger.debug(f"[dispatch] free queue skipped (FREE_FOMO_DISPATCH_ONLY=1) user={user_id}")
            return 0

        from db.session import get_engine_for_event_loop, get_session
        engine = get_engine_for_event_loop()
        if engine is None:
            raise RuntimeError("DATABASE_URL not configured. Postgres is required.")
        daily_limit = 3

        async def _queue() -> None:
            from db.pg_features import queue_free_signal_summary as queue_free_signal_summary_pg

            async with get_session() as session:
                # Queue any signals the bot generates (no score sorting - bot decides)
                for signal in signals_list:
                    ok = await queue_free_signal_summary_pg(
                        session,
                        telegram_user_id=int(user_id),
                        signal=signal,
                        daily_limit=int(daily_limit),
                    )
                    if not ok:
                        break
                await session.commit()
            return 0

        try:
            await _queue()
        except Exception as e:
            _log_once(
                "queue_free_legacy_failed",
                f"[bot] queue free (legacy path) failed: {type(e).__name__}: {e}",
            )
    except Exception:
        # As a last resort, send the limited preview
        try:
            bot = Bot(token=_require_telegram_token())
            await _send_message_async(bot, chat_id=user_id, text=_format_free_preview(signals_list[0]))
            return 1
        except Exception as e:
            logger.warning(f"[dispatch] Failed to send free preview to user {user_id}: {e}")
            pass
    return 0


def dispatch_signals(strategy_signals, user_id, regime=None):
    return run_sync(dispatch_signals_async(strategy_signals, user_id, regime=regime), timeout=240)


def downgrade_expired_subscriptions_job():
    """Daily job: downgrade expired subscriptions to FREE tier."""
    logger.info("\U0001F504 Checking for expired subscriptions...")
    try:
        from db.session import get_session
        from db.pg_features import downgrade_expired_subscriptions

        async def _do_downgrade():
            async with get_session() as session:
                count = await downgrade_expired_subscriptions(session)
                if count > 0:
                    logger.info(f"\U0001F4C9 Downgraded {count} user(s) to FREE tier")
                    await session.commit()
                else:
                    logger.info("\u2705 No expired subscriptions to downgrade")

        run_sync(_do_downgrade(), timeout=1800)
    except Exception as e:
        logger.error(f"\u274C Error downgrading subscriptions: {e}")


def auto_delete_old_signals_job():
    """Weekly job: hard delete signals older than 7 days."""
    logger.info("\U0001F5D1\uFE0F Deleting old signals (>7 days)...")
    try:
        from db.session import get_session
        from db.pg_features import delete_old_signals

        async def _do_delete():
            async with get_session() as session:
                count = await delete_old_signals(session, older_than_days=7)
                if count > 0:
                    logger.info(f"\U0001F5D1\uFE0F Deleted {count} old signal(s)")
                    await session.commit()
                else:
                    logger.info("\u2705 No old signals to delete")

        run_sync(_do_delete(), timeout=3600)
    except Exception as e:
        logger.error(f"\u274C Error deleting old signals: {e}")


def distribute_random_signals_to_free_users_job():
    """Periodic job: distribute random signals to FREE users from global pool.
    
    CRITICAL: This job ALWAYS runs to distribute signals to FREE users.
    The FREE_FOMO_DISPATCH_ONLY mode is an alternative that unlocks signals
    on VIP TP1 events, but the regular queue distribution should still work.
    """
    # NOTE: We intentionally removed the _is_free_fomo_dispatch_only_enabled() check
    # because FREE users need regular signal distribution regardless of FOMO mode.
    # The FOMO mode is for unlocking signals on VIP TP1 events, not for disabling
    # the regular queue distribution.

    if not _env_bool_any(("FREE_RANDOM_DISTRIBUTION_ENABLED", "FREE_SIGNAL_DISTRIBUTION_ENABLED"), False):
        logger.info("[free_distribution] disabled by env")
        return

    try:
        from db.session import critical_db_work_active
        if critical_db_work_active() and _env_bool("DB_BACKGROUND_JOBS_SKIP_WHEN_CRITICAL_ACTIVE", True):
            logger.info("[free_distribution] skipped: critical DB work active")
            return
    except Exception:
        pass

    logger.info("\U0001F3B2 Distributing random signals to FREE users...")
    try:
        from db.session import get_session
        from db.pg_features import queue_random_free_signals_for_all_users

        async def _do_distribute():
            async with get_session(priority="background", label="signalrank_telegram_bot") as session:
                count = await queue_random_free_signals_for_all_users(session)
                if count > 0:
                    logger.info(f"\U0001F4EC Queued signals for {count} FREE user(s)")
                    await session.commit()
                else:
                    logger.info("\u2705 All FREE users have reached daily limit or no new signals")

        run_sync(_do_distribute(), timeout=840)
    except Exception as e:
        # Foreground DB traffic intentionally outranks this best-effort job.
        # Deferral is normal backpressure, not a production error.
        try:
            from db.session import DatabaseWorkDeferred
            is_deferred = isinstance(e, DatabaseWorkDeferred)
        except Exception:
            is_deferred = type(e).__name__ in {
                "DatabaseWorkDeferred",
                "NoncriticalWriteDropped",
                "AnalyticsWorkDeferred",
            }
        if is_deferred:
            logger.info("[free_distribution] deferred by DB admission controller: %s", e)
        else:
            logger.error("\u274C Error distributing signals to FREE users: %s", e)


def refresh_active_signal_keyboards_once() -> None:
    """Refresh reply keyboards for unresolved active signal messages safely.

    This is a best-effort maintenance task.  It must never hold a database
    session while calling Telegram and must never block application startup.
    Railway keeps it disabled by default; operators may opt in after the
    service is healthy.
    """
    enabled = _env_bool_any(
        (
            "ACTIVE_SIGNAL_KEYBOARD_REFRESH_ENABLED",
            "TELEGRAM_ACTIVE_KEYBOARD_REFRESH_ENABLED",
        ),
        False,
    )
    if not enabled:
        logger.info("[keyboard_refresh] disabled by env")
        return

    try:
        import json
        from datetime import datetime, timedelta, timezone
        from sqlalchemy import exists, func, select
        from db.session import DatabaseWorkDeferred, get_session
        from db.models import (
            ActiveSignalMessage,
            Outcome,
            Signal,
            SignalEngagement,
        )

        max_rows = max(
            1,
            min(
                500,
                int(os.getenv("ACTIVE_SIGNAL_KEYBOARD_REFRESH_LIMIT", "200") or 200),
            ),
        )
        db_timeout = max(
            0.25,
            min(
                10.0,
                float(
                    os.getenv(
                        "ACTIVE_SIGNAL_KEYBOARD_REFRESH_DB_TIMEOUT_SECONDS",
                        "2",
                    )
                    or 2
                ),
            ),
        )
        telegram_timeout = max(
            2.0,
            min(
                30.0,
                float(
                    os.getenv(
                        "ACTIVE_SIGNAL_KEYBOARD_REFRESH_TELEGRAM_TIMEOUT_SECONDS",
                        "10",
                    )
                    or 10
                ),
            ),
        )
        concurrency = max(
            1,
            min(
                8,
                int(
                    os.getenv(
                        "ACTIVE_SIGNAL_KEYBOARD_REFRESH_CONCURRENCY",
                        "4",
                    )
                    or 4
                ),
            ),
        )

        def _payload_from_signal(sig) -> dict:
            take_profit = getattr(sig, "take_profit", None)
            if isinstance(take_profit, str):
                try:
                    take_profit = json.loads(take_profit)
                except Exception:
                    pass
            return {
                "signal_id": str(getattr(sig, "signal_id", "") or ""),
                "asset": getattr(sig, "asset", ""),
                "timeframe": getattr(sig, "timeframe", ""),
                "direction": getattr(sig, "direction", ""),
                "entry": getattr(sig, "entry", None),
                "stop_loss": getattr(sig, "stop_loss", None),
                "take_profit": take_profit,
                "score": getattr(sig, "score", None),
                "rr_ratio": getattr(sig, "rr_estimate", None),
                "regime": getattr(sig, "regime", None),
                "ml_probability": getattr(sig, "ml_probability", None),
                "strategy": getattr(sig, "strategy_name", None),
                "expires_at": getattr(sig, "expires_at", None),
                "created_at": getattr(sig, "created_at", None),
                "expired": getattr(sig, "expired", False),
            }

        async def _collect_snapshots() -> list[dict]:
            cutoff = datetime.now(timezone.utc) - timedelta(days=1)
            outcome_exists = exists(
                select(Outcome.id).where(Outcome.signal_id == Signal.signal_id)
            )
            async with get_session(
                priority="background",
                label="telegram.keyboard_refresh.snapshot",
                timeout_seconds=db_timeout,
            ) as session:
                rows = (
                    await session.execute(
                        select(
                            ActiveSignalMessage,
                            Signal,
                            outcome_exists.label("has_outcome"),
                        )
                        .join(
                            Signal,
                            Signal.signal_id == ActiveSignalMessage.signal_id,
                        )
                        .where(ActiveSignalMessage.is_active.is_(True))
                        .order_by(ActiveSignalMessage.id.asc())
                        .limit(max_rows)
                    )
                ).all()

                signal_ids = [
                    str(getattr(sig, "signal_id", "") or "")
                    for _, sig, _ in rows
                    if getattr(sig, "signal_id", None)
                ]
                counts_by_signal: dict[str, dict[str, int]] = {}
                if signal_ids:
                    engagement_rows = (
                        await session.execute(
                            select(
                                SignalEngagement.signal_id,
                                SignalEngagement.reaction,
                                func.count(SignalEngagement.id),
                            )
                            .where(SignalEngagement.signal_id.in_(signal_ids))
                            .group_by(
                                SignalEngagement.signal_id,
                                SignalEngagement.reaction,
                            )
                        )
                    ).all()
                    for sid, reaction, count in engagement_rows:
                        bucket = counts_by_signal.setdefault(
                            str(sid),
                            {"taking_it": 0, "watching": 0},
                        )
                        bucket[str(reaction)] = int(count or 0)

                snapshots: list[dict] = []
                deactivated = 0
                for active_row, sig, has_outcome in rows:
                    created = getattr(sig, "created_at", None)
                    if created is not None and getattr(created, "tzinfo", None) is None:
                        created = created.replace(tzinfo=timezone.utc)
                    should_deactivate = (
                        created is None
                        or bool(getattr(sig, "expired", False))
                        or bool(getattr(sig, "archived", False))
                        or created < cutoff
                        or bool(has_outcome)
                    )
                    if should_deactivate:
                        active_row.is_active = False
                        deactivated += 1
                        continue

                    sid = str(getattr(sig, "signal_id", "") or "")
                    snapshots.append(
                        {
                            "signal_id": sid,
                            "chat_id": int(active_row.chat_id),
                            "message_id": int(active_row.message_id),
                            "signal": _payload_from_signal(sig),
                            "counts": counts_by_signal.get(
                                sid,
                                {"taking_it": 0, "watching": 0},
                            ),
                        }
                    )

                if deactivated:
                    await session.commit()
                else:
                    await session.rollback()

                logger.info(
                    "[keyboard_refresh] snapshot_complete rows=%s refreshable=%s deactivated=%s",
                    len(rows),
                    len(snapshots),
                    deactivated,
                )
                return snapshots

        async def _run() -> None:
            try:
                snapshots = await _collect_snapshots()
            except DatabaseWorkDeferred as exc:
                logger.info("[keyboard_refresh] deferred by DB admission controller: %s", exc)
                return

            if not snapshots:
                logger.info("[keyboard_refresh] nothing to refresh")
                return

            bot = Bot(token=_require_telegram_token())
            semaphore = asyncio.Semaphore(concurrency)

            async def _refresh_one(item: dict) -> bool:
                async with semaphore:
                    try:
                        keyboard = _build_signal_keyboard(
                            item["signal_id"],
                            signal=item["signal"],
                            counts=item["counts"],
                        )
                        await asyncio.wait_for(
                            bot.edit_message_reply_markup(
                                chat_id=item["chat_id"],
                                message_id=item["message_id"],
                                reply_markup=keyboard,
                            ),
                            timeout=telegram_timeout,
                        )
                        return True
                    except Exception as exc:
                        if "message is not modified" in str(exc).lower():
                            return True
                        logger.debug(
                            "[keyboard_refresh] message skipped signal=%s chat=%s message=%s err=%s",
                            item["signal_id"],
                            item["chat_id"],
                            item["message_id"],
                            exc,
                        )
                        return False

            async with bot:
                results = await asyncio.gather(
                    *(_refresh_one(item) for item in snapshots),
                    return_exceptions=False,
                )
            refreshed = sum(1 for result in results if result)
            logger.info(
                "[keyboard_refresh] complete attempted=%s refreshed=%s failed=%s concurrency=%s",
                len(snapshots),
                refreshed,
                len(snapshots) - refreshed,
                concurrency,
            )

        run_sync(_run(), timeout=1800)
    except Exception as exc:
        logger.warning("[keyboard_refresh] one-shot refresh failed: %s", exc)


_bot_lock_conn = None
_bot_sched_lock_conn = None
_bot_init_lock = threading.Lock()
_bot_init_started = False
_bot_init_started_at = 0.0

# \u2500\u2500 Webhook mode module-level state \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
# When TELEGRAM_USE_WEBHOOK=1, run_bot() stores the fully-configured Application
# here instead of blocking in run_polling().  railway_main.py reads this variable
# after run_bot() returns to obtain the application for process_update() calls.
_webhook_application = None
_webhook_handlers_ready = False
_bot_scheduler = None  # keeps the BackgroundScheduler alive after run_bot() returns
# Public module-level handle used by cross-module senders (e.g. engine outcome
# notifications). Must be assigned during run_bot() startup.
application = None

async def profile_debug_command(update, context):
    """Owner-facing profile/Redis audit for proving profile propagation."""
    try:
        user = getattr(update, "effective_user", None)
        message = getattr(update, "message", None)
        telegram_user_id = int(getattr(user, "id", 0) or 0)
        if telegram_user_id <= 0 or message is None:
            return
        from db.session import get_session
        from services.user_intelligence import get_user_trading_preferences, format_preferences
        from services.trade_profiles import get_trade_profile
        import html

        async def _load_prefs_for_debug():
            # User-triggered diagnostics must be able to run while background
            # delivery/outcome work is active. Treat this as an interactive
            # read path, not as disposable telemetry.
            async with get_session(priority="interactive", label="signalrank_telegram_bot") as session:
                prefs_obj = await get_user_trading_preferences(session, telegram_user_id)
                await session.commit()
                return prefs_obj

        profile_timeout = float(os.getenv("PROFILE_DEBUG_DB_TIMEOUT_SECONDS", "8") or 8)
        prefs = await asyncio.wait_for(_load_prefs_for_debug(), timeout=max(2.0, profile_timeout))
        try:
            profile = get_trade_profile(getattr(prefs, "trade_profile", "all"))
            profile_line = (
                f"Resolved profile: {profile.name} | timeframes={','.join(profile.timeframes)} | "
                f"expiry={profile.expiry_minutes}m | min_rr={profile.min_rr}"
            )
        except Exception as profile_err:
            profile_line = f"Resolved profile error: {profile_err}"
        try:
            redis_diag = state.redis_diagnostics_sync()
        except Exception as redis_err:
            redis_diag = {"error": str(redis_err)}
        text = (
            "<b>Profile Debug</b>\n"
            f"User: <code>{telegram_user_id}</code>\n"
            f"Tier: <code>{html.escape(str(resolve_user_tier(telegram_user_id) or 'unknown'))}</code>\n\n"
            f"<pre>{html.escape(format_preferences(prefs))}</pre>\n"
            f"<pre>{html.escape(profile_line)}</pre>\n"
            "<b>Redis/state</b>\n"
            f"<pre>{html.escape(str(redis_diag))}</pre>\n"
            "Logs to look for: <code>[profile_apply]</code>, <code>[profile_apply_result]</code>, "
            "<code>[dispatch_sent_ok]</code>, <code>[delivery_proof_write]</code>."
        )
        logger.info(
            "[profile_debug] user=%s tier=%s profile=%s risk=%s execution=%s redis_source=%s separate_delivery=%s",
            telegram_user_id, resolve_user_tier(telegram_user_id), getattr(prefs, "trade_profile", "unknown"),
            getattr(prefs, "risk_profile", "unknown"), getattr(prefs, "execution_mode", "unknown"),
            redis_diag.get("active_source") or redis_diag.get("connected_source"),
            redis_diag.get("using_separate_delivery_redis"),
        )
        await message.reply_text(text, parse_mode="HTML")
    except Exception as exc:
        logger.exception("[profile_debug] failed: %s", exc)
        try:
            # Never leave an interactive command looking dead. If DB is under
            # pressure, return a degraded but useful Redis/system diagnostic.
            import html
            try:
                redis_diag = state.redis_diagnostics_sync()
            except Exception:
                redis_diag = {"status": "unavailable"}
            from signalrank_telegram.command_resilience import safe_command_error

            safe_error = safe_command_error("DB preference diagnostics are unavailable.", exc)
            fallback_text = (
                "<b>Profile Debug</b>\n"
                "\u26A0\uFE0F DB preference lookup is busy, but the bot is responsive.\n"
                f"{html.escape(safe_error)}\n\n"
                "<b>Redis/state</b>\n"
                f"<pre>{html.escape(str(redis_diag))}</pre>\n"
                "This means user commands are alive; DB background pressure still needs reducing if this repeats."
            )
            await update.message.reply_text(fallback_text, parse_mode="HTML")
        except Exception:
            pass


def run_bot() -> None:

    """Run the Telegram polling bot.

    This must be explicitly invoked (e.g. RUN_MODE=bot or RUN_MODE=all). It must
    not run on import.
    """

    # Default to webhook mode when running on Railway (RAILWAY_SERVICE_NAME is
    # always injected by Railway).  This prevents the bot from falling back to
    # long-polling on Railway where polling is unreliable and fights with the
    # FastAPI webhook route.  Local development is unaffected (no
    # RAILWAY_SERVICE_NAME \u2192 polling as before, unless TELEGRAM_USE_WEBHOOK=1
    # is set explicitly).
    if not os.getenv("TELEGRAM_USE_WEBHOOK") and os.getenv("RAILWAY_SERVICE_NAME"):
        os.environ["TELEGRAM_USE_WEBHOOK"] = "1"
        logger.info("[bot] TELEGRAM_USE_WEBHOOK defaulted to 1 (Railway deployment detected)")

    from apscheduler.schedulers.background import BackgroundScheduler

    # Idempotency guard for webhook deployments: if setup already completed in
    # this process, do not create a second scheduler/app instance.
    global _webhook_application, _webhook_handlers_ready, _bot_scheduler, _bot_init_started, _bot_init_started_at, application

    # Hard process-local guard (covers races during startup where run_bot() can
    # be invoked twice before _bot_scheduler is assigned).
    with _bot_init_lock:
        _now = time.monotonic()
        _stale_after = max(10, int(os.getenv("BOT_INIT_STALE_SECONDS", "120") or 120))
        if _bot_init_started:
            _age = float(_now - float(_bot_init_started_at or 0.0))
            # If init is stale and webhook app was never exposed, permit a retry.
            if os.getenv("TELEGRAM_USE_WEBHOOK") and _webhook_application is None and _age >= _stale_after:
                logger.warning(
                    "[bot] init guard stale (age=%.1fs, no webhook app); resetting for retry",
                    _age,
                )
                _bot_init_started = False
            else:
                logger.info("[bot] run_bot init already started; skipping duplicate init")
                return
        if _bot_init_started:
            logger.info("[bot] run_bot init already started; skipping duplicate init")
            return
        _bot_init_started = True
        _bot_init_started_at = _now

    try:
        if os.getenv("TELEGRAM_USE_WEBHOOK") and _webhook_application is not None:
            if _bot_scheduler is not None and bool(getattr(_bot_scheduler, "running", False)):
                _webhook_handlers_ready = True
                logger.info("[bot] run_bot already initialized in webhook mode; skipping duplicate init")
                return
    except Exception:
        pass

    # \u2500\u2500 Bulletproof DATABASE_URL validation \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    # Validate DATABASE_URL BEFORE any scheduler job or async session is
    # created.  If it is missing, raise immediately so Railway shows a clear
    # crash message rather than hundreds of "password authentication failed
    # for user 'postgres'" errors from asyncpg falling back to local auth.
    _db_raw = (resolve_database_url(async_driver=True) or "").strip()
    if not _db_raw:
        raise ValueError(
            "[FATAL] DATABASE_URL is not set. "
            "Add it as an environment variable on Railway before deploying."
        )
    # Safe log: print only the host portion, never the password.
    try:
        print(f"[boot] Connecting to DB at: {_mask_db_url_host(_db_raw)}", flush=True)
    except Exception:
        print("[boot] DATABASE_URL is set (host masked)", flush=True)
    # Force the global async engine to re-initialise using the fresh env value.
    # This is needed if session.py was imported before the env var was set
    # (e.g. in a hot-reload scenario) and the cached engine is None.
    try:
        from db.session import _get_global_engine, _global_engine
        if _global_engine is None:
            _get_global_engine()  # triggers engine creation with correct URL
    except Exception as _eng_err:
        print(f"[boot] DB engine init: {_eng_err}", flush=True)
    # \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500

    # Avoid leaking bot token in logs: httpx logs full request URLs at INFO.
    # We keep errors, but silence INFO/DEBUG.
    try:
        logging.getLogger("httpx").setLevel(logging.WARNING)
    except Exception as e:
        logger.debug(f"[bot] Failed to set httpx logging level: {e}")
        pass
    try:
        logging.getLogger("telegram").setLevel(logging.WARNING)
    except Exception as e:
        logger.debug(f"[bot] Failed to set telegram logging level: {e}")
        pass

    application = (
        Application.builder()
        .token(_require_telegram_token())
        .pool_timeout(TELEGRAM_POOL_TIMEOUT)
        .connect_timeout(TELEGRAM_CONNECT_TIMEOUT)
        .read_timeout(TELEGRAM_READ_TIMEOUT)
        .write_timeout(TELEGRAM_WRITE_TIMEOUT)
        .build()
    )

    # Webhook startup is transactional. Do not expose a partially configured
    # Application: Railway must never process updates against an app that has
    # only a subset of commands/callbacks because a later import failed.
    if os.getenv("TELEGRAM_USE_WEBHOOK"):
        _webhook_handlers_ready = False
        _webhook_application = None

    _webhook_mode = bool(os.getenv("TELEGRAM_USE_WEBHOOK"))

    def _refresh_webhook_handlers_ready(stage: str) -> None:
        """Expose the webhook app only after the complete handler contract exists."""
        global _webhook_handlers_ready, _webhook_application
        if not _webhook_mode:
            return
        try:
            handlers_map = getattr(application, "handlers", {}) or {}
            total_handlers = 0
            if isinstance(handlers_map, dict):
                for _group, _lst in handlers_map.items():
                    try:
                        total_handlers += int(len(_lst or []))
                    except Exception:
                        continue
            min_handlers = max(1, int(os.getenv("BOT_WEBHOOK_READY_MIN_HANDLERS", "60") or 60))
            _webhook_handlers_ready = total_handlers >= min_handlers
            if _webhook_handlers_ready:
                _webhook_application = application
            else:
                _webhook_application = None
            logger.info(
                "[bot] webhook handler readiness check: stage=%s total=%s min=%s ready=%s",
                stage,
                total_handlers,
                min_handlers,
                bool(_webhook_handlers_ready),
            )
        except Exception as _ready_err:
            logger.warning("[bot] webhook readiness check failed at stage=%s: %s", stage, _ready_err)


    async def _on_error(update, context) -> None:
        err = getattr(context, "error", None)
        err_text = str(err or "")
        # Harmless Telegram callback race: user tapped an old button and the
        # callback query answer window already expired.
        if (
            "Query is too old" in err_text
            or "response timeout expired" in err_text
            or "query id is invalid" in err_text
        ):
            logger.info("[bot] stale callback ignored: %s", err_text)
            return
        print(f"[bot] error: {err}", flush=True)
        # Alert all owners about every unhandled exception so nothing is silent
        try:
            import traceback
            tb = "".join(traceback.format_exception(type(err), err, err.__traceback__)) if err else "(no traceback)"
            alert = f"\U0001F6A8 *Bot Error*\n`{type(err).__name__}: {err}`\n\n```\n{tb[:800]}\n```"
            from config import OWNER_IDS
            for _oid in (OWNER_IDS or []):
                try:
                    await application.bot.send_message(
                        chat_id=int(_oid), text=alert, parse_mode="MarkdownV2"
                    )
                except Exception:
                    pass
        except Exception:
            pass  # Never let the error handler itself crash the bot

    application.add_error_handler(_on_error)

    async def _post_init(app):
        """Publish role-correct Telegram command scopes without blocking startup."""
        try:
            from telegram import (
                BotCommand,
                BotCommandScopeAllPrivateChats,
                BotCommandScopeChat,
                BotCommandScopeDefault,
            )
            from signalrank_telegram.command_catalog import botfather_commands

            def _commands_for(tier: str):
                return [BotCommand(name, description) for name, description in botfather_commands(tier)]

            # Reset stale global scopes first so old admin/placeholder menus cannot leak.
            for _scope in (BotCommandScopeDefault(), BotCommandScopeAllPrivateChats()):
                try:
                    await app.bot.delete_my_commands(scope=_scope)
                except Exception as _scope_err:
                    logger.debug("[bot_commands] scope clear skipped scope=%s err=%s", type(_scope).__name__, _scope_err)
            await app.bot.set_my_commands(_commands_for("FREE"), scope=BotCommandScopeDefault())
            await app.bot.set_my_commands(_commands_for("FREE"), scope=BotCommandScopeAllPrivateChats())
            logger.info("[bot_commands] global launch catalogue published commands=%d", len(_commands_for("FREE")))

            async def _set_per_user_commands() -> None:
                from sqlalchemy import select

                from config import ADMIN_IDS, OWNER_IDS
                from db.access import resolve_product_tier
                from db.models import User
                from db.priority import DBPriority
                from db.session import get_session

                tier_by_user: dict[int, str] = {}
                # A startup scan across every user becomes an N+1 database and
                # Telegram API storm at scale. The global FREE scope is already
                # published above. By default only owner/admin scopes are set at
                # startup; paid-user scopes should be refreshed when the user
                # starts the bot or when entitlement changes.
                bulk_refresh_enabled = str(
                    os.getenv("BOT_COMMAND_SCOPE_BULK_REFRESH_ENABLED", "0") or "0"
                ).strip().lower() in {"1", "true", "yes", "on"}
                if bulk_refresh_enabled:
                    bulk_limit = max(
                        1,
                        min(5000, int(os.getenv("BOT_COMMAND_SCOPE_BULK_LIMIT", "500") or 500)),
                    )
                    try:
                        async with get_session(
                            priority=DBPriority.BACKGROUND,
                            label="bot_commands.tier_snapshot",
                            timeout_seconds=5.0,
                        ) as session:
                            rows = (
                                await session.execute(
                                    # Web-only accounts have no Telegram id; one of them used to
                                    # end the whole refresh with int(None).
                                    select(User)
                                    .where(User.telegram_user_id.is_not(None))
                                    .order_by(User.id.desc())
                                    .limit(bulk_limit)
                                )
                            ).scalars().all()
                            for user in rows:
                                uid = int(user.telegram_user_id)
                                tier_by_user[uid] = str(
                                    await resolve_product_tier(session, user) or "free"
                                ).upper()
                    except Exception as exc:
                        logger.warning("[bot_commands] tier snapshot deferred err=%s", exc)
                else:
                    logger.info(
                        "[bot_commands] bulk per-user scope refresh disabled; "
                        "using global FREE plus owner/admin scopes"
                    )

                owner_ids = {int(uid) for uid in (OWNER_IDS or set())}
                admin_ids = {int(uid) for uid in (ADMIN_IDS or set())}
                user_ids = sorted(set(tier_by_user) | owner_ids | admin_ids)
                updated = failed = 0
                concurrency = max(1, min(10, int(os.getenv("BOT_COMMAND_SCOPE_CONCURRENCY", "4") or 4)))
                semaphore = asyncio.Semaphore(concurrency)

                async def _one(_uid):
                    nonlocal updated, failed
                    async with semaphore:
                        try:
                            uid = int(_uid)
                            if uid in owner_ids:
                                tier = "OWNER"
                            elif uid in admin_ids:
                                tier = "ADMIN"
                            else:
                                tier = tier_by_user.get(uid, "FREE")
                            scope = BotCommandScopeChat(chat_id=int(_uid))
                            try:
                                await app.bot.delete_my_commands(scope=scope)
                            except Exception:
                                pass
                            await app.bot.set_my_commands(_commands_for(tier), scope=scope)
                            updated += 1
                        except Exception as exc:
                            failed += 1
                            logger.warning("[bot_commands] user scope failed user=%s err=%s", _uid, exc)

                batch = max(1, min(100, int(os.getenv("BOT_COMMAND_SCOPE_BATCH_SIZE", "25") or 25)))
                for index in range(0, len(user_ids), batch):
                    await asyncio.gather(*(_one(uid) for uid in user_ids[index:index + batch]))
                    await asyncio.sleep(0)
                logger.info("[bot_commands] per-user scopes complete users=%d updated=%d failed=%d", len(user_ids), updated, failed)

            asyncio.create_task(_set_per_user_commands())
        except Exception as exc:
            logger.warning("[bot_commands] launch catalogue setup failed: %s", exc)

        try:
            from delivery.worker import start_delivery_receipt_reconciler

            start_delivery_receipt_reconciler(app)
            logger.info("[delivery_receipt_reconciler] startup scheduled")
        except Exception as exc:
            logger.warning("[delivery_receipt_reconciler] startup failed: %s", exc)

        # Outcome tracker is worker-owned in monolith runtime.
        logger.info("[bot] RealtimeOutcomeTracker startup skipped (worker-owned)")

        # \u2500\u2500 Post-deploy terms blast \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
        # Set env var TERMS_BLAST_ON_DEPLOY=1 on Railway to automatically send
        # the financial disclaimer to every existing user on this deployment.
        # After the blast runs once, remove the env var to prevent re-blasting.
        if str(os.getenv("TERMS_BLAST_ON_DEPLOY", "0")).strip() in {"1", "true", "yes"}:
            import asyncio as _aio
            async def _auto_blast():
                await _aio.sleep(30)  # Wait 30s for DB connections to settle
                try:
                    from db.session import get_session as _gs_ab
                    from db.models import User as _User_ab
                    from sqlalchemy import select as _sel_ab
                    from telegram import InlineKeyboardMarkup as _IKM_ab, InlineKeyboardButton as _IKB_ab

                    async with _gs_ab() as _session_ab:
                        _result_ab = await _session_ab.execute(
                            _sel_ab(_User_ab.telegram_user_id).where(_User_ab.accepted_terms == False)  # noqa: E712
                        )
                        _pending_ab = [row[0] for row in _result_ab.fetchall()]

                    logger.info(f"[blast_terms] Auto-blast: {len(_pending_ab)} users to notify")
                    _disclaimer_ab = (
                        "\u26A0\uFE0F <b>SignalRankAI - Financial Disclaimer</b>\n\n"
                        "We've updated our terms. Please confirm to continue using the bot:\n\n"
                        "\u2022 All signals are for <b>educational purposes only</b>\n"
                        "\u2022 Nothing here constitutes financial advice\n"
                        "\u2022 Trading involves significant risk; losses can exceed your deposit\n"
                        "\u2022 Past performance does not guarantee future results\n"
                        "\u2022 You are solely responsible for your trading decisions\n\n"
                        "Tap <b>\u2705 I Agree</b> to continue."
                    )
                    _kbd_ab = _IKM_ab([[
                        _IKB_ab("\u2705 I Agree", callback_data="agree_terms"),
                        _IKB_ab("\u274C Decline", callback_data="decline_terms"),
                    ]])
                    _sent_ab = 0
                    for _uid_ab in _pending_ab:
                        try:
                            await app.bot.send_message(
                                chat_id=int(_uid_ab),
                                text=_disclaimer_ab,
                                parse_mode="HTML",
                                reply_markup=_kbd_ab,
                            )
                            _sent_ab += 1
                        except Exception:
                            pass
                    logger.info(f"[blast_terms] Auto-blast complete: sent={_sent_ab}/{len(_pending_ab)}")
                except Exception as _be:
                    logger.warning(f"[blast_terms] Auto-blast failed: {_be}")

            _aio.ensure_future(_auto_blast())
            logger.info("[blast_terms] Auto-blast scheduled (30s delay)")

        # \u2500\u2500 Post-deploy active-message refresh \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
        # Re-render old active signal messages with latest template + buttons.
        if _env_bool("ACTIVE_SIGNAL_KEYBOARD_REFRESH_ENABLED", False):
            try:
                import asyncio as _aio_refresh

                async def _refresh_after_boot():
                    delay = max(
                        30,
                        int(os.getenv("REFRESH_ACTIVE_SIGNAL_STARTUP_DELAY_SECONDS", "90") or 90),
                    )
                    await _aio_refresh.sleep(delay)
                    _limit = int(os.getenv("REFRESH_ACTIVE_SIGNAL_LIMIT", "800") or 800)
                    await _refresh_active_signal_messages_on_startup(app.bot, limit=_limit)

                _aio_refresh.ensure_future(_refresh_after_boot())
                logger.info("[refresh_messages] startup refresh scheduled")
            except Exception as _r_err:
                logger.warning(f"[refresh_messages] failed to schedule startup refresh: {_r_err}")
        else:
            logger.info("[refresh_messages] startup refresh disabled")

    async def _post_stop(app):
        """Gracefully stop background tasks when the bot shuts down."""
        try:
            from delivery.worker import stop_delivery_receipt_reconciler

            await stop_delivery_receipt_reconciler(app)
        except Exception as exc:
            logger.debug("[delivery_receipt_reconciler] stop error: %s", exc)
        try:
            from engine.realtime_outcome_tracker import outcome_tracker
            await outcome_tracker.stop()
            logger.info("[bot] RealtimeOutcomeTracker stopped")
        except Exception as _e:
            logger.debug(f"[bot] RealtimeOutcomeTracker stop error: {_e}")
        for module_name, instance_name in (
            ("engine.derivatives", "default_squeeze_detector"),
            ("engine.microstructure", "default_order_book_analyzer"),
            ("engine.market_circuit_breaker", "default_market_circuit_breaker"),
        ):
            try:
                module = __import__(module_name, fromlist=[instance_name])
                instance = getattr(module, instance_name)
                await instance.close()
            except Exception as _e:
                logger.debug("[bot] HTTP client close skipped %s: %s", module_name, _e)

    application.post_init = _post_init
    application.post_stop = _post_stop

    application.add_handler(CommandHandler("start", _audit_handler("start", start_command)))
    application.add_handler(CommandHandler("status", _audit_handler("status", status_command)))
    application.add_handler(CommandHandler("help", _audit_handler("help", help_command)))
    application.add_handler(CommandHandler("about", _audit_handler("about", about_command)))
    application.add_handler(CommandHandler("faq", _audit_handler("faq", faq_command)))
    application.add_handler(CommandHandler("track_record", _audit_handler("track_record", track_record_command)))
    from signalrank_telegram.platform_parity_commands import check_trade_command, my_ideas_command
    application.add_handler(CommandHandler("check_trade", _audit_handler("check_trade", check_trade_command)))
    from signalrank_telegram.platform_parity_commands import news_command, size_command
    application.add_handler(CommandHandler("size", _audit_handler("size", size_command)))
    application.add_handler(CommandHandler("news", _audit_handler("news", news_command)))
    application.add_handler(CommandHandler("my_ideas", _audit_handler("my_ideas", my_ideas_command)))
    from signalrank_telegram.learning_commands import lessons_command, why_command
    application.add_handler(CommandHandler("lessons", _audit_handler("lessons", lessons_command)))
    application.add_handler(CommandHandler("why", _audit_handler("why", why_command)))
    application.add_handler(CommandHandler("disclaimer", _audit_handler("disclaimer", disclaimer_command)))
    application.add_handler(CommandHandler("support", _audit_handler("support", support_command)))
    application.add_handler(CommandHandler("public_test_status", _audit_handler("public_test_status", public_test_status_command)))
    application.add_handler(CommandHandler("release_guard", _audit_handler("release_guard", release_guard_command)))
    application.add_handler(CommandHandler("automaton_status", _audit_handler("automaton_status", automaton_status_command)))
    application.add_handler(CommandHandler("automaton_report", _audit_handler("automaton_report", automaton_report_command)))
    application.add_handler(CommandHandler("paper_balance", _audit_handler("paper_balance", paper_balance_command)))
    application.add_handler(CommandHandler("paper_positions", _audit_handler("paper_positions", paper_positions_command)))
    application.add_handler(CommandHandler("paper_performance", _audit_handler("paper_performance", paper_performance_command)))
    application.add_handler(CommandHandler("paper_history", _audit_handler("paper_history", paper_history_command)))
    application.add_handler(CommandHandler("paper_close_all", _audit_handler("paper_close_all", paper_close_all_command)))
    application.add_handler(CommandHandler("paper_reset", _audit_handler("paper_reset", paper_reset_command)))
    application.add_handler(CommandHandler("paper_settings", _audit_handler("paper_settings", paper_settings_command)))
    application.add_handler(CommandHandler("paper_status", _audit_handler("paper_status", paper_status_command)))
    application.add_handler(CommandHandler("paper_activity", _audit_handler("paper_activity", paper_activity_command)))
    application.add_handler(CommandHandler("paper_skips", _audit_handler("paper_skips", paper_skips_command)))
    application.add_handler(CommandHandler("paper_retry", _audit_handler("paper_retry", paper_retry_command)))
    application.add_handler(CommandHandler("receipt", _audit_handler("receipt", receipt_command)))
    application.add_handler(CommandHandler("receipts", _audit_handler("receipts", receipts_command)))
    application.add_handler(CommandHandler("report_issue", _audit_handler("report_issue", report_issue_command)))
    application.add_handler(CommandHandler("payment_help", _audit_handler("payment_help", payment_help_command)))
    application.add_handler(CommandHandler("refund_request", _audit_handler("refund_request", refund_request_command)))
    application.add_handler(CommandHandler("contact_admin", _audit_handler("contact_admin", contact_admin_command)))
    application.add_handler(CommandHandler("tester_feedback", _audit_handler("tester_feedback", tester_feedback_command)))
    application.add_handler(CommandHandler("automaton_pause", _audit_handler("automaton_pause", automaton_pause_command)))
    application.add_handler(CommandHandler("automaton_resume", _audit_handler("automaton_resume", automaton_resume_command)))
    application.add_handler(CommandHandler("automaton_reset_paper", _audit_handler("automaton_reset_paper", automaton_reset_paper_command)))
    application.add_handler(CommandHandler("performance_truth", _audit_handler("performance_truth", performance_truth_command)))
    application.add_handler(CommandHandler("provider_health", _audit_handler("provider_health", provider_health_command)))
    application.add_handler(CommandHandler("performance", _audit_handler("performance", performance_command)))
    application.add_handler(CommandHandler("profile", _audit_handler("profile", profile_command)))
    application.add_handler(CommandHandler("profile_debug", _audit_handler("profile_debug", profile_debug_command)))
    application.add_handler(CommandHandler("mission", _audit_handler("mission", mission_command)))
    application.add_handler(CommandHandler("quality", _audit_handler("quality", quality_command)))
    application.add_handler(CommandHandler("signal_quality", _audit_handler("signal_quality", quality_command)))
    application.add_handler(CommandHandler("winrate", _audit_handler("winrate", performance_command)))
    application.add_handler(CommandHandler("shadow_report", _audit_handler("shadow_report", performance_truth_command)))
    application.add_handler(CommandHandler("strategy_leaderboard", _audit_handler("strategy_leaderboard", admin_top_strategies_command)))
    application.add_handler(CommandHandler("admin_payment_lookup", _audit_handler("admin_payment_lookup", admin_command)))
    application.add_handler(CommandHandler("admin_receipt_lookup", _audit_handler("admin_receipt_lookup", admin_command)))
    application.add_handler(CommandHandler("gemini", _audit_handler("gemini", gemini_command)))
    application.add_handler(CommandHandler("gemini_review", _audit_handler("gemini_review", gemini_review_command)))
    application.add_handler(CommandHandler("gemini_analyze", _audit_handler("gemini_analyze", gemini_analyze_command)))
    application.add_handler(CommandHandler("gemini_audit", _audit_handler("gemini_audit", gemini_audit_command)))
    application.add_handler(CommandHandler("gemini_predict", _audit_handler("gemini_predict", gemini_predict_command)))
    application.add_handler(CommandHandler("ai", _audit_handler("ai", gemini_command)))
    application.add_handler(CommandHandler("ai_review", _audit_handler("ai_review", gemini_review_command)))
    application.add_handler(CommandHandler("ai_analyze", _audit_handler("ai_analyze", gemini_analyze_command)))
    application.add_handler(CommandHandler("ai_audit", _audit_handler("ai_audit", gemini_audit_command)))
    application.add_handler(CommandHandler("ai_predict", _audit_handler("ai_predict", gemini_predict_command)))
    application.add_handler(CommandHandler("ai_status", _audit_handler("ai_status", ai_status_command)))
    application.add_handler(CommandHandler("ai_test", _audit_handler("ai_test", ai_test_command)))
    application.add_handler(CommandHandler("ai_improve", _audit_handler("ai_improve", ai_improve_command)))
    application.add_handler(CommandHandler("codex_audit", _audit_handler("codex_audit", codex_audit_command)))
    application.add_handler(CommandHandler("codex_log_review", _audit_handler("codex_log_review", codexops_command)))
    application.add_handler(CommandHandler("codex_fix_plan", _audit_handler("codex_fix_plan", codexops_command)))
    application.add_handler(CommandHandler("codex_security_scan", _audit_handler("codex_security_scan", codexops_command)))
    application.add_handler(CommandHandler("codex_release_check", _audit_handler("codex_release_check", codexops_command)))
    application.add_handler(CommandHandler("codex_test_plan", _audit_handler("codex_test_plan", codexops_command)))
    application.add_handler(CommandHandler("codex_refactor_plan", _audit_handler("codex_refactor_plan", codexops_command)))
    application.add_handler(CommandHandler("codex_pr_summary", _audit_handler("codex_pr_summary", codexops_command)))
    application.add_handler(CommandHandler("codex_generate_issue", _audit_handler("codex_generate_issue", codexops_command)))
    application.add_handler(CommandHandler("pricing", _audit_handler("pricing", pricing_command)))
    application.add_handler(CommandHandler("upgrade", _audit_handler("upgrade", upgrade_command)))
    application.add_handler(CommandHandler("signals", _audit_handler("signals", signals_command)))
    application.add_handler(CommandHandler("trend", _audit_handler("trend", trend_command)))
    application.add_handler(CommandHandler("proof", _audit_handler("proof", proof_command)))
    application.add_handler(CommandHandler("signal", _audit_handler("signal", signal_command)))
    application.add_handler(CommandHandler("outcome", _audit_handler("outcome", outcome_command)))
    application.add_handler(CommandHandler("invite", _audit_handler("invite", invite_command)))

    # Premium (not advertised)
    application.add_handler(CommandHandler("stats", _audit_handler("stats", stats_command)))
    application.add_handler(CommandHandler("history", _audit_handler("history", history_command)))
    application.add_handler(CommandHandler("simulate", _audit_handler("simulate", simulate_command)))
    application.add_handler(CommandHandler("risk", _audit_handler("risk", risk_command)))
    application.add_handler(CommandHandler("alerts", _audit_handler("alerts", alerts_command)))
    application.add_handler(CommandHandler("mode", _audit_handler("mode", mode_command)))
    
    # New commands for live prices and portfolio
    application.add_handler(CommandHandler("liveprice", _audit_handler("liveprice", liveprice_command)))
    application.add_handler(CommandHandler("portfolio", _audit_handler("portfolio", portfolio_command)))
    application.add_handler(CommandHandler("market", _audit_handler("market", market_command)))

    # VIP (not advertised)
    application.add_handler(CommandHandler("elite", _audit_handler("elite", elite_command)))
    application.add_handler(CommandHandler("early", _audit_handler("early", early_command)))
    application.add_handler(CommandHandler("report", _audit_handler("report", report_command)))

    application.add_handler(CommandHandler("policy", _audit_handler("policy", policy_command)))
    application.add_handler(CommandHandler("refunds", _audit_handler("refunds", policy_command)))
    application.add_handler(CommandHandler("recap", _audit_handler("recap", recap_command)))
    application.add_handler(CommandHandler("selfcheck", _audit_handler("selfcheck", selfcheck_command)))
    application.add_handler(CommandHandler("ops_health", _audit_handler("ops_health", ops_health_command)))
    application.add_handler(CommandHandler("system", _audit_handler("system", system_command)))
    application.add_handler(CommandHandler("db_health", _audit_handler("db_health", db_health_command)))
    application.add_handler(CommandHandler("delivery_debug", _audit_handler("delivery_debug", delivery_debug_command)))
    application.add_handler(CommandHandler("signal_debug", _audit_handler("signal_debug", signal_debug_command)))
    application.add_handler(CommandHandler("format_debug", _audit_handler("format_debug", format_debug_command)))
    application.add_handler(CommandHandler("engine_debug", _audit_handler("engine_debug", engine_debug_command)))
    application.add_handler(CommandHandler("why_no_signal", _audit_handler("why_no_signal", why_no_signal_command)))
    application.add_handler(CommandHandler("delivery_eligibility", _audit_handler("delivery_eligibility", delivery_eligibility_command)))
    application.add_handler(CommandHandler("ohlc_health", _audit_handler("ohlc_health", ohlc_health_command)))
    application.add_handler(CommandHandler("asset_capability", _audit_handler("asset_capability", asset_capability_command)))
    application.add_handler(CommandHandler("asset_class_test", _audit_handler("asset_class_test", asset_class_test_command)))
    application.add_handler(CommandHandler("all_asset_test_status", _audit_handler("all_asset_test_status", all_asset_test_status_command)))
    application.add_handler(CommandHandler("owner_test_delivery", _audit_handler("owner_test_delivery", owner_test_delivery_command)))
    application.add_handler(CommandHandler("myid", _audit_handler("myid", myid_command)))
    application.add_handler(CommandHandler("account", _audit_handler("account", account_command)))
    application.add_handler(CommandHandler("dashboard", _audit_handler("dashboard", dashboard_command)))
    application.add_handler(CommandHandler("notify", _audit_handler("notify", notify_command)))
    application.add_handler(CommandHandler("feedback", _audit_handler("feedback", feedback_command)))
    application.add_handler(CommandHandler("analyze", _audit_handler("analyze", analyze_command)))
    try:
        application.add_handler(CommandHandler("filter", _audit_handler("filter", filter_command)))
    except NameError:
        logger.error("[commands] /filter implementation is unavailable; registering fail-closed degraded response")

        async def _filter_unavailable(update, context):
            message = getattr(update, "message", None)
            if message is not None:
                await message.reply_text(
                    "⚠️ /filter is disabled because its implementation did not load. "
                    "No preferences were changed. Reference: FILTER_HANDLER_UNAVAILABLE"
                )

        application.add_handler(CommandHandler("filter", _audit_handler("filter", _filter_unavailable)))

    application.add_handler(CommandHandler("app", _audit_handler("app", app_command)))
    application.add_handler(CommandHandler("open_app", _audit_handler("open_app", app_command)))
    application.add_handler(CommandHandler("login_code", _audit_handler("login_code", login_code_command)))
    application.add_handler(CommandHandler("link", _audit_handler("link", link_command)))
    application.add_handler(CommandHandler("devices", _audit_handler("devices", devices_command)))
    application.add_handler(CommandHandler("security", _audit_handler("security", security_command)))
    from .platform_parity_commands import account_merges_command, privacy_command
    application.add_handler(CommandHandler("privacy", _audit_handler("privacy", privacy_command)))
    application.add_handler(CommandHandler("account_merges", _audit_handler("account_merges", account_merges_command)))
    # Same watchlists and journal as the web workspace (services/platform).
    from .workspace_commands import journal_command, watchlist_command
    application.add_handler(CommandHandler("watchlist", _audit_handler("watchlist", watchlist_command)))
    application.add_handler(CommandHandler("journal", _audit_handler("journal", journal_command)))
    application.add_handler(CommandHandler("apikey", _audit_handler("apikey", apikey_command)))
    application.add_handler(CommandHandler("language", _audit_handler("language", language_command)))
    application.add_handler(CommandHandler("timezone", _audit_handler("timezone", timezone_command)))
    application.add_handler(CommandHandler("travelmode", _audit_handler("travelmode", travelmode_command)))
    application.add_handler(CommandHandler("settings", _audit_handler("settings", settings_command)))
    application.add_handler(CommandHandler("reports", _audit_handler("reports", reports_command)))
    application.add_handler(CommandHandler("referral_leaderboard", _audit_handler("referral_leaderboard", referral_leaderboard_command)))
    application.add_handler(CommandHandler("referral_rewards", _audit_handler("referral_rewards", referral_rewards_command)))
    application.add_handler(CommandHandler("admin_top_assets", _audit_handler("admin_top_assets", admin_top_assets_command)))
    application.add_handler(CommandHandler("admin_top_strategies", _audit_handler("admin_top_strategies", admin_top_strategies_command)))
    application.add_handler(CommandHandler("admin_user_engagement", _audit_handler("admin_user_engagement", admin_user_engagement_command)))
    application.add_handler(CommandHandler("admin_user", _audit_handler("admin_user", admin_command)))
    application.add_handler(CommandHandler("admin_subscription_fix", _audit_handler("admin_subscription_fix", admin_command)))
    application.add_handler(CommandHandler("admin_signal_lookup", _audit_handler("admin_signal_lookup", admin_command)))
    application.add_handler(CommandHandler("admin_feedback", _audit_handler("admin_feedback", admin_command)))
    application.add_handler(CommandHandler("assets", _audit_handler("assets", assets_command)))
    # Backward compatible alias

    # Adaptive owner controls are optional to Telegram core readiness. A broken
    # adaptive import must not remove callback handlers or every other command.
    try:
        from .adaptive_commands import (
            research_command,
            adaptive_status_command,
            adaptive_pause_command,
            adaptive_resume_command,
            adaptive_promote_command,
            adaptive_suspend_command,
            adaptive_rollback_command,
        )
        application.add_handler(CommandHandler("adaptive_status", _audit_handler("adaptive_status", adaptive_status_command)))
        application.add_handler(CommandHandler("research", _audit_handler("research", research_command)))
        application.add_handler(CommandHandler("adaptive_pause", _audit_handler("adaptive_pause", adaptive_pause_command)))
        application.add_handler(CommandHandler("adaptive_resume", _audit_handler("adaptive_resume", adaptive_resume_command)))
        application.add_handler(CommandHandler("adaptive_promote", _audit_handler("adaptive_promote", adaptive_promote_command)))
        application.add_handler(CommandHandler("adaptive_suspend", _audit_handler("adaptive_suspend", adaptive_suspend_command)))
        application.add_handler(CommandHandler("adaptive_rollback", _audit_handler("adaptive_rollback", adaptive_rollback_command)))
    except Exception as adaptive_command_error:
        logger.exception(
            "[bot] adaptive owner commands unavailable; continuing with core callbacks: %s",
            adaptive_command_error,
        )

    # Hidden owner-only commands (silent for non-owners)
    application.add_handler(CommandHandler("unlock", _audit_handler("unlock", unlock)))
    application.add_handler(CommandHandler("dev_pause", _audit_handler("dev_pause", dev_pause)))
    application.add_handler(CommandHandler("dev_resume", _audit_handler("dev_resume", dev_resume)))
    application.add_handler(CommandHandler("dev_force_signal", _audit_handler("dev_force_signal", dev_force_signal)))
    application.add_handler(CommandHandler("force_signal", _audit_handler("force_signal", dev_force_signal)))
    application.add_handler(CommandHandler("dev_invalidate", _audit_handler("dev_invalidate", dev_invalidate)))
    application.add_handler(CommandHandler("owner_users", _audit_handler("owner_users", owner_users)))
    application.add_handler(CommandHandler("owner_revenue", _audit_handler("owner_revenue", owner_revenue)))
    application.add_handler(CommandHandler("correct_signal", _audit_handler("correct_signal", correct_signal)))
    application.add_handler(CommandHandler("provider_status", _audit_handler("provider_status", provider_status_command)))
    application.add_handler(CommandHandler("qa_report", _audit_handler("qa_report", qa_report_command)))
    application.add_handler(CommandHandler("broadcast", _audit_handler("broadcast", broadcast_command)))
    application.add_handler(CommandHandler("performance_rebuild", _audit_handler("performance_rebuild", performance_rebuild_command)))
    application.add_handler(CommandHandler("stale_tick_relabel", _audit_handler("stale_tick_relabel", stale_tick_relabel_command)))
    application.add_handler(CommandHandler("delivery_latency", _audit_handler("delivery_latency", delivery_latency_command)))
    application.add_handler(CommandHandler("edge", _audit_handler("edge", edge_command)))
    application.add_handler(CommandHandler("funnel", _audit_handler("funnel", funnel_command)))
    application.add_handler(CommandHandler("why_no_signals", _audit_handler("why_no_signals", funnel_command)))
    application.add_handler(CommandHandler("verify_email_campaign", _audit_handler("verify_email_campaign", verify_email_campaign_command)))
    application.add_handler(CommandHandler("ml_status", _audit_handler("ml_status", ml_status_command)))
    from signalrank_telegram.owner_commands import ml_retrain_command
    application.add_handler(CommandHandler("ml_retrain", _audit_handler("ml_retrain", ml_retrain_command)))
    application.add_handler(CommandHandler("performance_audit", _audit_handler("performance_audit", performance_audit_command)))
    application.add_handler(CommandHandler("outcome_rebuild", _audit_handler("outcome_rebuild", outcome_rebuild_command)))
    application.add_handler(CommandHandler("outcome_audit", _audit_handler("outcome_audit", outcome_audit_command)))
    application.add_handler(CommandHandler("dedup_audit", _audit_handler("dedup_audit", dedup_audit_command)))
    application.add_handler(CommandHandler("notification_audit", _audit_handler("notification_audit", notification_audit_command)))
    application.add_handler(CommandHandler("paper_audit", _audit_handler("paper_audit", paper_audit_command)))
    application.add_handler(CommandHandler("queue_status", _audit_handler("queue_status", queue_status_command)))
    application.add_handler(CommandHandler("queue_replay", _audit_handler("queue_replay", queue_replay_command)))
    application.add_handler(CommandHandler("dead_letter_status", _audit_handler("dead_letter_status", dead_letter_status_command)))
    application.add_handler(CommandHandler("dead_letter_replay", _audit_handler("dead_letter_replay", dead_letter_replay_command)))
    application.add_handler(CommandHandler("ledger_audit", _audit_handler("ledger_audit", ledger_audit_command)))
    application.add_handler(CommandHandler("payment_reconcile", _audit_handler("payment_reconcile", payment_reconcile_command)))
    application.add_handler(CommandHandler("system_health", _audit_handler("system_health", system_health_command)))
    application.add_handler(CommandHandler("release_status", _audit_handler("release_status", release_status_command)))
    application.add_handler(CommandHandler("ml_candidate", _audit_handler("ml_candidate", ml_candidate_command)))
    application.add_handler(CommandHandler("ml_candidate_promote", _audit_handler("ml_candidate_promote", ml_candidate_promote_command)))
    application.add_handler(CommandHandler("kill_switch", _audit_handler("kill_switch", kill_switch_command)))
    from .commands import version_command
    application.add_handler(CommandHandler("version", _audit_handler("version", version_command)))

    # MT5 commands (Premium+)
    from .commands import (
        mt5_link_command, mt5_status_command, verifybroker_command,
        setlot_command, setrisk_command, setwebhook_command, drawdown_command, tiers_command,
        mystats_command, referral_command, execution_command, build_connect_broker_conversation,
        cancel_command,
    )
    application.add_handler(CommandHandler("mt5_link", _audit_handler("mt5_link", mt5_link_command)))
    application.add_handler(CommandHandler("connect_broker", _audit_handler("connect_broker", mt5_link_command)))
    # Aliases for users who type "/mt5link" or "/mt5 ..." by habit
    application.add_handler(CommandHandler("mt5link", _audit_handler("mt5link", mt5_link_command)))
    application.add_handler(CommandHandler("mt5", _audit_handler("mt5", mt5_link_command)))
    application.add_handler(CommandHandler("mt5_status", _audit_handler("mt5_status", mt5_status_command)))
    application.add_handler(CommandHandler("verifybroker", _audit_handler("verifybroker", verifybroker_command)))
    application.add_handler(CommandHandler("setlot", _audit_handler("setlot", setlot_command)))
    application.add_handler(CommandHandler("setrisk", _audit_handler("setrisk", setrisk_command)))
    application.add_handler(CommandHandler("setwebhook", _audit_handler("setwebhook", setwebhook_command)))
    application.add_handler(CommandHandler("drawdown", _audit_handler("drawdown", drawdown_command)))
    application.add_handler(CommandHandler("execution", _audit_handler("execution", execution_command)))
    application.add_handler(CommandHandler("tiers", _audit_handler("tiers", tiers_command)))
    application.add_handler(CommandHandler("mystats", _audit_handler("mystats", mystats_command)))
    application.add_handler(CommandHandler("referral", _audit_handler("referral", referral_command)))
    application.add_handler(CommandHandler("cancel", _audit_handler("cancel", cancel_command)))

    # \u2500\u2500 New commands \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    from .commands import leaderboard_command
    application.add_handler(CommandHandler("leaderboard", _audit_handler("leaderboard", leaderboard_command)))

    application.add_handler(build_connect_broker_conversation())

    # \u2500\u2500 Immediate callback ACK guard \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    # Telegram requires callback queries to be answered quickly. Heavy DB or
    # delivery work can delay downstream handlers and make buttons look dead.
    # This group runs before every concrete callback handler and only ACKs/logs.
    try:
        from telegram.ext import CallbackQueryHandler as _CQH_fast_ack
        async def _fast_callback_ack(update, context):
            query = getattr(update, "callback_query", None)
            if query is None:
                return
            data = str(getattr(query, "data", "") or "")
            uid = getattr(getattr(update, "effective_user", None), "id", None)
            try:
                await query.answer()
                logger.info("[callback_ack] answered user=%s data=%s", uid, data[:64])
            except Exception as ack_err:
                logger.warning("[callback_ack] failed user=%s data=%s err=%s", uid, data[:64], ack_err)
        application.add_handler(_CQH_fast_ack(_fast_callback_ack, pattern=r".*", block=True), group=-100)
        logger.info("[bot] immediate callback ack guard registered group=-100")
    except Exception as _cb_ack_err:
        logger.warning("[bot] failed to register callback ack guard: %s", _cb_ack_err)

    # Subscription cancellation confirmation callbacks
    from .commands import cancel_confirm_callback, cancel_nevermind_callback
    from telegram.ext import CallbackQueryHandler as _CQH_cancel
    application.add_handler(_CQH_cancel(cancel_confirm_callback, pattern="^cancel_confirm$"))
    application.add_handler(_CQH_cancel(cancel_nevermind_callback, pattern="^cancel_nevermind$"))

    # \u2500\u2500 Terms gate callbacks (/start disclaimer) \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    from telegram.ext import CallbackQueryHandler as _CQH_terms
    application.add_handler(_CQH_terms(agree_terms_callback, pattern="^agree_terms$"))
    application.add_handler(_CQH_terms(decline_terms_callback, pattern="^decline_terms$"))

    # \u2500\u2500 VIP waitlist join callback (/upgrade when full) \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    from telegram.ext import CallbackQueryHandler as _CQH_vip
    application.add_handler(_CQH_vip(vip_waitlist_join_callback, pattern="^vip_waitlist_join$"))

    # \u2500\u2500 Help pagination callbacks (/help) \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    from .commands import help_page_callback
    from telegram.ext import CallbackQueryHandler as _CQH_help
    application.add_handler(_CQH_help(help_page_callback, pattern=r"^help_page_[1-5]$"))

    # \u2500\u2500 Help/Navigation buttons \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    from .commands import button_click_handler
    from telegram.ext import CallbackQueryHandler as _CQH_nav
    application.add_handler(_CQH_nav(button_click_handler, pattern=r"^(nav_.*|timezone_.*|trade_now.*|mt5_link_guide|mt5_settings|advanced_portfolio|locked_.*|admin_.*|vip_sold_out)$"))

    # \u2500\u2500 Admin commands (OWNER/ADMIN only, silent for others) \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    # NOTE: All admin commands imported at module level; see imports near top of file.
    application.add_handler(CommandHandler("admin", _audit_handler("admin", admin_command)))
    application.add_handler(CommandHandler("admin_dashboard", _audit_handler("admin_dashboard", admin_dashboard)))
    application.add_handler(CommandHandler("admin_broadcast", _audit_handler("admin_broadcast", admin_broadcast_command)))
    application.add_handler(CommandHandler("force_market_scan", _audit_handler("force_market_scan", force_market_scan_command)))
    application.add_handler(CommandHandler("blast_terms", _audit_handler("blast_terms", blast_terms_command)))

    # NOTE: Commands are intentionally registered once above. Avoid duplicate
    # add_handler calls, which can execute the same command twice per update.

    # Lightweight command registry audit to catch missing handlers.
    try:
        from telegram.ext import CommandHandler as _CH, ConversationHandler as _Conv
        from signalrank_telegram.command_access import COMMAND_TIERS

        def _extract_commands(_handler) -> list[str]:
            if isinstance(_handler, _CH):
                return [str(c).lstrip("/") for c in (_handler.commands or [])]
            if isinstance(_handler, _Conv):
                cmds: list[str] = []
                for _ep in (_handler.entry_points or []):
                    if isinstance(_ep, _CH):
                        cmds.extend([str(c).lstrip("/") for c in (_ep.commands or [])])
                return cmds
            return []

        _registered: set[str] = set()
        _handlers_map = getattr(application, "handlers", {}) or {}
        if isinstance(_handlers_map, dict):
            for _lst in _handlers_map.values():
                for _h in (_lst or []):
                    _registered.update(_extract_commands(_h))

        _expected = set(COMMAND_TIERS.keys())
        _missing = sorted(_expected - _registered)
        _extras = sorted(_registered - _expected)
        if _missing:
            logger.warning("[bot] command registry mismatch: missing=%s", _missing)
        if _extras:
            logger.info("[bot] command registry extras=%s", _extras)
    except Exception as _cmd_audit_err:
        logger.debug("[bot] command registry audit skipped: %s", _cmd_audit_err)

    # \U0001F4CA Signal engagement reactions (\U0001F525 Taking It / \U0001F440 Watching)
    from telegram.ext import CallbackQueryHandler as _CQH
    async def _signal_reaction_callback(update, context):
        query = update.callback_query
        user_id = update.effective_user.id if update.effective_user else None
        if user_id is None:
            return
        try:
            # Callback data: signal_reaction_<signal_id>|<reaction>
            data = (query.data or "").replace("signal_reaction_", "", 1)
            signal_id_str, reaction = data.split("|", 1)
            signal_id = str(signal_id_str).strip()
            if reaction not in ("taking_it", "watching"):
                await query.answer("Invalid reaction.", show_alert=False)
                return
        except Exception:
            return
        try:
            from db.session import get_session as _gs
            from db.models import SignalEngagement
            from db.pg_features import get_or_create_user
            from sqlalchemy import select
            async with _gs() as session:
                user = await get_or_create_user(session, telegram_user_id=int(user_id))
                existing = (await session.execute(
                    select(SignalEngagement).where(
                        SignalEngagement.user_id == user.id,
                        SignalEngagement.signal_id == signal_id,
                    )
                )).scalar_one_or_none()
                if existing:
                    existing.reaction = reaction
                else:
                    session.add(SignalEngagement(
                        user_id=user.id,
                        signal_id=signal_id,
                        reaction=reaction,
                    ))
                await session.commit()
            signal_payload = await _load_signal_payload(signal_id)
            counts = await _load_signal_engagement_counts(signal_id)
            try:
                await query.edit_message_reply_markup(
                    reply_markup=_build_signal_keyboard(signal_id, signal=signal_payload, counts=counts)
                )
            except Exception as markup_exc:
                if "message is not modified" not in str(markup_exc).lower():
                    logger.debug(f"[engagement] reply markup refresh failed: {markup_exc}")
            try:
                await _refresh_signal_keyboards_for_all_recipients(signal_id, context.bot)
            except Exception as refresh_exc:
                logger.debug(f"[engagement] global keyboard refresh failed: {refresh_exc}")
            emoji = "\U0001F525" if reaction == "taking_it" else "\U0001F440"
            await query.answer(f"{emoji} Noted!", show_alert=False)
        except Exception as exc:
            logger.debug(f"[engagement] reaction save failed: {exc}")

    application.add_handler(_CQH(_signal_reaction_callback, pattern=r"^signal_reaction_"))

    async def _signal_monitor_callback(update, context):
        query = update.callback_query
        user_id = update.effective_user.id if update.effective_user else None
        chat_id = update.effective_chat.id if update.effective_chat else None
        if user_id is None or chat_id is None:
            await query.answer()
            return
        try:
            from core.tier_policy import evaluate_button_access
            from services.upgrade_intents import schedule_upgrade_intent
            from signalrank_telegram.access import resolve_user_tier

            monitor_tier = (resolve_user_tier(int(user_id)) or "FREE").upper()
            monitor_decision = evaluate_button_access("monitor_signal", monitor_tier)
            if not monitor_decision.allowed:
                schedule_upgrade_intent(
                    int(user_id),
                    monitor_decision,
                    action="monitor_signal",
                    source="telegram_button",
                )
                await query.answer("Lifecycle monitoring requires Premium.", show_alert=False)
                await context.bot.send_message(chat_id=int(chat_id), text=monitor_decision.reason)
                return
        except Exception as tier_exc:
            logger.debug("[monitor] tier check failed closed: %s", tier_exc)
            await query.answer("Unable to verify monitor access right now.", show_alert=True)
            return
        signal_ref = (query.data or "").replace("monitor_signal_", "", 1).strip()
        if not signal_ref:
            await query.answer("No signal selected.", show_alert=True)
            return
        try:
            await query.answer("Refreshing monitor\u2026", show_alert=False)
        except Exception:
            pass
        try:
            resolved_payload = await _load_signal_payload(signal_ref, telegram_user_id=int(user_id))
            if not resolved_payload:
                await context.bot.send_message(
                    chat_id=int(chat_id),
                    text="❌ Monitor unavailable. This signal was not found in your confirmed deliveries.",
                )
                return
            signal_id = str(resolved_payload.get("signal_id") or signal_ref)
            try:
                from engine.realtime_outcome_tracker import reconcile_signal_now

                reconcile_timeout = max(
                    2.0,
                    float(os.getenv("MONITOR_RECONCILE_TIMEOUT_SECONDS", "8") or 8),
                )
                reconciled = await asyncio.wait_for(
                    reconcile_signal_now(signal_id),
                    timeout=reconcile_timeout,
                )
                logger.info(
                    "[monitor] interactive reconciliation signal=%s trusted_quote=%s",
                    signal_id[:16],
                    reconciled,
                )
            except Exception as reconcile_exc:
                logger.info(
                    "[monitor] interactive reconciliation deferred signal=%s err=%s",
                    signal_id[:16],
                    reconcile_exc,
                )
            text, is_active, expires_at = await _build_monitor_snapshot(
                signal_id,
                telegram_user_id=int(user_id),
                signal_payload=resolved_payload,
            )
            from db.session import get_session as _gs_mon
            from db.models import RuntimeState
            from sqlalchemy import select

            runtime_key = f"monitor:{int(user_id)}:{signal_id}"
            message_id = None
            async with _gs_mon(
                priority="interactive",
                label="telegram.monitor.runtime_read",
                timeout_seconds=max(2.0, float(os.getenv("MONITOR_DB_TIMEOUT_SECONDS", "6") or 6)),
            ) as session:
                state_row = (
                    await session.execute(
                        select(RuntimeState).where(RuntimeState.key == runtime_key).limit(1)
                    )
                ).scalar_one_or_none()
                if state_row is not None:
                    try:
                        message_id = int((state_row.value or {}).get("message_id") or 0)
                    except Exception:
                        message_id = None
                await session.commit()

            if message_id:
                try:
                    await context.bot.edit_message_text(
                        chat_id=int(chat_id),
                        message_id=int(message_id),
                        text=text,
                        parse_mode="HTML",
                        reply_markup=_build_monitor_keyboard(signal_id),
                    )
                except Exception as exc:
                    err = str(exc).lower()
                    if "message is not modified" in err:
                        # Keep the tracked message; no need to send a duplicate.
                        pass
                    elif any(
                        token in err
                        for token in (
                            "message to edit not found",
                            "chat not found",
                            "bot was blocked",
                            "message can't be edited",
                        )
                    ):
                        # Original monitor message is no longer editable; recreate once.
                        message_id = None
                    else:
                        # A refresh button must always produce visible feedback. If
                        # Telegram cannot edit the tracked card, create a replacement
                        # and atomically repoint RuntimeState instead of silently
                        # leaving the old snapshot on screen.
                        logger.warning("[monitor] edit failed; recreating signal=%s err=%s", signal_id[:16], exc)
                        message_id = None

            if not message_id:
                monitor_msg = await context.bot.send_message(
                    chat_id=int(chat_id),
                    text=text,
                    parse_mode="HTML",
                    reply_markup=_build_monitor_keyboard(signal_id),
                    reply_to_message_id=int(getattr(getattr(query, "message", None), "message_id", 0) or 0) or None,
                    allow_sending_without_reply=True,
                    disable_notification=False,
                )
                message_id = int(monitor_msg.message_id)

            async with _gs_mon(
                priority="interactive",
                label="telegram.monitor.runtime_write",
                timeout_seconds=max(2.0, float(os.getenv("MONITOR_DB_TIMEOUT_SECONDS", "6") or 6)),
            ) as session:
                state_row = (
                    await session.execute(
                        select(RuntimeState).where(RuntimeState.key == runtime_key).limit(1)
                    )
                ).scalar_one_or_none()
                if state_row is None:
                    state_row = RuntimeState(key=runtime_key, value={})
                    session.add(state_row)
                state_row.value = {
                    "telegram_user_id": int(user_id),
                    "chat_id": int(chat_id),
                    "message_id": int(message_id),
                    "signal_id": str(signal_id),
                }
                state_row.expires_at = expires_at
                state_row.updated_at = now_utc_naive()
                await session.commit()

            logger.info(
                "[monitor_refresh_ok] user=%s signal=%s chat_id=%s message_id=%s active=%s",
                user_id, signal_id[:16], chat_id, message_id, is_active,
            )

            if not is_active:
                try:
                    await query.answer("Monitor captured final status.", show_alert=False)
                except Exception:
                    pass
        except Exception as exc:
            logger.warning("[monitor] callback failed user=%s ref=%s err=%s", user_id, signal_ref, exc)
            try:
                await context.bot.send_message(
                    chat_id=int(chat_id),
                    text="\u26A0\uFE0F Monitor refresh failed temporarily. The signal is still tracked; tap Refresh again.",
                    reply_markup=_build_monitor_keyboard(signal_ref),
                    disable_notification=False,
                )
            except Exception:
                pass

    async def _signal_monitoring_action_callback(update, context):
        """Apply one recipient Continue/Stop choice without closing the global signal."""
        query = update.callback_query
        await query.answer("Saving monitoring choice...", show_alert=False)
        data = str(query.data or "")
        parts = data.split("_", 3)
        if len(parts) != 4:
            await query.answer("Invalid monitoring action.", show_alert=True)
            return
        _prefix, action, stage_raw, reference = parts
        user_id = int(update.effective_user.id)
        try:
            stage = int(stage_raw)
            from core.signal_identity import public_signal_id
            from db.session import get_session
            from db.signal_reference import resolve_signal_reference
            from services.user_signal_monitoring import apply_monitoring_action

            async with get_session(
                priority="interactive",
                label="monitoring_action",
                timeout_seconds=12,
            ) as session:
                resolved = await resolve_signal_reference(
                    session,
                    reference,
                    telegram_user_id=user_id,
                    require_delivery_proof=True,
                )
                signal_id = str(resolved.signal.signal_id)
                result = await apply_monitoring_action(
                    session,
                    telegram_user_id=user_id,
                    signal_id=signal_id,
                    action=action,
                    stage=stage,
                    idempotency_key=f"monitor:{user_id}:{signal_id}:{action}:{stage}",
                )
                display_id = public_signal_id(resolved.signal)
                await session.commit()

            messages = {
                "stopped": f"Monitoring stopped at TP{stage}.",
                "already_stopped": f"Monitoring was already stopped at TP{stage}.",
                "continued": "Monitoring will continue automatically.",
                "already_continuing": "Monitoring is already continuing automatically.",
                "already_closed": "This signal is already closed; its final outcome is unchanged.",
            }
            text = (
                f"{messages.get(result.result, 'Monitoring preference saved.')}\n"
                f"\U0001F4CC Signal ID: {display_id}"
            )
            await context.bot.send_message(
                chat_id=int(query.message.chat_id),
                text=text,
                reply_to_message_id=int(query.message.message_id),
                allow_sending_without_reply=True,
                disable_notification=False,
            )
            logger.info(
                "[monitoring_action] user=%s signal=%s display_id=%s action=%s stage=%s result=%s duplicate=%s",
                user_id, signal_id, display_id, action, stage, result.result, result.duplicate,
            )
        except Exception as exc:
            logger.warning(
                "[monitoring_action_failed] user=%s ref=%s action=%s error=%s",
                user_id, reference, action, type(exc).__name__,
            )
            await context.bot.send_message(
                chat_id=int(query.message.chat_id),
                text="Could not save that monitoring choice. Use the latest signal message and retry.",
                disable_notification=False,
            )

    application.add_handler(_CQH(_signal_monitoring_action_callback, pattern=r"^sigmon_(?:continue|stop)_[12]_"))
    application.add_handler(_CQH(_signal_monitor_callback, pattern=r"^monitor_signal_"))

    # Execution preflight is VIP-only. Actual execution remains safety-gated.
    # Callback data: mt5_trade_<signal_id>|<asset>|<direction>|<entry>|<sl>|<tp>
    async def _mt5_trade_callback(update, context):
        query = update.callback_query
        user_id = update.effective_user.id if update.effective_user else None
        if user_id is None:
            await query.answer()
            return

        # \u2500\u2500 Tier gate: FREE users see an upsell paywall \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
        _ut = "FREE"
        try:
            from core.tier_policy import evaluate_button_access
            from signalrank_telegram.access import resolve_user_tier
            _ut = (resolve_user_tier(int(user_id)) or "FREE").upper()
            _decision = evaluate_button_access("mt5_trade", _ut)
            if not _decision.allowed:
                try:
                    from services.upgrade_intents import schedule_upgrade_intent
                    schedule_upgrade_intent(
                        int(user_id), _decision, action="mt5_trade", source="telegram_button"
                    )
                except Exception:
                    pass
                await query.answer("\U0001F512 VIP execution preflight required", show_alert=False)
                await context.bot.send_message(
                    chat_id=update.effective_chat.id,
                    text=_decision.reason,
                )
                return
        except Exception as _te:
            logger.debug("[mt5] tier check error: %s", _te)

        await query.answer()
        try:
            raw = (query.data or "").replace("mt5_trade_", "", 1).strip()
            signal_id = ""
            asset = ""
            direction = ""
            entry = 0.0
            sl = 0.0
            tp = 0.0
            payload: dict = {}

            # Backward-compatible parser (legacy payload with all fields)
            if "|" in raw:
                parts = raw.split("|")
                signal_id, asset, direction = parts[0], parts[1], parts[2]
                entry, sl, tp = float(parts[3]), float(parts[4]), float(parts[5])
                payload = await _load_signal_payload(signal_id, telegram_user_id=int(user_id)) or {}
            else:
                # Compact payload: mt5_trade_<signal_id>
                signal_id = raw
                payload = await _load_signal_payload(signal_id, telegram_user_id=int(user_id))
                if not payload:
                    await query.edit_message_text("\u274C Signal data unavailable for this trade.")
                    return
                asset = str(payload.get("asset") or "").upper().strip()
                direction = str(payload.get("direction") or "").lower().strip()
                entry = float(payload.get("entry") or 0)
                sl = float(payload.get("stop_loss") or 0)
                tp = float(_first_take_profit(payload) or 0)

        except Exception:
            await query.edit_message_text("\u274C Invalid trade button data.")
            return

        # Validate that we actually have sl/tp (FREE signals have 0)
        if not sl or not tp:
            await query.edit_message_text(
                "\u26A0\uFE0F Trade data incomplete \u2014 stop-loss or take-profit is missing on this signal."
            )
            return

        try:
            from services.broker_account_selection import (
                consume_account_selection,
                create_account_selection_choices,
            )

            choices = await create_account_selection_choices(
                int(user_id),
                str(signal_id),
            )
            if not choices:
                await query.edit_message_text(
                    "⚠️ No verified execution-enabled trading account is available. "
                    "Open /execution to connect, verify, configure and enable an account first."
                )
                return
            if len(choices) > 1:
                from telegram import InlineKeyboardButton, InlineKeyboardMarkup

                buttons = [
                    [
                        InlineKeyboardButton(
                            str(choice["label"]),
                            callback_data=f"broker_pick_{choice['token']}",
                        )
                    ]
                    for choice in choices
                ]
                await query.edit_message_text(
                    "🏦 <b>Choose the trading account for this signal</b>\n\n"
                    "Risk, prop rules and execution permission are evaluated separately "
                    "for the selected account.",
                    parse_mode="HTML",
                    reply_markup=InlineKeyboardMarkup(buttons),
                )
                return

            selection = await consume_account_selection(
                str(choices[0]["token"]),
                telegram_user_id=int(user_id),
            )
            selected_signal = {
                **dict(payload or {}),
                "signal_id": str(signal_id),
                "asset": str(asset),
                "direction": str(direction),
                "entry": float(entry),
                "stop_loss": float(sl),
                "take_profit": [float(tp)],
                "source": "telegram_manual_confirmed",
            }
            selected_platform = str(selection.get("platform") or "").lower()
            if selected_platform == "bybit":
                from services.bybit_signal_router import route_signal_to_bybit

                routed = await route_signal_to_bybit(
                    selected_signal,
                    int(user_id),
                    execution_mode="manual_confirmed",
                    connection_id=str(selection["connection_id"]),
                )
            elif selected_platform in {"mt4", "mt5"}:
                from services.mt5_signal_router import route_signal_to_metatrader

                routed = await route_signal_to_metatrader(
                    selected_signal,
                    int(user_id),
                    platform=selected_platform,
                    execution_mode="manual_confirmed",
                    connection_id=str(selection["connection_id"]),
                )
            else:
                await query.edit_message_text("❌ That trading account provider is not executable.")
                return

            if routed.success:
                oid = str(routed.order_id or "")
                await query.edit_message_text(
                    (
                        "✅ <b>Trade Executed</b>\n\n"
                        f"🏦 {asset} {direction.upper()}\n"
                        f"📍 Requested entry: <code>{entry:.5f}</code>\n"
                        f"SL: <code>{sl}</code> | TP: <code>{tp}</code>\n"
                        f"🆔 Order: <code>{oid}</code>"
                    ),
                    parse_mode="HTML",
                )
                try:
                    await _send_message_with_retry(
                        context.bot,
                        chat_id=int(user_id),
                        text=(
                            "🧾 <b>Execution Receipt (MANUAL)</b>\n\n"
                            f"Asset: <b>{asset}</b>\n"
                            f"Order: <code>{oid}</code>\n"
                            f"Signal ID: <code>{signal_id}</code>"
                        ),
                        parse_mode="HTML",
                    )
                except Exception:
                    pass
            else:
                reason = str(routed.error or routed.message or "unknown")
                from signalrank_telegram.execution_messages import execution_failure_html
                await query.edit_message_text(
                    execution_failure_html(reason, asset=asset, mode="manual"),
                    parse_mode="HTML",
                )
        except Exception as exc:
            logger.exception("[mt5] manual confirmed execution failed")
            from signalrank_telegram.command_resilience import safe_command_error

            await query.edit_message_text(
                safe_command_error("MT5 execution failed.", exc),
            )

    application.add_handler(_CQH(_mt5_trade_callback, pattern=r"^mt5_trade_"))

    async def _broker_account_trade_callback(update, context):
        """Resolve one opaque account choice and execute the bound signal."""
        query = update.callback_query
        user_id = update.effective_user.id if update.effective_user else None
        if user_id is None:
            try:
                await query.answer()
            except Exception:
                pass
            return
        try:
            await query.answer("Checking account…", show_alert=False)
        except Exception:
            pass
        token = str(query.data or "").replace("broker_pick_", "", 1).strip()
        try:
            from services.broker_account_selection import consume_account_selection

            selection = await consume_account_selection(
                token,
                telegram_user_id=int(user_id),
            )
            signal_id = str(selection["signal_id"])
            payload = await _load_signal_payload(
                signal_id,
                telegram_user_id=int(user_id),
            )
            if not payload:
                await query.edit_message_text(
                    "❌ Signal data is no longer available in your confirmed deliveries."
                )
                return
            asset = str(payload.get("asset") or "").upper().strip()
            direction = str(payload.get("direction") or "").lower().strip()
            entry = float(payload.get("entry") or 0)
            sl = float(payload.get("stop_loss") or 0)
            tp = float(_first_take_profit(payload) or 0)
            if not asset or entry <= 0 or sl <= 0 or tp <= 0:
                await query.edit_message_text(
                    "⚠️ Trade data is incomplete for this signal."
                )
                return

            selected_signal = {
                **dict(payload),
                "signal_id": signal_id,
                "asset": asset,
                "direction": direction,
                "entry": entry,
                "stop_loss": sl,
                "take_profit": [tp],
                "source": "telegram_manual_confirmed_account_selected",
            }
            platform = str(selection.get("platform") or "").lower()
            if platform == "bybit":
                from services.bybit_signal_router import route_signal_to_bybit

                routed = await route_signal_to_bybit(
                    selected_signal,
                    int(user_id),
                    execution_mode="manual_confirmed",
                    connection_id=str(selection["connection_id"]),
                )
            elif platform in {"mt4", "mt5"}:
                from services.mt5_signal_router import route_signal_to_metatrader

                routed = await route_signal_to_metatrader(
                    selected_signal,
                    int(user_id),
                    platform=platform,
                    execution_mode="manual_confirmed",
                    connection_id=str(selection["connection_id"]),
                )
            else:
                await query.edit_message_text("❌ Unsupported trading account provider.")
                return

            if routed.success:
                await query.edit_message_text(
                    (
                        "✅ <b>Trade Executed</b>\n\n"
                        f"🏦 Account: <b>{html.escape(str(selection.get('label') or platform.upper()))}</b>\n"
                        f"Asset: <b>{html.escape(asset)}</b> {html.escape(direction.upper())}\n"
                        f"Order: <code>{html.escape(str(routed.order_id or ''))}</code>\n"
                        f"Signal: <code>{html.escape(signal_id)}</code>"
                    ),
                    parse_mode="HTML",
                )
            else:
                from signalrank_telegram.execution_messages import execution_failure_html

                reason = str(routed.error or routed.message or "execution_blocked")
                await query.edit_message_text(
                    execution_failure_html(reason, asset=asset, mode="manual"),
                    parse_mode="HTML",
                )
        except PermissionError as exc:
            await query.edit_message_text(
                "⚠️ That account-selection button expired or is no longer valid. "
                "Open /signals and choose Trade Now again."
            )
            logger.info("[broker_pick] rejected user=%s reason=%s", user_id, exc)
        except Exception as exc:
            logger.exception("[broker_pick] account-selected execution failed")
            from signalrank_telegram.command_resilience import safe_command_error

            await query.edit_message_text(
                safe_command_error("Broker execution failed.", exc),
            )

    application.add_handler(
        _CQH(_broker_account_trade_callback, pattern=r"^broker_pick_")
    )

    # \U0001F517 Open latest active signal message for this signal
    async def _open_signal_callback(update, context):
        query = update.callback_query
        raw = (query.data or "").replace("open_signal_", "", 1).strip()
        uid = int(getattr(getattr(update, "effective_user", None), "id", 0) or 0)
        chat_id = int(getattr(getattr(update, "effective_chat", None), "id", 0) or 0)
        if chat_id <= 0:
            try:
                chat_id = int(query.message.chat_id)
            except Exception:
                chat_id = uid
        try:
            await query.answer("Opening signal…", show_alert=False)
        except Exception:
            pass
        if not raw or uid <= 0 or chat_id <= 0:
            try:
                await context.bot.send_message(
                    chat_id=chat_id or uid,
                    text="⚠️ Signal reference missing. Use /signals to open a current signal.",
                    disable_notification=False,
                )
            except Exception:
                pass
            return

        try:
            reply_to = int(getattr(getattr(query, "message", None), "message_id", 0) or 0) or None
            message = await _send_signal_card_for_user(
                context.bot,
                chat_id=int(chat_id),
                telegram_user_id=int(uid),
                signal_ref=str(raw),
                reply_to_message_id=reply_to,
            )
            if message is None:
                await context.bot.send_message(
                    chat_id=int(chat_id),
                    text="❌ Signal not found in your confirmed deliveries. Use /signals for your latest signals.",
                    disable_notification=False,
                )
        except Exception as open_err:
            logger.warning("[open_signal] failed user=%s ref=%s err=%s", uid, raw[:16], open_err)
            try:
                await context.bot.send_message(
                    chat_id=int(chat_id),
                    text="⚠️ Could not open that signal right now. Use /signal <reference> or retry the button.",
                    disable_notification=False,
                )
            except Exception:
                pass

    application.add_handler(_CQH(_open_signal_callback, pattern=r"^open_signal_"))

    # \U0001F50D Check Outcome \u2014 resolve signal status and send a real response message.
    # The global fast-ACK guard already answers the callback instantly, so this
    # handler must not rely on a second popup answer. It replies/edits visibly.
    async def _check_outcome_callback(update, context):
        query = update.callback_query
        raw = (query.data or "").replace("check_outcome_", "", 1).strip()
        uid = int(getattr(getattr(update, "effective_user", None), "id", 0) or 0)
        if not raw:
            try:
                await query.message.reply_text("\u26A0\uFE0F No signal reference was found for that button.")
            except Exception:
                pass
            return
        try:
            import asyncio as _asyncio
            from engine.outcome_snapshots import (
                format_outcome_snapshot as _format_outcome_snapshot,
                read_cached_outcome_snapshot as _read_cached_outcome_snapshot,
            )

            # Resolve compact references to the canonical UUID and enforce that
            # non-privileged users may inspect only Telegram-confirmed deliveries
            # belonging to their own account.
            _resolved = await _load_signal_payload(raw, telegram_user_id=uid)
            if _resolved is None:
                await query.message.reply_text(
                    f"❌ Signal <code>{html.escape(raw)}</code> was not found in your confirmed deliveries. "
                    "Use /signals to open a current signal.",
                    parse_mode="HTML",
                )
                return
            _canonical_ref = str(_resolved.get("signal_id") or raw).strip()

            # Read-through reconciliation makes this button authoritative rather
            # than a passive DB lookup. A missed worker cycle is repaired before
            # the user is shown an "active / not reached" response.
            _reconciled = False
            try:
                from engine.realtime_outcome_tracker import reconcile_signal_now

                _reconcile_timeout = max(
                    2.0,
                    float(os.getenv("CHECK_OUTCOME_RECONCILE_TIMEOUT_SECONDS", "8") or 8),
                )
                _reconciled = await _asyncio.wait_for(
                    reconcile_signal_now(_canonical_ref),
                    timeout=_reconcile_timeout,
                )
            except Exception as _reconcile_err:
                logger.info(
                    "[check_outcome] reconcile deferred user=%s ref=%s err=%s",
                    uid,
                    _canonical_ref[:16],
                    _reconcile_err,
                )

            _snapshot_timeout = max(
                0.1,
                float(os.getenv("CHECK_OUTCOME_SNAPSHOT_TIMEOUT_SECONDS", "0.75") or 0.75),
            )
            try:
                _snapshot = await _asyncio.wait_for(
                    _read_cached_outcome_snapshot(_canonical_ref),
                    timeout=_snapshot_timeout,
                )
            except Exception:
                _snapshot = None
            if _snapshot is not None and (
                _reconciled
                or not _snapshot.is_stale(
                    max_age_seconds=max(
                        5.0,
                        float(os.getenv("CHECK_OUTCOME_MAX_SNAPSHOT_AGE_SECONDS", "30") or 30),
                    )
                )
            ):
                logger.info(
                    "[check_outcome] user=%s ref=%s snapshot_hit=true reconciled=%s state=%s tp=%s",
                    uid,
                    _canonical_ref[:16],
                    _reconciled,
                    _snapshot.state,
                    _snapshot.highest_tp_hit,
                )
                await query.message.reply_text(
                    _format_outcome_snapshot(_snapshot),
                    parse_mode="HTML",
                )
                return

            from db.session import get_session as _gs_oc
            from db.models import Signal as _Sig, Outcome as _Out, SignalLifecycle as _Life
            from sqlalchemy import select as _sel_oc

            async def _load_outcome():
                from db.session import DBPriority as _DBP_OC
                async with _gs_oc(priority=_DBP_OC.INTERACTIVE, label="telegram.check_outcome", timeout=timeout_s) as _s:
                    _ref = _canonical_ref
                    sig_stmt = _sel_oc(_Sig).where(_Sig.signal_id == _ref)
                    sig_row = (await _s.execute(sig_stmt.order_by(_Sig.created_at.desc()).limit(1))).scalar_one_or_none()
                    out_row = None
                    life_row = None
                    if sig_row is not None:
                        sid = str(getattr(sig_row, "signal_id", "") or "")
                        out_row = (await _s.execute(_sel_oc(_Out).where(_Out.signal_id == sid).limit(1))).scalar_one_or_none()
                        try:
                            life_row = (await _s.execute(_sel_oc(_Life).where(_Life.signal_id == sid).limit(1))).scalar_one_or_none()
                        except Exception:
                            life_row = None
                    await _s.commit()
                    return sig_row, out_row, life_row

            timeout_s = max(2.0, float(os.getenv("CHECK_OUTCOME_DB_TIMEOUT_SECONDS", "6") or 6))
            sig_row, out_row, life_row = await _asyncio.wait_for(_load_outcome(), timeout=timeout_s)

            if sig_row is None:
                msg = f"\u274C Signal <code>{raw}</code> was not found. It may be too old or only a compact reference."
            else:
                asset = getattr(sig_row, 'asset', '?')
                direction = str(getattr(sig_row, 'direction', '?')).upper()
                score = float(getattr(sig_row, 'score', 0) or 0)
                expired = bool(getattr(sig_row, 'expired', False))
                created = getattr(sig_row, 'created_at', None)
                age_str = ""
                if created:
                    try:
                        from datetime import datetime, timezone
                        _c = created.replace(tzinfo=timezone.utc) if created.tzinfo is None else created
                        _mins = int((datetime.now(timezone.utc) - _c).total_seconds() / 60)
                        age_str = f"\n\u23F3 Age: {_mins}m"
                    except Exception:
                        pass
                if out_row:
                    outcome = str(getattr(out_row, 'status', 'unknown')).upper()
                    emoji = "\u2705" if outcome.startswith("TP") else ("\U0001F6D1" if outcome == "SL" else "\u2139\uFE0F")
                    pnl = getattr(out_row, "pnl_pct", None)
                    pnl_txt = f"\n\U0001F4C8 PnL: {float(pnl):+.2f}%" if pnl is not None else ""
                    msg = f"{emoji} <b>Outcome</b>\nAsset: <b>{asset}</b>\nDirection: <b>{direction}</b>\nStatus: <b>{outcome}</b>\nScore: {score:.1f}%{pnl_txt}{age_str}"
                elif life_row is not None:
                    state_txt = str(getattr(life_row, "state", "ACTIVE") or "ACTIVE").replace("_", " ").title()
                    last_price = getattr(life_row, "last_price", None)
                    lp_txt = f"\nLast price: <code>{float(last_price):.6g}</code>" if last_price is not None else ""
                    msg = f"\U0001F7E2 <b>Signal Status</b>\nAsset: <b>{asset}</b>\nDirection: <b>{direction}</b>\nState: <b>{state_txt}</b>\nScore: {score:.1f}%{lp_txt}{age_str}"
                elif expired:
                    msg = f"\u23F0 <b>Signal Expired</b>\nAsset: <b>{asset}</b>\nDirection: <b>{direction}</b>{age_str}"
                else:
                    msg = f"\U0001F7E2 <b>Signal Active</b>\nAsset: <b>{asset}</b>\nDirection: <b>{direction}</b>\nOutcome: not reached yet\nScore: {score:.1f}%{age_str}"
            logger.info("[check_outcome] user=%s ref=%s ok=%s", uid, raw[:16], sig_row is not None)
            await query.message.reply_text(msg, parse_mode="HTML")
        except Exception as _oc_err:
            logger.warning("[check_outcome] failed user=%s ref=%s err=%s", uid, raw[:16], _oc_err)
            try:
                cached_snapshot = locals().get("_snapshot")
                if cached_snapshot is not None:
                    await query.message.reply_text(
                        _format_outcome_snapshot(cached_snapshot)
                        + "\n\n<i>Live refresh is temporarily busy; this is the latest persisted status.</i>",
                        parse_mode="HTML",
                    )
                else:
                    await query.message.reply_text(
                        "⚠️ Live refresh is temporarily busy. The signal card remains valid until a "
                        "TP, SL, expiry, or cancellation alert is confirmed. Tap Monitor again shortly."
                    )
            except Exception:
                pass

    application.add_handler(_CQH(_check_outcome_callback, pattern=r"^check_outcome_"))

    try:
        from .callback_handlers import create_global_callback_handler
        application.add_handler(create_global_callback_handler())
    except Exception as _global_cb_err:
        logger.warning("[bot] global callback fallback registration failed: %s", _global_cb_err)

    # True fallback: keep this after every concrete CommandHandler so it does
    # not shadow valid commands registered later in the setup flow.
    application.add_handler(MessageHandler(filters.LOCATION, _audit_handler("timezone_location", timezone_location_handler)))
    application.add_handler(MessageHandler(filters.Regex(r"^Keep UTC$"), _audit_handler("timezone_keep_utc", timezone_keep_utc_message_handler)))
    application.add_handler(MessageHandler(filters.COMMAND, _audit_handler("unknown_command", _handle_unknown_command)))

    # In webhook mode, handlers are now fully registered. Mark readiness here so
    # railway_main can begin processing updates while non-critical jobs continue
    # bootstrapping in this thread.
    _refresh_webhook_handlers_ready("post_handler_registration")

    def send_weekly_recap():
        user_ids = get_all_user_ids_compat()
        # Prefer Postgres-backed recap when configured
        from db.session import is_db_configured, get_session
        if is_db_configured():
            from db.pg_features import get_weekly_recap_stats

            async def _fetch(uid: int) -> dict:
                async with get_session() as session:
                    data = await get_weekly_recap_stats(session, int(uid))
                    await session.commit()
                    return data

            for user_id in user_ids:
                try:
                    stats = run_sync(_fetch(int(user_id)), timeout=30)
                except Exception:
                    stats = {"total": 0, "top_assets": [], "top_strategies": []}
                total = int(stats.get("total") or 0)
                if total <= 0:
                    recap_msg = (
                        "\U0001F4CA SignalRankAI Weekly Recap\n\n"
                        "No signals were sent to you this week.\n\n"
                        "Remember: No signals is sometimes better than bad signals.\n\n"
                        "Thank you for trading responsibly."
                    )
                else:
                    most_active = ", ".join(list(stats.get("top_assets") or [])[:2]) or "N/A"
                    best_strategy = ", ".join(list(stats.get("top_strategies") or [])[:1]) or "N/A"
                    recap_msg = (
                        "\U0001F4CA SignalRankAI Weekly Recap\n\n"
                        "Here\u2019s a quick overview of your past week:\n\n"
                        f"\u2022 Total signals delivered: {total}\n"
                        f"\u2022 Markets most active: {most_active}\n"
                        f"\u2022 Best-performing strategy: {best_strategy}\n\n"
                        "Market conditions can be mixed, so signal frequency is intentionally limited.\n\n"
                        "Thank you for trading responsibly."
                    )
                try:
                    _send_message_with_retry_sync(application.bot, chat_id=int(user_id), text=recap_msg)
                    try:
                        import asyncio
                        run_sync(asyncio.sleep(0.5))
                    except Exception:
                        pass
                except Exception as e:
                    logger.warning(f"[recap] Failed to send weekly recap to user {user_id}: {e}")
                    pass
            return

    # Initialize and schedule jobs
    def _send_outcome_notifications_owned():
        _cycle_started = time.monotonic()
        _cycle_outcomes = 0
        _cycle_recipients = 0
        _cycle_sent = 0
        _cycle_failed = 0
        _cycle_quiet_deferred = 0
        if not _env_bool("SEND_OUTCOME_NOTIFICATIONS_ENABLED", True):
            logger.info("[outcome_notify] disabled by env")
            return
        try:
            from db.session import critical_db_work_active
            if critical_db_work_active() and _env_bool("DB_BACKGROUND_JOBS_SKIP_WHEN_CRITICAL_ACTIVE", True):
                logger.info("[outcome_notify] deferred: interactive/critical DB work active")
                return
        except Exception:
            pass
        # Send outcome notifications only once per outcome (notified_at tracks this).
        # Fetches unnotified outcomes and sends them to all users who received the signal.
        # Once sent and marked as notified, the outcome will never be resent.
        try:
            from db.session import is_db_configured, get_session
            if not is_db_configured():
                return
            from db.pg_features import (
                list_unnotified_outcomes,
                list_delivery_recipients_for_signal,
                mark_outcome_notified,
                claim_outcome_notification_for_delivery,
                mark_outcome_notification_delivered,
                mark_outcome_notification_failed,
                get_alert_prefs,
            )
            from datetime import datetime
            _outcome_limit = max(1, min(50, int(os.getenv("OUTCOME_NOTIFICATION_MAX_OUTCOMES_PER_RUN", "5") or 5)))
            _outcome_budget_seconds = max(10.0, float(os.getenv("OUTCOME_NOTIFICATION_JOB_BUDGET_SECONDS", "45") or 20))
            # The budget governs delivery work, not the prerequisite DB snapshot.
            # Starting it before `_fetch()` caused every run to expire before the
            # first recipient whenever Postgres was briefly slow.
            _outcome_deadline = float("inf")

            async def _fetch() -> list[tuple[object, object, list[tuple[int, str, dict]]]]:
                # "Trade closed" messages are user-facing: read them in the critical lane
                # (background work is deferred whenever foreground work is busy; 10 Nov 2026).
                async with get_session(priority="critical", label="outcome_notify.pending",
                                       timeout_seconds=15.0) as session:
                    rows = await list_unnotified_outcomes(session, limit=_outcome_limit)
                    out = []
                    for oc, sig in rows:
                        recipients = await list_delivery_recipients_for_signal(session, str(sig.signal_id))
                        enriched: list[tuple[int, str, dict]] = []
                        for telegram_user_id, tier_at_send in recipients:
                            try:
                                prefs = await get_alert_prefs(session, int(telegram_user_id))
                            except Exception:
                                prefs = {"tp_sl_enabled": True, "quiet_start_hour": None, "quiet_end_hour": None}
                            enriched.append((int(telegram_user_id), str(tier_at_send), dict(prefs or {})))
                        out.append((oc, sig, enriched))
                    await session.commit()
                    return out

            try:
                pending = run_sync(_fetch(), timeout=60)
            except Exception as _pending_exc:
                if type(_pending_exc).__name__ in {"NoncriticalWriteDropped", "DatabaseWorkDeferred",
                                                   "AnalyticsWorkDeferred"}:
                    logger.info("[outcome_notify] pending snapshot deferred (DB busy); retrying next run")
                else:
                    logger.exception("[outcome_notify] pending snapshot failed")
                pending = []
            if not pending:
                logger.debug(
                    "[outcome_notify_cycle] pending=0 elapsed_ms=%s",
                    int((time.monotonic() - _cycle_started) * 1000),
                )
                return

            _outcome_deadline = time.monotonic() + _outcome_budget_seconds
            outcome_bot = Bot(token=_require_telegram_token())

            for oc, sig, recipients in pending:
                _cycle_outcomes += 1
                _cycle_recipients += len(recipients or [])
                if time.monotonic() >= _outcome_deadline:
                    logger.info("[outcome] job budget exhausted before next outcome; deferring remaining work")
                    break
                status = str(getattr(oc, 'status', '') or '').lower()
                ref = str(getattr(sig, 'signal_id', '') or '')
                # Shorten ref to 8 chars for display
                ref_short = ref[:8] if ref else 'unknown'
                r_multiple = getattr(oc, 'r_multiple', None)
                asset = str(getattr(sig, 'asset', '') or '')
                timeframe = str(getattr(sig, 'timeframe', '') or '')
                direction = str(getattr(sig, 'direction', '') or '')

                # Keep MT5 execution rows in sync with signal outcomes.
                # This powers drawdown guard and reconciliation logic.
                try:
                    from db.models import MT5Execution as _MT5Exec
                    from sqlalchemy import select as _sel, and_ as _and
                    from datetime import datetime, timezone

                    async def _sync_exec_rows() -> None:
                        async with get_session() as _sx:
                            _rows = (
                                await _sx.execute(
                                    _sel(_MT5Exec).where(
                                        _and(
                                            _MT5Exec.signal_id == str(ref),
                                            _MT5Exec.closed_at.is_(None),
                                        )
                                    )
                                )
                            ).scalars().all()
                            if not _rows:
                                await _sx.commit()
                                return

                            for _ex in _rows:
                                _entry = float(getattr(_ex, "entry_price", 0) or 0)
                                _sl = float(getattr(_ex, "stop_loss", 0) or 0)

                                if status == "sl":
                                    _risk = 0.0
                                    try:
                                        _risk = abs(((_entry - _sl) / _entry) * 100.0) if _entry else 0.0
                                    except Exception:
                                        _risk = abs(float(getattr(oc, "percent", 0) or 0))
                                    _ex.status = "sl"
                                    _ex.realized_pnl_pct = -abs(float(_risk or 0.0))
                                    _ex.closed_at = now_utc_naive()
                                elif status in {"tp3", "tp"}:
                                    _ex.status = "tp3"
                                    _ex.realized_pnl_pct = abs(float(getattr(oc, "percent", 0) or 0.0))
                                    _ex.closed_at = now_utc_naive()
                                elif status == "tp2":
                                    _ex.status = "tp2"
                                elif status in {"tp1", "partial_tp"}:
                                    _ex.status = "tp1"

                            await _sx.commit()

                    run_sync(_sync_exec_rows(), timeout=30)
                except Exception as _mx:
                    logger.debug(f"[outcome] mt5 execution reconcile failed ref={ref[:8]} err={_mx}")

                # FOMO trigger: VIP TP1 unlocks an immediate FREE dispatch.
                try:
                    if status in {"tp1", "partial_tp"} and _is_free_fomo_dispatch_only_enabled():
                        from signalrank_telegram.access import resolve_user_tier
                        is_vip_event = any(
                            str(resolve_user_tier(int(uid)) or "free").lower() in {"vip", "admin", "owner"}
                            for uid, _tier, _prefs in (recipients or [])
                        )
                        if is_vip_event:
                            try:
                                import json as _json
                                _tp = getattr(sig, "take_profit", None)
                                if isinstance(_tp, str):
                                    try:
                                        _tp = _json.loads(_tp)
                                    except Exception:
                                        pass
                                fomo_signal = {
                                    "signal_id": ref,
                                    "asset": asset,
                                    "timeframe": timeframe,
                                    "direction": direction,
                                    "entry": getattr(sig, "entry", None),
                                    "stop_loss": getattr(sig, "stop_loss", None),
                                    "take_profit": _tp,
                                    "score": getattr(sig, "score", 0),
                                    "rr_ratio": getattr(sig, "rr_estimate", None),
                                    "regime": getattr(sig, "regime", None),
                                    "strategy": getattr(sig, "strategy_name", None),
                                }
                                _dispatch_free_fomo_unlock_for_signal(fomo_signal)
                            except Exception as _fomo_exc:
                                logger.debug(f"[fomo_free] signal build failed ref={ref[:8]} err={_fomo_exc}")
                except Exception as _fomo_outer_exc:
                    logger.debug(f"[fomo_free] outcome hook failed ref={ref[:8]} err={_fomo_outer_exc}")

                now_hour = int(datetime.now().hour)
                sent_count = 0
                failed_count = 0
                quiet_deferred_count = 0
                eligible_count = 0

                # Parse the outcome stage once per outcome. This must happen before
                # stored-price fallback selection; the former code referenced
                # tp_level_num before assignment and silently lost TP evidence.
                tp_level_num = 0
                if status in ("tp1", "partial_tp"):
                    tp_level_num = 1
                elif status == "tp2":
                    tp_level_num = 2
                elif status in {"tp3", "tp"}:
                    tp_level_num = 3
                elif status in {"partial_win_be", "partial_win"}:
                    try:
                        _status_meta = getattr(oc, "meta", {}) or {}
                        if isinstance(_status_meta, str):
                            import json as _json
                            _status_meta = _json.loads(_status_meta)
                        tp_level_num = max(0, min(2, int((_status_meta or {}).get("tp_hit_index") or 0)))
                    except Exception:
                        tp_level_num = 0
                else:
                    # Terminal time-stop/expiry records may still contain TP1/TP2
                    # progress. Preserve that evidence in the user-facing close.
                    try:
                        _status_meta = getattr(oc, "meta", {}) or {}
                        if isinstance(_status_meta, str):
                            import json as _json
                            _status_meta = _json.loads(_status_meta)
                        tp_level_num = max(
                            tp_level_num,
                            max(0, min(3, int((_status_meta or {}).get("tp_hit_index") or 0))),
                        )
                    except Exception:
                        pass

                # Outcome notifications must use the price evidence captured by the
                # lifecycle/outcome tracker. Fetching a fresh OHLC series here used
                # most of the front-door job budget and repeatedly deferred every
                # recipient. A bounded network fallback is opt-in only.
                current_market_price = None
                try:
                    import json as _json

                    _meta = getattr(oc, "meta", None)
                    if isinstance(_meta, str):
                        try:
                            _meta = _json.loads(_meta)
                        except Exception:
                            _meta = {}
                    if not isinstance(_meta, dict):
                        _meta = {}
                    _evidence = _meta.get("terminal_evidence")
                    if not isinstance(_evidence, dict):
                        _evidence = {}
                    for _candidate in (
                        # The terminal event's own observation first; terminal_price
                        # can be a later mark recorded during reconciliation.
                        _meta.get("observation_price"),
                        _evidence.get("observation_price"),
                        _meta.get("terminal_price"),
                        _meta.get("observed_price"),
                        _meta.get("hit_price"),
                        _meta.get("current_price"),
                        _evidence.get("terminal_price"),
                        _evidence.get("observed_price"),
                        _evidence.get("price"),
                    ):
                        try:
                            _value = float(_candidate)
                            if _value > 0:
                                current_market_price = _value
                                break
                        except Exception:
                            continue

                    if current_market_price is None and status == "sl":
                        _value = float(getattr(sig, "stop_loss", 0) or 0)
                        current_market_price = _value if _value > 0 else None
                    elif current_market_price is None and tp_level_num > 0:
                        _levels = _parse_tp_levels_for_outcome(getattr(sig, "take_profit", None))
                        if _levels:
                            _idx = min(len(_levels), tp_level_num) - 1
                            current_market_price = float(_levels[_idx])
                except Exception as exc:
                    logger.debug("[outcome] stored evidence price unavailable asset=%s err=%s", asset, exc)

                if current_market_price is None and _env_bool(
                    "OUTCOME_NOTIFICATION_FETCH_MARKET_PRICE_FALLBACK", False
                ):
                    try:
                        import asyncio as _asyncio
                        from data.market_data import fetch_market_data_cached

                        async def _fetch_market_price_once():
                            tf = timeframe or "1h"
                            timeout_s = max(1.0, min(5.0, float(os.getenv(
                                "OUTCOME_NOTIFICATION_PRICE_TIMEOUT_SECONDS", "3"
                            ) or 3)))
                            data = await _asyncio.wait_for(
                                fetch_market_data_cached(asset, [tf]),
                                timeout=timeout_s,
                            )
                            payload = data.get(tf) or {}
                            candles = payload.get("candles") or []
                            return candles[-1].get("close") if candles else None

                        current_market_price = run_sync(_fetch_market_price_once(), timeout=20)
                    except Exception as exc:
                        logger.debug("[outcome] bounded market price fallback unavailable asset=%s err=%s", asset, exc)

                # Once an outcome starts, finish its recipient set. Applying the
                # global budget inside this loop repeatedly stranded the first
                # recipient at sent=0 and retried the same terminal event forever.
                for telegram_user_id, tier_at_send, prefs in recipients:
                    try:
                        if isinstance(prefs, dict) and not prefs.get('tp_sl_enabled', True):
                            continue
                        qs = prefs.get('quiet_start_hour')
                        qe = prefs.get('quiet_end_hour')
                        if qs is not None and qe is not None:
                            qs = int(qs)
                            qe = int(qe)
                            if qs == qe:
                                # Quiet all day: keep the durable notification pending.
                                quiet_deferred_count += 1
                                continue
                            if qs < qe:
                                if qs <= now_hour < qe:
                                    quiet_deferred_count += 1
                                    continue
                            else:
                                # Wrap-around (e.g. 22 -> 6)
                                if now_hour >= qs or now_hour < qe:
                                    quiet_deferred_count += 1
                                    continue
                    except Exception as e:
                        logger.debug(f"[dispatch] Failed to check quiet hours for user: {e}")
                        pass

                    # Check if user is owner/admin for VIP formatting
                    from signalrank_telegram.access import resolve_user_tier
                    user_tier = resolve_user_tier(telegram_user_id).lower()
                    
                    # Signal plan is global and immutable after confirmed delivery;
                    # avoid one blocking database round-trip per recipient.
                    signal_data = dict(sig.__dict__)
                    signal_data.setdefault("asset", asset)
                    signal_data.setdefault("symbol", asset)
                    signal_data.setdefault("timeframe", timeframe or "1h")
                    signal_data.setdefault("id", ref)
                    signal_data.setdefault("signal_id", ref)
                    signal_data.setdefault("direction", getattr(sig, "direction", "") or "")
                    signal_data.setdefault("entry", getattr(sig, "entry", None))
                    signal_data.setdefault("stop_loss", getattr(sig, "stop_loss", None))
                    signal_data.setdefault("targets", getattr(sig, "take_profit", None))
                    signal_data.setdefault("tp_levels", getattr(sig, "take_profit", None))

                    # Outcome notification logic by tier
                    notify = False
                    msg = None
                    def _format_terminal_close_message(*, protected_stage: int = 0) -> str:
                        try:
                            entry_v = float(signal_data.get("entry") or 0)
                            sl_v = float(signal_data.get("stop_loss") or 0)
                        except Exception:
                            entry_v, sl_v = 0.0, 0.0
                        outcome_meta = dict(getattr(oc, "meta", {}) or {})
                        actual_pct = float(getattr(oc, "percent", 0) or 0.0)
                        planned_pct = abs(((entry_v - sl_v) / entry_v) * 100.0) if entry_v and sl_v else 0.0
                        observed_price = current_market_price or outcome_meta.get("close_price") or outcome_meta.get("last_event_price")
                        provider = str(outcome_meta.get("observation_provider") or "stored lifecycle evidence")
                        closed_at = getattr(oc, "closed_at", None)
                        event_time = outcome_meta.get("outcome_event_time") or (closed_at.isoformat() if closed_at else "unknown")
                        notification_time = datetime.utcnow().isoformat(timespec="seconds") + "Z"
                        historical = False
                        try:
                            delay_limit = max(60, int(os.getenv("OUTCOME_NOTIFICATION_HISTORICAL_AFTER_SECONDS", "300") or 300))
                            if closed_at is not None:
                                historical = (datetime.utcnow() - closed_at.replace(tzinfo=None)).total_seconds() > delay_limit
                        except Exception:
                            historical = False
                        identity = (
                            f"<b>{asset} {str(direction or '').upper()} • {timeframe}</b>\n"
                            f"Signal ID: <code>{ref}</code>\n"
                        )
                        try:
                            # The entry price is not an observation of the exit (owner
                            # report, BTCUSDT c790abba 8 Nov 2026: "Observed: 75969.4"
                            # on a stop-loss close).
                            if observed_price is not None and entry_v and abs(float(observed_price) - entry_v) <= entry_v * 1e-9:
                                observed_price = None
                        except (TypeError, ValueError):
                            observed_price = None
                        evidence = (
                            f"Entry: <b>{entry_v:g}</b> | Invalidation: <b>{sl_v:g}</b>\n"
                            f"Observed: <b>{float(observed_price):g}</b> | Provider: <b>{provider}</b>\n"
                            if observed_price is not None else
                            f"Entry: <b>{entry_v:g}</b> | Invalidation: <b>{sl_v:g}</b>\n"
                            f"Provider: <b>{provider}</b>\n"
                        )
                        # One readable time line; the late-report flag only when it applies
                        # (14 Dec 2026: every close carried three ISO timestamps/flags).
                        timing = (
                            f"🕒 Outcome time: <code>{_human_utc(event_time)}</code> · "
                            f"Notification time: <code>{_human_utc(notification_time)}</code>"
                            + ("\nHistorical reconciliation: <b>Yes</b> (reported after the fact)" if historical else "")
                        )
                        if protected_stage > 0:
                            realized_r = getattr(oc, "r_multiple", None)
                            realized_text = "n/a" if realized_r is None else f"{float(realized_r):+.2f}R"
                            # The remainder exits at the protected stop (entry); that
                            # is the booked fill. The stored close price is that same
                            # level, so it was shown as "Observed" (LINKUSDT 5 Nov
                            # 2026: "Observed: 11.069" while the market was 10.859).
                            # Show a market price only when one was really observed.
                            market = current_market_price or outcome_meta.get("observation_price")
                            market_line = ""
                            try:
                                if market is not None and entry_v and abs(float(market) - entry_v) / entry_v > 1e-6:
                                    market_line = (
                                        f"Market at detection: <b>{float(market):g}</b> | Provider: <b>{provider}</b>\n"
                                    )
                            except (TypeError, ValueError):
                                market_line = ""
                            return (
                                "✅ <b>Protected Exit</b>\n"
                                + identity
                                + f"Highest TP reached: <b>TP{protected_stage}</b>\n"
                                + f"Final realized result: <b>{realized_text}</b>\n"
                                + f"Exit: protected stop at entry <b>{entry_v:g}</b> | Original stop: <b>{sl_v:g}</b>\n"
                                + market_line
                                + timing
                            )
                        risk_pct = planned_pct if planned_pct > 0 else abs(actual_pct)
                        extra = ""
                        if abs(actual_pct) > 0 and risk_pct > 0 and abs(actual_pct) > (risk_pct + 0.25):
                            extra = f"Market move at close: <b>{actual_pct:+.2f}%</b>\n"
                        stop_r = getattr(oc, "r_multiple", None)
                        stop_r_text = f" ({float(stop_r):+.2f}R)" if stop_r is not None else ""
                        return (
                            "❌ <b>Trade Closed</b>\n"
                            + identity
                            + "Final outcome: <b>Stop Loss before TP1</b>" + stop_r_text + "\n"
                            + f"Planned risk: <b>-{risk_pct:.2f}%</b>\n"
                            + extra
                            + evidence
                            + timing
                        )

                    def _format_non_price_terminal_message(
                        label: str,
                        explanation: str,
                        *,
                        no_trade: bool = False,
                    ) -> str:
                        outcome_meta = dict(getattr(oc, "meta", {}) or {})
                        closed_at = getattr(oc, "closed_at", None)
                        event_time = outcome_meta.get("outcome_event_time") or (
                            closed_at.isoformat() if closed_at else "unknown"
                        )
                        notification_time = datetime.utcnow().isoformat(timespec="seconds") + "Z"
                        provider = str(outcome_meta.get("observation_provider") or "stored lifecycle evidence")
                        observed_price = (
                            current_market_price
                            or outcome_meta.get("close_price")
                            or outcome_meta.get("last_event_price")
                            or outcome_meta.get("terminal_price")
                        )
                        price_line = (
                            f"Observed: <b>{float(observed_price):g}</b> | Provider: <b>{provider}</b>\n"
                            if observed_price is not None
                            else f"Provider: <b>{provider}</b>\n"
                        )
                        realized_r = getattr(oc, "r_multiple", None)
                        if no_trade:
                            result_line = (
                                "Trade result: <b>No trade — entry never triggered</b>\n"
                                "Realized R: <b>N/A</b>\n"
                            )
                        else:
                            result_line = (
                                f"Recorded result: <b>{float(realized_r):+.2f}R</b>\n"
                                if realized_r is not None else ""
                            )
                        highest_tp_text = f"TP{tp_level_num}" if tp_level_num else "None"
                        return (
                            f"{label}\n"
                            f"<b>{asset} {str(direction or '').upper()} • {timeframe}</b>\n"
                            f"Signal ID: <code>{ref}</code>\n"
                            f"{explanation}\n"
                            f"Highest TP reached: <b>{highest_tp_text}</b>\n"
                            + result_line
                            + price_line
                            + f"🕒 Outcome time: <code>{_human_utc(event_time)}</code> · "
                            + f"Notification time: <code>{_human_utc(notification_time)}</code>"
                        )


                    if status in {"partial_win_be", "partial_win"}:
                        notify = True
                        msg = _format_terminal_close_message(protected_stage=tp_level_num)
                    elif status == "sl":
                        notify = True
                        msg = _format_terminal_close_message(protected_stage=tp_level_num)
                    elif status in {"expired", "time_stop"}:
                        notify = True
                        if tp_level_num > 0:
                            msg = _format_terminal_close_message(protected_stage=tp_level_num)
                        else:
                            msg = _format_non_price_terminal_message(
                                "⏰ <b>Signal Window Closed</b>",
                                "The monitoring window ended before a verified TP or stop-loss close.",
                            )
                    elif status in {"missed", "missed_entry"}:
                        notify = True
                        msg = _format_non_price_terminal_message(
                            "⚪ <b>Entry Not Triggered</b>",
                            "The verified entry zone was not reached before the signal expired.",
                            no_trade=True,
                        )
                    elif status in {"invalid", "invalidated", "cancel", "cancelled", "canceled"}:
                        notify = True
                        msg = _format_non_price_terminal_message(
                            "🚫 <b>Signal Invalidated</b>",
                            "The setup was invalidated or cancelled before normal completion.",
                        )
                    elif tp_level_num in (1, 2, 3):
                        notify = True
                        display_outcome_tier = (
                            user_tier if user_tier in {"owner", "admin", "vip", "premium"}
                            else "free"
                        )
                        msg = _tier_notifier.format_tp_hit_notification(
                            signal_data,
                            display_outcome_tier,
                            tp_level_num,
                            float(getattr(oc, "percent", 0) or 0),
                            current_market_price,
                        )

                    if notify and msg and _env_bool("OUTCOME_WHY_LINE_ENABLED", True) and (
                        status in {"sl", "partial_win", "partial_win_be"} or tp_level_num in (1, 2, 3)
                    ):
                        # Why it worked or failed, from the lessons of every resolved trade (ml/trade_review.py).
                        try:
                            import html as _html

                            from ml.trade_review import load_snapshot_sync, review_trade

                            _sd = dict(signal_data or {}) if isinstance(signal_data, dict) else {}
                            _tp = _sd.get("take_profit")
                            if isinstance(_tp, str):
                                _tp = _tp.replace("[", "").replace("]", "").split(",")[0]
                            elif isinstance(_tp, (list, tuple)):
                                _tp = _tp[0] if _tp else None
                            _review = review_trade({**_sd, "take_profit": _tp,
                                                    "target": 1 if tp_level_num > 0 else 0}, load_snapshot_sync())
                            _bits = []
                            if _review.get("why"):
                                _bits.append(("Why it worked: " if tp_level_num > 0 else "Why it failed: ")
                                             + "; ".join(_review["why"][:2]))
                            if _review.get("improve") and tp_level_num == 0:
                                _bits.append("Next time: " + _review["improve"][0])
                            if _bits:
                                msg += "\n\n🧠 " + _html.escape(". ".join(_bits))[:400] + f"\n/why {ref}"
                        except Exception:
                            pass
                    if notify and msg:
                        eligible_count += 1
                        notification_id = None
                        try:
                            async def _claim_notification() -> int | None:
                                from db.models import OutcomeNotification
                                from sqlalchemy import select as _select

                                async with get_session() as session:
                                    row = (
                                        await session.execute(
                                            _select(OutcomeNotification)
                                            .where(
                                                OutcomeNotification.outcome_id == int(getattr(oc, "id")),
                                                OutcomeNotification.signal_id == str(ref),
                                                OutcomeNotification.telegram_user_id == int(telegram_user_id),
                                                OutcomeNotification.outcome_status == str(status)[:16],
                                            )
                                            .order_by(OutcomeNotification.id.desc())
                                            .limit(1)
                                        )
                                    ).scalar_one_or_none()
                                    if row is None:
                                        await session.commit()
                                        return None
                                    claimed = await claim_outcome_notification_for_delivery(session, int(row.id))
                                    await session.commit()
                                    return int(row.id) if claimed else None

                            notification_id = run_sync(_claim_notification(), timeout=15)
                            if not notification_id:
                                logger.debug(
                                    "[outcome] notification already claimed/delivered ref=%s user=%s status=%s",
                                    ref_short,
                                    telegram_user_id,
                                    status,
                                )
                                continue
                            _send_message_with_retry_sync(
                                outcome_bot,
                                chat_id=int(telegram_user_id),
                                text=msg,
                                parse_mode="HTML",
                                reply_markup=_build_monitor_keyboard(str(ref)),
                            )
                            async def _mark_notification_delivered(notification_id: int) -> None:
                                async with get_session() as session:
                                    await mark_outcome_notification_delivered(session, int(notification_id))
                                    await session.commit()

                            run_sync(_mark_notification_delivered(int(notification_id)), timeout=15)
                            sent_count += 1
                            _cycle_sent += 1
                        except Exception as e:
                            logger.warning(f"[outcome] Failed to send outcome notification to user {telegram_user_id}: {e}")
                            if notification_id:
                                try:
                                    async def _mark_notification_failed(notification_id: int, error: str) -> None:
                                        async with get_session() as session:
                                            await mark_outcome_notification_failed(
                                                session,
                                                int(notification_id),
                                                error=error,
                                            )
                                            await session.commit()

                                    run_sync(_mark_notification_failed(int(notification_id), str(e)), timeout=15)
                                except Exception:
                                    pass
                            failed_count += 1
                            _cycle_failed += 1
                            pass

                _cycle_quiet_deferred += quiet_deferred_count

                mark_notified = False
                if len(recipients or []) == 0:
                    # No recipients for this signal; avoid permanent retry loop.
                    mark_notified = True
                elif quiet_deferred_count == 0 and failed_count == 0:
                    # Every non-quiet recipient either received this outcome in this
                    # run, was already durably delivered by an earlier run, or was
                    # not eligible. Mark the global outcome handled so successful
                    # sends do not remain in the unnotified queue forever.
                    mark_notified = True

                if mark_notified:
                    try:
                        async def _mark(oid: int) -> None:
                            async with get_session() as session:
                                await mark_outcome_notified(session, int(oid))
                                await session.commit()

                        run_sync(_mark(int(getattr(oc, 'id'))), timeout=15)
                    except Exception as e:
                        logger.debug(f"[outcome] Failed to mark outcome as handled: {e}")
                else:
                    logger.info(
                        "[outcome] deferring notify mark ref=%s status=%s recipients=%s sent=%s failed=%s quiet_deferred=%s",
                        ref_short,
                        status,
                        len(recipients or []),
                        sent_count,
                        failed_count,
                        quiet_deferred_count,
                    )
            logger.info(
                "[outcome_notify_cycle] pending=%s recipients=%s sent=%s failed=%s quiet_deferred=%s elapsed_ms=%s",
                _cycle_outcomes,
                _cycle_recipients,
                _cycle_sent,
                _cycle_failed,
                _cycle_quiet_deferred,
                int((time.monotonic() - _cycle_started) * 1000),
            )
        except Exception as e:
            logger.exception("[outcome] Failed to process outcomes: %s", e)
            return


    def send_outcome_notifications():
        from core.job_leases import acquire_scheduler_job_lease
        configured_budget = max(10, int(float(os.getenv("OUTCOME_NOTIFICATION_JOB_BUDGET_SECONDS", "45") or 45)))
        lease_seconds = max(60, configured_budget + 30, int(os.getenv("OUTCOME_NOTIFICATION_JOB_LEASE_SECONDS", "75") or 75))
        with acquire_scheduler_job_lease("outcome_notifications", lease_seconds=lease_seconds) as lease:
            if not lease.acquired:
                logger.info(
                    "[outcome_notify] standby: active notification owner holds lease backend=%s scope=%s",
                    lease.backend,
                    lease.scope,
                )
                return
            return _send_outcome_notifications_owned()


    def smart_exit_guard_job():
        """Phase 2: close weak AUTO positions early on structural deterioration."""
        try:
            from db.session import is_db_configured, get_session
            if not is_db_configured():
                return

            from datetime import datetime, timedelta, timezone
            from sqlalchemy import select, and_
            from db.models import MT5Execution, User
            from services.mt5_client import get_live_price as _mt5_live_price, close_position as _mt5_close_position
            from data.fetcher import async_get_candles
            from engine.confluence_engine import run_confluence_engine

            min_loss_pct = float(os.getenv("SMART_EXIT_MIN_LOSS_PCT", "0.25") or 0.25)
            max_sl_share = float(os.getenv("SMART_EXIT_MAX_SL_SHARE", "0.90") or 0.90)
            weak_votes = int(os.getenv("SMART_EXIT_MIN_CONFLUENCE_VOTES", "4") or 4)
            btc_crash_pct = float(os.getenv("SMART_EXIT_BTC_CRASH_PCT", "-1.20") or -1.20)

            async def _run() -> None:
                now = datetime.now(timezone.utc)
                cutoff = now - timedelta(days=3)
                async with get_session() as session:
                    rows = (
                        await session.execute(
                            select(MT5Execution, User)
                            .join(User, User.id == MT5Execution.user_id)
                            .where(
                                and_(
                                    User.execution_mode == "auto",
                                    MT5Execution.closed_at.is_(None),
                                    MT5Execution.executed_at >= cutoff,
                                    MT5Execution.status.in_(["pending", "open", "tp1", "tp2"]),
                                )
                            )
                            .limit(100)
                        )
                    ).all()

                    if not rows:
                        await session.commit()
                        return

                    btc_1h_drop = 0.0
                    try:
                        _btc = await async_get_candles("BTCUSDT", "1h")
                        if _btc and len(_btc) >= 2:
                            _a = float((_btc[-2] or {}).get("close") or 0.0)
                            _b = float((_btc[-1] or {}).get("close") or 0.0)
                            if _a > 0:
                                btc_1h_drop = ((_b - _a) / _a) * 100.0
                    except Exception:
                        btc_1h_drop = 0.0

                    for exec_row, user in rows:
                        try:
                            account_id = str(getattr(exec_row, "metaapi_account_id", "") or "").strip()
                            if not account_id:
                                continue

                            symbol = str(getattr(exec_row, "symbol", "") or "").upper().strip()
                            direction = str(getattr(exec_row, "direction", "long") or "long").lower()
                            position_id = str(getattr(exec_row, "order_id", "") or "").strip()
                            entry = float(getattr(exec_row, "entry_price", 0.0) or 0.0)
                            sl = float(getattr(exec_row, "stop_loss", 0.0) or 0.0)

                            if not symbol or not position_id or entry <= 0 or sl <= 0:
                                continue

                            live = await _mt5_live_price(account_id, symbol)
                            if live is None:
                                continue

                            hard_sl_pct = abs(((entry - sl) / entry) * 100.0)
                            if hard_sl_pct <= 0:
                                continue

                            if direction == "short":
                                cur_loss_pct = max(0.0, ((float(live) - entry) / entry) * 100.0)
                                expected_dir = "SHORT"
                            else:
                                cur_loss_pct = max(0.0, ((entry - float(live)) / entry) * 100.0)
                                expected_dir = "LONG"

                            if cur_loss_pct < min_loss_pct:
                                continue
                            if cur_loss_pct >= hard_sl_pct * max_sl_share:
                                # Too close to hard SL \u2014 let broker stop handle it.
                                continue

                            candles = await async_get_candles(symbol, "1h")
                            if not candles:
                                continue
                            conf = run_confluence_engine(candles)
                            conf_score = int(conf.get("score", 0) or 0)
                            conf_total = int(conf.get("total", 15) or 15)
                            conf_dir = str(conf.get("direction", "NEUTRAL") or "NEUTRAL").upper()

                            structural_shift = (conf_score <= weak_votes) or (conf_dir != expected_dir)
                            market_shock = float(btc_1h_drop) <= float(btc_crash_pct)
                            if not structural_shift and not market_shock:
                                continue

                            closed = await _mt5_close_position(account_id, position_id, comment="SignalRankAI-SmartExit")
                            if not bool(closed.get("success")):
                                continue

                            exec_row.status = "smart_exit"
                            exec_row.realized_pnl_pct = -abs(float(cur_loss_pct))
                            exec_row.closed_at = now
                            _meta = dict(getattr(exec_row, "meta", {}) or {})
                            _meta.update({
                                "smart_exit": True,
                                "smart_exit_at": now.isoformat(),
                                "smart_exit_confluence": f"{conf_score}/{conf_total}",
                                "smart_exit_confluence_dir": conf_dir,
                                "smart_exit_expected_dir": expected_dir,
                                "smart_exit_btc_1h_pct": round(float(btc_1h_drop), 3),
                            })
                            exec_row.meta = _meta

                            try:
                                await application.bot.send_message(
                                    chat_id=int(user.telegram_user_id),
                                    text=(
                                        "\u26A0\uFE0F <b>Smart Exit</b>\n"
                                        f"Structural shift detected on <b>{symbol}</b>.\n"
                                        f"Closed early at <b>-{float(cur_loss_pct):.2f}%</b> "
                                        f"(vs hard SL ~-{float(hard_sl_pct):.2f}%)."
                                    ),
                                    parse_mode="HTML",
                                )
                            except Exception:
                                pass
                        except Exception as _one_err:
                            logger.debug(f"[smart_exit] row error: {_one_err}")

                    await session.commit()

            run_sync(_run())
        except Exception as _se:
            logger.warning(f"[smart_exit] job failed: {_se}")


    def drawdown_circuit_breaker_job():
        """Phase 3: pause AUTO mode when rolling 24h drawdown reaches user cap."""
        try:
            from db.session import is_db_configured, get_session
            if not is_db_configured():
                return

            from datetime import datetime, timedelta, timezone
            from sqlalchemy import select, func
            from db.models import User, MT5Execution

            async def _run() -> None:
                # mt5_executions.executed_at is timestamp without time zone.
                now = datetime.now(timezone.utc).replace(tzinfo=None)
                window_start = now - timedelta(hours=24)
                async with get_session() as session:
                    users = (
                        await session.execute(
                            select(User).where(User.execution_mode == "auto", User.max_daily_drawdown_pct > 0)
                        )
                    ).scalars().all()
                    if not users:
                        await session.commit()
                        return

                    # One grouped sum for every id in play instead of one query per user (28 Dec 2026).
                    # Rows may carry the internal id or the Telegram id, so both count, as before.
                    _ids = sorted({int(getattr(u, "id", 0) or 0) for u in users}
                                  | {int(getattr(u, "telegram_user_id", 0) or 0) for u in users} - {0})
                    pnl_by_id = {
                        int(k): float(v or 0.0) for k, v in (
                            await session.execute(
                                select(MT5Execution.user_id, func.sum(MT5Execution.realized_pnl_pct)).where(
                                    MT5Execution.user_id.in_(_ids),
                                    MT5Execution.executed_at >= window_start,
                                    MT5Execution.realized_pnl_pct.is_not(None),
                                ).group_by(MT5Execution.user_id)
                            )
                        ).all()
                    } if _ids else {}

                    for user in users:
                        uid = int(getattr(user, "telegram_user_id", 0) or 0)
                        user_pk = int(getattr(user, "id", 0) or 0)
                        if uid <= 0 or user_pk <= 0:
                            continue

                        pnl_24h = sum(pnl_by_id.get(i, 0.0) for i in {user_pk, uid})
                        cap = float(getattr(user, "max_daily_drawdown_pct", 0.0) or 0.0)
                        if cap <= 0 or pnl_24h > -abs(cap):
                            continue

                        user.execution_mode = "manual"

                        try:
                            await application.bot.send_message(
                                chat_id=uid,
                                text=(
                                    "\U0001F6D1 <b>Capital Protection Activated</b>\n"
                                    f"Daily drawdown limit ({abs(cap):.2f}%) reached: <b>{pnl_24h:.2f}%</b>.\n"
                                    "Auto-trading is paused for now. You will still receive manual signals.\n"
                                    "Use /execution auto when you are ready to resume."
                                ),
                                parse_mode="HTML",
                            )
                        except Exception:
                            pass

                    await session.commit()

            run_sync(_run())
        except Exception as _dd:
            logger.warning(f"[drawdown_guard] job failed: {_dd}")


    def killswitch_close_all_watchdog_job():
        """When kill-switch turns ON, close all linked broker positions once."""
        try:
            ks = state.get_killswitch_sync()
            if not bool(getattr(ks, "enabled", False)):
                try:
                    # expire quickly so next kill-switch ON can re-run close-all
                    state.set_sync("killswitch:closeall:done", "0", ex=1)
                except Exception:
                    pass
                return

            marker = "killswitch:closeall:done"
            try:
                if state.get_sync(marker):
                    return
            except Exception:
                pass

            from db.session import is_db_configured, get_session
            if not is_db_configured():
                return

            from sqlalchemy import text
            from services.mt5_client import close_all_positions
            from datetime import datetime, timezone

            async def _run() -> tuple[int, int, int]:
                accounts_total = 0
                attempted = 0
                closed = 0
                async with get_session() as session:
                    rows = (
                        await session.execute(
                            text(
                                """
                                SELECT u.telegram_user_id, c.metaapi_account_id
                                FROM users u
                                JOIN mt5_credentials c ON c.user_id = u.id
                                WHERE c.metaapi_account_id IS NOT NULL
                                """
                            )
                        )
                    ).fetchall()

                    # best-effort close all positions per linked account
                    for telegram_user_id, account_id in rows:
                        try:
                            if not account_id:
                                continue
                            accounts_total += 1
                            res = await close_all_positions(str(account_id), comment="SignalRankAI-KillSwitch")
                            attempted += int(res.get("attempted", 0) or 0)
                            closed += int(res.get("closed", 0) or 0)
                            if int(res.get("attempted", 0) or 0) > 0:
                                try:
                                    await application.bot.send_message(
                                        chat_id=int(telegram_user_id),
                                        text=(
                                            "\U0001F6D1 <b>Emergency Capital Protection</b>\n"
                                            "Kill-switch is ON. Open broker positions were force-closed."
                                        ),
                                        parse_mode="HTML",
                                    )
                                except Exception:
                                    pass
                        except Exception as _row_err:
                            logger.debug(f"[killswitch_closeall] account close error: {_row_err}")

                    # Mark DB executions as closed by kill-switch when still open.
                    await session.execute(
                        text(
                            """
                            UPDATE mt5_executions
                            SET status = 'closed_by_killsw',
                                closed_at = COALESCE(closed_at, NOW()),
                                meta = COALESCE(meta, '{}'::jsonb) || CAST(:meta AS JSONB)
                            WHERE closed_at IS NULL
                              AND status IN ('pending','open','tp1','tp2')
                            """
                        ),
                        {
                            "meta": '{"closed_by_killswitch": true}',
                        },
                    )
                    await session.commit()

                return accounts_total, attempted, closed

            accounts_total, attempted, closed = run_sync(_run())
            logger.warning(
                "[killswitch_closeall] executed accounts=%d attempted=%d closed=%d",
                int(accounts_total),
                int(attempted),
                int(closed),
            )
            try:
                state.set_sync(marker, str(datetime.now(timezone.utc).isoformat()), ex=60 * 60 * 24)
            except Exception:
                pass
        except Exception as _ke:
            logger.warning(f"[killswitch_closeall] watchdog failed: {_ke}")


    def broker_reconciliation_job():
        """Reconcile local MT5 execution rows against broker positions to catch ghost/orphan fills."""
        try:
            from db.session import is_db_configured, get_session
            if not is_db_configured():
                return

            from datetime import datetime, timedelta, timezone
            from sqlalchemy import select, and_
            from db.models import MT5Execution
            from services.mt5_client import list_open_positions

            grace_minutes = int(os.getenv("BROKER_RECONCILE_GRACE_MINUTES", "12") or 12)
            stale_days = int(os.getenv("BROKER_RECONCILE_STALE_DAYS", "5") or 5)

            async def _run() -> None:
                # executed_at/closed_at are timestamp without time zone: compare and store naive UTC.
                now = datetime.now(timezone.utc).replace(tzinfo=None)
                cutoff = now - timedelta(days=stale_days)
                grace_before = now - timedelta(minutes=grace_minutes)

                async with get_session() as session:
                    rows = (
                        await session.execute(
                            select(MT5Execution).where(
                                and_(
                                    MT5Execution.closed_at.is_(None),
                                    MT5Execution.executed_at >= cutoff,
                                    MT5Execution.status.in_(["pending", "open", "tp1", "tp2"]),
                                )
                            )
                        )
                    ).scalars().all()

                    if not rows:
                        await session.commit()
                        return

                    account_cache: dict[str, set[str]] = {}

                    def _extract_pos_id(row: dict) -> str:
                        for k in ("id", "positionId", "position_id", "orderId", "order_id"):
                            v = row.get(k)
                            if v is not None and str(v).strip():
                                return str(v).strip()
                        return ""

                    for ex in rows:
                        try:
                            acct = str(getattr(ex, "metaapi_account_id", "") or "").strip()
                            oid = str(getattr(ex, "order_id", "") or "").strip()
                            if not acct or not oid:
                                continue

                            if acct not in account_cache:
                                pos_rows = await list_open_positions(acct)
                                account_cache[acct] = {
                                    _extract_pos_id(r) for r in (pos_rows or []) if _extract_pos_id(r)
                                }

                            open_ids = account_cache.get(acct) or set()
                            in_broker = oid in open_ids

                            if in_broker and str(getattr(ex, "status", "")).lower() == "pending":
                                ex.status = "open"

                            if (not in_broker) and (getattr(ex, "executed_at", now) <= grace_before):
                                # Position not visible at broker after grace period.
                                # Mark closed_unknown to avoid lingering ghost rows.
                                ex.status = "closed_unknown"
                                ex.closed_at = now
                                _meta = dict(getattr(ex, "meta", {}) or {})
                                _meta["broker_reconciled"] = True
                                _meta["broker_state"] = "not_found"
                                ex.meta = _meta
                        except Exception as _ex_err:
                            logger.debug(f"[broker_reconcile] row error: {_ex_err}")

                    await session.commit()

            run_sync(_run(), timeout=300)
        except Exception as _br:
            logger.warning(f"[broker_reconcile] job failed: {_br}")


    def orphan_execution_cleanup_job():
        """Cleanup stale/orphaned execution rows to keep ops tables healthy."""
        try:
            from db.session import is_db_configured, get_session
            if not is_db_configured():
                return
            from sqlalchemy import text

            retention_days = int(os.getenv("MT5_EXECUTION_RETENTION_DAYS", "45") or 45)

            async def _run() -> None:
                async with get_session() as session:
                    # Step 1: close ancient still-open rows as orphaned.
                    await session.execute(
                        text(
                            """
                            UPDATE mt5_executions
                            SET status = 'orphaned',
                                closed_at = COALESCE(closed_at, NOW()),
                                meta = COALESCE(meta, '{}'::jsonb) || '{"cleanup_orphaned": true}'::jsonb
                            WHERE closed_at IS NULL
                              AND executed_at < NOW() - (:days || ' days')::interval
                              AND status IN ('pending','open','tp1','tp2','closed_unknown')
                            """
                        ),
                        {"days": str(retention_days)},
                    )

                    # Step 2: delete very old terminal rows that are no longer useful.
                    await session.execute(
                        text(
                            """
                            DELETE FROM mt5_executions
                            WHERE closed_at IS NOT NULL
                              AND closed_at < NOW() - (:days || ' days')::interval
                              AND status IN ('error','orphaned','closed_unknown','closed_by_killsw')
                            """
                        ),
                        {"days": str(retention_days)},
                    )
                    await session.commit()

            run_sync(_run(), timeout=1800)
        except Exception as _oc:
            logger.warning(f"[orphan_cleanup] job failed: {_oc}")


    def data_integrity_backfill_job():
        """Backfill critical operational tables so required data is not left empty.

        This is conservative/idempotent and only fills missing baseline rows.
        """
        try:
            from db.session import is_db_configured, get_session
            if not is_db_configured():
                return
            from sqlalchemy import text

            async def _run() -> None:
                async with get_session() as session:
                    # 1) Ensure each user has alert preferences row.
                    await session.execute(
                        text(
                            """
                            INSERT INTO alert_prefs (user_id, tp_sl_enabled, quiet_start_hour, quiet_end_hour, updated_at)
                            SELECT u.id, TRUE, NULL, NULL, NOW()
                            FROM users u
                            LEFT JOIN alert_prefs a ON a.user_id = u.id
                            WHERE a.user_id IS NULL
                            """
                        )
                    )

                    # 2) Ensure signals have expiry timestamp for lifecycle jobs.
                    await session.execute(
                        text(
                            """
                            UPDATE signals
                            SET expires_at = COALESCE(expires_at, created_at + INTERVAL '12 hours')
                            WHERE expires_at IS NULL
                            """
                        )
                    )

                    # 3) Repair historical MT5 rows created with telegram_user_id
                    # instead of users.id (legacy bug compatibility).
                    await session.execute(
                        text(
                            """
                            UPDATE mt5_executions m
                            SET user_id = u.id,
                                meta = COALESCE(m.meta, '{}'::jsonb) || '{"user_id_repaired": true}'::jsonb
                            FROM users u
                            WHERE m.user_id = u.telegram_user_id
                              AND m.user_id <> u.id
                            """
                        )
                    )

                    # 4) Ensure mt5 execution status has at least baseline value.
                    await session.execute(
                        text(
                            """
                            UPDATE mt5_executions
                            SET status = 'open'
                            WHERE (status IS NULL OR status = '')
                              AND closed_at IS NULL
                            """
                        )
                    )

                    # 5) Every Telegram-proof delivery must immediately have one
                    # canonical outcome projection, even while it is still pending.
                    from services.outcome_reconciliation import ensure_outcome_projections
                    projection_result = await ensure_outcome_projections(session)
                    logger.info("[integrity_backfill] outcome_projection=%s", projection_result.as_dict())

                    # 6) Backfill missing closed_at on clearly terminal statuses.
                    await session.execute(
                        text(
                            """
                            UPDATE mt5_executions
                            SET closed_at = COALESCE(closed_at, NOW())
                            WHERE closed_at IS NULL
                              AND status IN ('sl','tp3','tp','smart_exit','orphaned','closed_unknown','closed_by_killsw','error')
                            """
                        )
                    )

                    await session.commit()

            run_sync(_run(), timeout=1800)
        except Exception as _ib:
            logger.warning(f"[integrity_backfill] job failed: {_ib}")


    def compute_outcomes_best_effort():
        """Best-effort outcome writer.

        Scans recently delivered signals that have no outcome yet, fetches candles,
        and records TP/SL if hit. This enables follow-up messages end-to-end.
        """
        try:
            from db.session import _get_global_engine, get_engine_for_event_loop, get_session
            engine = _get_global_engine()  # ensure engine is initialised in this thread
            if engine is None:
                logger.warning("[outcome] DB engine not initialised \u2014 skipping job")
                return
            from db.pg_features import list_signals_missing_outcomes, upsert_outcome
            from datetime import datetime
            from data.fetcher import get_candles

            async def _fetch_candidates():
                async with get_session() as session:
                    recent = await list_signals_missing_outcomes(
                        session,
                        max_age_days=int(os.getenv("OUTCOME_SCAN_MAX_AGE_DAYS", "3") or 3),
                        min_age_hours=0,
                        limit=int(os.getenv("OUTCOME_SCAN_LIMIT", "40") or 40),
                    )
                    catchup = await list_signals_missing_outcomes(
                        session,
                        max_age_days=int(os.getenv("OUTCOME_CATCHUP_MAX_AGE_DAYS", "30") or 30),
                        min_age_hours=int(os.getenv("OUTCOME_CATCHUP_MIN_AGE_HOURS", "24") or 24),
                        limit=int(os.getenv("OUTCOME_CATCHUP_LIMIT", "250") or 250),
                    )
                    await session.commit()
                    dedup: dict[str, object] = {}
                    for _s in list(recent or []) + list(catchup or []):
                        try:
                            _sid = str(getattr(_s, "signal_id", "") or "")
                            if _sid:
                                dedup[_sid] = _s
                        except Exception:
                            continue
                    return list(dedup.values())

            try:
                candidates = run_sync(_fetch_candidates(), timeout=60)
            except Exception:
                candidates = []
            if not candidates:
                return

            now = now_utc_naive()

            def _ms(dt):
                try:
                    return int(dt.timestamp() * 1000)
                except Exception:
                    return 0


            for sig in candidates:
                try:
                    asset = str(getattr(sig, "asset", "") or "").upper().strip()
                    tf = str(getattr(sig, "timeframe", "") or "").lower().strip()
                    direction = str(getattr(sig, "direction", "") or "").lower().strip()
                    entry = float(getattr(sig, "entry"))
                    sl = float(getattr(sig, "stop_loss"))
                    tp_levels = _parse_tp_levels_for_outcome(getattr(sig, "take_profit", None))
                    created_at = getattr(sig, "created_at", None)
                    if not asset or not tf or direction not in {"long", "short"}:
                        continue
                    if not tp_levels or created_at is None:
                        continue

                    # Normalize TP ordering in favorable direction
                    if direction == "long":
                        tp_levels = sorted(tp_levels)
                    else:
                        tp_levels = sorted(tp_levels, reverse=True)

                    print(f"[DEBUG][outcome] Evaluating signal {sig.signal_id} {asset} {tf} {direction}", flush=True)

                    # Only the signal's own timeframe: another timeframe's bars
                    # cannot show which level was touched first on this plan.
                    candles = get_candles(asset, tf)
                    if not candles:
                        print(f"[DEBUG][outcome] No candles found for {asset} {tf}", flush=True)
                        continue

                    created_ms = _ms(created_at)
                    filtered = []
                    for c in candles:
                        try:
                            ts = c.get("timestamp")
                            if isinstance(ts, (int, float)):
                                if int(ts) >= created_ms:
                                    filtered.append(c)
                            else:
                                filtered.append(c)
                        except Exception:
                            continue
                    if not filtered:
                        print(f"[DEBUG][outcome] No filtered candles for {asset} {tf}", flush=True)
                        continue

                    # Only progress outcome status (TP1->TP2->TP3->SL), never backwards or duplicate
                    from db.session import get_session
                    from db.pg_features import get_outcome_for_signal
                    prev_status = None
                    try:
                        async def _get_prev():
                            async with get_session() as session:
                                return await get_outcome_for_signal(session, str(sig.signal_id))
                        prev = run_sync(_get_prev(), timeout=15)
                        if prev:
                            prev_status = str(getattr(prev, 'status', '') or '').lower()
                    except Exception:
                        prev_status = None


                    eval_result = evaluate_signal_outcome_from_candles(
                        entry=entry,
                        stop_loss=sl,
                        tp_levels=tp_levels,
                        direction=direction,
                        candles=filtered,
                    )
                    status = eval_result.get("status")
                    entry_filled = bool(eval_result.get("entry_filled"))
                    entry_filled_at = eval_result.get("entry_filled_at")
                    max_tp_hit = int(eval_result.get("max_tp_hit") or 0)

                    if entry_filled and entry_filled_at is not None:
                        print(f"[DEBUG][outcome] Entry filled for {sig.signal_id} at {entry_filled_at}", flush=True)

                    if status == "invalidated":
                        print(f"[DEBUG][outcome] Signal {sig.signal_id} invalidated: SL hit before entry", flush=True)
                    elif status == "missed":
                        # "Entry not triggered" is final only once the signal has
                        # expired. Until 8 Nov 2026 this scan wrote it whenever the
                        # bars since creation had not touched entry, so a BCHUSDT 5m
                        # signal delivered at 06:50 UTC on 4 Nov (expires in 24h) was
                        # closed as "Entry Not Triggered" at 06:55.
                        expires_at = getattr(sig, "expires_at", None)
                        if not isinstance(expires_at, datetime):
                            expires_at = created_at + timedelta(
                                hours=float(os.getenv("OUTCOME_MISSED_ENTRY_FALLBACK_HOURS", "24") or 24)
                            )
                        if getattr(expires_at, "tzinfo", None) is not None:
                            from datetime import timezone as _utc_tz

                            expires_at = expires_at.astimezone(_utc_tz.utc).replace(tzinfo=None)
                        if now < expires_at:
                            continue
                        print(f"[DEBUG][outcome] Signal {sig.signal_id} missed: entry never touched", flush=True)
                    elif status is None:
                        continue

                    # Only progress outcome status, never duplicate or regress
                    status_order = ["tp1", "tp2", "partial_win_be", "tp3", "tp", "sl"]
                    if prev_status:
                        try:
                            prev_idx = status_order.index(prev_status) if prev_status in status_order else -1
                            curr_idx = status_order.index(status) if status in status_order else -1
                            if curr_idx <= prev_idx:
                                print(f"[DEBUG][outcome] Skipping duplicate/regressive outcome for {sig.signal_id}: {status} (prev: {prev_status})", flush=True)
                                continue
                        except Exception as e:
                            logger.debug(f"[outcome] Failed to check outcome progression: {e}")
                            pass

                    risk = abs(entry - sl)
                    tp_exit = tp_levels[min(max(max_tp_hit, 1), len(tp_levels)) - 1] if tp_levels else entry
                    reward = abs(float(tp_exit) - entry)
                    r_mult = None
                    pct = None
                    try:
                        if status == "partial_win_be":
                            # Planned partial closes, remainder at entry: the same
                            # accounting the realtime tracker books.
                            from core.partial_exit_accounting import calculate_partial_exit_result

                            partial = calculate_partial_exit_result(
                                entry=entry, stop_loss=sl, take_profit=tp_levels, direction=direction,
                                highest_tp=min(max_tp_hit, 2),
                            )
                            r_mult = float(partial.realized_r) if partial is not None else None
                            pct = float(partial.realized_percent) if partial is not None else None
                        elif status in {"missed", "invalidated"}:
                            # No position was opened: no realized R or P/L.
                            r_mult = None
                            pct = None
                        elif risk > 0:
                            if status.startswith("tp"):
                                r_mult = reward / risk
                            else:
                                r_mult = -1.0
                        if status in {"partial_win_be", "missed", "invalidated"}:
                            pass
                        elif status.startswith("tp"):
                            if direction == "long":
                                pct = ((float(tp_exit) - entry) / entry) * 100.0
                            else:
                                pct = ((entry - float(tp_exit)) / entry) * 100.0
                        else:
                            if direction == "long":
                                pct = -((entry - sl) / entry) * 100.0
                            else:
                                pct = -((sl - entry) / entry) * 100.0
                    except Exception:
                        r_mult = None
                        pct = None

                    meta = {
                        "source": "candle_scan",
                        "evaluated_at": now.isoformat(),
                        "tp_levels": tp_levels,
                        "tp_hit_index": max_tp_hit if max_tp_hit > 0 else None,
                        "tp_exit": float(tp_exit) if status and status.startswith("tp") else None,
                        "sl": sl,
                    }
                    entry_filled_dt = None
                    try:
                        if isinstance(entry_filled_at, (int, float)):
                            entry_filled_dt = datetime.utcfromtimestamp(float(entry_filled_at) / 1000.0)
                        elif entry_filled_at:
                            entry_filled_dt = datetime.fromisoformat(str(entry_filled_at).replace("Z", ""))
                    except Exception:
                        entry_filled_dt = None
                    if entry_filled_at is not None:
                        meta["entry_filled_at"] = entry_filled_at

                    print(f"[DEBUG][outcome] Writing outcome for {sig.signal_id}: {status}", flush=True)
                    async def _write():
                        async with get_session() as session:
                            await upsert_outcome(
                                session,
                                str(sig.signal_id),
                                status,
                                meta=meta,
                                r_multiple=r_mult,
                                percent=pct,
                                opened_at=entry_filled_dt or created_at,
                                closed_at=now,
                            )
                            await session.commit()
                    try:
                        run_sync(_write(), timeout=30)
                    except Exception as e:
                        print(f"[DEBUG][outcome] Exception writing outcome: {e}", flush=True)

                    # Fire outcome notifications immediately
                    try:
                        print(f"[DEBUG][outcome] Sending outcome notifications for {sig.signal_id}", flush=True)
                        send_outcome_notifications()
                    except Exception as e:
                        print(f"[DEBUG][outcome] Exception sending notifications: {e}", flush=True)
                except Exception as e:
                    print(f"[DEBUG][outcome] Exception in outcome computation: {e}", flush=True)
                    continue

        except Exception:
            logger.exception("[outcome] compute_outcomes_best_effort failed")

    def _in_quiet_hours(current_hour, start_hour, end_hour):
        """Check if current_hour is within quiet hours (respecting wrap-around)."""
        if start_hour == end_hour:
            return True  # Quiet all day
        if start_hour < end_hour:
            return start_hour <= current_hour < end_hour
        else:
            # Wrap-around (e.g., 22 to 6 means quiet 22-23 and 0-5)
            return current_hour >= start_hour or current_hour < end_hour

    def send_free_delayed_summaries():
        if not _env_bool_any(
            ("FREE_RANDOM_DISTRIBUTION_ENABLED", "FREE_SIGNAL_DISTRIBUTION_ENABLED"),
            False,
        ):
            logger.info("[free_summary] disabled by env; queued rows will not be delivered")
            return
        if _is_free_fomo_dispatch_only_enabled():
            logger.debug("[free_summary] skipped (FREE_FOMO_DISPATCH_ONLY=1)")
            return

        # Respect kill-switch
        try:
            if state.get_killswitch_sync().enabled:
                return
        except Exception as e:
            logger.debug(f"[free_summary] Failed to check killswitch: {e}")
            pass

        logger.info("\U0001F504 send_free_delayed_summaries job triggered")

        # Prefer Postgres-backed delayed queue
        try:
            from db.session import get_engine_for_event_loop, get_session
            engine = get_engine_for_event_loop()
            if engine is not None:
                from db.pg_features import (
                    expire_old_free_signal_summaries as expire_old_free_signal_summaries_pg,
                    get_alert_prefs as get_alert_prefs_pg,
                    get_due_free_signal_summaries as get_due_free_signal_summaries_pg,
                    mark_free_signal_summaries_sent as mark_free_signal_summaries_sent_pg,
                    mark_signal_delivery_result,
                    record_signal_delivery,
                )
                from datetime import datetime

                async def _fetch_due() -> dict[int, dict]:
                    async with get_session() as session:
                        try:
                            await expire_old_free_signal_summaries_pg(session, max_age_hours=24)
                        except Exception as e:
                            logger.debug(f"[free_summary] Failed to expire old free signal summaries: {e}")
                            pass
                        due = await get_due_free_signal_summaries_pg(session)
                        out: dict[int, dict] = {}
                        for uid, items in due.items():
                            prefs = await get_alert_prefs_pg(session, int(uid))
                            out[int(uid)] = {"items": items, "prefs": prefs}
                        await session.commit()
                        return out

                try:
                    due = run_sync(_fetch_due(), timeout=60)
                    logger.info(f"\U0001F4EC Free queue check: {len(due)} user(s) with due signals")
                except Exception as e:
                    logger.error(f"Error fetching due signals: {e}", exc_info=True)
                    due = {}

                if not due:
                    logger.info("\u2705 No free signals due for delivery")
                    return

                async def _deliver_due(_due: dict[int, dict]) -> int:
                    import asyncio

                    now_hour = datetime.now().hour
                    per_user_limit = int(getattr(config, 'FREE_DAILY_LIMIT', 3))
                    actions: list[tuple[int, list[int], list[str], str, dict | None]] = []
                    bot = Bot(token=_require_telegram_token())

                    async with bot:
                        for uid, data in _due.items():
                            items = list(data.get("items") or [])
                            prefs = dict(data.get("prefs") or {})

                            logger.info(f"\U0001F4E8 User {uid}: {len(items)} queued signal(s)")

                            from services.delivery_authorization import authorize_signal_delivery
                            async with get_session(
                                priority="interactive",
                                label="free_summary.delivery_authorization",
                                timeout_seconds=5.0,
                            ) as auth_session:
                                authorization = await authorize_signal_delivery(
                                    auth_session,
                                    telegram_user_id=int(uid),
                                    enforce_daily_limit=False,
                                )
                            if not authorization.allowed or authorization.tier != "free":
                                logger.info(
                                    "[delivery_authorization_denied] path=free_summary user=%s code=%s tier=%s",
                                    uid,
                                    authorization.code,
                                    authorization.tier,
                                )
                                actions.append(
                                    (int(uid), [it["id"] for it in items], [it["signal_id"] for it in items], 'suppressed', None)
                                )
                                continue

                            if not prefs.get("tp_sl_enabled", True):
                                logger.info(f"\u23F8\uFE0F User {uid} has alerts disabled, marking as suppressed")
                                actions.append(
                                    (int(uid), [it["id"] for it in items], [it["signal_id"] for it in items], 'suppressed', None)
                                )
                                continue

                            qs = prefs.get("quiet_start_hour")
                            qe = prefs.get("quiet_end_hour")
                            if qs is not None and qe is not None:
                                try:
                                    if _in_quiet_hours(now_hour, int(qs), int(qe)):
                                        logger.info(f"\U0001F507 User {uid} in quiet hours ({qs}-{qe}), skipping")
                                        continue
                                except Exception as e:
                                    logger.debug(f"[free_summary] Failed to check quiet hours for user {uid}: {e}")

                            items_to_send = items[:per_user_limit]
                            items_to_skip = items[per_user_limit:]

                            status = 'sent'
                            telegram_proof = None
                            if items_to_send:
                                msg = _format_free_delayed_digest(items_to_send)
                                try:
                                    sent_msg = await _send_message_with_retry(bot, chat_id=int(uid), text=msg)
                                    telegram_proof = {
                                        "mode": "digest",
                                        "chat_id": int(getattr(getattr(sent_msg, "chat", None), "id", uid)),
                                        "message_id": int(getattr(sent_msg, "message_id")),
                                    }
                                    await asyncio.sleep(0.5)
                                    logger.info(f"\u2705 Delivered {len(items_to_send)} signal(s) to user {uid}")
                                except Exception as e:
                                    logger.error(f"\u274C Failed to send to user {uid}: {e}")
                                    status = 'failed'

                                actions.append(
                                    (
                                        int(uid),
                                        [it["id"] for it in items_to_send],
                                        [it["signal_id"] for it in items_to_send],
                                        status,
                                        telegram_proof,
                                    )
                                )

                            if items_to_skip:
                                logger.info(f"\u23F1\uFE0F User {uid}: {len(items_to_skip)} signal(s) overflow, marking as expired")
                                actions.append(
                                    (
                                        int(uid),
                                        [it["id"] for it in items_to_skip],
                                        [it["signal_id"] for it in items_to_skip],
                                        'expired',
                                        None,
                                    )
                                )

                    if not actions:
                        logger.info("\u2705 No actions to apply")
                        return 0

                    async with get_session() as session:
                        for uid, ids, signal_ids, status, telegram_proof in actions:
                            await mark_free_signal_summaries_sent_pg(session, ids, status=status)
                            if status == 'sent':
                                for sid in signal_ids:
                                    reserved = await record_signal_delivery(
                                        session,
                                        telegram_user_id=int(uid),
                                        signal_id=str(sid),
                                        tier_at_send='free',
                                    )
                                    if reserved:
                                        await mark_signal_delivery_result(
                                            session,
                                            telegram_user_id=int(uid),
                                            signal_id=str(sid),
                                            sent_ok=bool(telegram_proof),
                                            error=None if telegram_proof else "missing_telegram_ack",
                                            telegram_chat_id=(telegram_proof or {}).get("chat_id"),
                                            telegram_message_id=(telegram_proof or {}).get("message_id"),
                                            telegram_api_result=dict(telegram_proof or {}),
                                            delivery_state="sent" if telegram_proof else "failed",
                                        )
                        await session.commit()
                    return len(actions)

                try:
                    action_count = int(run_sync(_deliver_due(due), timeout=540) or 0)
                    logger.info(f"\U0001F4BE Applied {action_count} queue action(s)")
                except Exception as e:
                    logger.error(f"Error delivering/applying free summary actions: {e}", exc_info=True)
                return
        except Exception as e:
            logger.debug(f"[free_summary] Failed to send free summaries: {e}")
            pass

        # Postgres-only: no SQLite fallback
        return

    def auto_retrain_ml_model_job():
        """Automatically retrain ML model when enough outcome data exists."""
        try:
            if state.get_killswitch_sync().enabled:
                return
        except Exception as e:
            logger.debug(f"[ml_retrain] Failed to check killswitch: {e}")
            pass

        logger.info("\U0001F916 ML auto-retrain job triggered")

        try:
            from ml.train_model import main as train_main

            async def _retrain():
                try:
                    success = await train_main()
                    if success:
                        logger.info("\u2705 ML model retrained successfully")
                    else:
                        logger.warning("\u26A0\uFE0F ML retrain skipped (insufficient data)")
                except Exception as e:
                    logger.error(f"\u274C ML retrain failed: {e}", exc_info=True)

            run_sync(_retrain(), timeout=7200)
        except Exception as e:
            logger.error(f"Error in ML retrain job: {e}", exc_info=True)

    def vip_scarcity_broadcast_job():
        """Broadcast a VIP scarcity nudge to PREMIUM users when seats are available."""
        try:
            if state.get_killswitch_sync().enabled:
                return
        except Exception:
            pass
        try:
            from db.session import get_session
            from db.repository import count_active_vip_users
            from config import OWNER_IDS

            async def _check():
                async with get_session() as session:
                    exclude = set(OWNER_IDS or [])
                    used = await count_active_vip_users(session, exclude_telegram_user_ids=exclude)
                    return used

            used = run_sync(_check(), timeout=60)
            vip_limit = int(os.getenv("VIP_SEAT_LIMIT", "15"))
            available = max(0, vip_limit - used)
            if available <= 0:
                return

            from db.pg_compat import get_all_user_ids_compat
            from signalrank_telegram.access import resolve_user_tier
            msg = (
                f"\U0001F525 *VIP Seats Available \u2014 {available} of {vip_limit} open!*\n\n"
                "VIP members get:\n"
                "\u2022 Real-time signals (30/day)\n"
                "\u2022 TP1/TP2/TP3 notifications\n"
                "\u2022 One-click MT5 execution\n"
                "\u2022 Trailing SL to break-even on TP1\n\n"
                "Seats fill fast. Use /upgrade to claim yours."
            )
            for _uid in (get_all_user_ids_compat() or []):
                try:
                    _t = (resolve_user_tier(int(_uid)) or "free").lower()
                    if _t == "premium":
                        _send_message_with_retry_sync(application.bot, chat_id=int(_uid), text=msg)
                        try:
                            import asyncio
                            run_sync(asyncio.sleep(0.5))
                        except Exception:
                            pass
                except Exception:
                    pass
        except Exception as e:
            logger.debug(f"[vip_scarcity] job failed: {e}")

    # \u2500\u2500 FOMO engine \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    def fomo_engine_job():
        """Broadcast today's VIP highlights to FREE users at 5PM UTC."""
        try:
            if state.get_killswitch_sync().enabled:
                return
        except Exception:
            pass
        try:
            from db.session import get_session as _gs
            from db.models import MT5Execution
            from sqlalchemy import select, func
            from datetime import datetime, timedelta

            async def _fetch_vip_pnl():
                today_start = now_utc_naive().replace(hour=0, minute=0, second=0, microsecond=0)
                async with _gs() as session:
                    rows = await session.execute(
                        select(
                            func.count().label("trades"),
                            func.sum(MT5Execution.realized_pnl).label("total_pnl"),
                        ).where(
                            MT5Execution.executed_at >= today_start,
                            MT5Execution.tier_at_execution == "VIP",
                            MT5Execution.realized_pnl.isnot(None),
                        )
                    )
                    row = rows.one_or_none()
                    return row

            stats = run_sync(_fetch_vip_pnl(), timeout=60)
            trades = int(getattr(stats, "trades", 0) or 0)
            total_pnl = float(getattr(stats, "total_pnl", 0.0) or 0.0)
            if trades == 0:
                return  # Nothing to FOMO about today

            sign = "+" if total_pnl >= 0 else ""
            msg = (
                f"\u26A1 <b>Today's VIP Execution Recap</b>\n\n"
                f"\U0001F4CA VIP members executed <b>{trades}</b> trade(s) today\n"
                f"\U0001F4B0 Combined P&amp;L: <b>{sign}${total_pnl:.2f}</b>\n\n"
                f"\U0001F3AF Upgrade to VIP for unlimited automated executions.\n"
                f"\U0001F449 /tiers to compare plans \u2022 /upgrade to subscribe"
            )
            from db.pg_compat import get_all_user_ids_compat
            from signalrank_telegram.access import resolve_user_tier
            for _uid in (get_all_user_ids_compat() or []):
                try:
                    _t = (resolve_user_tier(int(_uid)) or "free").lower()
                    if _t == "free":
                        _send_message_with_retry_sync(application.bot, chat_id=int(_uid), text=msg)
                        try:
                            import asyncio
                            run_sync(asyncio.sleep(0.5))
                        except Exception:
                            pass
                except Exception:
                    pass
        except Exception as exc:
            logger.debug(f"[fomo] job failed: {exc}")

    # \u2500\u2500 Friday leaderboard \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    def friday_leaderboard_job():
        """Every Friday at 5PM UTC \u2014 3-block leaderboard broadcast.

        Blocks:
        1) Top 3 Signals
        2) Top 3 VIP MT5 Traders (actual realised PnL)
        3) Top 3 Fantasy Scorers (\U0001F525 votes mapped to outcome pips/points)
        """
        try:
            if state.get_killswitch_sync().enabled:
                return
        except Exception:
            pass
        try:
            from db.session import get_session as _gs
            from db.models import MT5Execution, Outcome, Signal, SignalEngagement, User
            from sqlalchemy import select, func
            from datetime import datetime, timedelta
            import json

            week_start = now_utc_naive() - timedelta(days=7)

            def _parse_tp_list(raw_tp) -> list[float]:
                if raw_tp is None:
                    return []
                if isinstance(raw_tp, (list, tuple)):
                    out = []
                    for item in raw_tp:
                        try:
                            if isinstance(item, dict):
                                candidate = item.get("price") or item.get("tp") or item.get("target")
                            else:
                                candidate = item
                            out.append(float(candidate))
                        except Exception:
                            continue
                    return [x for x in out if x > 0]
                if isinstance(raw_tp, str):
                    s = raw_tp.strip()
                    if not s:
                        return []
                    try:
                        parsed = json.loads(s)
                        return _parse_tp_list(parsed)
                    except Exception:
                        try:
                            return [float(s)]
                        except Exception:
                            return []
                try:
                    return [float(raw_tp)]
                except Exception:
                    return []

            def _pip_size(asset: str) -> float:
                a = str(asset or "").upper()
                is_fx = looks_like_pair(a)
                if is_fx:
                    return 0.01 if "JPY" in a else 0.0001
                if a.startswith("XAU") or a.startswith("XAG"):
                    return 0.1
                return 1.0  # point-based fallback for non-FX assets

            def _signal_pips(sig: Signal, out: Outcome) -> float | None:
                try:
                    entry = float(getattr(sig, "entry", 0) or 0)
                    sl = float(getattr(sig, "stop_loss", 0) or 0)
                    if entry <= 0:
                        return None
                    direction = str(getattr(sig, "direction", "long") or "long").lower()
                    status = str(getattr(out, "status", "") or "").lower()
                    tps = _parse_tp_list(getattr(sig, "take_profit", None))

                    exit_price = None
                    if status in ("tp", "tp3"):
                        exit_price = tps[-1] if tps else None
                    elif status == "tp2":
                        exit_price = tps[1] if len(tps) > 1 else (tps[-1] if tps else None)
                    elif status == "tp1":
                        exit_price = tps[0] if tps else None
                    elif status == "sl":
                        exit_price = sl if sl > 0 else None
                    else:
                        return None

                    if exit_price is None or exit_price <= 0:
                        return None

                    raw_move = (exit_price - entry) if direction in ("long", "buy") else (entry - exit_price)
                    size = _pip_size(getattr(sig, "asset", ""))
                    if size <= 0:
                        return None
                    pips = raw_move / size

                    if status == "sl" and pips > 0:
                        pips = -abs(pips)
                    if status.startswith("tp") and pips < 0:
                        pips = abs(pips)
                    return float(pips)
                except Exception:
                    return None

            async def _fetch_leaderboard():
                async with _gs() as session:
                    # Block 1: Top 3 signals by realised % this week
                    sig_rows = await session.execute(
                        select(Signal, Outcome)
                        .join(Outcome, Outcome.signal_id == Signal.signal_id)
                        .where(
                            Outcome.closed_at >= week_start,
                            Outcome.status.in_(["tp", "tp1", "tp2", "tp3", "sl"]),
                        )
                    )
                    raw_signals = sig_rows.all()

                    ranked_signals: list[tuple[Signal, Outcome, float]] = []
                    for sig, out in raw_signals:
                        pct = getattr(out, "percent", None)
                        if pct is None:
                            r_mult = getattr(out, "r_multiple", None)
                            if r_mult is not None:
                                pct = float(r_mult) * 100.0
                        try:
                            pct_val = float(pct) if pct is not None else 0.0
                        except Exception:
                            pct_val = 0.0
                        ranked_signals.append((sig, out, pct_val))

                    ranked_signals.sort(key=lambda x: x[2], reverse=True)
                    top_signals = ranked_signals[:3]

                    # Block 2: Top 3 VIP MT5 traders
                    vip_rows = await session.execute(
                        select(
                            MT5Execution.user_id,
                            func.sum(MT5Execution.realized_pnl).label("pnl"),
                            func.count().label("trades"),
                            User.telegram_user_id,
                            User.username,
                        )
                        .join(User, User.id == MT5Execution.user_id)
                        .where(
                            MT5Execution.executed_at >= week_start,
                            MT5Execution.realized_pnl.isnot(None),
                            MT5Execution.tier_at_execution == "VIP",
                        )
                        .group_by(MT5Execution.user_id, User.telegram_user_id, User.username)
                        .order_by(
                            func.sum(MT5Execution.realized_pnl).desc()
                        )
                        .limit(3)
                    )
                    top_vip = vip_rows.all()

                    # Block 3: Top 3 fantasy scorers (\U0001F525 votes weighted by realised pips)
                    fantasy_rows = await session.execute(
                        select(User.telegram_user_id, User.username, Signal, Outcome)
                        .join(SignalEngagement, SignalEngagement.user_id == User.id)
                        .join(Signal, Signal.signal_id == SignalEngagement.signal_id)
                        .join(Outcome, Outcome.signal_id == Signal.signal_id)
                        .where(
                            SignalEngagement.reaction == "taking_it",
                            SignalEngagement.created_at >= week_start,
                            Outcome.closed_at >= week_start,
                            Outcome.status.in_(["tp", "tp1", "tp2", "tp3", "sl"]),
                        )
                    )

                    fantasy_map: dict[int, dict] = {}
                    for tg_id, uname, sig, out in fantasy_rows.all():
                        try:
                            tg_uid = int(tg_id)
                        except Exception:
                            continue
                        pips = _signal_pips(sig, out)
                        if pips is None:
                            continue
                        slot = fantasy_map.setdefault(
                            tg_uid,
                            {"username": uname, "score": 0.0, "count": 0},
                        )
                        slot["score"] = float(slot["score"] or 0.0) + float(pips)
                        slot["count"] = int(slot["count"] or 0) + 1

                    top_fantasy = sorted(
                        fantasy_map.items(),
                        key=lambda kv: float(kv[1].get("score") or 0.0),
                        reverse=True,
                    )[:3]

                    return top_signals, top_vip, top_fantasy

            top_signals, top_traders, top_fantasy = run_sync(_fetch_leaderboard(), timeout=60)
            if not top_signals and not top_traders and not top_fantasy:
                return

            lines = ["\U0001F3C6 <b>Friday Leaderboard</b>", ""]
            medals = ["\U0001F947", "\U0001F948", "\U0001F949"]

            # Block 1: Top 3 Signals
            lines.append("<b>Top 3 Signals</b>")
            if top_signals:
                for i, (sig, out, pct_val) in enumerate(top_signals):
                    asset = str(getattr(sig, "asset", "?") or "?")
                    tf = str(getattr(sig, "timeframe", "?") or "?")
                    direction = str(getattr(sig, "direction", "?") or "?").upper()
                    status = str(getattr(out, "status", "?") or "?").upper()
                    sign = "+" if pct_val >= 0 else ""
                    lines.append(
                        f"{medals[i]} <b>{asset}</b> {direction} ({tf})  {status}  {sign}{pct_val:.2f}%"
                    )
            else:
                lines.append("\u2022 No closed signal outcomes this week")

            lines.append("")
            lines.append("<b>Top 3 VIP MT5 Traders</b>")
            for i, row in enumerate(top_traders):
                uid = row.user_id
                pnl = float(row.pnl or 0)
                trades = int(row.trades or 0)
                sign = "+" if pnl >= 0 else ""
                tg_uid = getattr(row, "telegram_user_id", None)
                uname = (getattr(row, "username", None) or "").strip()
                trader_label = f"@{uname}" if uname else f"Trader #{tg_uid or uid}"
                lines.append(
                    f"{medals[i]} <b>{trader_label}</b>  "
                    f"{sign}${pnl:.2f}  ({trades} trades)"
                )
            if not top_traders:
                lines.append("\u2022 No VIP MT5 realised trades this week")

            lines.append("")
            lines.append("<b>Top 3 Fantasy Scorers</b>")
            if top_fantasy:
                for i, (tg_uid, data) in enumerate(top_fantasy):
                    uname = str(data.get("username") or "").strip()
                    label = f"@{uname}" if uname else f"User {tg_uid}"
                    score = float(data.get("score") or 0.0)
                    picks = int(data.get("count") or 0)
                    sign = "+" if score >= 0 else ""
                    lines.append(
                        f"{medals[i]} <b>{label}</b>  {sign}{score:.1f} pips  ({picks} voted signals)"
                    )
            else:
                lines.append("\u2022 No fantasy score data this week")

            lines.append(
                "\n\U0001F4A1 Join VIP for automated execution and leaderboard inclusion.\n"
                "\U0001F449 /upgrade"
            )
            msg = "\n".join(lines)
            from db.pg_compat import get_all_user_ids_compat
            for _uid in (get_all_user_ids_compat() or []):
                try:
                    _send_message_with_retry_sync(application.bot, chat_id=int(_uid), text=msg)
                    try:
                        import asyncio
                        run_sync(asyncio.sleep(0.5))
                    except Exception:
                        pass
                except Exception:
                    pass
        except Exception as exc:
            logger.debug(f"[leaderboard] job failed: {exc}")

    # \u2500\u2500 Signal auto-expiry \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    def expire_old_signals_job():
        """Mark signals where expires_at < now as expired=True, excluding unresolved tracked states."""
        try:
            from db.session import get_session as _gs
            from db.models import Signal, Outcome
            from sqlalchemy import select, update, and_
            from datetime import datetime

            async def _expire():
                now = now_utc_naive()
                async with _gs() as session:
                    unresolved_tracked = (
                        select(Outcome.id)
                        .where(
                            and_(
                                Outcome.signal_id == Signal.signal_id,
                                Outcome.status.in_(["tp1", "tp2"]),
                            )
                        )
                        .exists()
                    )
                    await session.execute(
                        update(Signal)
                        .where(
                            Signal.expires_at <= now,
                            Signal.expired.is_(False),
                            ~unresolved_tracked,
                        )
                        .values(expired=True)
                    )
                    await session.commit()

            run_sync(_expire(), timeout=1500)
        except Exception as exc:
            logger.debug(f"[expiry] expire_old_signals_job failed: {exc}")

    def refresh_monitor_snapshots_job():
        """Refresh tracked monitor messages without holding DB lanes during network I/O."""
        if not _env_bool("MONITOR_REFRESH_ENABLED", True):
            logger.info("[monitor_refresh] disabled")
            return

        async def _refresh() -> None:
            import asyncio
            from db.session import get_session as _gs_mon
            from db.models import RuntimeState
            from sqlalchemy import delete, select, update

            limit = max(1, int(os.getenv("MONITOR_REFRESH_LIMIT", "100") or 100))
            concurrency = max(1, int(os.getenv("MONITOR_REFRESH_CONCURRENCY", "4") or 4))
            db_timeout = max(0.5, float(os.getenv("MONITOR_REFRESH_DB_TIMEOUT_SECONDS", "5") or 5))
            snapshot_timeout = max(1.0, float(os.getenv("MONITOR_REFRESH_SNAPSHOT_TIMEOUT_SECONDS", "8") or 8))
            telegram_timeout = max(1.0, float(os.getenv("MONITOR_REFRESH_TELEGRAM_TIMEOUT_SECONDS", "10") or 10))

            # Phase 1: copy only primitive row data, then release the DB session.
            try:
                async with _gs_mon(
                    priority="interactive",
                    label="monitor_refresh.snapshot",
                    timeout_seconds=db_timeout,
                ) as session:
                    rows = (
                        await session.execute(
                            select(RuntimeState.key, RuntimeState.value)
                            .where(RuntimeState.key.like("monitor:%"))
                            .order_by(RuntimeState.updated_at.asc())
                            .limit(limit)
                        )
                    ).all()
                    snapshots = [(str(key), dict(value or {})) for key, value in rows]
            except Exception as exc:
                if type(exc).__name__ in {"NoncriticalWriteDropped", "AnalyticsWorkDeferred"}:
                    logger.info("[monitor_refresh] snapshot deferred: %s", exc)
                    return
                raise

            if not snapshots:
                logger.debug("[monitor_refresh] no tracked messages")
                return

            sem = asyncio.Semaphore(concurrency)
            mutations: list[tuple[str, bool, object | None]] = []
            refreshed = 0
            deleted = 0
            failed = 0

            bot = Bot(token=_require_telegram_token())
            async with bot:
                async def _process(runtime_key: str, payload: dict) -> None:
                    nonlocal refreshed, deleted, failed
                    signal_id = str(payload.get("signal_id") or "")
                    telegram_user_id = payload.get("telegram_user_id")
                    chat_id = payload.get("chat_id")
                    message_id = payload.get("message_id")
                    if not signal_id or not chat_id or not message_id:
                        mutations.append((runtime_key, True, None))
                        deleted += 1
                        return

                    async with sem:
                        try:
                            text, is_active, expires_at = await asyncio.wait_for(
                                _build_monitor_snapshot(signal_id, telegram_user_id=int(telegram_user_id) if telegram_user_id else None), timeout=snapshot_timeout
                            )
                            try:
                                await asyncio.wait_for(
                                    bot.edit_message_text(
                                        chat_id=int(chat_id),
                                        message_id=int(message_id),
                                        text=text,
                                        parse_mode="HTML",
                                        reply_markup=_build_monitor_keyboard(signal_id),
                                    ),
                                    timeout=telegram_timeout,
                                )
                            except Exception as edit_exc:
                                edit_text = str(edit_exc).lower()
                                if "message is not modified" not in edit_text:
                                    if any(token in edit_text for token in (
                                        "message to edit not found",
                                        "chat not found",
                                        "bot was blocked",
                                        "message can't be edited",
                                    )):
                                        mutations.append((runtime_key, True, None))
                                        deleted += 1
                                        return
                                    logger.debug("[monitor_refresh] edit failed key=%s err=%s", runtime_key, edit_exc)
                                    failed += 1
                                    return
                            mutations.append((runtime_key, not is_active, expires_at))
                            refreshed += 1
                        except asyncio.TimeoutError:
                            logger.info("[monitor_refresh] item timeout key=%s", runtime_key)
                            failed += 1
                        except Exception as item_exc:
                            logger.debug("[monitor_refresh] item failed key=%s err=%s", runtime_key, item_exc)
                            failed += 1

                await asyncio.gather(
                    *(_process(runtime_key, payload) for runtime_key, payload in snapshots),
                    return_exceptions=True,
                )

            # Phase 3: persist state after all Telegram/price I/O has completed.
            if mutations:
                try:
                    async with _gs_mon(
                        priority="interactive",
                        label="monitor_refresh.persist",
                        timeout_seconds=db_timeout,
                    ) as session:
                        now_value = now_utc_naive()
                        for runtime_key, should_delete, expires_at in mutations:
                            if should_delete:
                                await session.execute(
                                    delete(RuntimeState).where(RuntimeState.key == runtime_key)
                                )
                            else:
                                await session.execute(
                                    update(RuntimeState)
                                    .where(RuntimeState.key == runtime_key)
                                    .values(updated_at=now_value, expires_at=expires_at)
                                )
                        await session.commit()
                except Exception as persist_exc:
                    if type(persist_exc).__name__ in {"NoncriticalWriteDropped", "AnalyticsWorkDeferred"}:
                        logger.info("[monitor_refresh] persist deferred: %s", persist_exc)
                    else:
                        raise

            logger.info(
                "[monitor_refresh] completed rows=%s refreshed=%s deleted=%s failed=%s concurrency=%s",
                len(snapshots), refreshed, deleted, failed, concurrency,
            )

        try:
            import asyncio
            job_timeout = max(10.0, float(os.getenv("MONITOR_REFRESH_JOB_TIMEOUT_SECONDS", "45") or 45))
            run_sync(asyncio.wait_for(_refresh(), timeout=job_timeout))
        except TimeoutError:
            logger.warning("[monitor_refresh] job timeout; remaining rows deferred")
        except Exception as exc:
            logger.warning("[monitor_refresh] job failed: %s", exc)

    # ── ML market analysis scan ────────────────────────────────────────────
    def ml_market_analysis_job():
        """Every 15 min: run the ML filter over recent unscored signals.

        This makes ML activity visible in APScheduler logs.  Live market
        features are taken from the signal rows already stored by the engine
        loop (which populates indicators, ATR, regime, etc. before persisting).
        """
        try:
            if state.get_killswitch_sync().enabled:
                return
        except Exception:
            pass

        logger.info("\U0001F916 [ML] Market analysis scan starting \u2026")

        try:
            from ml.inference import MLFilter
            from ml.features import extract_features
        except ImportError:
            logger.warning("[ML] ml.inference not available \u2014 analysis scan skipped")
            return

        try:
            ml_filter = MLFilter()
            if not getattr(ml_filter, "active", False):
                logger.info("[ML] Model not loaded \u2014 scan skipped (train first)")
                return

            threshold_raw = str(os.getenv("ML_PROB_THRESHOLD") or "").strip()
            threshold = float(threshold_raw) if threshold_raw else None

            async def _scan():
                from db.session import get_session
                from db.models import Signal
                from sqlalchemy import select
                from datetime import datetime, timedelta

                cutoff = now_utc_naive() - timedelta(hours=4)
                async with get_session() as session:
                    rows = await session.execute(
                        select(Signal).where(
                            Signal.created_at >= cutoff,
                            Signal.ml_probability.is_(None),
                            Signal.expired.is_(False),
                            Signal.status.not_like("shadow_%"),
                        ).limit(50)
                    )
                    signals = rows.scalars().all()

                approved = rejected = errors = 0
                for sig_row in signals:
                    try:
                        sig_dict = {
                            col.name: getattr(sig_row, col.name)
                            for col in sig_row.__table__.columns
                        }
                        features = extract_features(sig_dict, {})
                        ok, prob = ml_filter.ml_filter(features, threshold=threshold)
                        if ok:
                            approved += 1
                        else:
                            rejected += 1
                    except Exception as fe:
                        errors += 1
                        logger.debug("[ML] feature error: %s", fe)
                return len(signals), approved, rejected, errors

            total, approved, rejected, errors = run_sync(_scan(), timeout=840)
            threshold_label = f"{threshold:.2f}" if threshold is not None else "auto"
            logger.info(
                "\U0001F916 [ML] Scan done \u2014 signals=%d  approved=%d  rejected=%d  "
                "errors=%d  threshold=%s",
                total, approved, rejected, errors, threshold_label,
            )
        except Exception as exc:
            logger.error("[ML] ml_market_analysis_job failed: %s", exc, exc_info=True)

    def weekly_gemini_ml_review_job():
        """Weekly Gemini review plus model retrain from recent aggregate window."""
        try:
            _enabled = str(os.getenv("GEMINI_REVIEW_ENABLED", "1") or "1").strip().lower() in {
                "1", "true", "yes", "y", "on"
            }
            if not _enabled:
                logger.info("[gemini] weekly job disabled via GEMINI_REVIEW_ENABLED=0")
                return
            from services.gemini_ml import run_gemini_review_pipeline

            result = run_sync(
                run_gemini_review_pipeline(trigger="scheduler:weekly", scope="weekly"),
                timeout=1800.0,
            )
            if bool(result.get("ok", False)):
                logger.info("[gemini] weekly run complete: training=%s", bool((result.get("training") or {}).get("succeeded", False)))
                # Notify all owners via DM so the review is visible without needing to
                # run /gemini_review manually.
                try:
                    from config import OWNER_IDS as _owner_ids_gemini
                    _wh_app = _webhook_application or globals().get("application")
                    if _wh_app and _owner_ids_gemini:
                        _rx = result.get("received") or {}
                        _wins = int(_rx.get("wins") or 0)
                        _losses = int(_rx.get("losses") or 0)
                        _total = int(_rx.get("outcomes_total") or 0)
                        _wr = f"{_wins/max(1,_wins+_losses)*100:.1f}%" if (_wins + _losses) > 0 else "n/a"
                        _review_snippet = str(result.get("review") or "")
                        _snippet = (_review_snippet[:500] + "\u2026") if len(_review_snippet) > 500 else _review_snippet
                        _training_ok = bool((result.get("training") or {}).get("succeeded", False))
                        _msg = (
                            "\u2705 <b>Weekly Gemini Review Complete</b>\n\n"
                            f"Win rate: <b>{_wr}</b> ({_wins}W / {_losses}L of {_total} outcomes)\n"
                            f"Model retrained: <b>{'yes' if _training_ok else 'no'}</b>\n\n"
                            + (_snippet or "<i>No review text returned.</i>")
                        )
                        async def _notify_owners_gemini():
                            for _oid in _owner_ids_gemini:
                                try:
                                    await _wh_app.bot.send_message(
                                        chat_id=int(_oid),
                                        text=_msg,
                                        parse_mode="HTML",
                                    )
                                except Exception as _dm_err:
                                    logger.debug("[gemini] owner DM failed for %s: %s", _oid, _dm_err)
                        run_sync(_notify_owners_gemini(), timeout=30.0)
                except Exception as _notify_err:
                    logger.debug("[gemini] weekly owner notification failed: %s", _notify_err)
            else:
                logger.warning("[gemini] weekly run skipped/failed: %s", result.get("error"))
        except Exception as exc:
            logger.warning(f"[gemini] weekly ML review failed: {exc}")

    def daily_gemini_ml_review_job():
        """Daily Gemini review using last 24-hour scope for faster feedback loops."""
        try:
            _enabled = str(os.getenv("GEMINI_REVIEW_ENABLED", "1") or "1").strip().lower() in {
                "1", "true", "yes", "y", "on"
            }
            _daily_enabled = str(os.getenv("GEMINI_DAILY_REVIEW_ENABLED", "1") or "1").strip().lower() in {
                "1", "true", "yes", "y", "on"
            }
            if not _enabled or not _daily_enabled:
                logger.info("[gemini] daily review disabled by env flag")
                return
            from services.gemini_ml import run_gemini_review_pipeline
            result = run_sync(
                run_gemini_review_pipeline(trigger="scheduler:daily", scope="weekly"),
                timeout=600.0,
            )
            if bool(result.get("ok", False)):
                logger.info("[gemini] daily review complete: training=%s", bool((result.get("training") or {}).get("succeeded", False)))
            else:
                logger.info("[gemini] daily review skipped/failed: %s", result.get("error"))
        except Exception as exc:
            logger.warning("[gemini] daily ML review failed: %s", exc)

    # \u2500\u2500 APScheduler setup \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    # APScheduler 3.x's SQLAlchemyJobStore uses *synchronous* SQLAlchemy.
    # Passing an asyncpg:// URL causes the driver to be rejected and the store
    # to silently fall back to  postgresql://postgres@localhost  \u2014 which Railway
    # always rejects with "password authentication failed for user postgres".
    # Strip the async driver prefix before creating the job store.
    _sched_raw = (resolve_database_url(async_driver=False) or "").strip()
    _sched_sync_url: str | None = None
    if _sched_raw:
        _sched_sync_url = _sched_raw
        for _pfx, _rep in (
            ("postgresql+asyncpg://", "postgresql://"),
            ("postgres://", "postgresql://"),
        ):
            if _sched_sync_url.startswith(_pfx):
                _sched_sync_url = _sched_sync_url.replace(_pfx, _rep, 1)
                break

    # Register a 'persistent' jobstore for module-level (picklable) callables.
    # Closure functions defined inside run_bot() cannot be pickled for
    # SQLAlchemy \u2014 they are added to the implicit default MemoryJobStore.
    _jobstores: dict = {}
    _running_on_railway_sched = any(
        bool((os.getenv(name) or "").strip())
        for name in (
            "RAILWAY_SERVICE_NAME",
            "RAILWAY_ENVIRONMENT",
            "RAILWAY_ENVIRONMENT_NAME",
            "RAILWAY_PROJECT_ID",
            "RAILWAY_SERVICE_ID",
            "RAILWAY_DEPLOYMENT_ID",
            "RAILWAY_REPLICA_ID",
        )
    )
    _persistent_jobstore_default = "0" if _running_on_railway_sched else "1"
    _persistent_jobstore_enabled = str(
        os.getenv("BOT_SCHEDULER_PERSISTENT_JOBSTORE_ENABLED", _persistent_jobstore_default)
        or _persistent_jobstore_default
    ).strip().lower() in {"1", "true", "yes", "y", "on"}
    if _sched_sync_url and _persistent_jobstore_enabled:
        try:
            from apscheduler.jobstores.sqlalchemy import SQLAlchemyJobStore as _SAJobStore
            _jobstore_engine_options = {
                "pool_size": max(1, _env_int("BOT_SCHEDULER_DB_POOL_SIZE", 1)),
                "max_overflow": max(0, _env_int("BOT_SCHEDULER_DB_MAX_OVERFLOW", 0)),
                "pool_timeout": max(1, _env_int("BOT_SCHEDULER_DB_POOL_TIMEOUT_SECONDS", 30)),
                "pool_recycle": max(30, _env_int("BOT_SCHEDULER_DB_POOL_RECYCLE_SECONDS", 1800)),
                "pool_pre_ping": True,
            }
            _jobstores["persistent"] = _SAJobStore(
                url=_sched_sync_url,
                engine_options=_jobstore_engine_options,
            )
            logger.info(
                "[sched] SQLAlchemyJobStore ready \u2192 %s (pool_size=%s max_overflow=%s)",
                _mask_db_url_host(_sched_sync_url),
                _jobstore_engine_options["pool_size"],
                _jobstore_engine_options["max_overflow"],
            )
        except Exception as _sa_err:
            logger.warning(
                "[sched] SQLAlchemyJobStore unavailable (%s) \u2014 using MemoryJobStore",
                _sa_err,
            )

    if _sched_sync_url and not _persistent_jobstore_enabled:
        logger.info(
            "[sched] persistent SQLAlchemyJobStore disabled; using MemoryJobStore "
            "(set BOT_SCHEDULER_PERSISTENT_JOBSTORE_ENABLED=1 to persist jobs)"
        )

    # _sa: alias for the store to use for picklable module-level jobs.
    _sa = "persistent" if "persistent" in _jobstores else "default"

    # Cross-process scheduler ownership lock (important when multiple workers/
    # replicas are alive). Only the lock holder starts APScheduler jobs.
    _scheduler_enabled = True
    # PATCH: Always enable scheduler in single-instance mode (Railway Free Tier)
    # so resend job and all critical jobs run, even if not lock-owner.
    # The lock logic is bypassed to ensure jobs are always scheduled.
    # If you ever run multiple instances, restore the lock logic for safety.

    scheduler = None
    if _scheduler_enabled:
        from apscheduler.executors.pool import ThreadPoolExecutor as _APThreadPoolExecutor
        _running_on_railway = _running_on_railway_sched
        _sched_default_workers = 4 if _running_on_railway else 12
        _sched_workers = max(2, _env_int("BOT_SCHEDULER_MAX_WORKERS", _sched_default_workers))
        _executors = {
            "default": _APThreadPoolExecutor(max_workers=_sched_workers),
        }
        # job_defaults ensure that:
        #  - coalesce=True collapses multiple missed firings into one, preventing
        #    job storms after startup lag or container restarts.
        #  - misfire_grace_time=60 discards a job only if it misfired by more than
        #    60 s, which avoids cascaded submissions that race with executor shutdown.
        #  - max_instances=1 prevents concurrent overlapping runs of the same job.
        _job_defaults = {
            "coalesce": True,
            "max_instances": 1,
            "misfire_grace_time": 60,
        }
        scheduler = BackgroundScheduler(
            jobstores=_jobstores or {},
            executors=_executors,
            job_defaults=_job_defaults,
            timezone="UTC",
        )
        logger.info(
            "[sched] BackgroundScheduler created workers=%s jobstore=%s job_defaults=%s",
            _sched_workers,
            _sa,
            _job_defaults,
        )

    # Clear stale jobs in the persistent store to prevent duplicates on restart.
    if scheduler is not None:
        try:
            if _sa != "default":
                scheduler.remove_all_jobs(jobstore=_sa)
                logger.info("[sched] cleared stale jobs from jobstore=%s", _sa)
        except Exception as _clr_err:
            logger.warning("[sched] failed to clear jobstore=%s: %s", _sa, _clr_err)

    # \u2500\u2500 Closure jobs (defined inside run_bot \u2014 cannot be pickled for SQLAlchemy)
    # These always land in the default MemoryJobStore.
    if scheduler is not None:
        _minimal_scheduler_mode = str(
            os.getenv(
                "BOT_MINIMAL_SCHEDULER_MODE",
                "1" if _running_on_railway else "0",
            )
        ).strip().lower() in {"1", "true", "yes", "on"}
        _outcome_start_delay_seconds = max(
            10,
            int(os.getenv("OUTCOME_NOTIFICATION_STARTUP_DELAY_SECONDS", os.getenv("OUTCOME_NOTIFICATION_START_DELAY_SECONDS", "20")) or 20),
        )
        _outcome_notification_interval_seconds = max(
            15,
            int(os.getenv("OUTCOME_NOTIFICATION_INTERVAL_SECONDS", "90") or 90),
        )
        _monitor_refresh_interval_seconds = max(
            30,
            int(os.getenv("MONITOR_REFRESH_INTERVAL_SECONDS", "120") or 120),
        )
        _outcome_first_run = now_utc_naive() + timedelta(seconds=_outcome_start_delay_seconds)
        _worker_outcome_owner = _env_bool("WORKER_OUTCOME_TRACKER_ENABLED", True)
        logger.info(
            "[background_job_ownership] job=realtime_outcomes owner=%s duplicate=false",
            "worker" if _worker_outcome_owner else "telegram_scheduler",
        )

        if _minimal_scheduler_mode:
            logger.info("[sched] minimal mode enabled: scheduling only core closure jobs")
            if not _worker_outcome_owner:
                scheduler.add_job(
                    compute_outcomes_best_effort,
                    'interval',
                    minutes=5,
                    id='compute_outcomes_best_effort',
                    replace_existing=True,
                    max_instances=1,
                )
            scheduler.add_job(
                send_outcome_notifications,
                'interval',
                seconds=_outcome_notification_interval_seconds,
                id='send_outcome_notifications',
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=min(300, _outcome_notification_interval_seconds),
                next_run_time=_outcome_first_run,
            )
            scheduler.add_job(
                refresh_monitor_snapshots_job,
                'interval',
                seconds=_monitor_refresh_interval_seconds,
                id='refresh_monitor_snapshots_job',
                replace_existing=True,
                max_instances=1,
            )
            # Signal expiry must also run in minimal mode so signals transition
            # to an expired terminal state when their expires_at timestamp passes.
            scheduler.add_job(
                expire_old_signals_job,
                'interval',
                minutes=30,
                id='expire_old_signals_job',
                replace_existing=True,
                max_instances=1,
            )
        else:
            scheduler.add_job(
                ml_market_analysis_job,
                'interval',
                minutes=15,
                id='ml_market_analysis',
                replace_existing=True,
                max_instances=1,
            )
            scheduler.add_job(
                send_free_delayed_summaries,
                'interval',
                minutes=10,
                id='send_free_delayed_summaries',
                replace_existing=True,
                max_instances=1,
            )
            if not _worker_outcome_owner:
                scheduler.add_job(
                    compute_outcomes_best_effort,
                    'interval',
                    minutes=3,
                    id='compute_outcomes_best_effort',
                    replace_existing=True,
                    max_instances=1,
                )
            scheduler.add_job(
                refresh_monitor_snapshots_job,
                'interval',
                seconds=_monitor_refresh_interval_seconds,
                id='refresh_monitor_snapshots_job',
                replace_existing=True,
                max_instances=1,
            )
            scheduler.add_job(
                send_outcome_notifications,
                'interval',
                seconds=_outcome_notification_interval_seconds,
                id='send_outcome_notifications',
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=min(300, _outcome_notification_interval_seconds),
                next_run_time=_outcome_first_run,
            )
            scheduler.add_job(
                smart_exit_guard_job,
                'interval',
                minutes=5,
                id='smart_exit_guard_job',
                replace_existing=True,
                max_instances=1,
            )
            scheduler.add_job(
                drawdown_circuit_breaker_job,
                'interval',
                minutes=5,
                id='drawdown_circuit_breaker_job',
                replace_existing=True,
                max_instances=1,
            )
            scheduler.add_job(
                killswitch_close_all_watchdog_job,
                'interval',
                minutes=1,
                id='killswitch_close_all_watchdog_job',
                replace_existing=True,
                max_instances=1,
            )
            scheduler.add_job(
                broker_reconciliation_job,
                'interval',
                minutes=6,
                id='broker_reconciliation_job',
                replace_existing=True,
                max_instances=1,
            )
            scheduler.add_job(
                orphan_execution_cleanup_job,
                'cron',
                hour=3,
                minute=30,
                id='orphan_execution_cleanup_job',
                replace_existing=True,
                max_instances=1,
            )
            # Heavy repair sweep is maintenance-only. Continuous outcome
            # projection reconciliation is worker-owned, so the front door no
            # longer performs this every ten minutes while serving callbacks.
            scheduler.add_job(
                data_integrity_backfill_job,
                'interval',
                minutes=max(
                    60,
                    int(os.getenv('DATA_INTEGRITY_BACKFILL_INTERVAL_MINUTES', '360') or 360),
                ),
                id='data_integrity_backfill_job',
                replace_existing=True,
                max_instances=1,
                next_run_time=(
                    now_utc_naive()
                    if str(os.getenv('DATA_INTEGRITY_BACKFILL_RUN_AT_STARTUP', '0')).strip().lower()
                    in {'1', 'true', 'yes', 'on'}
                    else None
                ),
            )
            scheduler.add_job(
                vip_scarcity_broadcast_job,
                'interval',
                hours=6,
                id='vip_scarcity_broadcast_job',
                replace_existing=True,
                max_instances=1,
            )
            scheduler.add_job(
                fomo_engine_job,
                'cron',
                hour=17,
                minute=0,
                id='fomo_engine_job',
                replace_existing=True,
                max_instances=1,
            )
            scheduler.add_job(
                friday_leaderboard_job,
                'cron',
                day_of_week='fri',
                hour=17,
                minute=0,
                id='friday_leaderboard_job',
                replace_existing=True,
                max_instances=1,
            )
            scheduler.add_job(
                expire_old_signals_job,
                'interval',
                minutes=30,
                id='expire_old_signals_job',
                replace_existing=True,
                max_instances=1,
            )
            scheduler.add_job(
                send_weekly_recap,
                'cron',
                day_of_week='sun',
                hour=18,
                minute=0,
                id='send_weekly_recap',
                replace_existing=True,
                max_instances=1,
            )
            scheduler.add_job(
                auto_retrain_ml_model_job,
                'cron',
                day_of_week='sun',
                hour=2,
                minute=0,
                id='auto_retrain_ml_model_job',
                replace_existing=True,
                max_instances=1,
            )
            scheduler.add_job(
                weekly_gemini_ml_review_job,
                'cron',
                day_of_week='sun',
                hour=3,
                minute=0,
                id='weekly_gemini_ml_review_job',
                replace_existing=True,
                max_instances=1,
            )
            # Daily Gemini review \u2014 runs every day at 04:00 UTC for fast feedback
            scheduler.add_job(
                daily_gemini_ml_review_job,
                'cron',
                hour=4,
                minute=0,
                id='daily_gemini_ml_review_job',
                replace_existing=True,
                max_instances=1,
            )

    # \u2500\u2500 Module-level jobs (picklable) \u2192 SQLAlchemy persistent store when available
    if scheduler is not None:
        try:
            from worker.proxy_worker import (
                proxy_validation_enabled as _proxy_validation_enabled,
                proxy_validation_job as _proxy_validation_job,
            )
            if _proxy_validation_enabled():
                scheduler.add_job(
                    _proxy_validation_job,
                    'interval',
                    minutes=30,
                    id='proxy_validation_job',
                    replace_existing=True,
                    max_instances=1,
                    coalesce=True,
                    misfire_grace_time=120,
                    jobstore=_sa,
                )
            else:
                logger.info("[sched] proxy_validation_job disabled or provider URL not configured")
        except Exception as _proxy_job_err:
            logger.warning("[sched] failed to schedule proxy_validation_job: %s", _proxy_job_err, exc_info=True)
        resend_interval_seconds = max(
            15,
            int(os.getenv("RESEND_UNSENT_INTERVAL_SECONDS", "60") or 60),
        )
        resend_start_delay_seconds = max(
            10,
            int(os.getenv("RESEND_UNSENT_STARTUP_DELAY_SECONDS", os.getenv("RESEND_START_DELAY_SECONDS", "15")) or 15),
        )
        if _env_bool("RESEND_UNSENT_JOB_ENABLED", True):
            scheduler.add_job(
                resend_unsent_signals_job,
                'interval',
                seconds=resend_interval_seconds,
                id='resend_unsent_signals_job',
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=min(300, resend_interval_seconds),
                jobstore=_sa,
                next_run_time=now_utc_naive() + timedelta(seconds=resend_start_delay_seconds),
            )
        else:
            logger.info("[sched] resend_unsent_signals_job disabled by RESEND_UNSENT_JOB_ENABLED=0")
        if _env_bool_any(("FREE_RANDOM_DISTRIBUTION_ENABLED", "FREE_SIGNAL_DISTRIBUTION_ENABLED"), False):
            free_start_delay_seconds = max(
                resend_start_delay_seconds + 60,
                int(os.getenv("FREE_DISTRIBUTION_STARTUP_DELAY_SECONDS", "150") or 150),
            )
            scheduler.add_job(
                distribute_random_signals_to_free_users_job,
                'interval',
                minutes=15,
                id='distribute_random_signals_to_free_users_job',
                replace_existing=True,
                max_instances=1,
                coalesce=True,
                misfire_grace_time=120,
                jobstore=_sa,
                next_run_time=now_utc_naive() + timedelta(seconds=free_start_delay_seconds),
            )
        else:
            logger.info("[sched] distribute_random_signals_to_free_users_job disabled by env")
        scheduler.add_job(
            downgrade_expired_subscriptions_job,
            'cron',
            hour=0,
            minute=0,
            id='downgrade_expired_subscriptions_job',
            replace_existing=True,
            max_instances=1,
            jobstore=_sa,
        )
        scheduler.add_job(
            auto_delete_old_signals_job,
            'cron',
            day_of_week='sun',
            hour=1,
            minute=0,
            id='auto_delete_old_signals_job',
            replace_existing=True,
            max_instances=1,
            jobstore=_sa,
        )

        logger.info("[sched] BackgroundScheduler starting (state=pre_start)")
        scheduler.start()
        logger.info("[sched] BackgroundScheduler started (state=running jobs=%d)", len(scheduler.get_jobs()))

    # Register scheduled jobs for signal distribution and system maintenance
    # This includes distribute_random_signals_to_free_users_job (every 30min)
    try:
        _schedule_bot_jobs(scheduler)
    except Exception as _sched_err:
        logger.warning(f"[sched] _schedule_bot_jobs failed: {_sched_err}")

    # Optional one-shot maintenance: never run inline with webhook startup.
    # The task is disabled by default on Railway and, when explicitly enabled,
    # starts only after the service has had time to pass readiness.
    _keyboard_refresh_enabled = _env_bool_any(
        (
            "ACTIVE_SIGNAL_KEYBOARD_REFRESH_ENABLED",
            "TELEGRAM_ACTIVE_KEYBOARD_REFRESH_ENABLED",
        ),
        False,
    )
    if _keyboard_refresh_enabled and scheduler is not None:
        _keyboard_refresh_delay = max(
            60,
            int(
                os.getenv(
                    "ACTIVE_SIGNAL_KEYBOARD_REFRESH_STARTUP_DELAY_SECONDS",
                    "120",
                )
                or 120
            ),
        )
        scheduler.add_job(
            refresh_active_signal_keyboards_once,
            "date",
            id="refresh_active_signal_keyboards_once",
            replace_existing=True,
            run_date=now_utc_naive() + timedelta(seconds=_keyboard_refresh_delay),
            misfire_grace_time=120,
            jobstore=_sa,
        )
        logger.info(
            "[keyboard_refresh] scheduled delayed one-shot delay_seconds=%s",
            _keyboard_refresh_delay,
        )
    else:
        logger.info(
            "[keyboard_refresh] startup refresh disabled enabled=%s scheduler=%s",
            _keyboard_refresh_enabled,
            bool(scheduler),
        )

    # \u2500\u2500 Webhook mode \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    # When TELEGRAM_USE_WEBHOOK is set, railway_main.py owns the event loop and
    # calls application.process_update() via the POST /telegram/webhook FastAPI
    # route.  Store the configured application and scheduler so they survive
    # this function's scope, then return without starting long-polling.
    if os.getenv("TELEGRAM_USE_WEBHOOK"):
        _bot_scheduler = scheduler  # prevent GC; daemon threads keep running
        _refresh_webhook_handlers_ready("webhook_return")
        if not _webhook_handlers_ready or _webhook_application is None:
            raise RuntimeError("Telegram webhook handler contract incomplete; refusing partial startup")
        if scheduler is None:
            print("[bot] webhook mode: application ready, scheduler disabled on this instance", flush=True)
        else:
            print("[bot] webhook mode: application ready, scheduler running, not polling", flush=True)
        return

    # \u2500\u2500 Polling mode \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
    # Run polling with an explicit event loop (Python 3.12 safe)
    try:
        import asyncio as _asyncio
        loop = _asyncio.new_event_loop()
        _asyncio.set_event_loop(loop)
        print("[boot] telegram bot polling starting", flush=True)
        application.run_polling()
    except Exception:
        # Last resort: retry without custom loop
        print("[boot] telegram bot polling starting", flush=True)
        application.run_polling()


if __name__ == "__main__":
    run_bot()
