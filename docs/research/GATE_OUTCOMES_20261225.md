# What each gate blocks, and how the blocked setups turned out (25 Dec 2026)

Read-only study on the production database (`sr sql`, 60 s limit, read-only transaction).
No setting was changed.

## Method

- **Rows:** `decision_log` setups the engine turned away between 18 and 23 Dec 2026
  (ids from 6,497,231, created more than 2 days before the query so they had time to play out).
- **Sample:** up to 300 random rows per gate (13 gates). Delivered signals (`decision='issued'`)
  use all of the last 30 days, because there were only 18.
- **Outcome:** each setup's stored entry, stop and first target, checked against the stored
  `market_candles` of the same symbol and timeframe for 48 bars after it was created. "Target first"
  means the target was touched before the stop. A bar that touched both counts as **stop first**, which
  is conservative. Rows with fewer than 12 bars of price history were left out.
- **Hit rate** is target-first out of the setups that reached either level, with a 95% Wilson range.
  **Break-even** is 1 / (1 + reward-to-risk). **Average R** counts a target as +reward/risk, a stop as −1
  and "neither" as 0, before fees and slippage.
- **Not modelled:** entry fills (assumed filled at entry), partial exits, spreads.

## Results

| Gate | Sampled | Target first | Stop first | Neither | Hit rate (95% range) | Needed to break even | Avg R per setup |
|---|---:|---:|---:|---:|---|---:|---:|
| Ultra score 70-79 (needs 80) | 260 | 32 | 166 | 62 | 16% (12–22%) | 25% | -0.29 |
| Ultra score below 70 | 273 | 35 | 155 | 83 | 18% (14–25%) | 27% | -0.23 |
| Ultra confluence below 35% | 276 | 40 | 162 | 74 | 20% (15–26%) | 26% | -0.20 |
| Ultra regime not trending | 282 | 45 | 172 | 65 | 21% (16–27%) | 26% | -0.17 |
| Ultra session not allowed | 215 | 40 | 128 | 47 | 24% (18–31%) | 25% | -0.02 |
| Weak trend (low ADX) | 276 | 36 | 166 | 74 | 18% (13–24%) | 28% | -0.27 |
| FX higher-timeframe mismatch | 294 | 12 | 164 | 118 | 7% (4–12%) | 26% | -0.44 |
| Reward/risk too high (stocks) | 205 | 5 | 106 | 94 | 5% (2–10%) | 21% | -0.43 |
| Low liquidity (Asia session) | 296 | 19 | 190 | 87 | 9% (6–14%) | 26% | -0.46 |
| Price stretched from EMA50 | 262 | 23 | 141 | 98 | 14% (10–20%) | 22% | -0.25 |
| Risk/volatility | 155 | 12 | 104 | 39 | 10% (6–17%) | 25% | -0.47 |
| Reward/risk below 1.5 | 270 | 142 | 120 | 8 | 54% (48–60%) | 49% | +0.10 |
| ML filter | 277 | 36 | 160 | 81 | 18% (14–24%) | 26% | -0.21 |
| Delivered signals (30 days) | 13 | 0 | 7 | 6 | 0% (0–35%) | 24% | -0.54 |

## Reading

1. **Eleven of the thirteen gates block setups that lost money.** Their hit rates are below break-even,
   and for ten of them the whole 95% range is below it. Loosening any of these, including the
   score-80 bar, would have sent more losing trades, not more winners.
2. **"Ultra session not allowed" is about break-even** (24% against 25%, −0.02R). Opening those
   sessions would add volume with no evidence of an edge.
3. **"Reward/risk below 1.5" is the only gate whose blocked setups made money on paper**
   (54% against a 49% break-even, +0.10R). The range (48–60%) includes break-even, the targets are
   only about 1R away, and spreads and fees on targets that close are a large share of 0.1R. That is
   not enough evidence to change the gate. It is worth tracking.
4. **The drought is not over-filtering.** The setups being generated in this period lose money at
   almost every gate. The few signals that passed (13 measurable in 30 days) also lost. The strategies'
   edge in current conditions is the problem, not the gates.

## Caveats

- One week of setups, one market regime; samples of about 150–300 per gate.
- 13 delivered signals is too few to judge on its own.
- Rows are logged per scan, so the same setup can appear in several rows; the random sample spreads
  across many setups but is not de-duplicated.
- The rule gates' rejections ("skipped") are not outcome-tracked by the system today; only
  setups that reach the ML stage are. This study labelled them directly from price history.
