"""Trade replay, position sizing and company news (25 Dec 2026).

Adapted from three MIT-licensed trading skills the owner shared: a seeded
time-of-day Monte Carlo replay with a break-even verdict, risk-based position
sizing (fixed fractional, ATR, half Kelly) and SEC 8-K / headline tagging.
"""
from __future__ import annotations

import asyncio
import math
import random

import pytest

from engine import position_sizer as ps
from engine import trade_replay as tr
from services import filings_monitor as fm

HOUR = 3_600_000


def _walk(n: int, *, seed: int = 7, drift: float = 0.0, vol: float = 0.004, start: float = 100.0):
    rng = random.Random(seed)
    bars, price, t0 = [], start, 1_790_000_000_000 // HOUR * HOUR
    for i in range(n):
        o = price
        c = o * math.exp(drift + rng.gauss(0, vol))
        h = max(o, c) * (1 + abs(rng.gauss(0, vol / 2)))
        low = min(o, c) * (1 - abs(rng.gauss(0, vol / 2)))
        bars.append({"t": t0 + i * HOUR, "o": o, "h": h, "l": low, "c": c})
        price = c
    return bars


# ---------- trade replay ----------

def test_break_even_rate_matches_one_over_one_plus_r():
    assert tr.break_even_rate(1) == 0.5
    assert round(tr.break_even_rate(2), 4) == 0.3333
    assert tr.break_even_rate(3) == 0.25


def test_verdict_weighs_target_r_not_raw_odds():
    # The skill's own example: a 2R plan, 24.1 % target first vs 50.5 % stop first is close to break-even.
    lines = tr.verdict_lines(0.241, 0.505, 0.254, -0.03, 2.0)
    assert lines[0].startswith("Close to break-even")
    assert tr.verdict_lines(0.294, 0.255, 0.451, 0.034, 1.0)[0].startswith("Close to a coin flip")
    assert tr.verdict_lines(0.60, 0.20, 0.20, 0.4, 1.0)[0].startswith("Strongly toward the target")
    assert tr.verdict_lines(0.30, 0.42, 0.28, -0.1, 1.0)[0].startswith("Leans toward the stop")
    assert any("hit neither" in line for line in tr.verdict_lines(0.25, 0.25, 0.50, 0.0, 1.0))


def test_replay_is_seeded_and_repeatable():
    bars = _walk(600)
    start = bars[-1]["t"] + HOUR
    entry = bars[-1]["c"]
    kwargs = dict(bar_ms=HOUR, direction="LONG", entry=entry, stop=entry * 0.99, target=entry * 1.01,
                  start_ms=start, horizon_bars=24, replays=2000)
    a = tr.replay_trade(bars, **kwargs)
    b = tr.replay_trade(bars, **kwargs)
    assert a == b
    odds = a["odds"]
    assert abs(odds["target_first"] + odds["stop_first"] + odds["neither"] - 1) < 1e-3
    assert a["seed"] == 19 and a["replays"] == 2000
    assert a["history"]["trials"] > 0
    assert a["end_price"]["p05"] <= a["end_price"]["median"] <= a["end_price"]["p95"]


def test_replay_never_uses_bars_at_or_after_the_start():
    bars = _walk(600)
    start = bars[400]["t"]
    # Make the future wildly bullish; a leak would show up as near-certain target hits.
    future = [dict(b, o=b["o"] * 3, h=b["h"] * 3, l=b["l"] * 3, c=b["c"] * 3) for b in bars[400:]]
    entry = bars[399]["c"]
    kwargs = dict(bar_ms=HOUR, direction="LONG", entry=entry, stop=entry * 0.99, target=entry * 1.01,
                  start_ms=start, horizon_bars=24, replays=1000)
    assert tr.replay_trade(bars[:400] + future, **kwargs) == tr.replay_trade(bars[:400], **kwargs)


def test_trending_market_leans_toward_the_target_for_a_long():
    bars = _walk(1500, drift=0.002, vol=0.003)
    entry = bars[-1]["c"]
    out = tr.replay_trade(bars, bar_ms=HOUR, direction="LONG", entry=entry, stop=entry * 0.98, target=entry * 1.02,
                          start_ms=bars[-1]["t"] + HOUR, horizon_bars=48, replays=2000)
    assert out["odds"]["target_first"] > out["odds"]["stop_first"]
    assert "toward the target" in out["verdict"][0]
    short = tr.replay_trade(bars, bar_ms=HOUR, direction="SHORT", entry=entry, stop=entry * 1.02,
                            target=entry * 0.98, start_ms=bars[-1]["t"] + HOUR, horizon_bars=48, replays=2000)
    assert short["odds"]["stop_first"] > short["odds"]["target_first"]


