# Strategies, inputs and probabilities: what was measured (30 Dec 2026)

## Strategies

Rules were fixed before any result was seen: one parameter set each, entry at the next open, the
stop counted first when a bar touches both levels, costs included (crypto 0.15 %, forex 0.02 %,
metals and oil 0.08 %, indices 0.05 %, stocks 0.10 % per round trip). 48 markets: 15 crypto pairs
(2021-26), 9 forex pairs, 3 commodities, 5 indices and 16 stocks and ETFs.

| Rule | Crypto and forex | Stocks and indices, long, daily |
|---|---|---|
| 60-day momentum with a 20-day break | no edge after costs on 1h, 4h or 1d | +0.09R to +0.27R |
| 55-bar breakout | no edge | +0.07R to +0.22R |
| RSI(2) pullback | loses on 1h | +0.02R to +0.08R |
| Weak close (IBS) | loses on 1h | +0.02R to +0.06R |
| Pullback to the 50 average | no edge | -0.06R to +0.12R |

**Control:** random long entries on the same stocks and indices, with the same stops and targets,
earned as much (+0.15R to +0.26R with the momentum exits). The profit is those markets rising,
not the rules. None of the five was added.

**Added: Monthly Trend Hold.** One further rule, fixed before testing, that uses that rise openly:
buy an index, gold, silver or oil when its first daily close of the month is above the 200-day
average; stop 2 ATR, target 2R, at most 60 sessions.

| Markets | Before 2005 | 2005-2019 | 2020-2026 |
|---|---:|---:|---:|
| Indices (5) | +0.15R (696) | +0.12R (483) | +0.35R (230) |
| Gold, silver, oil | +0.34R (77) | +0.08R (254) | +0.28R (113) |
| Forex (9), excluded | -0.03R (54) | -0.12R (535) | +0.04R (262) |

Trades in brackets. Only the first and last index periods and the first metals period are clearly
above zero on their own (t of 2.0 or more). It wins 39-49 % of the time and gives about one setup
per market per month. It is recorded in shadow and reaches users only once its own live record
beats break-even. At that rate, proof takes many months.

**Strategy discovery** now also requires a rule to beat entering at any time with the same side,
stop and target, so it cannot approve market drift as a strategy.

## Repeated setups

Exact copies in training: 0. In ten days of finished shadow setups, 190,941 log rows covered
33,212 combinations of market, timeframe, side and hour; 17 % of those held both wins and losses.
Repeats of one strategy on one bar were already removed. Rows from several strategies on the same
bar now share one row's weight.

Weighting down *neighbouring* bars as well was tried on 120,000 replayed crypto setups, five test
periods. It narrowed the train/test gap and did not predict better, so it was not adopted:

| Weighting | Train AUC | Test AUC | Test log loss |
|---|---:|---:|---:|
| None | 0.548 | 0.525 | 0.6731 |
| 1 / overlapping setups | 0.512 | 0.511 | 0.6744 |
| 1 / square root | 0.538 | 0.522 | 0.6732 |

## Serving probabilities

Ten days of finished `ml_filter` setups, one row in ten:

| Stated | 3 % | 14 % | 25 % | 34 % | 45 % | 55 % | 65 % | 74 % |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| Won | 23 % | 21 % | 19 % | 21 % | 24 % | 23 % | 17 % | 0 % |
| Setups | 5,323 | 1,348 | 499 | 194 | 76 | 40 | 46 | 14 |

The serving model's probability does not separate winners from losers.
`ml/live_reliability.py` now lowers each one to what the model's setups really did, once the model
has 300 setups on 5 days recorded with its identity. It never raises one.

## Inputs

Live scoring sent 0 for 12 inputs; training had 0 for nine. Three (`dxy_trend`, `vix_trend`,
`us10y_trend`) were real in replay rows and 0 live. `ml/alt_data.py` now gives both the same
point-in-time values. Limits:

* funding and open interest reach back about 100 days (OKX);
* past economic releases were never stored (the recorder was not started), so those three inputs
  only gain history from now on;
* spot forex has no real volume, so `relative_volume_clamped` stays constant for forex.
