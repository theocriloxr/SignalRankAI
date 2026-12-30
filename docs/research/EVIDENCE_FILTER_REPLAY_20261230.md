# Does the 60-day setup filter choose winners? (30 Dec 2026)

The live filter (`services/segment_evidence.py`) lets a strategy, timeframe and side produce
signals while its cautious 60-day win rate beats break-even. All 25 of the latest signals
(24 Nov to 24 Dec) were shorts, after a falling market.

## Test

The five indicator strategies behind those signals (MACD, Stoch RSI, RSI, EMA, ADX) were run with the
live formulas on 1h and 4h candles: 15 crypto pairs from 2021, 9 forex pairs, gold, silver and oil
from 2024. Entry at the next open, stop 2 ATR, target 1R, 2R or 3.5R, the stop counted first when a
bar touches both, a new setup at most every 4 bars, costs included. Each day the filter chose from
trades already finished, exactly as live. Results from 2022 on.

| Rule | Net per trade, 1R | 2R | 3.5R |
|---|---:|---:|---:|
| Take everything | -0.069 | -0.054 | -0.054 |
| **Live rule (60 days)** | **-0.067** | **-0.056** | **-0.075** |
| 60 days, after costs | -0.067 | -0.055 | -0.086 |
| 60 days, after costs, counting days not trades | -0.140 | -0.130 | -0.114 |
| 365 days | -0.051 | -0.052 | -0.060 |
| Live rule and a profitable two years | -0.098 | -0.112 | -0.259 |

The filter does not find winners among these strategies, and no variant does. What did well in the
last 60 days did not go on doing well. None of the variants was adopted.

Over the whole period, none of 46 strategy, market and timeframe combinations was proven
profitable after costs. That includes the three structure setups that led the last 35 days: Channel
Break on 1h crypto made +0.28R in that month and -0.10R over 6,434 trades since 2022.

## Limits

* Fixed target or stop; no partial closes, break-even stop or time stop.
* The filter alone: the score, quality and validation gates before it are not in the replay.
* 15m, 5m and index setups were not tested; costs weigh more on shorter timeframes.
* Today's crypto pairs only, so pairs that died are missing, which flatters long trades.

## Also found

"Stoch RSI" applies the stochastic formula to price, not RSI. The signal text now describes what it
measures. The strategy keeps its name because its record is stored under it.
