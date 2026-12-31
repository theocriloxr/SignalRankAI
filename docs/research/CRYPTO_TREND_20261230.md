# Crypto Trend: test results (30 Dec 2026)

**Verdict: promising, not proven.** It made money after costs in past data, on coins it had never seen
as well, but the evidence is below the bar set before testing. It runs on paper only.

## The search

Six published rules, one setting each, written down before any was run. Profit is in R (the amount
risked), after costs. "Unseen" is 2015 on (crypto: 2021 on). The bar was t >= 2.6 for profit on the
unseen years (six tries) and t >= 2 for profit above the market's own drift.

| Rule | Trades | Unseen profit | t | Above drift | t |
|---|---|---|---|---|---|
| Turtle 55/20, long and short, 45 markets | 1,968 | +0.188R | 1.3 | +0.073R | 0.5 |
| Turtle 55/20, long, indices + gold + crypto | 497 | +1.048R | 2.0 | +0.441R | 0.9 |
| **Crypto 20/10, long** | 400 | +1.001R | 2.4 | +0.603R | 1.5 |
| Index RSI2 dip | 765 | +0.031R | 1.0 | -0.017R | -0.6 |
| Index weak close | 1,957 | +0.010R | 0.6 | -0.039R | -2.2 |
| Index turn of month | 1,144 | +0.027R | 0.7 | -0.023R | -0.6 |

**None passed.** A first run of the Turtle rule on 45 markets up to 2014 showed +0.676R, but that came
from trades spanning years of missing prices; trades may no longer cross a gap.

## The closest rule, on new coins

The rule was then run unchanged on 31 other coins that were large in January 2021, including ones that
later collapsed (LUNA, FTT) or were delisted.

| | Trades | Profit | t | Above drift | t | Won |
|---|---|---|---|---|---|---|
| 31 new coins | 870 | +0.380R | 1.5 | +0.249R | 1.1 | 27% |
| All 43 | 1,270 | +0.576R | 2.1 | +0.361R | 1.4 | 29% |

By year, all 43: 2021 +1.18, 2022 -0.50, 2023 +0.90, 2024 +1.09, 2025 +0.18, 2026 +0.14. The last two
years are weak. Without the best 1 % of trades the new coins made +0.13R, so missing a few big winners
removes most of the profit. Risking 0.25 % on every trade, the largest fall was about 27 % (closed
trades only; open losses would add to it), with up to 43 positions open together.

## Limits

- The first 12 coins were chosen today, so they favour survivors. The 31 were listed from memory as large in
  January 2021, not from a saved ranking, so some hindsight is possible there too.
- The live list leaves out six coins that died or collapsed. That is right for trading today, but the
  history above includes them.
- Coins move together: 43 coins are far fewer than 43 independent bets.
- Costs are 0.15 % per round trip. Real fills in small coins can be worse.

## What runs

`services/trend_book.py`, once a day after 00:00 UTC: 37 coins, buy the open after a close above the
20-day high, stop 2 ATR(20), sell the open after a close below the 10-day low. The live code gave the
same result as the research code on all 158 trades compared (5 coins). It keeps its own paper book because the
signal format has fixed targets and cannot follow a trend. It never sends orders or normal signals.
`/trend` shows it; `TREND_BOOK_ENABLED=0` stops it.

**Before anyone treats it as proven:** at least 100 closed live trades with profit clearly above zero
after costs, including a falling market.

## Metals and indices (added the same day)

The 55/20 rule by market type, long side only, 2015 on, after costs, trades over missing prices excluded:

| Market | Trades | Profit | t | Above drift | t |
|---|---|---|---|---|---|
| Gold and silver | 44 | +1.17R | 1.5 | +0.46R | 0.7 |
| 8 stock indices | 259 | +0.25R | 1.5 | -0.34R | -2.7 |
| Both | 303 | +0.39R | 1.8 | -0.23R | -1.3 |
| Forex (7 majors) | 129 | -0.23R | -1.0 | -0.25R | -1.3 |

These markets were chosen after seeing this table, so the numbers flatter them. For indices, simply holding
did better. 2025 supplied most of the profit and 2026 lost 0.63R per trade. They run on paper to be
measured. Forex, energy and farm markets are left out. Stocks were not tested, because a list of today's
large companies would favour winners.
