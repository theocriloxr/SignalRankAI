# Institutional research blueprint, filtered (21 Dec 2026)

The owner pasted a long roadmap from another AI ("trading basics", "institutional roadmap",
"master prompts", "beyond Wall Street"). This file keeps what applies to SignalRank, a
signal-only system with no order book feed and no own order execution, and says where each
item already lives, what was added, and what was left out and why.

## Already in place (no change needed)

| Idea from the paste | Where it lives |
|---|---|
| Meta-labeling (a second model decides whether to take a rule's setup) | The ML filter over rule candidates, `engine/core.py`; the edge decision in `ml/edge_model.py` |
| Purged, embargoed walk-forward validation | `ml/train_model.py` `_embargoed_windows`, `_walk_forward_metrics`; `ml/edge_model.walk_forward_edge` |
| Overfitting control | Regularised shallow trees, early stopping on a separate window, the train/validation gap gate (`ML_MAX_OVERFIT_GAP`), champion comparison, forward proof, and the owner's `/ml_candidate_promote CONFIRM` |
| Probability calibration | Platt or isotonic, chosen without touching validation; ECE and Brier limits |
| Multiple testing in strategy search | `ml/strategy_discovery.py`: only the ten best in-sample variants are tried out of sample, an out-of-sample t ≥ 1.5 bar chosen by noise simulation, and forward approval at z 3.09 for weekly repeated looks |
| Expectancy over a real sample | `engine/expectancy_gate.py`, minimum sample now 30 (owner, 21 Dec 2026) |
| Monte Carlo loss streaks | `engine/adaptive/statistics.py` |
| Daily-loss breakers, correlation caps, spread and news guards, sessions, slippage | Risk and guard modules (about 20 files each); not loosened |
| Triple barrier (stop, target, time) | Live signals: the outcome tracker's expiry, missed-entry and time-stop endings |

## Added in this round

* **Setups past the time limit keep being tracked** (`engine/beyond_limit.py`): a signal that
  expired, missed its entry or hit its time stop is still followed to stop or target. The result
  is reported as `beyond_limit_*` in `refused_setup_outcomes`, so the bot can see whether its
  time limits cut winners or losers.
* **Coarser-candle fallback for shadow labels**: rows whose own timeframe has no candles are
  labelled from the next coarser series, so only rows with no data at all stay unverifiable.
  Before this, unlabelled rows were silently dropped, which is survivorship bias.
* **Evidence-based ML override for stocks and indices** (`engine/ml_evidence_override.py`,
  owner decision): the stale model is bypassed only while the de-duplicated refused-setup
  record of that class shows a clear multi-day edge; it switches itself off otherwise. It is
  paper-only, and every other gate applies.
* **Calibration diagnostics for specialists**: the status line now names which calibration
  limit a specialist missed.
* **Small accounts ($10 and up)**: cards give a fractional size at 2% risk for crypto and
  stocks, warn when that needs leverage or falls under exchange minimums, and say when the
  smallest MT5 lot (0.01) is too large for a $10 account.

## Left out, and why

* Gamma exposure, order-book imbalance, cumulative volume delta, high-frequency trading, and
  TWAP/VWAP execution all need Level 2 data or own order routing, which the system does not have.
* "Insider" or "what Wall Street hides" claims are not testable, so they are not used.
* Fixed risk numbers (0.5–1% per trade, 2% daily and 5% weekly breakers) are already user and
  risk-profile settings. They are not hard-coded over users' own choices.
* A full tear sheet (Sharpe, Sortino, Calmar) as a separate product. Sortino and Calmar
  already exist in performance reporting; a new page adds no decision value until there
  are more issued signals.
* "Pause after Phase 2 for approval": approval gates already exist for model promotion and
  gate-policy changes.

## Open item: the stale ML champion

The champion is from 29 Sep 2026. The daily retrain saved a candidate on 20 Dec, but its
global model is weak on validation (AUC 0.589). The crypto specialist is promising (AUC 0.62,
gap 0.04, +0.19R expected) but failed calibration. Promotion goes only through the existing
forward proof and `/ml_candidate_promote CONFIRM`; no gate is lowered to force it. The new
diagnostics show the exact calibration miss on the next run.
