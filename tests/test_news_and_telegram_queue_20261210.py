"""10 Dec 2026: the news sync's forced refresh really asks the providers, and the Telegram update
queue is visible on /readyz (owner alert "telegram_updates oldest item is 126 min old")."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from services import economic_calendar as ec

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def sources(monkeypatch):
    calls = {"ff": 0, "finnhub": 0, "redis": 0, "db": 0, "stored": []}
    soon = datetime.now(timezone.utc) + timedelta(hours=3)
    feeds = {"ff": [{"title": "CPI", "currency": "USD", "impact": "high", "event_time": soon,
                     "forecast": "0.3%", "actual": None, "source": "forex_factory"}],
             "db": [{"title": "Old copy", "currency": "USD", "impact": "high", "event_time": soon, "source": "db"}]}

    def counted(name):
        async def load(*_args):
            calls[name] += 1
            return list(feeds.get(name, []))
        return load

    monkeypatch.setattr(ec, "_fetch_forex_factory", counted("ff"))
    monkeypatch.setattr(ec, "_fetch_finnhub", counted("finnhub"))
    monkeypatch.setattr(ec, "_load_events_from_redis", counted("redis"))
    monkeypatch.setattr(ec, "_load_events_from_db", counted("db"))
    monkeypatch.setattr(ec, "_store_events_in_redis", lambda events: calls["stored"].append(events))
    monkeypatch.setattr(ec, "_EVENTS_CACHE", [])
    monkeypatch.setattr(ec, "_CACHE_FETCHED_AT", None)
    monkeypatch.setattr(ec, "_CACHE_IS_FALLBACK", False)
    return calls, feeds


def test_forced_refresh_asks_the_feed_even_when_a_stored_copy_exists(sources):
    calls, _feeds = sources
    events = asyncio.run(ec.fetch_economic_events(force_refresh=True))
    assert [e["title"] for e in events] == ["CPI"] and events[0]["forecast"] == "0.3%"
    assert calls["ff"] == 1 and calls["db"] == 0 and calls["redis"] == 0 and len(calls["stored"]) == 1


def test_forced_refresh_falls_back_to_the_stored_copy_when_providers_fail(sources):
    calls, feeds = sources
    feeds["ff"] = []
    events = asyncio.run(ec.fetch_economic_events(force_refresh=True))
    assert [e["title"] for e in events] == ["Old copy"]
    assert calls["ff"] == 1 and calls["finnhub"] == 1 and calls["db"] == 1  # providers not asked twice


def test_normal_reads_still_prefer_the_shared_copies(sources):
    calls, _feeds = sources
    events = asyncio.run(ec.fetch_economic_events())
    assert [e["title"] for e in events] == ["Old copy"] and calls["ff"] == 0


def test_sync_worker_keeps_history_and_has_room_for_two_weeks():
    from worker import news_sync_worker as worker

    assert worker.RETENTION_DAYS >= 365 and worker.MAX_EVENTS_PER_SYNC >= 500
    assert worker._figure(" 0.5% ") == "0.5%" and worker._figure("") is None and worker._figure(None) is None


class _FakeRedis:
    def __init__(self, *, now_ms, pending=0, oldest_ms=None):
        self.now_ms, self.pending, self.oldest_ms = now_ms, pending, oldest_ms

    async def xlen(self, name):
        return 7 if name == "s" else 1

    async def xpending(self, name, group):
        if not self.pending:
            return {"pending": 0}
        return {"pending": self.pending, "min": f"{self.oldest_ms}-0"}

    async def xinfo_groups(self, name):
        return [{"name": "g", "last-delivered-id": f"{self.now_ms}-0"}]

    async def xrange(self, name, min, max, count):
        return []


def _stream(client):
    from core.redis_streams import RecoverableStream

    stream = RecoverableStream(name="s", group="g", dead_letter_name="dlq", redis_url="redis://unused")
    stream._client = client
    return stream


def test_stream_snapshot_reports_backlog_read_only(monkeypatch):
    import time

    now_ms = int(time.time() * 1000)
    stuck = asyncio.run(_stream(_FakeRedis(now_ms=now_ms, pending=2, oldest_ms=now_ms - 7_560_000)).snapshot())
    assert stuck["configured"] and stuck["pending"] == 2 and stuck["depth"] == 7 and stuck["dead_letter_depth"] == 1
    assert 7_550 <= stuck["oldest_age_seconds"] <= 7_570   # 126 minutes
    clear = asyncio.run(_stream(_FakeRedis(now_ms=now_ms)).snapshot())
    assert clear["pending"] == 0 and clear["oldest_age_seconds"] is None


def test_stream_snapshot_never_raises():
    class Broken(_FakeRedis):
        async def xlen(self, name):
            raise ConnectionError("down")

    out = asyncio.run(_stream(Broken(now_ms=0)).snapshot())
    assert out == {"configured": True, "error": "ConnectionError"}


def test_readyz_exposes_the_queue_without_ever_failing_readiness():
    source = (ROOT / "railway_main.py").read_text(encoding="utf-8")
    block = source[source.index("# Telegram update queue (10 Dec 2026)"):source.index("# Signal funnel per asset class")]
    assert '"ok": True' in block and '"required": False' in block and "wait_for(_webhook_stream.snapshot()" in block
    assert block.count('"ok": True') == 2   # also on error
