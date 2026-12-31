"""Signal-drought alerts must name what actually blocks signals.

Production, 14 Dec 2026: no signal for 131 h, and every alert said "the ML
filter is the main blocker". The ML gate was advisory: those rows are logged
as rejections but the candidate continues. Challenger shadow observations are
logged the same way. Neither blocks anything, so neither may lead the alert.
The stale-model alert also re-sent several times a day because its dedupe key
was the changing "why" text.
"""
from __future__ import annotations

import asyncio
import os

import pytest

_PG_DSN = os.getenv("SIGNALRANK_TEST_PG_DSN", "")


@pytest.mark.skipif(not _PG_DSN, reason="set SIGNALRANK_TEST_PG_DSN to an owned scratch PostgreSQL at head")
def test_advisory_and_shadow_rows_do_not_lead_the_drought_alert(monkeypatch):
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from db.session import _normalize_database_url
    from observability import owner_alerts

    url = _normalize_database_url(_PG_DSN, async_driver=True)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("OWNER_ALERT_SIGNAL_DROUGHT_HOURS", "1")

    async def scenario():
        from db.session import dispose_engine_for_event_loop

        engine = create_async_engine(url)
        insert = text(
            "INSERT INTO decision_log(asset, timeframe, decision, reason, meta, created_at) VALUES "
            "('DROUGHTADV','1h','rejected',:r,CAST(:m AS JSON), NOW() AT TIME ZONE 'utc')"
        )
        try:
            async with engine.begin() as conn:
                await conn.execute(text("DELETE FROM decision_log WHERE asset='DROUGHTADV'"))
                for _ in range(900):
                    await conn.execute(insert, {"r": "ml_filter", "m": '{"ml_gate_mode": "advisory"}'})
                    await conn.execute(insert, {"r": "candidate_shadow_observation", "m": "{}"})
                for _ in range(600):
                    await conn.execute(insert, {"r": "drought_test_real_blocker", "m": "{}"})
                newest = (await conn.execute(text("SELECT MAX(created_at) FROM signals"))).scalar()
            finding = await owner_alerts.signal_drought_finding()
            return newest, finding
        finally:
            async with engine.begin() as conn:
                await conn.execute(text("DELETE FROM decision_log WHERE asset='DROUGHTADV'"))
            await engine.dispose()
            await dispose_engine_for_event_loop()

    newest, finding = asyncio.run(scenario())
    if finding is None:
        pytest.skip(f"the scratch database has a signal newer than 1 h ({newest})")
    reasons = [row["reason"] for row in finding["top_reasons"]]
    assert reasons[0] == "drought_test_real_blocker"
    assert "candidate_shadow_observation" not in reasons
    assert "ml_filter" not in reasons


def test_a_blocking_ml_rejection_still_counts():
    """Only advisory verdicts are excluded; a certified ML veto is a real blocker."""
    import inspect

    from observability import owner_alerts

    source = inspect.getsource(owner_alerts.signal_drought_finding)
    assert "ml_gate_mode" in source and "'advisory'" in source
    assert "NOT IN ('ml_filter'" not in source


def test_stale_model_alert_is_keyed_on_the_champion_not_the_reason_text(monkeypatch):
    from observability import owner_alerts

    claims = []

    def fake_claim(event_type, evidence, ttl_seconds=0):
        claims.append((event_type, dict(evidence), ttl_seconds))
        return (len(claims) == 1, None)

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123:test")
    monkeypatch.setattr(owner_alerts, "_owner_ids", lambda: [42])
    monkeypatch.setattr("core.health_notifications.claim_health_notification", fake_claim)
    sent = []
    base = {"champion_age_days": 75, "champion_trained_at": "2026-09-29T19:40:45"}
    for why in ("last run: candidate_saved", "the new model failed a promotion check (quality_gate)",
                "a challenger is still collecting forward evidence"):
        owner_alerts.ml_stale_alert({**base, "why_not_replaced": why},
                                    post=lambda token, chat, text: sent.append(text) or True)
    assert len(sent) == 1
    assert {str(c[1]) for c in claims} == {str({"champion": "2026-09-29T19:40:45"})}
    assert all(c[2] == 24 * 3600 for c in claims)
