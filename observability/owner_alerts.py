"""Owner alerts for the failures that stopped signals in October 2026.

The engine loop hung for six days (22–28 Oct) while every service reported
Online, and nobody was told. These alerts reach the owner on Telegram:

- ``engine_stalled``: sent by the engine's own stall watchdog, before it exits.
- ``engine_silent``: sent by the worker when the engine heartbeat is missing,
  stale or not healthy, so a dead or frozen engine process is still reported.
- ``provider_outage``: sent by the engine's outage job (``engine.core``).
- ``queue_age``: sent by the worker when a delivery queue holds old work.

Each alert is de-duplicated across processes through
``claim_health_notification``, ends with its runbook line, and carries only
operational facts (no tokens, user data or exception text from requests).
"""
from __future__ import annotations

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Callable

logger = logging.getLogger("observability.owner_alerts")

RUNBOOK = {
    "engine_stalled": (
        "Runbook: the engine log shows the stuck call's stack. A dedicated engine exits "
        "with code 70 and Railway restarts it; if no new cycle appears within 10 minutes, "
        "restart the engine service and check Postgres and Redis."
    ),
    "engine_silent": (
        "Runbook: send /system_health (or open the website's /readyz page) and check the engine logs. 'missing' means no engine is "
        "publishing (crashed, not deployed or wrong Redis); 'stalled' or an old heartbeat "
        "means the loop is stuck: restart the engine service. 'skipped' names why cycles end early."
    ),
    "provider_outage": (
        "Runbook: the engine log's provider failure reason names the cause (missing key, "
        "HTTP status, rate limit, region block). Check the provider's key, plan and status page; "
        "signals for affected assets pause until it recovers."
    ),
    "signal_drought": (
        "Runbook: the reasons listed are the most common rejections in the decision log. "
        "A single dominant gate (e.g. quality_rr, quality_score, setup evidence) usually means one "
        "change or a data/provider issue blocks everything; check the engine log's "
        "[engine_post_ml_funnel] lines and the last deploy. Never loosen risk gates just to restore volume."
    ),
    "ml_model_stale": (
        "Runbook: send /ml_status for the champion's age and the last training outcome. "
        "A challenger waiting for approval is promoted with /ml_candidate_promote CONFIRM after reviewing "
        "/ml_candidate; a failed quality check needs more or better data, not looser gates. "
        "The model is advisory; signals keep flowing meanwhile."
    ),
    "queue_age": (
        "Runbook: confirm the worker service is running and its logs show the relay or consumer "
        "loop; check Postgres and Redis health. Old items are delivered when the consumer "
        "recovers; do not delete queue rows."
    ),
}

HEALTHY_ENGINE_STATUSES = {"started", "market_data_fetched", "pipeline_in_progress", "completed"}


def _float_env(name: str, default: float, minimum: float) -> float:
    try:
        value = float(os.getenv(name, str(default)) or default)
    except ValueError:
        return default
    return max(minimum, value) if value == value else default


def _owner_ids() -> list[int]:
    try:
        from config import OWNER_IDS

        return sorted(int(owner) for owner in (OWNER_IDS or []))
    except Exception:
        return []


def _telegram_post(bot_token: str, chat_id: int, text: str) -> bool:
    import requests

    response = requests.post(
        f"https://api.telegram.org/bot{bot_token}/sendMessage",
        json={"chat_id": chat_id, "text": text},
        timeout=10,
    )
    return bool(getattr(response, "ok", False))


