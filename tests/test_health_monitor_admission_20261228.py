"""The health monitor must get a database slot even when analytics fills both (28 Dec 2026)."""
from __future__ import annotations

import asyncio
import inspect

import pytest

from db.priority import DBAdmissionController
from engine.adaptive import learning, lifecycle, repository


def _controller() -> DBAdmissionController:
    return DBAdmissionController(2, foreground_reserve=0, critical_limit=1, analytics_limit=2, background_limit=2)


def test_waiting_critical_work_gets_the_next_free_slot():
    async def run():
        gate = _controller()
        for _ in range(2):
            assert await gate.acquire_async("analytics", timeout_s=0)
        order = []

        async def want(priority):
            assert await gate.acquire_async(priority, timeout_s=2)
            order.append(priority)

        analytics = asyncio.create_task(want("analytics"))
        await asyncio.sleep(0.02)
        critical = asyncio.create_task(want("critical"))
        await asyncio.sleep(0.02)
        gate.release("analytics")
        await critical
        await asyncio.sleep(0.05)
        assert order == ["critical"]
        gate.release("critical")
        await analytics
        assert order == ["critical", "analytics"]

    asyncio.run(run())


def test_newly_arriving_analytics_cannot_jump_the_queue():
    async def run():
        gate = _controller()
        for _ in range(2):
            assert await gate.acquire_async("analytics", timeout_s=0)
        critical = asyncio.create_task(gate.acquire_async("critical", timeout_s=2))
        await asyncio.sleep(0.02)
        gate.release("analytics")
        assert not await gate.acquire_async("analytics", timeout_s=0, nonblocking=True)
        assert await critical

    asyncio.run(run())


def test_queued_critical_work_does_not_idle_a_slot_it_cannot_use():
    async def run():
        gate = _controller()
        assert await gate.acquire_async("critical", timeout_s=0)
        second = asyncio.create_task(gate.acquire_async("critical", timeout_s=1))
        await asyncio.sleep(0.02)
        assert await gate.acquire_async("analytics", timeout_s=0, nonblocking=True)
        gate.release("critical")
        assert await second

    asyncio.run(run())


def test_health_check_and_lease_renewal_are_both_critical():
    for function in (learning.monitor_profile_health, repository.publish_approved_profiles):
        source = inspect.getsource(function)
        assert 'priority="critical"' in source and "health_db_timeout_seconds()" in source


def test_health_wait_is_bounded_inside_the_lease(monkeypatch):
    monkeypatch.delenv("ADAPTIVE_HEALTH_DB_TIMEOUT_SECONDS", raising=False)
    monkeypatch.delenv("ADAPTIVE_HEALTH_INTERVAL_SECONDS", raising=False)
    lease = lifecycle.approval_lease("p")
    # One interval plus both database waits must fit inside a lease.
    assert lifecycle.health_interval_seconds() + 2 * lifecycle.health_db_timeout_seconds() < (
        lease["expires_at"] - lease["issued_at"])
    monkeypatch.setenv("ADAPTIVE_HEALTH_DB_TIMEOUT_SECONDS", "nan")
    with pytest.raises(ValueError):
        lifecycle.health_db_timeout_seconds()
