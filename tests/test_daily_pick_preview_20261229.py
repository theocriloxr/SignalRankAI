"""The daily pick preview reaches the main owner only, once, and always says it is a test."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest

import config
from services import daily_pick
from services import daily_pick_preview as preview

NOW = datetime(2026, 12, 29, 13, 0, tzinfo=timezone.utc)
OWNER = 111


@pytest.fixture(autouse=True)
def _owner(monkeypatch):
    monkeypatch.setattr(config, "OWNER_TELEGRAM_ID", OWNER)
    monkeypatch.setattr(config, "OWNER_TELEGRAM_IDS", {OWNER, 222, 333})
    monkeypatch.setattr(config, "OWNER_IDS", {444})
    monkeypatch.setattr(preview, "_attempted", set())
    monkeypatch.delenv("DAILY_PICK_OWNER_PREVIEW", raising=False)


def _pick(minutes_ago=1, **extra):
    at = NOW - timedelta(minutes=minutes_ago)
    return {"day": "2026-12-29", "asset": "NZDUSD", "timeframe": "15m", "direction": "short", "entry": 0.57123,
            "stop_loss": 0.57223, "target": 0.57023, "target_r": 1.0, "win": 0.57, "outcome": None,
            "picked_at_ms": int(at.timestamp() * 1000), **extra}


def _run(history, answers=(True,), now=NOW):
    out, replies = [], list(answers)

    async def post(chat, message):
        out.append((chat, message))
        reply = replies.pop(0) if replies else True
        if isinstance(reply, Exception):
            raise reply
        return reply

    asyncio.run(preview.notify(history, lambda: None, now=now, post=post))
    return out


def test_only_the_main_owner_gets_it_once_and_it_says_test():
    history = [_pick()]
    out = _run(history)
    assert [chat for chat, _ in out] == [OWNER]
    message = out[0][1]
    assert "UNPROVEN TEST" in message and "Do not use real money" in message and "NZDUSD 15m SHORT" in message
    assert "0.57123" in message and "57%" in message
    assert _run(history) == []


def test_several_operators_without_a_main_owner_means_nobody(monkeypatch):
    monkeypatch.setattr(config, "OWNER_TELEGRAM_ID", 0)
    assert preview.recipient() is None and preview.readiness() == "no_main_owner"
    assert _run([_pick()]) == []


def test_a_late_message_says_the_entry_has_passed():
    assert "entry has probably passed" in _run([_pick(minutes_ago=300)])[0][1]


def test_yesterdays_pick_is_not_sent_late():
    assert _run([_pick(day="2026-12-28")]) == []


def test_result_follows_only_a_pick_that_was_sent():
    sent = _pick(outcome="sl", owner_notice="sent")
    out = _run([sent, _pick(outcome="tp1")])
    assert len(out) == 1 and "hit its stop (-1R)" in out[0][1]
    assert _run([sent]) == []


def test_refused_send_is_retried_but_an_uncertain_one_is_not():
    refused = [_pick()]
    _run(refused, answers=(False,))
    assert len(_run(refused)) == 1
    preview._attempted.clear()
    uncertain = [_pick()]
    _run(uncertain, answers=(TimeoutError(),))
    preview._attempted.clear()  # as after a restart
    assert _run(uncertain) == []


def test_off_switch(monkeypatch):
    monkeypatch.setenv("DAILY_PICK_OWNER_PREVIEW", "0")
    assert _run([_pick()]) == [] and preview.readiness() == "off"


def test_evening_note_once_and_only_without_a_pick():
    out, claimed = [], set()

    async def post(chat, message):
        out.append((chat, message))
        return True

    def claim(day):
        return day not in claimed and not claimed.add(day)

    evening = NOW.replace(hour=20)
    for history, now in (([], NOW), ([_pick()], evening), ([], evening), ([], evening)):
        asyncio.run(preview.notify_no_pick(history, claim, now=now, post=post))
    assert len(out) == 1 and out[0][0] == OWNER


def test_a_message_failure_does_not_cost_the_pick(monkeypatch):
    store = {}
    monkeypatch.setattr(daily_pick, "_redis_get", store.get)
    monkeypatch.setattr(daily_pick, "_redis_set", lambda k, v, ex: store.__setitem__(k, v))

    async def choose(_cfg):
        return {**_pick(), "expectancy_r": 0.15}

    async def boom(*_a, **_k):
        raise RuntimeError("telegram")

    monkeypatch.setattr(daily_pick, "choose", choose)
    monkeypatch.setattr(preview, "notify", boom)
    assert asyncio.run(daily_pick.run_once())["picked"] is True
    assert len(store[daily_pick.HISTORY_KEY]) == 1


@pytest.mark.parametrize("value,shown", [(44502.238, "44,502.24"), (156.1234, "156.123"), (0.00001234, "0.00001234")])
def test_prices_are_readable(value, shown):
    assert preview._price(value) == shown
