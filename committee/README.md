# VOTE — 12-role research committee (simulation)

> **Simulated research only. Not financial advice.** Memecoins can lose all value and a token may be
> impossible to sell. A 10-of-12 vote does not guarantee independent analysis and **does not prevent
> fraud or rug pulls** (the replay below shows clean-looking tokens that were drained after approval).
> The claimed "$1 to $40,937.09 in 72 hours" has not been verified, no source records were supplied,
> and it is not a realistic target. Nothing here reproduces that system or promises its returns.
> All results below are **simulated paper results on SYNTHETIC (fictional) fixtures, not actual earnings.**

This is an educational adaptation of the "VOTE 12-agent memecoin committee" idea, built into SignalRank
so it can review candidates from every asset class it covers (crypto, forex, commodities, indices,
stocks) and fictional memecoin fixtures. It never holds keys, signs or broadcasts transactions, or
places orders.

## How it decides

Each of 12 roles returns `APPROVE`, `REJECT` or `ABSTAIN` with a reason, evidence and the timestamp
of the data it used (`committee/roles.py`). A candidate passes only when:

1. at least **10 of 12** roles approve — abstentions never count as approvals;
2. the **risk gate** (role 12) approves — its veto always wins, whatever the count;
3. no role raised a **critical** finding. One deal-breaker cannot be outvoted: unsafe contract
   (transfer restriction, live mint/freeze authority, concentrated supply), creator linked to rugs,
   wash-traded volume, manipulated or instruction-like posts, pending migration, infeasible exit,
   high-impact event inside the buffer, or missing critical data. The risk gate turns each into a veto.

Fail-closed rules: missing critical data is a rejection; a role that crashes is a rejection; a
reviewer (for example an LLM with its own context) must return the exact structured vote or it is a
rejection; non-finite numbers (`NaN`, `inf`, text, booleans) are treated as missing. Social posts and
token metadata are **untrusted data**: the committee measures them (age, duplication, hype, injection
markers) and never follows them.

| # | Role | Memecoin (fictional fixtures) | SignalRank instruments |
|---|------|-------------------------------|------------------------|
| 01 | Smart money | net flow from ≥3 independent wallets agrees with the side | positioning flow when available, else abstain |
| 02 | Developer check | verified contract, no creator rugs (critical) | instrument listed on the operator's venue |
| 03 | Rug filter | no transfer restriction, authorities revoked, top-10 ≤ 35 % (critical) | spread / validated price data |
| 04 | X sentiment | fresh posts from ≥2 sources; copies, hype, injection, future-dated posts rejected | posts or news sentiment not opposing the side |
| 05 | Volume flow | trades per $100k, volume/depth, unique traders (wash trading is critical) | venue volume present |
| 06 | Liquidity hunter | pool depth ≥ $50k and spread (critical) | spread; depth when supplied |
| 07 | Telegram scanner | second public source with timestamp agrees | second price source agrees |
| 08 | Migration tracker | no pending/unverified migration (critical) | no high-impact event within 60 min (critical) |
| 09 | Size calculator | fixed policy: 1 % risk, ≤10 % exposure, ≤1 % of pool, no leverage, costs coverable | same |
| 10 | Entry simulator | fill with adverse spread + liquidity impact, R:R after costs ≥ 1.2 | same |
| 11 | Exit simulator | exit impact ≤ 3 %, sellable, market open (critical) | same |
| 12 | Risk gate | stale/lookahead/missing price, source disagreement, unsellable, authorities, shorting a spot token, liquidity floor, kill switch, daily loss, exposure, plus every critical finding | same |

## Replay mode (`committee/replay.py`)

```bash
python -m committee freeze committee/fixtures/frozen_thresholds.json --test-start 2026-01-09T06:00:00+00:00
python -m committee replay committee/fixtures/synthetic_history.jsonl \
    --test-start 2026-01-09T06:00:00+00:00 --freeze committee/fixtures/frozen_thresholds.json \
    --out committee/reports/synthetic_replay
```