def send_owner_alert(
    event_type: str,
    evidence: dict[str, Any],
    text: str,
    *,
    ttl_seconds: int = 3600,
    post: Callable[[str, int, str], bool] | None = None,
) -> int:
    """Send one de-duplicated owner alert; returns how many owners were reached."""
    bot_token = str(os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    owners = _owner_ids()
    if not bot_token or not owners:
        logger.warning("[owner_alert] %s not sent: no bot token or owner ids configured", event_type)
        return 0
    from core.health_notifications import claim_health_notification

    claimed, _ = claim_health_notification(event_type, evidence, ttl_seconds=ttl_seconds)
    if not claimed:
        return 0
    message = f"{text}\n\n{RUNBOOK.get(event_type, '')}".strip()
    sender = post or _telegram_post
    reached = 0
    for owner in owners:
        try:
            reached += 1 if sender(bot_token, owner, message) else 0
        except Exception as exc:
            logger.warning("[owner_alert] %s delivery failed: %s", event_type, type(exc).__name__)
    logger.info("[owner_alert] %s sent to %d of %d owners", event_type, reached, len(owners))
    return reached


def engine_stall_alert(details: dict[str, Any], *, post: Callable[[str, int, str], bool] | None = None) -> int:
    """Called by the stall watchdog with the stalled heartbeat it publishes."""
    stage = str(details.get("stall_stage") or "unknown")
    age_minutes = float(details.get("stall_age_seconds") or 0) / 60.0
    action = "exiting so Railway restarts it" if details.get("stall_action") == "exit" else "left running (shared process)"
    text = (
        f"🛑 Engine stalled: no progress for {age_minutes:.0f} min at stage '{stage}'; {action}. "
        "No signals are produced while it is stuck."
    )
    evidence = {"stage": stage, "deployment": str(os.getenv("RAILWAY_DEPLOYMENT_ID") or "local")}
    return send_owner_alert("engine_stalled", evidence, text, ttl_seconds=1800, post=post)


def engine_heartbeat_finding(raw: Any, *, now: datetime | None = None) -> dict[str, Any] | None:
    """Return a finding when the ``engine:last_cycle`` heartbeat is unhealthy, else ``None``."""
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    try:
        cycle = raw if isinstance(raw, dict) else json.loads(str(raw or "{}"))
    except ValueError:
        cycle = {}
    if not isinstance(cycle, dict):
        cycle = {}
    silent_after = _float_env("OWNER_ALERT_ENGINE_SILENT_SECONDS", 900.0, 300.0)
    status = str(cycle.get("status") or "missing")
    stamp_raw = cycle.get("completed_at") or cycle.get("started_at")
    if not stamp_raw:
        return {"status": "missing", "age_seconds": None, "limit_seconds": silent_after}
    try:
        stamp = datetime.fromisoformat(str(stamp_raw).replace("Z", "+00:00"))
    except ValueError:
        return {"status": "unreadable", "age_seconds": None, "limit_seconds": silent_after}
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    age = max(0.0, ((now or datetime.now(timezone.utc)) - stamp).total_seconds())
    if status in HEALTHY_ENGINE_STATUSES and age <= silent_after:
        return None
    if status == "skipped" and age <= silent_after:
        return None  # alive; readiness already names the skip reason
    finding = {"status": status, "age_seconds": round(age), "limit_seconds": silent_after}
    if status == "stalled":
        finding["stall_stage"] = str(cycle.get("stall_stage") or "unknown")
    return finding


def engine_silent_alert(finding: dict[str, Any], *, post: Callable[[str, int, str], bool] | None = None) -> int:
    age = finding.get("age_seconds")
    age_text = "no heartbeat at all" if age is None else f"last heartbeat {float(age) / 60.0:.0f} min ago"
    detail = f" at stage '{finding['stall_stage']}'" if finding.get("stall_stage") else ""
    text = f"⚠️ Engine not producing signals: status '{finding['status']}'{detail}, {age_text}."
    # One alert per status per hour; a recovery and a new failure alert again.
    return send_owner_alert("engine_silent", {"status": finding["status"]}, text, ttl_seconds=3600, post=post)


async def event_outbox_oldest_age_seconds() -> tuple[float | None, int]:
    """Age of the oldest undelivered ``event_outbox`` row and the backlog size (read-only)."""
    from sqlalchemy import text

    from db.session import get_session

    async with get_session(
        priority="background", label="owner_alerts.outbox_age", timeout_seconds=2.0, drop_if_busy=True
    ) as session:
        row = (
            await session.execute(
                text(
                    "SELECT EXTRACT(EPOCH FROM (NOW() - MIN(created_at))), COUNT(*) FROM event_outbox "
                    "WHERE status IN ('pending','claimed','failed')"
                )
            )
        ).first()
        await session.rollback()
    if not row or row[1] in (None, 0):
        return None, 0
    return (float(row[0]) if row[0] is not None else None), int(row[1])


async def queue_age_findings() -> list[dict[str, Any]]:
    """Queues whose oldest unprocessed item is older than ``OWNER_ALERT_QUEUE_AGE_SECONDS``."""
    limit = _float_env("OWNER_ALERT_QUEUE_AGE_SECONDS", 300.0, 60.0)
    findings: list[dict[str, Any]] = []
    try:
        age, backlog = await event_outbox_oldest_age_seconds()
        if age is not None and age > limit:
            findings.append({"queue": "event_outbox", "age_seconds": round(age), "backlog": backlog,
                             "limit_seconds": limit})
    except Exception as exc:
        logger.debug("[owner_alert] event_outbox age unavailable: %s", type(exc).__name__)
    try:
        from core.redis_streams import telegram_update_stream

        stream = telegram_update_stream()
        if stream.configured:
            age = await stream.oldest_unprocessed_age_seconds()
            if age is not None and age > limit:
                findings.append({"queue": "telegram_updates", "age_seconds": round(age), "backlog": None,
                                 "limit_seconds": limit})
    except Exception as exc:
        logger.debug("[owner_alert] telegram stream age unavailable: %s", type(exc).__name__)
    return findings


def queue_age_alert(finding: dict[str, Any], *, post: Callable[[str, int, str], bool] | None = None) -> int:
    backlog = f", {finding['backlog']} items waiting" if finding.get("backlog") else ""
    text = (
        f"⏳ Queue backing up: {finding['queue']} oldest item is "
        f"{float(finding['age_seconds']) / 60.0:.0f} min old (limit {float(finding['limit_seconds']) / 60.0:.0f} min){backlog}."
    )
    return send_owner_alert("queue_age", {"queue": finding["queue"]}, text, ttl_seconds=3600, post=post)


async def signal_drought_finding() -> dict[str, Any] | None:
    """No signal issued for ``OWNER_ALERT_SIGNAL_DROUGHT_HOURS`` (default 8), with the top reasons.

    Production, 9 Nov 2026: a change made one gate reject every candidate and
    no signal went out all day, but nothing alerted the owner. Read-only.
    """
    from sqlalchemy import text

    from db.session import get_session

    hours = _float_env("OWNER_ALERT_SIGNAL_DROUGHT_HOURS", 8.0, 1.0)
    window_rows = int(_float_env("OWNER_ALERT_SIGNAL_DROUGHT_DECISION_ROWS", 40000.0, 1000.0))
    async with get_session(
        priority="background", label="owner_alerts.signal_drought", timeout_seconds=3.0, drop_if_busy=True
    ) as session:
        age = (
            await session.execute(
                text("SELECT EXTRACT(EPOCH FROM ((NOW() AT TIME ZONE 'utc') - MAX(created_at))) FROM signals")
            )
        ).scalar()
        if age is not None and float(age) <= hours * 3600:
            await session.rollback()
            return None
        # A literal id bound keeps this an index range scan; a subquery bound let
        # the planner scan the whole 4.7 M-row table (15 s per check, 9 Nov 2026).
        newest_id = (await session.execute(text("SELECT MAX(id) FROM decision_log"))).scalar() or 0
        rows = (
            await session.execute(
                text(
                    "SELECT LEFT(REGEXP_REPLACE(COALESCE(reason, decision), '[0-9]+([.][0-9]+)?', 'N', 'g'), 90) AS r, "
                    "COUNT(*) AS n FROM decision_log "
                    "WHERE id > :floor AND decision <> 'issued' "
                    # Advisory ML verdicts and challenger shadow rows are logged as
                    # rejections but block nothing; counting them made the alert
                    # name the ML filter for a 131 h drought (14 Dec 2026).
                    "AND COALESCE(reason, '') NOT IN ('candidate_shadow_observation') "
                    "AND COALESCE(meta ->> 'ml_gate_mode', '') <> 'advisory' "
                    "GROUP BY 1 ORDER BY 2 DESC LIMIT 3"
                ),
                {"floor": max(0, int(newest_id) - window_rows)},
            )
        ).all()
        # 11 Nov 2026: the setup-evidence snapshot was 19 h stale and the fail-closed
        # filter blocked everything, yet the alert only named the advisory ML filter.
        evidence_age = (
            await session.execute(
                text("SELECT EXTRACT(EPOCH FROM (NOW() - updated_at)) FROM runtime_state WHERE key = 'segment_evidence:v1'")
            )
        ).scalar()
        await session.rollback()
    return {
        "hours_since_last_signal": None if age is None else round(float(age) / 3600.0, 1),
        "limit_hours": hours,
        "top_reasons": [{"reason": str(r[0]), "count": int(r[1])} for r in rows],
        "segment_evidence_age_hours": None if evidence_age is None else round(float(evidence_age) / 3600.0, 1),
    }


_DROUGHT_LAST_CHECK = {"at": 0.0}


async def _signal_drought_throttled() -> dict[str, Any] | None:
    """The drought check needs minutes, not seconds: run it at most every 15 min per process."""
    import time

    every = _float_env("OWNER_ALERT_SIGNAL_DROUGHT_CHECK_SECONDS", 900.0, 120.0)
    now = time.monotonic()
    if _DROUGHT_LAST_CHECK["at"] and now - _DROUGHT_LAST_CHECK["at"] < every:
        return None
    _DROUGHT_LAST_CHECK["at"] = now
    return await signal_drought_finding()


def signal_drought_alert(finding: dict[str, Any], *, post: Callable[[str, int, str], bool] | None = None) -> int:
    since = finding.get("hours_since_last_signal")
    since_text = "no signal has ever been issued" if since is None else f"no signal issued for {since:.1f} h"
    reasons = "; ".join(f"{row['reason']} ×{row['count']}" for row in finding.get("top_reasons") or [])
    text = f"📭 Signal drought: {since_text}. Top rejection reasons: {reasons or 'none recorded'}."
    top = str((finding.get("top_reasons") or [{"reason": ""}])[0]["reason"]).lower()
    if top.startswith("ml_filter") or top.startswith("ml "):
        # 10 Nov 2026: a 42-day-old champion never cleared the 0.70 bar and the alert did not say so.
        try:
            from ml.lifecycle_status import lifecycle_status

            ml = lifecycle_status()
            run = ml.get("last_training_run") or {}
            text += (f" The ML filter is the main blocker: champion trained {ml.get('champion_age_days')} days ago"
                     f"{' (stale)' if ml.get('stale') else ''}; last retraining {run.get('status', 'unknown')}"
                     f"{(': ' + str(ml.get('why_not_replaced'))) if ml.get('stale') else ''}. Details: /ml_status.")
        except Exception:
            text += " The ML filter is the main blocker; see /ml_status."
    evidence_age = finding.get("segment_evidence_age_hours")
    if evidence_age is None or float(evidence_age) > 0.5:
        text = (f"{text} Setup-evidence snapshot is "
                f"{'missing' if evidence_age is None else f'{float(evidence_age):.1f} h old'}: while ML is advisory the "
                "setup filter fails closed, so every candidate is blocked until the worker refreshes it.")
    # The dominant reason is the evidence key: a new cause alerts again at once.
    key = (finding.get("top_reasons") or [{"reason": "none"}])[0]["reason"]
    return send_owner_alert("signal_drought", {"reason": key}, text, ttl_seconds=6 * 3600, post=post)


_ML_LAST_CHECK = {"at": 0.0}


def ml_stale_finding(*, force: bool = False) -> dict[str, Any] | None:
    """The champion is older than ML_CHAMPION_STALE_DAYS (default 14); checked at most hourly."""
    import time

    now = time.monotonic()
    if not force and _ML_LAST_CHECK["at"] and now - _ML_LAST_CHECK["at"] < 3600:
        return None
    _ML_LAST_CHECK["at"] = now
    from ml.lifecycle_status import lifecycle_status

    status = lifecycle_status()
    return status if status.get("stale") else None


def ml_stale_alert(finding: dict[str, Any], *, post: Callable[[str, int, str], bool] | None = None) -> int:
    text = (f"🧠 ML model is stale: the champion was trained {finding.get('champion_age_days')} days ago "
            f"({finding.get('champion_trained_at')}). Why it was not replaced: {finding.get('why_not_replaced')}.")
    # One alert per champion per day: the "why" text changes between training
    # attempts, which re-sent the alert several times a day (Dec 2026).
    return send_owner_alert("ml_model_stale", {"champion": str(finding.get("champion_trained_at"))}, text,
                            ttl_seconds=24 * 3600, post=post)


async def run_checks_once(*, read_heartbeat: Callable[[], Any] | None = None) -> dict[str, Any]:
    """One worker pass: engine heartbeat and queue ages. Returns what was found."""
    import asyncio

    if read_heartbeat is None:
        from core.redis_state import state

        def read_heartbeat() -> Any:
            return state.get_sync("engine:last_cycle")

    raw = await asyncio.wait_for(asyncio.to_thread(read_heartbeat), timeout=5.0)
    engine = engine_heartbeat_finding(raw)
    if engine is not None:
        await asyncio.to_thread(engine_silent_alert, engine)
    queues = await queue_age_findings()
    for finding in queues:
        await asyncio.to_thread(queue_age_alert, finding)
    drought = None
    try:
        drought = await _signal_drought_throttled()
        if drought is not None:
            await asyncio.to_thread(signal_drought_alert, drought)
    except Exception as exc:
        logger.debug("[owner_alert] signal drought check unavailable: %s", type(exc).__name__)
    ml_stale = None
    try:
        ml_stale = await asyncio.to_thread(ml_stale_finding)
        if ml_stale is not None:
            await asyncio.to_thread(ml_stale_alert, ml_stale)
    except Exception as exc:
        logger.debug("[owner_alert] ml staleness check unavailable: %s", type(exc).__name__)
    return {"engine": engine, "queues": queues, "signal_drought": drought, "ml_stale": ml_stale}


__all__ = [
    "RUNBOOK",
    "engine_heartbeat_finding",
    "engine_silent_alert",
    "engine_stall_alert",
    "queue_age_alert",
    "queue_age_findings",
    "run_checks_once",
    "send_owner_alert",
    "ml_stale_alert",
    "ml_stale_finding",
    "signal_drought_alert",
    "signal_drought_finding",
]
