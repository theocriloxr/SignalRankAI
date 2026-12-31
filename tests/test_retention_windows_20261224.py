"""Retention sweeps fixed id windows and resumes from a cursor (24 Dec 2026).

Production evidence: every pass failed with "statement timeout" because the
old ``ORDER BY id LIMIT n`` delete had to read past millions of kept rows and
dead tuples to find n deletable ones; decision_log grew to 11 GB with rows
back to September despite a 30-day setting.
"""
from __future__ import annotations

import asyncio
import contextlib

import pytest

from db import storage_maintenance as sm

DAY = 86400.0


class _Res:
    def __init__(self, value=None, row=None, rowcount=0):
        self._value, self._row, self.rowcount = value, row, rowcount

    def scalar(self):
        return self._value

    def first(self):
        return self._row


class _Table:
    """Rows: id -> (age_days, kind) with kind in {'other', 'ml_tracked', 'ml_untracked'}."""

    def __init__(self, rows):
        self.rows = dict(rows)
        self.windows: list[tuple[str, int, int]] = []
        self.fail_wide_windows_over = None


class _Session:
    def __init__(self, table: _Table):
        self.t = table

    async def execute(self, statement, params=None):
        sql = str(statement)
        params = params or {}
        if "set_config" in sql:
            return _Res()
        if "MAX(id)" in sql:
            return _Res(max(self.t.rows, default=0))
        if "MIN(id)" in sql:
            return _Res(min(self.t.rows, default=0))
        if "ORDER BY id LIMIT 1" in sql:
            ids = sorted(i for i in self.t.rows if i >= int(params["mid"]))
            if not ids:
                return _Res(row=None)
            first = ids[0]
            return _Res(row=(first, self.t.rows[first][0] > int(params["days"])))
        assert "DELETE FROM decision_log AS target" in sql
        lo, hi, max_id, days = (int(params[k]) for k in ("lo", "hi", "max_id", "days"))
        if self.t.fail_wide_windows_over is not None and hi - lo > self.t.fail_wide_windows_over:
            raise RuntimeError("canceling statement due to statement timeout")
        if "NOT (" in sql:
            kind = {"other"}
        elif "IS NOT NULL" in sql:
            kind = {"ml_tracked"}
        else:
            kind = {"ml_untracked"}
        self.t.windows.append((next(iter(kind)), lo, hi))
        doomed = [
            i
            for i, (age, k) in self.t.rows.items()
            if lo <= i < hi and i < max_id and k in kind and age > days
        ]
        for i in doomed:
            del self.t.rows[i]
        return _Res(rowcount=len(doomed))

    async def commit(self):
        return None


def _install(monkeypatch, table, **env):
    @contextlib.asynccontextmanager
    async def fake_session(*_a, **_k):
        yield _Session(table)

    monkeypatch.setattr(sm, "get_session", fake_session)
    monkeypatch.setattr(sm, "_cursors", {})
    monkeypatch.setenv("LEARNING_HISTORY_RETENTION_ENABLED", "1")
    monkeypatch.setenv("LEARNING_HISTORY_RETENTION_BATCH_SIZE", str(env.get("batch", 100)))
    for k, v in env.items():
        if k != "batch":
            monkeypatch.setenv(k, str(v))


def _table():
    # 2000 rows, oldest first. The first 800 are kept ML rejections (tracked,
    # 100 days old: under the 120-day window) - the shape that stalled the old query.
    rows = {}
    for i in range(1, 2001):
        age = 200 - i * 0.095
        if i <= 800:
            rows[i] = (100.0, "ml_tracked")
        elif i % 3 == 0:
            rows[i] = (age, "ml_untracked")
        else:
            rows[i] = (age, "other")
    return _Table(rows)


def test_pass_deletes_only_expired_rows_by_window(monkeypatch):
    table = _table()
    _install(monkeypatch, table)
    totals = asyncio.run(sm.run_learning_history_retention_once())
    assert totals["rejections_tracked"] == 0  # 100 days < 120
    for i, (age, kind) in table.rows.items():
        if kind == "other":
            assert age <= 30
        if kind == "ml_untracked":
            assert age <= 14
    assert all(i in table.rows for i in range(1, 801))
    assert totals["decision_log"] > 0 and totals["rejections_untracked"] > 0
    # every statement covered at most batch_size ids
    assert all(hi - lo <= 100 for _k, lo, hi in table.windows)


def test_pass_stops_on_budget_and_resumes_from_cursor(monkeypatch):
    table = _table()
    _install(monkeypatch, table, LEARNING_HISTORY_RETENTION_PASS_SECONDS=10)
    clock = {"t": 0.0}

    class _Loop:
        def time(self):
            clock["t"] += 1.0  # every check costs one second
            return clock["t"]

    monkeypatch.setattr(sm.asyncio, "get_running_loop", lambda: _Loop())
    asyncio.run(sm.run_learning_history_retention_once())
    assert sm._work_remaining is True
    first_windows = len(table.windows)
    cursor = dict(sm._cursors)
    assert cursor.get("decision_log", 0) > 1
    table.windows.clear()
    asyncio.run(sm.run_learning_history_retention_once())
    # the second pass starts where the first stopped, not at the front again
    starts = [lo for k, lo, _hi in table.windows if k == "other"]
    assert starts and starts[0] == cursor["decision_log"]
    assert first_windows > 0


def test_timeout_halves_the_window_instead_of_failing_the_pass(monkeypatch):
    table = _table()
    table.fail_wide_windows_over = 30
    _install(monkeypatch, table)
    totals = asyncio.run(sm.run_learning_history_retention_once())
    assert totals["decision_log"] > 0
    assert all(hi - lo <= 30 for _k, lo, hi in table.windows)


def test_disabled_does_nothing(monkeypatch):
    table = _table()
    _install(monkeypatch, table)
    monkeypatch.setenv("LEARNING_HISTORY_RETENTION_ENABLED", "0")
    before = dict(table.rows)
    assert asyncio.run(sm.run_learning_history_retention_once()) == {
        "decision_log": 0,
        "rejections_tracked": 0,
        "rejections_untracked": 0,
    }
    assert table.rows == before


@pytest.mark.parametrize("name", ["LEARNING_HISTORY_RETENTION_PASS_SECONDS", "LEARNING_HISTORY_RETENTION_CATCHUP_SECONDS"])
def test_new_settings_are_bounded(monkeypatch, name):
    monkeypatch.setenv(name, "999999")
    cfg = sm.retention_config()
    key = "pass_seconds" if "PASS" in name else "catchup_seconds"
    assert cfg[key] == 3600
