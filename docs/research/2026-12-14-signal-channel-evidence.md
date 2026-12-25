# Signal-channel evidence and price-source measurements (14 Dec 2026)

Owner request: learn from the trading Telegram channels the owner follows, build a
better model, use the best USD prices for USDT pairs, and use Binance, Bybit,
yfinance, TradingView and CoinGecko where possible.

## 1. What the channels' calls are worth on real prices

Source: 2,700 messages of a public XAUUSD channel (Sep–Dec 2026; a 2025 sample
had the same structure), plus two other public signal channels read earlier.
Calls were parsed as entry zone, stop and target ladder.

| Channel | Calls | Median TP1 | TP1 below 1R | Median last TP |
|---|---:|---:|---:|---:|
| XAU channel A | 203 | 0.65R | 93 % | 2.75R |
| Channel B | 207 | 0.67R | 77 % | 1.56R |
| Channel C | 120 | 0.98R | 50 % | 2.88R |

The 139 channel-A calls inside Yahoo's 5-minute gold history (5 Oct–13 Dec 2026)
were scored. Gold futures (GC=F) were shifted so the price at the call minute
equals the entry midpoint, then each call was replayed for 24 h; a bar touching
stop and target counts as the stop. The scoring script is not committed: it
reads the owner's private chat export.

* TP1 reached: 56 %. At a 0.6R first target the break-even rate is 62 %.
* 95 of 139 calls ended at the stop; the channel posted results only for winners.
* Expectancy per call:
  * Everything closed at TP1: −0.09R.
  * Equal split across the targets, stop unchanged: +0.02R.
  * Equal split with the stop moved to entry after TP1: +0.16R.

Conclusions:

* The channel calls are not a training set: copying them reproduces a
  break-even strategy. A first target below 1R exists to post "TP1 hit".
* Stop-to-entry after TP1 is the only rule that made the ladder positive. The
  engine already does this (`BREAKEVEN_STOP`, see `core/signal_lifecycle.py`)
  and requires ≥1.0–1.5R (`MIN_RR_RATIO`, `QUALITY_MIN_RR`). No gate changed.
* A new model needs the engine's own outcomes from production. The ops relay
  has not published since 29 Nov 2026, so no model was trained or promoted.
  Challenger promotion rules are unchanged.

## 2. USDT prices

Measured on 14 Dec 2026 against OKX's USDT book.

| Asset | Coinbase USDT book: age | Spread | vs OKX | Coinbase USD book ÷ USDT-USD: age | vs OKX |
|---|---:|---:|---:|---:|---:|
| BTC | 83 s | 7 bp | +1.6 bp | 1.5 s | +1.2 bp |
| DOGE | 817 s | 11 bp | −2.1 bp | 4 s | +1.2 bp |
| LINK | 364 s | 46 bp | +11.8 bp | 5 s | −2.2 bp |
| AVAX | 5,128 s | 42 bp | +13.2 bp | 3 s | −3.0 bp |
| LTC | no book | — | — | 3 s | −0.9 bp |

Changes:

* Coinbase now serves a USDT request from the USD book, divided bar by bar by
  Coinbase's USDT-USD rate. Live quotes are converted the same way, and their
  source time is the older of the two legs.
* Live crypto quotes now try OKX, Binance, Bybit, then Coinbase.

## 3. Providers

* **Binance:** public market data now comes from `data-api.binance.vision`. From
  this cloud region `api.binance.com` returned 451 while that host returned 200.
  Binance candles are on by default, second after OKX
  (`BINANCE_MARKET_DATA_ENABLED=false` removes them).
* **Delisted pairs:** Binance still serves XMRUSDT and TONUSDT history, but the
  last bars are about 2.8 years and 5.5 months old. The freshness gate rejects
  them. TON now has live candles from Coinbase's TON-USD book. XMR relies on
  Bybit and Kraken, which were not reachable from the sandbox.
* **yfinance FX daily bars:** 9–14 opens and 23–29 closes per 516 bars sat just
  outside the bar's high/low (median 0.01 %, worst 0.3 %), and a 60-day period
  gave about 60 bars. Validation rejected the whole series (`invalid_candles`).
  Bars within 0.5 % are now widened, anything worse is dropped, and daily
  history uses a 2-year period.
* **TradingView:** a quote fallback for FX, gold, silver, GER40, US30 and oil
  through the public scanner, using bid/ask and its bar-update time. No
  streaming ticker was found for the S&P 500, UK100 or Nikkei.
  `TRADINGVIEW_QUOTES_ENABLED=0` removes it. This is an unofficial endpoint
  (the same one `tradingview-ta` already uses for indicators).
* **CoinGecko:** stays the last-resort crypto candle source. It is aggregated
  across venues, so it is not used for execution quotes.

## ICC + desk call (added 14 Dec 2026)

The owner's ICC Signal Desk rules are ported unchanged in `strategies/icc.py`
(116/116 identical signals on the desk's 11,939-candle NG 5m fixture) and run
in the structure-setup family as `ICC + Desk Call`: only in the direction of the
desk's daily call (`docs/calls.csv`), 5-minute chart, stop beyond the pullback's
extreme, one take profit at 2R, no new trades Friday 19:00 to Sunday 23:00 UTC.

Evidence on raw ICC (no desk filter) before it went in:

| Source | Trades | Avg R |
|---|---|---|
| Desk nightly scan, 13 Dec, stocks (5m, 2R) | 22,212 | -0.17 |
| Desk nightly scan, forex | 1,952 | -0.06 |
| Desk nightly scan, futures | 2,366 | +0.02 |
| OKX crypto 15m, 8 coins, 135 days, no costs | 821 | +0.105 |
| same, 10 bp round-trip cost | 821 | +0.013 |
| OKX crypto 1h, 10 bp cost | 571 | -0.030 |

The desk's paper ledgers (9-14 Dec): desk-filtered +0.167R over 51 trades vs
every signal -0.017R over 214 trades; too few trades to separate from chance.
So the setup runs shadow-first: desk-agreeing setups are offered under their own
evidence segment and reach users only once that segment's measured TP1 rate
beats break-even; disagreeing or stand-down setups stay in shadow for comparison.
