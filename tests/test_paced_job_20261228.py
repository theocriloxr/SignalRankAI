"""Paid background jobs: no rerun on restart, quick retry after a refused pass (28 Dec 2026)."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from services import daily_pick, paced_job

NOW = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
DAY = 86400.0


def _doc(hours_ago, ok=True):
    return {"ok": ok, "generated_at": (NOW - timedelta(hours=hours_ago)).isoformat()}


def test_due_time_comes_from_last_success():
    due = paced_job.seconds_until_due
    assert due(None, DAY, NOW) == 0
    assert due(_doc(1, ok=False), DAY, NOW) == 0
    assert due(_doc(6), DAY, NOW) == 18 * 3600
    assert due(_doc(30), DAY, NOW) == 0
    assert due({"ok": True, "generated_at": "rubbish"}, DAY, NOW) == 0
    assert due(_doc(-500), DAY, NOW) == DAY  # clock skew cannot park the job


def _drive(monkeypatch, *, outcomes, latest):
    """Run the loop until the outcomes run out; return the sleeps it asked for."""
    sleeps, runs = [], iter(outcomes)

    async def sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) > len(outcomes):
            raise asyncio.CancelledError

    async def run_once():
        item = next(runs)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(paced_job.asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(paced_job.paced_loop(name="t", run_once=run_once, latest=lambda: latest, interval=7 * DAY,
                                         startup_delay=5, logger=logging.getLogger("t")))
    return sleeps


def test_busy_database_retries_in_minutes_not_a_week(monkeypatch):
    sleeps = _drive(monkeypatch, outcomes=[RuntimeError("deferred"), {"ok": True}], latest=None)
    assert sleeps == [5, paced_job.CRASH_RETRY, 7 * DAY]


def test_missing_key_and_claude_errors_wait_longer(monkeypatch):
    sleeps = _drive(monkeypatch, outcomes=[{"ok": False, "error": "claude_not_available"}, {"ok": False, "error": "refusal"}],
                    latest=None)
    assert sleeps == [5, paced_job.NOT_CONFIGURED_RETRY, paced_job.CLAUDE_ERROR_RETRY]


def test_restart_does_not_repeat_a_recent_paid_run(monkeypatch):
    fresh = {"ok": True, "generated_at": datetime.now(timezone.utc).isoformat()}
    sleeps = _drive(monkeypatch, outcomes=[AssertionError("must not run")], latest=fresh)
    assert sleeps[1] > 6 * DAY


def _evidence(monkeypatch, fail_first):
    calls = {"n": 0}

    @asynccontextmanager
    async def session(_label, _timeout=15.0):
        calls["n"] += 1
        if fail_first and calls["n"] == 1:
            raise RuntimeError("analytics DB work deferred")

        async def execute(*_a, **_k):
            return SimpleNamespace(all=lambda: [("tp1", 1.5)] * 400)

        async def rollback():
            return None

        yield SimpleNamespace(execute=execute, rollback=rollback)

    monkeypatch.setattr(daily_pick, "_session", session)
    cfg = dict(daily_pick.config(), evidence_days=3, evidence_since=datetime(2020, 1, 1))
    return asyncio.run(daily_pick.population_evidence(cfg))


def test_unreadable_day_blocks_ready_for_live(monkeypatch):
    complete = _evidence(monkeypatch, fail_first=False)
    assert complete["days_skipped"] == [] and complete["ready_for_live"] is True
    partial = _evidence(monkeypatch, fail_first=True)
    assert len(partial["days_skipped"]) == 1 and partial["ready_for_live"] is False


def test_days_before_the_forward_start_are_not_read(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("no day qualifies yet")

    monkeypatch.setattr(daily_pick, "_session", boom)
    cfg = dict(daily_pick.config(), evidence_since=datetime(2100, 1, 1))
    judged = asyncio.run(daily_pick.population_evidence(cfg))
    assert judged["days_skipped"] == [] and judged["ready_for_live"] is False


def test_short_jobs_wait_for_the_database_instead_of_giving_up():
    """Rank alerts, idea tracking and post-deploy jobs woke together and refused each other (28 Dec)."""
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    for name in ("services/rank_alerts", "services/trade_ideas", "services/post_deploy_maintenance",
                 "services/data_corrections", "services/asset_class_backfill", "services/daily_teaser",
                 "services/gate_scorecard", "ml/trade_review", "ml/lifecycle_status"):
        calls = re.findall(r'get_session\(priority=(?:"analytics"|DBPriority\.ANALYTICS)[^()]*\)',
                           (root / f"{name}.py").read_text())
        assert calls, name
        assert all("drop_if_busy=False" in call for call in calls), name


def test_failed_trade_review_retries_soon_instead_of_next_cycle(monkeypatch):
    from ml import trade_review

    waits = []

    class Stop:
        def is_set(self):
            return len(waits) > 2

        def wait(self):
            return None

    async def wait_for(_awaitable, timeout):
        waits.append(timeout)
        raise asyncio.TimeoutError

    outcomes = iter([RuntimeError("busy"), {}])

    async def refresh(_days):
        result = next(outcomes)
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(trade_review, "refresh", refresh)
    monkeypatch.setattr(asyncio, "wait_for", wait_for)
    monkeypatch.setenv("TRADE_REVIEW_INTERVAL_SECONDS", "21600")
    asyncio.run(trade_review.trade_review_loop(Stop()))
    assert waits[1:] == [1800.0, 21600.0]
