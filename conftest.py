import os
import asyncio
import tempfile
from pathlib import Path

import pytest

from tests._dependency_stubs import install_optional_dependency_stubs

install_optional_dependency_stubs()

# Keep pytest runs hermetic and avoid import-time daemon workers that can race
# with the test runner or hit live services in smoke tests.
os.environ.setdefault("SIGNALRANK_DISABLE_BACKGROUND_THREADS", "1")
os.environ.setdefault("PYTHONUNBUFFERED", "1")
# Provider unit tests must not write AI cost ledger rows into whatever database
# DATABASE_URL names; the ledger's own tests enable it explicitly.
os.environ.setdefault("AI_COST_LEDGER_ENABLED", "0")
# Training tests must not rewrite the tracked ml/ml_drift.json while the governance
# test compares the working tree (they clashed when run in parallel, 28 Dec 2026).
os.environ.setdefault("ML_DRIFT_REPORT_PATH", str(Path(tempfile.gettempdir()) / f"ml_drift_test_{os.getpid()}.json"))


async def _inline_to_thread(func, /, *args, **kwargs):
	return func(*args, **kwargs)


if os.environ.get("SIGNALRANK_DISABLE_BACKGROUND_THREADS", "1").strip().lower() in {"1", "true", "yes", "y", "on"}:
	asyncio.to_thread = _inline_to_thread


_IGNORED_MANUAL_TESTS = {
	"test_market_data_manual.py",
	"test_batch_engine.py",
	"test_batch_v2.py",
	"test_signals_diag.py",
	"test_strategy_debug.py",
}


def pytest_ignore_collect(collection_path, config):
	path = Path(str(collection_path))
	return path.name in _IGNORED_MANUAL_TESTS


def pytest_collection_modifyitems(config, items):
	for item in items:
		try:
			obj = getattr(item, "obj", None)
			if obj is not None and asyncio.iscoroutinefunction(obj):
				item.add_marker(pytest.mark.asyncio)
		except Exception:
			continue
