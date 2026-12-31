"""Read cache for rarely-changing data, with shared invalidation (28 Dec 2026)."""
from __future__ import annotations

import asyncio

import pytest

from services import read_cache


class FakeRedis:
    def __init__(self):
        self.data: dict[str, int] = {}

    def get(self, key):
        return self.data.get(key)

    def incr(self, key):
        self.data[key] = int(self.data.get(key) or 0) + 1
        return self.data[key]


@pytest.fixture
def redis(monkeypatch):
    fake = FakeRedis()
    monkeypatch.setattr(read_cache, "_redis", lambda: fake)
    monkeypatch.setattr(read_cache, "VERSION_CHECK_SECONDS", 0.0)
    read_cache.clear()
    yield fake
    read_cache.clear()


def _counter():
    calls = {"n": 0}

    async def load():
        calls["n"] += 1
        return {"value": calls["n"]}

    return calls, load


def test_second_read_is_served_from_cache(redis):
    calls, load = _counter()
    assert asyncio.run(read_cache.cached("x", 60, load)) == {"value": 1}
    assert asyncio.run(read_cache.cached("x", 60, load)) == {"value": 1}
    assert calls["n"] == 1


def test_invalidate_reloads_on_next_read(redis):
    calls, load = _counter()
    asyncio.run(read_cache.cached("x", 60, load))
    read_cache.invalidate("x")
    assert asyncio.run(read_cache.cached("x", 60, load)) == {"value": 2}


def test_another_process_invalidation_is_seen(redis):
    calls, load = _counter()
    asyncio.run(read_cache.cached("x", 60, load))
    redis.incr(read_cache._PREFIX + "x")  # another process edited the data
    assert asyncio.run(read_cache.cached("x", 60, load)) == {"value": 2}


def test_ttl_expiry_without_redis(monkeypatch):
    monkeypatch.setattr(read_cache, "_redis", lambda: None)
    read_cache.clear()
    calls, load = _counter()
    asyncio.run(read_cache.cached("y", 0.0, load))
    asyncio.run(read_cache.cached("y", 0.0, load))
    assert calls["n"] == 2
    read_cache.invalidate("y")  # no Redis: must not raise


def test_concurrent_misses_load_once(redis):
    calls = {"n": 0}

    async def slow():
        calls["n"] += 1
        await asyncio.sleep(0.01)
        return 1

    async def main():
        return await asyncio.gather(*(read_cache.cached("z", 60, slow) for _ in range(5)))

    assert asyncio.run(main()) == [1] * 5
    assert calls["n"] == 1


def test_writers_invalidate_after_commit():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    seg = (root / "services" / "segment_evidence.py").read_text()
    store = seg.index('await _with_retry(store, "segment_evidence_refresh.store")')
    assert seg.index("read_cache.invalidate(SNAPSHOT_CACHE)") > store
    boot = (root / "tools" / "bootstrap_ecosystem.py").read_text()
    assert boot.index('read_cache.invalidate("billing_products")') > boot.index("await session.commit()")
    api = (root / "web" / "platform_api.py").read_text()
    assert 'BILLING_PRODUCTS_CACHE = "billing_products"' in api
    gate_reads = (root / "engine" / "core.py").read_text()
    assert "load_snapshot_cached" not in gate_reads  # gate decisions read the stored row