@pytest.mark.parametrize("plan,reason", [
    (dict(direction="LONG", entry=100, stop=101, target=102), "losing side"),
    (dict(direction="SHORT", entry=100, stop=101, target=102), "winning side"),
    (dict(direction="UP", entry=100, stop=99, target=102), "LONG or SHORT"),
])
def test_replay_refuses_plans_that_make_no_sense(plan, reason):
    with pytest.raises(tr.ReplayRefused, match=reason):
        tr.replay_trade(_walk(400), bar_ms=HOUR, start_ms=10**15, horizon_bars=10, **plan)


def test_replay_refuses_a_thin_pool():
    bars = _walk(50)
    with pytest.raises(tr.ReplayRefused, match="usable past bars"):
        tr.replay_trade(bars, bar_ms=HOUR, direction="LONG", entry=100, stop=99, target=101,
                        start_ms=bars[-1]["t"] + HOUR, horizon_bars=10)


def test_bars_accept_adapter_timestamps_in_seconds_or_ms():
    rows = [{"timestamp": 1_790_000_000, "open": 1, "high": 2, "low": 0.5, "close": 1.5},
            {"timestamp": 1_790_003_600_000, "open": 1.5, "high": 2, "low": 1, "close": 1.8},
            {"timestamp": 1_790_007_200_000, "open": 1, "high": 0.5, "low": 2, "close": 1}]  # invalid high/low
    bars = tr.normalise_bars(rows)
    assert [b.t for b in bars] == [1_790_000_000_000, 1_790_003_600_000]


# ---------- position sizer ----------

def test_fixed_fractional_matches_the_reference_example():
    out = ps.size_position(account_size=100000, entry=155, stop=148.50, risk_pct=1.0)
    assert out["units"] == 153
    assert out["position_value"] == 23715.0
    assert out["final_risk"] == 994.50
    assert out["final_risk_pct"] == 0.99
    assert out["binding_constraint"] is None


def test_short_and_fractional_floor_never_round_up():
    out = ps.size_position(account_size=1000, entry=100, stop=103, risk_pct=1, fractional=True, precision=2)
    assert out["direction"] == "SHORT"
    assert out["units"] == 3.33
    assert out["final_risk"] <= 10.0


def test_atr_stop_and_value_per_point():
    out = ps.size_position(account_size=100000, entry=155, atr=3.2, atr_multiplier=2, risk_pct=1)
    assert out["method"] == "atr" and out["stop"] == 148.6
    lots = ps.size_position(account_size=10000, entry=1.0850, stop=1.0820, risk_pct=1, value_per_point=100000,
                            fractional=True, precision=2)
    assert lots["units"] == 0.33  # 0.003 x 100,000 = 300 per lot; 100 / 300 = 0.333 floored


def test_half_kelly_budget_and_no_edge():
    out = ps.size_position(account_size=100000, win_rate=0.55, avg_win=2.5, avg_loss=1.0)
    assert out["mode"] == "budget"
    assert out["kelly"]["full_kelly_pct"] == 37.0
    assert out["risk_pct"] == ps.MAX_RISK_PCT  # half Kelly 18.5 % is capped
    assert any("capped" in w for w in out["warnings"])
    none = ps.size_position(account_size=100000, win_rate=0.3, avg_win=1, avg_loss=1, entry=10, stop=9)
    assert none["risk_budget"] == 0 and none["units"] == 0
    assert any("No edge" in w for w in none["warnings"])


def test_strictest_cap_wins_and_is_named():
    out = ps.size_position(account_size=100000, entry=155, stop=148.5, risk_pct=1, max_position_pct=10,
                           max_class_pct=30, current_class_exposure_pct=22)
    assert out["units"] == 51  # 8 % room left in the class: 8000 / 155
    assert out["binding_constraint"] == "max_class_pct"


def test_heat_and_risk_warnings_and_refusals():
    out = ps.size_position(account_size=10000, entry=100, stop=95, risk_pct=3, open_risk_pct=6)
    assert any("above the usual" in w for w in out["warnings"])
    assert any("8 % ceiling" in w for w in out["warnings"])
    with pytest.raises(ps.SizingError):
        ps.size_position(account_size=10000, entry=100, stop=95, risk_pct=6)
    with pytest.raises(ps.SizingError):
        ps.size_position(account_size=10000, entry=100, stop=100, risk_pct=1)
    with pytest.raises(ps.SizingError):
        ps.size_position(account_size=float("nan"), entry=100, stop=95, risk_pct=1)


# ---------- filings and headlines ----------

