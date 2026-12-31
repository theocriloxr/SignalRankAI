"""FRD-driven QA fixes (21 Dec 2026), on real PostgreSQL where the bug needed it.

* FR-AU-02: "sign out everywhere" failed on PostgreSQL (untyped NULL parameter), so it
  revoked nothing and returned 500.
* FR-SC-05: a non-object body on /analytics/events returned 500.
"""
from __future__ import annotations

from uuid import uuid4

import time

import pytest

from tests.test_multi_user_isolation_postgres_20261024 import (  # noqa: F401 - fixtures
    _client,
    isolated_postgres,
    platform_app,
)


async def _two_sessions_for_one_user():
    from db.models import User
    from db.session import get_session
    from services.platform.identity import create_session_tokens

    async with get_session() as session:
        user = User(username=f"qa-logout-{uuid4().hex[:12]}", tier="free")
        session.add(user)
        await session.flush()
        first = await create_session_tokens(session, user_id=user.id)
        second = await create_session_tokens(session, user_id=user.id)
        await session.commit()
    return ({"Authorization": f"Bearer {first.access_token}"}, {"Authorization": f"Bearer {second.access_token}"})


@pytest.mark.asyncio
async def test_logout_all_revokes_every_session_on_postgres(isolated_postgres, platform_app):
    phone, laptop = await _two_sessions_for_one_user()
    async with _client(platform_app) as client:
        assert (await client.get("/api/v1/platform/me", headers=laptop)).status_code == 200
        out = await client.post("/api/v1/platform/auth/logout-all", headers=phone)
        assert out.status_code == 200, out.text
        assert out.json()["sessions_revoked"] == 2
        assert (await client.get("/api/v1/platform/me", headers=laptop)).status_code == 401
        assert (await client.get("/api/v1/platform/me", headers=phone)).status_code == 401


@pytest.mark.asyncio
async def test_revoke_all_sessions_can_keep_the_current_one(isolated_postgres, platform_app):
    from db.session import get_session
    from services.platform.identity import create_session_tokens, revoke_all_sessions
    from db.models import User

    async with get_session() as session:
        user = User(username=f"qa-keep-{uuid4().hex[:12]}", tier="free")
        session.add(user)
        await session.flush()
        keep = await create_session_tokens(session, user_id=user.id)
        await create_session_tokens(session, user_id=user.id)
        revoked = await revoke_all_sessions(session, user_id=user.id, except_session_id=keep.session_id)
        await session.commit()
    assert revoked == 1


@pytest.mark.asyncio
async def test_analytics_event_rejects_non_object_bodies(isolated_postgres, platform_app):
    headers, _ = await _two_sessions_for_one_user()
    async with _client(platform_app) as client:
        for body in (b"", b"null", b"[1,2]", b"not json"):
            r = await client.post("/api/v1/platform/analytics/events", content=body,
                                  headers={**headers, "content-type": "application/json"})
            assert r.status_code == 422, (body, r.status_code, r.text)


@pytest.mark.asyncio
async def test_public_track_record_builds_once_and_serves_stale_while_refreshing(monkeypatch):
    """FR-WB-07 / NFR-01: the public record took ~15 s cold; concurrent cold requests each built it."""
    import asyncio
    import contextlib

    import services.public_track_record as tr

    builds = []

    async def slow_build(session):
        builds.append(1)
        await asyncio.sleep(0.05)
        return {"n": len(builds)}

    class _S:
        async def rollback(self):
            pass

    @contextlib.asynccontextmanager
    async def factory():
        yield _S()

    monkeypatch.setattr(tr, "build_track_record", slow_build)
    monkeypatch.setattr(tr, "_CACHE", {})
    monkeypatch.setattr(tr, "_LOCK", None)
    monkeypatch.setattr(tr, "_REFRESH", None)
    shared = {}

    async def shared_get():
        return shared.get("x")

    async def shared_set(record):
        shared["x"] = (time.time(), record)

    monkeypatch.setattr(tr, "_shared_get", shared_get)
    monkeypatch.setattr(tr, "_shared_set", shared_set)
    results = await asyncio.gather(*(tr.cached_track_record(factory) for _ in range(20)))
    assert len(builds) == 1 and all(r == {"n": 1} for r in results)

    stamp, record = tr._CACHE["record"]
    tr._CACHE["record"] = (stamp - tr._TTL_SECONDS - 1, record)  # expire it
    assert await tr.cached_track_record(factory) == {"n": 1}  # stale copy, no wait
    await tr._REFRESH
    assert len(builds) == 2 and tr._CACHE["record"][1] == {"n": 2}

    # A new worker process (empty local cache) serves the shared copy without building.
    monkeypatch.setattr(tr, "_CACHE", {})
    assert await tr.cached_track_record(factory) == {"n": 2} and len(builds) == 2
    # A stale shared copy is served at once and refreshed in the background.
    monkeypatch.setattr(tr, "_CACHE", {})
    shared["x"] = (time.time() - tr._TTL_SECONDS - 5, {"n": 2})
    assert await tr.cached_track_record(factory) == {"n": 2}
    await tr._REFRESH
    assert len(builds) == 3 and shared["x"][1] == {"n": 3}


def test_telegram_plan_gate_keeps_paid_asset_classes_from_free_users(monkeypatch):
    """FR-DL-01: FREE is crypto and FX only; Telegram dispatch checked only the score."""
    from signalrank_telegram.tier_delivery import TierDeliveryManager

    monkeypatch.setattr("services.asset_mapper.classify_asset",
                        lambda a: {"AAPL": "stock", "SPX500": "index", "XAUUSD": "commodity", "EURUSD": "forex",
                                   "BTCUSDT": "crypto"}.get(a, ""))
    mgr = TierDeliveryManager.__new__(TierDeliveryManager)
    for asset, free_ok in (("AAPL", False), ("SPX500", False), ("XAUUSD", False), ("EURUSD", True),
                           ("BTCUSDT", True), ("UNKNOWN1", True)):
        assert mgr.asset_class_allowed("free", {"asset": asset}) is free_ok, asset
        for tier in ("premium", "vip", "admin", "owner"):
            assert mgr.asset_class_allowed(tier, {"asset": asset}) is True, (tier, asset)
    assert mgr.asset_class_allowed("free", {"asset": "X", "asset_class": "equities"}) is False


def test_telegram_dispatch_applies_the_plan_gate():
    from pathlib import Path

    source = (Path(__file__).resolve().parents[1] / "signalrank_telegram" / "bot.py").read_text(encoding="utf-8")
    gate = source.index("# Canonical tier quality gate")
    assert "delivery_mgr.asset_class_allowed(routing_tier, _sig)" in source[gate:gate + 2500]


def test_optional_alert_emails_link_to_turn_them_off(monkeypatch):
    """FR-NT-02: alert and digest emails said why they arrived but not how to stop them."""
    monkeypatch.setenv("APP_BASE_URL", "https://app.example")
    from services.notification_channels import render_event_email
    from services.platform.email_layout import EmailContent, render_email

    subject, plain, html_doc = render_event_email("Target hit", "TP1 reached on EURUSD", "https://app.example/app")
    assert "https://app.example/app/notifications" in plain and "https://app.example/app/notifications" in html_doc
    assert html_doc.startswith("<!doctype html>") and html_doc.rstrip().endswith("</html>")
    _s, plain2, html2 = render_email(EmailContent(subject="Reset", heading="Reset your password"))
    assert "turn off these emails" not in plain2 and "turn off these emails" not in html2

