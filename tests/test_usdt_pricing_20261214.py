"""USDT prices: Coinbase serves USDT requests from its USD book, deep USDT venues lead.

Measured 14 Dec 2026: Coinbase USDT books for alts were minutes to hours stale
(AVAX-USDT 5,128 s, 42 bp spread, 13 bp off OKX; LTC-USDT does not exist) while
the USD books divided by USDT-USD sat within 3 bp of OKX.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch


def test_coinbase_product_uses_usd_book_for_usdt_requests():
    from data.connectors.sdk_adapters import coinbase_product

    assert coinbase_product("AVAXUSDT") == ("AVAX-USD", True)
    assert coinbase_product("BTC/USDT") == ("BTC-USD", True)
    assert coinbase_product("BTCUSDC") == ("BTC-USDC", False)
    assert coinbase_product("ETHUSD") == ("ETH-USD", False)
    assert coinbase_product("USDTUSD") == ("USDT-USD", False)
    assert coinbase_product("???") is None


def test_coinbase_candles_are_converted_to_usdt_bar_by_bar():
    from data.connectors import coinbase_adapter

    books = {
        "AVAX-USD": [[7200, 9.0, 12.0, 10.0, 11.0, 5], [3600, 9.0, 11.0, 10.0, 10.0, 4]],
        "USDT-USD": [[7200, 0.99, 1.01, 1.0, 0.5, 1], [3600, 0.99, 1.01, 1.0, 2.0, 1]],
    }
    asked = []

    class Client:
        async def get(self, url, params=None, timeout=None):
            product = url.split("/products/")[1].split("/")[0]
            asked.append(product)
            resp = MagicMock()
            resp.status_code = 200
            resp.json.return_value = books[product]
            return resp

    with patch("data.connectors.coinbase_adapter.httpx_client.get_client", return_value=Client()):
        out = coinbase_adapter.get_candles("AVAXUSDT", "1h", limit=10)

    assert sorted(asked) == ["AVAX-USD", "USDT-USD"]
    assert [bar["timestamp"] for bar in out] == [3600000, 7200000]
    # each bar divided by the USDT-USD close of the same bar (2.0 then 0.5)
    assert out[0]["close"] == 5.0 and out[0]["high"] == 5.5
    assert out[1]["close"] == 22.0 and out[1]["open"] == 20.0


def test_conversion_never_guesses_a_rate_for_bars_before_the_first_rate():
    from data.connectors.coinbase_adapter import _convert_usd_to_usdt

    usd = [{"timestamp": 1, "open": 1, "high": 1, "low": 1, "close": 1},
           {"timestamp": 3, "open": 4, "high": 4, "low": 4, "close": 4}]
    assert _convert_usd_to_usdt(usd, [{"timestamp": 2, "close": 2.0}]) == [
        {"timestamp": 3, "open": 2.0, "high": 2.0, "low": 2.0, "close": 2.0, "volume": 0.0}]
    assert _convert_usd_to_usdt(usd, []) == []


def test_coinbase_live_quote_divides_by_usdt_rate_and_keeps_older_timestamp(monkeypatch):
    from data import get_live_price as glp

    tickers = {
        "AVAX-USD": {"price": "10.0", "bid": "9.9", "ask": "10.1", "time": "2026-12-14T10:00:05Z"},
        "USDT-USD": {"price": "1.0", "bid": "0.999", "ask": "1.001", "time": "2026-12-14T10:00:00Z"},
    }

    def fake_get(url, timeout=None):
        product = url.split("/products/")[1].split("/")[0]
        resp = MagicMock()
        resp.ok = True
        resp.json.return_value = tickers[product]
        return resp

    monkeypatch.setenv("COINBASE_QUOTE_TRANSPORT", "rest")
    monkeypatch.setattr("requests.get", fake_get)
    quote = asyncio.run(glp._fetch_coinbase_quote("AVAXUSDT"))
    assert isinstance(quote, glp.LivePriceQuote), quote
    assert abs(quote.price - 10.0) < 1e-9
    assert abs(quote.bid - 9.9) < 1e-9 and abs(quote.ask - 10.1) < 1e-9
    assert quote.provider_symbol == "AVAX-USD/USDT-USD"
    assert quote.source_timestamp == glp._epoch_seconds("2026-12-14T10:00:00Z")


def test_crypto_quote_route_leads_with_deep_usdt_books():
    from data import get_live_price as glp

    route = glp._get_providers_for_asset("BTCUSDT")
    assert route[:3] == ["okx", "binance", "bybit"]
    assert route.index("coinbase") > route.index("bybit")


def test_binance_candles_on_by_default_after_okx(monkeypatch):
    from data import connector_registry

    monkeypatch.delenv("BINANCE_MARKET_DATA_ENABLED", raising=False)
    names = [name for name, _ in connector_registry._default_provider_order("crypto", MagicMock())]
    assert names[:2] == ["okx_connector", "binance_connector"]
    monkeypatch.setenv("BINANCE_MARKET_DATA_ENABLED", "false")
    names = [name for name, _ in connector_registry._default_provider_order("crypto", MagicMock())]
    assert "binance_connector" not in names


def test_binance_public_data_uses_market_data_host():
    from utils.binance_endpoints import BINANCE_SPOT_DATA_URL

    assert BINANCE_SPOT_DATA_URL == "https://data-api.binance.vision"


def test_yahoo_fx_daily_snapshot_artifact_is_repaired_not_rejected():
    from data.connectors.yfinance_adapter import _repair_open_outside_range as repair

    ok = {"open": 1.0, "high": 1.1, "low": 0.9, "close": 1.05}
    assert repair(dict(ok)) == ok
    fixed = repair({"open": 1.1003, "high": 1.1, "low": 0.9, "close": 1.0})
    assert fixed["high"] == 1.1003 and fixed["_repaired"]
    fixed = repair({"open": 1.0, "high": 1.1, "low": 0.9, "close": 0.8999})
    assert fixed["low"] == 0.8999
    assert repair({"open": 1.0, "high": 1.1, "low": 0.9, "close": 1.2}) is None  # 9 % outside: bad data
    assert repair({"open": 1.0, "high": 0.9, "low": 1.1, "close": 1.0}) is None


def test_yahoo_daily_period_covers_two_hundred_bars(monkeypatch):
    import pandas as pd
    from data.connectors import yfinance_adapter as y

    asked = {}

    def fake_history(symbol, interval, period):
        asked["period"] = period
        return pd.DataFrame()

    monkeypatch.setattr(y, "_history", fake_history)
    y._sync_get_candles_impl("EURUSD", "1d", 200)
    assert asked["period"] == "2y"


def test_tradingview_ticker_map_is_explicit():
    from data.get_live_price import _tradingview_ticker

    assert _tradingview_ticker("XAUUSD") == "OANDA:XAUUSD"
    assert _tradingview_ticker("GBPJPY") == "OANDA:GBPJPY"
    assert _tradingview_ticker("GER40") == "OANDA:DE30EUR"
    assert _tradingview_ticker("US500") is None  # no streaming ticker verified
    assert _tradingview_ticker("BTCUSDT") is None


def test_tradingview_quote_uses_last_price_and_bar_time(monkeypatch):
    from data import get_live_price as glp

    resp = MagicMock()
    resp.ok = True
    resp.json.return_value = {"data": [{"s": "OANDA:XAUUSD", "d": [3691.0, 3692.0, 3691.6, "streaming", 1797249703]}]}
    monkeypatch.setattr("requests.post", lambda *a, **k: resp)
    glp._price_breakers.clear()
    quote = asyncio.run(glp._fetch_tradingview_quote("XAUUSD"))
    assert isinstance(quote, glp.LivePriceQuote)
    # The bar time belongs to the last price (30 Dec 2026: bid and ask can be frozen).
    assert quote.price == 3691.6 and (quote.bid, quote.ask) == (3691.0, 3692.0)
    assert quote.provider_symbol == "OANDA:XAUUSD"
    assert quote.source_timestamp == 1797249703

    resp.json.return_value = {"data": [{"s": "OANDA:XAUUSD", "d": [3691.0, 3692.0, 3690.0, "delayed_streaming_900", 1]}]}
    glp._price_breakers.clear()
    assert isinstance(asyncio.run(glp._fetch_tradingview_quote("XAUUSD")), glp.LivePriceFailure)


def test_tradingview_quotes_can_be_switched_off(monkeypatch):
    from data import get_live_price as glp

    monkeypatch.setenv("TRADINGVIEW_QUOTES_ENABLED", "0")
    assert "tradingview" not in glp._get_providers_for_asset("XAUUSD")


def test_okx_daily_bars_are_utc_aligned():
    from data.connectors.okx_adapter import _map_timeframe

    assert _map_timeframe("1d") == "1Dutc"
    assert _map_timeframe("4h") == "4H"