SEC_ATOM = b"""<?xml version="1.0" encoding="ISO-8859-1" ?>
<feed xmlns="http://www.w3.org/2005/Atom">
<company-info><conformed-name>TESLA, INC.</conformed-name></company-info>
<entry>
<category label="form type" scheme="https://www.sec.gov/" term="8-K"/>
<content type="text/xml">
<accession-number>0001628280-26-000001</accession-number>
<filing-type>8-K</filing-type>
<items-desc>items 2.02 and 9.01</items-desc>
</content>
<link href="https://www.sec.gov/Archives/edgar/data/1318605/x.htm" rel="alternate" type="text/html"/>
<updated>2026-12-24T16:05:12-05:00</updated>
</entry>
</feed>"""

YAHOO_RSS = b"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel>
<item><title>Analyst upgrades Tesla, raises price target</title><link>https://finance.yahoo.com/news/a</link>
<pubDate>Thu, 24 Dec 2026 13:00:00 +0000</pubDate><guid>a</guid></item>
<item><title>Tesla faces lawsuit over recall</title><link>javascript:alert(1)</link>
<pubDate>Thu, 24 Dec 2026 12:00:00 +0000</pubDate><guid>b</guid></item>
</channel></rss>"""


def test_sec_atom_marks_important_items_and_earnings():
    items = fm.parse_sec_atom(SEC_ATOM, "TSLA")
    assert len(items) == 1
    item = items[0]
    assert item["important"] is True
    assert item["items"] == ["2.02", "9.01"]
    assert item["title"] == "TESLA, INC. filed a 8-K: earnings results"
    assert item["tags"][0] == "earnings"
    assert item["link"].startswith("https://www.sec.gov/")


def test_headlines_are_tagged_and_unsafe_links_dropped():
    items = fm.parse_yahoo_rss(YAHOO_RSS, "TSLA")
    assert items[0]["tags"] == ["analyst"]
    assert set(items[1]["tags"]) == {"legal", "risk"}
    assert items[1]["link"] == ""


def test_feeds_with_entities_are_refused():
    with pytest.raises(ValueError):
        fm.parse_yahoo_rss(b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><rss/>', "X")


def test_event_risk_summary():
    items = fm.parse_sec_atom(SEC_ATOM, "TSLA")
    assert fm.event_risk(items)["level"] == "high"
    heads = fm.parse_yahoo_rss(YAHOO_RSS, "TSLA")
    assert fm.event_risk(heads)["level"] == "elevated"
    assert fm.event_risk([])["level"] == "none"


def test_sec_user_agent_needs_a_real_contact(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", "SignalRank you@example.com")
    assert fm.sec_user_agent() is None
    monkeypatch.setenv("SEC_USER_AGENT", "SignalRank ops@criloxsolutions.com")
    assert fm.sec_user_agent() == "SignalRank ops@criloxsolutions.com"


def test_company_news_without_sec_agent_still_reports_headlines(monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    fm._cache.clear()

    async def fake_get(url, *, user_agent):
        assert "sec.gov" not in url
        return YAHOO_RSS.replace(b"24 Dec 2026", b"%s" % __import__("datetime").datetime.now(
            __import__("datetime").timezone.utc).strftime("%d %b %Y").encode())

    monkeypatch.setattr(fm, "_get", fake_get)
    data = asyncio.run(fm.company_news("tsla", hours=72))
    assert data["ticker"] == "TSLA"
    assert any("SEC filings skipped" in n for n in data["notes"])
    assert len(data["items"]) == 2
    assert asyncio.run(fm.company_news("BTC/USDT"))["items"] == []


# ---------- Telegram text ----------

def test_size_command_parsing_and_text():
    from signalrank_telegram.platform_parity_commands import _size_args, news_text, size_text

    params = _size_args(["10000", "1.0850", "1.0820", "1%", "pv", "100000"])
    assert params == {"account_size": "10000", "entry": "1.0850", "value_per_point": "100000",
                      "stop": "1.0820", "risk_pct": "1"}
    atr = _size_args(["10000", "155", "atr", "3.2", "x3", "0.5"])
    assert atr["atr"] == "3.2" and atr["atr_multiplier"] == "3" and atr["risk_pct"] == "0.5"
    text = size_text(ps.size_position(**{**params, "fractional": True, "precision": 2}))
    assert "0.33 units" in text and "Arithmetic only" in text
    news = news_text({"ticker": "TSLA", "hours": 72, "items": fm.parse_sec_atom(SEC_ATOM, "TSLA"),
                      "notes": [], "event_risk": fm.event_risk(fm.parse_sec_atom(SEC_ATOM, "TSLA"))})
    assert "❗" in news and "Important filing" in news
