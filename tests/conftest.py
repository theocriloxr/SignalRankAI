"""Repository-wide pytest dependency boundaries."""
from __future__ import annotations

import sys

# SignalRankAI is asyncio-native and does not declare Eventlet. Some developer
# machines have an unrelated user-level Eventlet install; curl_cffi probes for
# it opportunistically and emits a deprecation warning. Mark the undeclared
# optional module unavailable so tests exercise the production dependency set.
sys.modules.setdefault("eventlet", None)


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_read_cache():
    """Each test starts with an empty in-process read cache (services.read_cache, 28 Dec 2026)."""
    from services import read_cache

    read_cache.clear()
    yield
    read_cache.clear()
