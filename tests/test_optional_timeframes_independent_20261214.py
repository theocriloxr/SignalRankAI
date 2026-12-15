"""One slow optional timeframe no longer discards the others (14 Dec 2026).

Production recorded 0 candles on 4h and 1d for every crypto and FX market: the
optional timeframes were fetched as one group under one limit shorter than a
single provider call, so a slow 1m fetch cancelled 4h and 1d with it.
"""
import asyncio

import engine.core as core


def test_slow_optional_timeframe_does_not_cancel_the_others(monkeypatch):
    candles = [{"timestamp": i, "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1} for i in range(60)]

    async def fake_fetch(asset, timeframes, diagnostic_scope="full"):
        tfs = list(timeframes)
        if tfs == ["1m"]:
            await asyncio.sleep(5)
        return {tf: {"candles": list(candles)} for tf in tfs}

    monkeypatch.setattr(core, "fetch_market_data_cached", fake_fetch)
    monkeypatch.setenv("OHLC_OPTIONAL_ASSET_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("DEFAULT_TRADING_STYLE", "day")
    out = asyncio.run(core._fetch_market_data_for_assets({"BTCUSDT": ["5m", "15m", "1h", "1m", "4h", "1d"]}))
    data = out["BTCUSDT"]
    assert {"5m", "15m", "1h", "4h", "1d"} <= set(data)
    assert "1m" not in data