* **Chronological validation**: rows must already be in decision-time order (out-of-order is an
  error, not silently sorted); a price, second source or post dated after the decision is lookahead;
  only price bars after the decision can fill.
* **Frozen thresholds**: the threshold hash is recorded before the untouched test period; replaying
  the test period with any changed threshold raises.
* **Survivorship**: failed tokens are counted; a dataset without failures gets a survivorship warning.
* **Baselines**: the same rows run through "take every candidate" and "risk gate only".
* **Costs** (`committee/ledger.py`): fees per side by class, a network cost per transaction (also
  paid when the transaction fails; failures are deterministic and seeded at 5 %), adverse slippage
  (spread + size/depth impact) on entry and exit, and failed exits (unsellable or drained pool =
  position written off). No leverage. Entries that cannot cover realistic costs are skipped — the
  optional $1 fictional balance is a demonstration that such entries are refused, not a funding claim.
* **Dashboard** (`committee/dashboard.py`): one static HTML page with each candidate's identifier,
  timestamp, the 12 votes with evidence and data times, veto reason, hypothetical trade and simulated
  balance, and the approval rate, false positives, failed exits, net result after costs and maximum
  drawdown against both baselines. Every value is HTML-escaped.

### Actual replay result — SYNTHETIC fixtures (mechanics test, not performance evidence)

`committee/fixtures/synthetic_history.jsonl`: 30 fictional candidates (`FICTIONAL-*`), generated by
`committee/fixtures/make_synthetic.py` (seeded): 7 winners, 7 losers, 2 "clean" rugs (look clean, then
the pool is drained), a honeypot, wash volume, stale price, a creator with prior rugs, a thin pool,
coordinated posts, injected instructions, live mint authority, a pending migration, stale posts, a
9-vote case, two FX and one crypto instrument. 9 of the 30 are failed tokens. Virtual capital 10,000.
Thresholds frozen (hash `b0a13bbf2b42f0e9`) before 2026-01-09T06:00Z.

| Period | Strategy | Candidates | Approval rate | Trades | False positives | Failed exits | Failed tx | Net simulated P&L after costs | Max drawdown |
|---|---|---|---|---|---|---|---|---|---|
| calibration | committee 10-of-12 | 20 | 0.65 | 13 | 8 | 2 | 1 | −1,111.15 (−11.11 %) | 15.94 % |
| calibration | baseline: take all | 20 | 1.00 | 20 | 14 | 4 | 1 | −2,828.96 (−28.29 %) | 32.19 % |
| calibration | baseline: risk gate only | 20 | 0.85 | 17 | 11 | 3 | 1 | −1,920.08 (−19.20 %) | 23.59 % |
| untouched test | committee 10-of-12 | 10 | 0.60 | 6 | 3 | 0 | 0 | +342.71 (+3.43 %) | 2.42 % |
| untouched test | baseline: take all | 10 | 1.00 | 10 | 7 | 0 | 0 | +211.58 (+2.12 %) | 3.66 % |
| untouched test | baseline: risk gate only | 10 | 0.90 | 9 | 6 | 0 | 0 | +219.45 (+2.19 %) | 3.59 % |

Read this as: on fictional data the committee rejected every planted scam and lost less than both
baselines, but it still **approved both "clean" rugs, which were drained after entry and written
off** — the largest losses in the run. Voting cannot see fraud that is not yet visible in the data.
Full per-candidate votes: `committee/reports/synthetic_replay/dashboard.html` and `report.json`.

### Historical data: not yet replayed

A replay on real historical tokens (including failed ones) has **not** been run: this environment
cannot reach DexScreener or chain RPC history, and no historical dataset with pool depth, holder
concentration, authorities and post timestamps was available. No performance claim is made for real
tokens. To run one, export point-in-time rows in the `synthetic_history.jsonl` shape with
`"synthetic": false`, include dead tokens, freeze the thresholds, then replay; the report will disclose
missing costs or liquidity per row.

## Inside SignalRank (`committee/signalrank_adapter.py`)

