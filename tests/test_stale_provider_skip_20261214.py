"""A provider that keeps answering with stale candles stops using up an attempt.

Production, 14 Dec 2026: Coinbase answered BTC/ETH/DOGE USDT 15m and 1h with
200 stale candles every cycle. Only empty answers counted as misses, so it kept
one of the two attempts and the working providers behind it were never asked.
"""
from __future__ import annotations

import time


def _candles(last_open_epoch: float, n: int = 60, step: int = 3600) -> list[dict]:
    out = []
    price = 100.0
    for i in range(n):
        ts = int((last_open_epoch - (n - 1 - i) * step) * 1000)
        out.append({"timestamp": ts, "open": price, "high": price + 1, "low": price - 1,
                    "close": price + 0.5, "volume": 10.0})
        price += 0.1
    return out


def _permissive(monkeypatch, fetcher):
    fetcher._SYMBOL_MISSES.clear()
    monkeypatch.setattr(fetcher, "_provider_timeframe_eligible", lambda *a, **k: True)
    monkeypatch.setattr(fetcher, "_provider_supports_symbol", lambda *a, **k: True)
    monkeypatch.setattr(fetcher, "_provider_cooling_down", lambda *a, **k: False)
    monkeypatch.setattr(fetcher, "provider_is_healthy", lambda *a, **k: True)
    monkeypatch.setattr(fetcher, "_set_last_provider_used", lambda *a, **k: None)
    monkeypatch.setattr(fetcher, "_track_provider_error", lambda *a, **k: None)
    monkeypatch.setattr(fetcher, "mark_provider_result", lambda *a, **k: None)
    monkeypatch.setattr(fetcher, "mark_provider_capability_miss", lambda *a, **k: None)
    monkeypatch.setenv("OHLC_MAX_PROVIDER_ATTEMPTS_PER_TIMEFRAME", "1")
    monkeypatch.delenv("OHLC_CRYPTO_MAX_PROVIDER_ATTEMPTS_PER_TIMEFRAME", raising=False)
    monkeypatch.delenv("OHLC_SYMBOL_MISS_HOLD_SECONDS", raising=False)


def test_stale_answers_hand_the_attempt_to_the_next_provider(monkeypatch):
    from data import fetcher

    _permissive(monkeypatch, fetcher)
    now = time.time()
    calls: list[str] = []

    def stale(timeout=None):
        calls.append("coinbase")
        return _candles(now - 10 * 3600)

    def fresh(timeout=None):
        calls.append("okx")
        return _candles(now - 600)

    providers = [("coinbase_connector", stale), ("okx_connector", fresh)]
    results = [fetcher._try_provider_chain(providers, asset="BTCUSDT", timeframe="1h", asset_kind="crypto")
               for _ in range(4)]
    assert calls == ["coinbase", "coinbase", "coinbase", "okx"], calls
    assert results[:3] == [[], [], []] and len(results[3]) == 60
    # Only this timeframe is held back; the same provider is still asked for another one.
    assert not fetcher._provider_skips_request("coinbase_connector", "BTCUSDT", "1d")
    assert fetcher._provider_skips_request("coinbase_connector", "BTCUSDT", "1h")
    fetcher._SYMBOL_MISSES.clear()


def test_a_good_answer_clears_the_stale_count(monkeypatch):
    from data import fetcher

    _permissive(monkeypatch, fetcher)
    now = time.time()
    answers = [_candles(now - 10 * 3600), _candles(now - 10 * 3600), _candles(now - 600)]

    def flaky(timeout=None):
        return answers.pop(0)

    providers = [("coinbase_connector", flaky)]
    for _ in range(3):
        fetcher._try_provider_chain(providers, asset="ETHUSDT", timeframe="1h", asset_kind="crypto")
    assert not fetcher._provider_skips_request("coinbase_connector", "ETHUSDT", "1h")
    assert fetcher._SYMBOL_MISSES == {}
