# Lessons from the owner's trading videos (16-20 Dec 2026)

Sources: 11 screen recordings uploaded to the session and 30 short videos from the
owner's Telegram Saved Messages (the 45 larger ones could not be fetched through the
connector; it caps downloads at about 4.7 MB). Frames only: there was no audio
transcription. The videos are third-party social content, so every concrete rule in
them was treated as a claim to test, not as evidence.

## What the videos teach (recurring ideas)

- **Higher timeframe for direction, lower timeframe for entry**: D -> H1, H4 -> M15,
  H1 -> M5. Matches `strategies/candle_range.py` `HTF_FOR`.
- **A sweep only counts when the candle closes back inside** (a wick through an
  obvious high or low that closes back in the range). A close beyond the level is a
  breakout, not a sweep.
- **Sweep, then break of structure (CHoCH/BOS), then enter at the fair-value gap or
  order block** the break left behind ("3 steps": FVG, liquidity sweep, BOS). Already
  covered by the SMC order-block, ICC and liquidity-sweep strategies.
- **Fibonacci "golden zone"** (0.5-0.618 retracement of the move that broke
  structure) as the entry area, targets at the 1.272/1.414 extensions. Already used
  by `fibonacci_confluence`.
- **Candle psychology and confirmation patterns** (hammer, engulfing, morning/evening
  star, harami, tweezer, three soldiers/crows) at the FVG; wait for the candle close.
- **Volume profile**: the previous session's point of control and value-area low as
  retest levels.
- **Discipline**: wait for the setup ("you can't trade every day"); session timing.
- **Statistics**: a 60% win-rate strategy has an ~80% chance of a 4-loss streak in
  100 trades; judge a strategy on a meaningful sample, not a streak. Count the
  versions you tried and keep 20-30% of the data unseen; too few trades prove nothing.

## What was built and how it tested

Every backtest uses one pre-declared rule set: no parameters were tuned.

| Setup | Data | Result | Status |
|---|---|---|---|
| Candle Range Sweep (HTF candle sweep + LTF shift, >=1.5R) | OKX crypto 8 coins 15m/1h; Yahoo gold/EURUSD/GBPUSD 15m/1h | crypto 15m n=101 -0.12R, 1h n=102 -0.07R at 10bp; about break-even before costs; FX/gold 1h n=52 -0.31R | shadow-tracked only |
| IBS Reversion (daily close in bottom 20% of range, long; stop 2 ATR, target 1 ATR, 10 days max) | SPY, QQQ, IWM, DIA daily 2000-2026, last 30% held out, 2bp cost | positive in all 8 segments: +0.04 to +0.11R, PF 1.13-1.40; above the same exits on non-IBS days by +0.02 to +0.08R | shadow-tracked; 0.5R target is below the engine's minimum R:R, which is unchanged |
| IBS as shown in the video (exit on close above 0.5, no stop) | SPY daily | n=971, +24bp in-sample / +31bp hold-out per trade after costs | not used: SignalRank never sends a trade without a stop |
| Daily range breakout USD/JPY (06:00 six-bar range, stop entry, out 21:00) | Yahoo USDJPY 1h, 730 days | in-sample +2.2bp (t=1.0), hold-out -0.2bp (PF 0.99); worse at 1.5bp cost | rejected, not built |

Versions tried in total: four (the four rows above). The IBS edge over drift is small
and long-only in a mostly rising market; the shadow record decides whether it is real.

## Position sizing (the MT5 screenshot)

The screenshot shows XAUUSD sold at 0.01 lot from 3720.28 with the stop at 3732 on a
$13.72 balance: $11.72 at risk, about 85% of the account on one trade. Premium/VIP
cards now carry a sizing line even when the user has not set a balance: what 0.01 lot
risks to the stop and the smallest balance for which 0.01 lot is a 2% risk (here
$586).

## Recommendation for the owner (not applied)

`EXPECTANCY_MIN_SAMPLE` defaults to 10: a strategy/market/timeframe with a negative
realised record over 10 resolved trades is blocked. A strategy that truly wins 40% at
2R (+0.2R a trade) shows a negative record over 10 trades 38% of the time (17.6% over
30, 15.6% over 50). Raising the sample, or blocking on the upper bound of the
expectancy confidence interval rather than the point estimate, would stop good
strategies being benched by noise. That is a gate-policy change and needs the owner's
decision.

## Update 21 Dec 2026

**Owner decision applied:** `EXPECTANCY_MIN_SAMPLE` default raised from 10 to 30
(`engine/expectancy_gate.py`, `engine/expectancy_shadow.py`; the shadow bootstrap
therefore needs 60). If the server's environment file sets the variable explicitly,
that value still wins and has to be changed there.

**Audio.** The 30 retrievable Telegram videos were transcribed (faster-whisper
`small.en`). The speech repeats the frame lessons (order blocks, liquidity raids,
displacement/FVG, inverse FVG, internal range liquidity, power of three at the New York
open, kill zones, change in state of delivery, HTF bias with LTF entry, wait for the
candle close, judge streaks on a meaningful sample). One new testable claim:

| Setup | Data | Result | Status |
|---|---|---|---|
| Previous-day volume POC retest in the 20-day trend direction (stop 0.25 daily ATR, target prior-day extreme) | SPY, QQQ 1h, 730 days, last 30% held out | -0.03R to -0.36R in 3 of 4 segments, no better than random levels near the prior close | rejected, not built |

| "A 4h candle with no wick gets revisited" (open retraded within 2 days) | OKX crypto 8 coins; Yahoo EURUSD/GBPUSD/gold (4h built from 1h) | no-wick 65.6% vs wicked 75.3% (crypto, n=975/3,678); 67.7% vs 73.5% (FX/gold, n=982/2,697): the claim is backwards | rejected |

Versions tried in total, both sessions: six.

**Evidence quality fix.** The funnel's "how refused setups turned out" counted the same
setup once per engine cycle (every 2-3 minutes) while it stayed refused, so n was
inflated and the 99% bounds far too tight. Each distinct setup now counts once, with
`n_logged` and `distinct_days` shown, and no verdict is given on fewer than 10 market
days. Before the fix, ML-refused stock setups read n=3,434, +0.24R; indices n=1,252,
+0.37R; crypto n=45,071, +0.09R (FX -0.03R, commodities -0.36R). These numbers must be
re-read after the fix before any change to the ML gate.

**ML model.** Serving model trained 29 Sep (82 days, stale after 14). The latest
retrain candidate overfits (train AUC 0.713, validation 0.589, gap 0.124) and was
correctly not promoted; the crypto specialist failed calibration.

## Update 21 Dec 2026 (evening): ML override, time limits, small accounts

* Live evidence before the de-duplication fix reached production. Stocks were refused by
  ml_filter on n=6,519 logged rows: win rate 30.5% against a 25.3% break-even, mean +0.20R,
  verdict blocking_winners. Indices: n=2,180, +0.11R, undecided. Commodities (−0.26R) and FX
  (−0.13R): protecting. The override does not use these numbers; it reads the de-duplicated
  verdict live and needs 10 market days, so it stays off until the corrected evidence agrees.
* Multiple testing in strategy discovery was checked and is already controlled (see
  `docs/institutional_research_blueprint.md`).
* ML: the 20 Dec candidate has validation AUC 0.589 (gap 0.124). The crypto specialist (AUC
  0.62, gap 0.04, +0.19R) failed calibration only. No gate was lowered; the next run reports
  which calibration limit it missed.