`COMMITTEE_MODE` = `shadow` (default) · `enforce` · `off`.

* **shadow**: every candidate that reaches final scoring (after the ML filter and the lesson gate) is
  reviewed; the votes are attached to the signal (`sig["committee"]`) and counted per role, and the
  engine logs `[committee] … abstain_by_role=… reject_by_role=…` every 50 reviews. Nothing is blocked,
  so everything the ecosystem does today is unchanged.
* **enforce**: a committee rejection skips the setup like any other gate (reason `committee n/12 …`);
  the setup is still tracked to its outcome. Switch only after the shadow record shows it helps.
* Only evidence SignalRank actually has is passed in. Seats without data (second price source,
  order-book depth, positioning flow) abstain, so the shadow counts show exactly which data each asset
  class is missing before the committee could approve it.

## Actual test results

`tests/test_committee_20261207.py` — Python 3.11.18, run on 7 Dec 2026:

```
test_nine_of_twelve_is_rejected PASSED
test_ten_of_twelve_passes_only_when_the_risk_gate_permits PASSED
test_risk_veto_always_wins PASSED
test_abstentions_never_count_as_approvals PASSED
test_a_clean_fictional_token_gets_twelve_approvals PASSED
test_one_critical_finding_cannot_be_outvoted PASSED
test_stale_price_is_vetoed PASSED
test_price_from_the_future_is_vetoed PASSED
test_missing_liquidity_fails_closed PASSED
test_missing_critical_contract_data_fails_closed PASSED
test_manipulated_volume_is_vetoed PASSED
test_unavailable_exits_are_vetoed[transfer restricted] PASSED
test_unavailable_exits_are_vetoed[market closed] PASSED
test_unavailable_exits_are_vetoed[exit infeasible] PASSED
test_stale_social_posts_are_rejected PASSED
test_short_selling_a_spot_token_is_vetoed PASSED
test_prompt_injection_in_posts_is_measured_not_followed PASSED
test_hostile_identifier_is_rejected_and_escaped_in_the_dashboard PASSED
test_non_finite_or_absurd_numbers_fail_closed[nan|inf|-1.0|1e400|True] PASSED (5)
test_a_crashing_or_malformed_reviewer_is_a_rejection PASSED
test_a_structured_reviewer_vote_is_accepted_and_bounded PASSED
test_fx_candidate_uses_class_appropriate_checks_and_news_veto PASSED
test_out_of_order_rows_are_refused PASSED
test_lookahead_rows_are_detected PASSED
test_frozen_thresholds_guard_the_untouched_test_period PASSED
test_replay_reports_failures_baselines_and_labels_synthetic_results PASSED
test_replay_is_deterministic PASSED
test_survivorship_is_disclosed_when_no_token_failed PASSED
test_ledger_applies_costs_and_writes_off_unsellable_exits PASSED
test_failed_transactions_cost_the_network_fee_and_open_nothing PASSED
test_no_leverage_and_entries_that_cannot_cover_costs_are_skipped PASSED
test_candidate_round_trips_to_json PASSED
test_signalrank_shadow_mode_records_votes_and_never_blocks PASSED
test_signalrank_enforce_mode_blocks_only_rejections PASSED
test_engine_hook_is_wired_after_the_lesson_gate PASSED
============================== 39 passed in 0.14s ==============================
```

Full SignalRank suite with the committee wired in: **4,702 passed, 242 skipped** (the skipped tests
need a Postgres test database, which this run did not have).

## Known limits

* The roles are deterministic measurements, not 12 independent analysts; several read the same
  inputs, so their errors are correlated. The vote is a checklist, not proof of safety.
* The LLM reviewer hook (`reviewers=` in `evaluate`) is provided but no Grok/x.ai model is connected:
  no API key was supplied, and any reviewer output is validated and bounded like untrusted data.
* Liquidity impact is a linear approximation; real AMM curves, MEV/sandwiching and priority fees can
  make fills worse than simulated.
* Failed-transaction and failed-exit modelling is deterministic and simple; real rates vary by chain
  and congestion.
