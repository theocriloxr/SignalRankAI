"""IBS Reversion: the daily weak-close setup from the owner's saved videos (20 Dec 2026)."""
from strategies import structure_setups as ss


def _daily(n=30, last=(100.0, 101.0, 95.0, 95.5)):
    rows = [{"open": 100.0, "high": 101.0, "low": 99.0, "close": 100.0} for _ in range(n)]
    o, h, l, c = last
    rows[-2] = {"open": o, "high": h, "low": l, "close": c}  # last closed bar
    rows[-1] = {"open": c, "high": c + 0.2, "low": c - 0.2, "close": c}  # forming
    return rows


def test_weak_close_on_us_index_gives_long_with_atr_exits():
    s = ss.ibs_reversion_setup(_daily(), "SPY")
    assert s and s["direction"] == "LONG" and s["strategy_name"] == ss.IBS_NAME
    assert s["internal_bar_strength"] < 0.2
    atr = s["atr"]
    assert abs(s["entry"] - 95.5) < 1e-9
    assert abs(s["stop"] - (95.5 - 2 * atr)) < 1e-9 and abs(s["take_profit"][0] - (95.5 + atr)) < 1e-9


def test_no_signal_on_strong_close_or_untested_market():
    assert ss.ibs_reversion_setup(_daily(last=(100, 101, 95, 100.5)), "SPY") is None
    assert ss.ibs_reversion_setup(_daily(), "AAPL") is None  # single stocks were not tested
    assert ss.ibs_reversion_setup(_daily(), "BTCUSDT") is None
    assert ss.ibs_reversion_setup(_daily(n=10), "SPY") is None


def test_daily_route_only_runs_ibs(monkeypatch):
    recorded = []
    monkeypatch.setattr(ss, "mode", lambda: "shadow")
    monkeypatch.setattr(ss, "_claim", lambda key: True)
    monkeypatch.setattr(ss, "_record_shadow", lambda setup: recorded.append(setup))
    assert ss.structure_setup_candidates("NAS100", "24h", {"candles": _daily()}) == []  # shadow returns nothing
    assert [r["strategy_name"] for r in recorded] == [ss.IBS_NAME] and recorded[0]["timeframe"] == "1d"
    recorded.clear()
    ss.structure_setup_candidates("EURUSD", "1d", {"candles": _daily()})
    assert recorded == []
