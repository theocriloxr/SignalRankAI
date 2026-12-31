"""Forward setups are replayed before the old backfill, and no finished window is lost (29 Dec 2026)."""
import asyncio
import json
from contextlib import asynccontextmanager
from datetime import datetime

import pytest

from services import replay_shadow as rs

TOP, FLOOR, OLD = 3000, 2000, 1000


class _Result:
    def __init__(self, value=None):
        self.value = value

    def scalar(self):
        return self.value

    def mappings(self):
        return self

    def all(self):
        return []


class _Db:
    def __init__(self, floor=FLOOR):
        self.floor, self.saved, self.windows, self.fail_write = floor, None, [], False

    async def get(self, _model, _key):
        return type("Row", (), {"value": self.saved})() if self.saved else None

    async def execute(self, stmt, params=None):
        sql, params = str(stmt), params or {}
        if "INSERT INTO runtime_state" in sql:
            if self.fail_write:
                raise RuntimeError("busy")
            self.saved = json.loads(params["v"])
        elif "ml_shadow_predictions" in sql:
            return _Result(str(OLD - 1))
        elif "id >= :lo" in sql:
            self.windows.append((params["lo"], params["hi"]))
        elif "created_at >= :s" in sql:
            return _Result(self.floor)
        elif "created_at >= :c" in sql:
            return _Result(TOP + 1)
        return _Result()

    def add_all(self, _rows):
        pass

    async def commit(self):
        pass

    async def rollback(self):
        pass


@pytest.fixture
def db(monkeypatch):
    fake = _Db()

    @asynccontextmanager
    async def session(_label):
        yield fake

    monkeypatch.setattr(rs, "_session", session)
    monkeypatch.setattr(rs, "_cursors", {})
    monkeypatch.delenv("REPLAY_SHADOW_FORWARD_SINCE", raising=False)
    return fake


def test_new_setups_first_then_backfill_and_every_row_once(db):
    asyncio.run(rs.run_once())
    assert db.windows[0][0] == FLOOR
    seen = [i for lo, hi in db.windows for i in range(lo, hi)]
    assert len(seen) == len(set(seen)) and set(seen) == set(range(OLD, TOP + 1))
    assert seen.index(TOP) < seen.index(OLD)


def test_restart_resumes_both_positions(db, monkeypatch):
    asyncio.run(rs.run_once())
    db.windows.clear()
    monkeypatch.setattr(rs, "_cursors", {})
    asyncio.run(rs.run_once())
    assert db.windows == []


def test_failed_write_repeats_the_window(db):
    db.fail_write = True
    with pytest.raises(RuntimeError):
        asyncio.run(rs.run_once())
    db.fail_write = False
    asyncio.run(rs.run_once())
    assert db.windows[0] == db.windows[1]


def test_without_forward_rows_the_backfill_still_runs_and_floor_is_found_later(db, monkeypatch):
    db.floor = None
    asyncio.run(rs.run_once())
    assert db.windows[0][0] == OLD and rs._cursors == {}
    db.floor = FLOOR
    asyncio.run(rs.run_once())
    assert rs._cursors["floor"] == FLOOR


def test_session_waits_for_the_database(monkeypatch):
    import db.session as sessions

    seen = {}
    monkeypatch.setattr(sessions, "get_session", lambda **kw: seen.update(kw))
    rs._session("x")
    assert seen["drop_if_busy"] is False


def test_forward_date_matches_the_daily_pick_and_bad_values_fall_back(monkeypatch):
    from services import daily_pick

    monkeypatch.delenv("REPLAY_SHADOW_FORWARD_SINCE", raising=False)
    monkeypatch.delenv("DAILY_PICK_EVIDENCE_SINCE", raising=False)
    assert rs.config()["forward_since"] == daily_pick.config()["evidence_since"]
    monkeypatch.setenv("REPLAY_SHADOW_FORWARD_SINCE", "nonsense")
    assert rs.config()["forward_since"] == datetime(2026, 12, 28)
