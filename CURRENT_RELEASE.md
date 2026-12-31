# Current SignalRankAI Release

The authoritative recovery/handoff contract is now
[`docs/release/MASTER_EXECUTION_CONTRACT.md`](docs/release/MASTER_EXECUTION_CONTRACT.md),
with exact source revisions in [`baseline.json`](docs/release/baseline.json).
Stage 1 acceptance and current evidence are recorded there. Production baseline
values below are historical observations, not a fresh deployment certification.

```text
Version: 1.5.1
Patch level: master-blueprint-release-candidate-20261001
Fingerprint: signalrank-blueprint-0048-runtime-schema-bridge-20261002
Repository Alembic head: 0065_time_window_indexes
Release-candidate branch: fix/stage1-canonical-reconciliation-20261014
Release-candidate status: NOT YET LIVE-CERTIFIED
Previously certified staging baseline: 0045_mt5_credential_retirement (historical only)
Production runtime baseline: 9865a3d1bcee632bfd9347e50d5de34d355225d9 (schema 0053_research_market_inputs)
Production live-money posture during certification: keep disabled / fail-closed
```

This file summarizes release provenance. Historical staging,
production and clean-room reports remain evidence for the exact older SHAs they
name; they do **not** certify the current release candidate.

## Current release-candidate changes

The repository schema now extends the previously certified credential-retirement
chain with:

- `0046_decision_log`: unified decision/rejection evidence;
- `0047_event_outbox`: durable PostgreSQL fallback for critical events when the Redis transport is unavailable;
- `0048_runtime_schema_bridge`: canonical Alembic bridge for runtime-critical columns that previously existed only in the retired parallel migration tree or startup auto-repair;
- `0049_research_trial_ledger`: append-only hypothesis versions, trial definitions, terminal results and enforced lineage. Research evidence does not activate trading.
- `0050_profile_health_index`: validated concurrent profile/signal lookup index for bounded strategy-health surveillance. Index availability does not certify trading.
- `0051_strategy_health_baselines`: immutable, owner-approved delivery baselines and predefined decay limits, forward-evidence comparisons and append-only health receipts. Unverified baselines cannot receive runtime cache approvals.

- `0052_research_dataset_snapshots`: append-only canonical outcome dataset snapshots. Adaptive research replays persisted rows after source corrections.
- `0053_research_market_inputs`: bounded immutable normalized component inputs, deduplicated across signals from one capture. Source publication vintages, historical universe membership and calendar qualification remain unverified.

- `0054_shadow_pending_index`: concurrent validated partial index for pending ML-shadow observations; no account or execution state changes.

- `0055_user_renewal_default`: opt-in renewal default for future users; existing preferences and subscription records are untouched.

- `0056_ai_usage_ledger`: append-only AI usage/cost ledger and budget alerts (new tables only; no change to existing data).

- `0057_expectancy_shadow_index`: concurrent, validated partial index for expectancy-shadow decision rows; no data change.
- `0058_exclude_no_trade_outcomes`: data-only. Missed-entry/expired outcomes that carry an R get an audited correction (R cleared, original kept in `correction_reason`) and are excluded from performance; outcomes with |R| > 10 (degenerate stops) are excluded with a reason. Nothing is deleted; no schema change.
- `0059_close_pending_terminal`: data-only. Closed outcomes stored with `canonical_outcome` `pending` or empty (the 4 Nov ZECUSDT stop) get the canonical result `upsert_outcome` now derives, as an audited correction (previous value named in `correction_reason`). Status, R, percent and inclusion are unchanged; nothing is deleted; no schema change.
- `0060_notification_channels`: new table `notification_channel_deliveries` (one row per notification and external channel, email or push) so each is sent at most once. No existing data changes.
- `0061_tracked_shadow_index`: partial index `ix_decision_log_tracked_id` on `decision_log(id)` for rows with a tracked outcome, built concurrently (no write blocking). The strategy scorecard reads only those rows. No data changes.
- `0062_candidate_shadow_index`: partial index `ix_ml_rejected_candidate_shadow` on `ml_rejected_signals` (artifact hash, created_at) for challenger forward-proof rows, built concurrently. `/ml_candidate` and the training lease read only those rows. No data changes.
- `0064_economic_event_history`: nullable `forecast`, `previous`, `actual`, `updated_at` on `economic_events`; the news sync now refreshes from the providers, upserts released figures and keeps history (default ten years) instead of deleting events two days after release. Additive columns only.
- `0063_user_trade_ideas`: new table `user_trade_ideas` for trades users submit for analysis (Telegram `/check_trade`, website/app Analyse page, API); the idea tracker labels each one from candles after its entry is touched, the owner of the idea is notified, and resolved ideas join training as low-weight fit-only rows. Additive table and indexes only.
- `0065_time_window_indexes`: `outcomes(closed_at)` and `ml_shadow_predictions(model_name, created_at)`, built concurrently (no write blocking) and validated. Track-record, evidence and replay reads fetch only their time window. No data changes.
- Claude brief and research jobs (`services/paced_job.py`) are timed from the last stored success: a restart does not repeat a paid run and a busy database is retried in 15 minutes. Daily-pick evidence lists `days_skipped` and is never `ready_for_live` while a day could not be read.

The current release candidate also includes:

- complete financial-switch admission and startup clamping, including prop, legacy MT5, unsupported mainnet and automatic-payout switches; paper-release approval and monitoring reject these switches without their required safety posture;
- transactional ML promotion bound to the reviewed candidate and champion row identities, with stale reviews rejected;
- strictly typed ML qualification, finite metrics/tolerances and required champion comparisons; market-class certification requires the canonical calendar session to be open;
- cycle-bound background delivery and lock cleanup, shared final-opportunity prefiltering, and freshness-first resend selection ([incident details](docs/CONTINUATION_DELIVERY_20261011.md));
- bounded prospective engine-universe observations bound to immutable component inputs, with historical membership still unverified;
- immediate removal of ineligible assets from pending and refill scanner queues;
- exact-branch CI/release-manifest gating;
- setup-evidence snapshot refreshed one hour per short session with retries (a single 30 s session timed out and the fail-closed filter blocked every candidate for 19 h, 10-11 Nov 2026), named in the drought alert; Coinbase 4h built from complete UTC hours; scorer rejections named in place of "Score 0.0"; background trade-idea, rank-alert and teaser reads at analytics DB priority; each ML training run also kept in `runtime_state`;
- web fan-out ORM materialization before SQLAlchemy session expiry;
- bounded adaptive-candle database transaction wall time;
- separate Telegram queue-delay and handler-duration SLOs;
- Redis-first event publication with durable PostgreSQL fallback and replay;
- process-only liveness plus dependency readiness;
- explicit build/version provenance;
- a real Next.js SignalRankAI public/application shell instead of the default
  Create Next App page.

### 14-15 Dec 2026 (no schema change)

- `036ca4f` optional timeframes (4h/1d) fetch one by one, so one slow timeframe no longer cancels the rest; cross-site writes refused; real 404 pages.
- `4a7c19b` USDT pairs priced from liquid USD books; Binance and TradingView price sources; clean FX daily bars; rewritten email and bot message templates.
- `d7daf19` Premium signal cards stop at TP2; the TP3 ladder stays VIP-only.
- `948c28a` new strategy **ICC Continuation** (5m: indication, correction, continuation; stop beyond the pullback, single 2R target). It is offered only as **ICC + Desk Call** when the owner's desk call for that market agrees (`ICC_DESK_CALLS_*`, `ICC_REQUIRE_DESK_CALL`) and never over the weekend. Every other ICC setup is tracked in shadow. ML status reports the serving model's overfit line.
- `fbb3bd5` every web form posts (a sign-in before page load could put the password in the URL); recovery and magic-link pages have one h1.
- 15 Dec: the desk's daily call is checked against **every** strategy's candidates (`engine/desk_call_filter.py`). Default `DESK_CALL_FILTER_MODE=shadow` tags candidates `desk_call`/`desk_call_agreement` and blocks nothing. `enforce` refuses candidates against an explicit BUY ONLY/SELL ONLY call (reason `desk_call_against`, still tracked). Enforce stays off until the tracked results show that trading against the desk loses.
- 15 Dec: stock history covers 200 bars on every timeframe. The Polygon/Massive window is sized from the bars requested (it was a flat 30 days intraday and 200 days daily: about 84 4h bars and 138 daily bars per stock). Yahoo 1h and 4h bars come from one cached year of 1h bars (60 days gave 149 4h bars). Discovered strategies need 200 bars.
- 15 Dec: a failed market scan records only its required timeframes. 4h/1d were never fetched in that case, yet they were logged as 0 candles, so readyz showed "no 4h/1d data" for every crypto and FX market.
- 15 Dec: the deployment diagnostic's Telegram delivery probe is sent once per release (Redis SET NX, same rule as the startup notice) instead of on every run. `DEPLOYMENT_TELEGRAM_SEND_TEST_EVERY_RUN=1` restores the old behaviour.

### 20 Dec 2026 (no schema change)

- Owner's trading videos reviewed (`docs/research/2026-12-20-trading-videos-lessons.md`).
- New structure setup **Candle Range Sweep** (`strategies/candle_range.py`): the last higher-timeframe candle sweeps the previous one's high/low and closes back inside; entry on the lower-timeframe shift, at least 1.5R. Backtest showed no edge, so it is tracked in shadow.
- New daily setup **IBS Reversion** for US index markets (bottom-fifth daily close, stop 2 ATR, target 1 ATR). Positive on SPY/QQQ/IWM/DIA including a 30% hold-out; its 0.5R target stays under the minimum R:R, so it is measured in shadow only.
- Premium/VIP cards show what 0.01 lot risks to the stop and the balance needed for that to be a 2% risk, when the user has no balance on file.

### 21 Dec 2026 (no schema change)

- `EXPECTANCY_MIN_SAMPLE` default 10 -> 30 (owner decision): a strategy is no longer benched by a 10-trade losing run.
- Crypto markets with no usable candles for 5 cycles in a row are skipped for 15 min, doubling to 6 h; one success clears it (`NO_CANDLE_BACKOFF_*`). XMRUSDT had 1,902 failed scans in 33 h.
- Funnel evidence on refused setups counts each distinct setup once and reports `n_logged` and `distinct_days`; no verdict under 10 days.
- Website lockfile: cross-spawn 7.1.2, semver 6.3.2 and 7.8.6 (npm advisories). One moderate lint-only advisory (minimatch under typescript-eslint) needs a major lint upgrade.
- Signals that expired, missed entry or hit their time stop are still tracked to stop or target (`engine/beyond_limit.py`, `BEYOND_LIMIT_TRACKING_ENABLED`), reported as `beyond_limit_*` in the refused-setup outcomes. Shadow rows without candles on their own timeframe are labelled from the next coarser series (`SHADOW_COARSE_FALLBACK_ENABLED`).
- Owner decision: stock and index setups refused by the stale ML model pass only while their class's de-duplicated refused-setup record shows a clear edge (blocking-winners verdict, ≥10 market days, ≥100 setups, mean R > 0, snapshot < 6 h old); otherwise the ML veto stays. Paper-only, delivered to all tiers, every other gate unchanged (`ML_EVIDENCE_OVERRIDE_*`, `engine/ml_evidence_override.py`).
- Refused-setup outcomes also read older non-crypto rows (`SIGNAL_FUNNEL_NONCRYPTO_OUTCOME_IDS`, default 2,000,000 ids, about 30 days): the newest 600k ids held only 5 stock sessions, so the 10-day rule could never be met.
- Specialist status names the calibration limit missed (`calibration_failed_on`).
- Small accounts: crypto/stock cards size for a $10 account at 2% risk (leverage and exchange-minimum warnings); MT5 cards say when 0.01 lot is too large for $10; USDJPY/USDCHF/USDCAD now included.
- `docs/institutional_research_blueprint.md`: the pasted institutional roadmap filtered against the codebase.
- Security (pentest 22 Dec 2026, docs/PENTEST_20261222.md): anonymous `/readyz` and `/telegram/webhook_status` return verdicts only (detail with `X-Readyz-Token` = `READYZ_DETAIL_TOKEN`); TradingView webhook fails closed without `TV_WEBHOOK_SECRET`; rate-limit key no longer includes the User-Agent; webhook rejections drop diagnostics; edge security headers and strict default CSP on backend-served pages, no server header; API docs off in production; unresolvable webhook host is a 422; `/.well-known/security.txt` added.
- Sign in / sign up with Google, Apple and Microsoft (docs/SOCIAL_LOGIN_SETUP.md): each button appears once its keys are set; PKCE, signed state, verified ID tokens, no linking to unverified accounts, MFA still required.
- TradingView alerts: secret accepted in the alert message (TradingView cannot send headers), validated, delivered to the owners' Telegram only (60 s de-duplication, hourly cap); optional TradingView IP allowlist. Organisation invitations answer non-members with 404. Next.js 16.5.1; npm audit clean including dev tools.
- Track record on phones: the page no longer overflows to ~670 px; full site footer; Result column next to the instrument.
- Desk-call review: readyz `signal_funnel.refused_setup_outcomes.desk_call` and the owner funnel report give tracked results by `desk_call_agreement` (agree, against, stand_down, no_call; overall and per class) and for "ICC + Desk Call" vs "ICC Continuation", de-duplicated, with 95 % Wilson bounds. Needed for the one-week `DESK_CALL_FILTER_MODE` review; the mode stays `shadow` until the owner chooses.
- Site SEO and link previews: real `/robots.txt` (public pages allowed; app, accounts and API disallowed) and `/sitemap.xml` built from the router's own page lists (both answered 200 with an HTML page before); absolute canonical URLs via `metadataBase` (`SIGNALRANK_PUBLIC_SITE_URL`, default the production domain); Open Graph and Twitter card tags with a generated 1200x630 share image. Lighthouse SEO 85-92 -> 100 on the pages tested.
- readyz `signal_funnel.ml_evidence_override` and the owner funnel report show, per class, whether the ML evidence override is ON right now and why (same rule the engine applies).
- Public track record: the built record is shared across worker processes through Redis (kept 24 h). A cold worker serves the shared copy and refreshes it in the background instead of building it on the visitor's request; production's first request per process took ~17 s and sometimes answered 503.
- ML evidence override now covers crypto as well as stocks and indices (owner decision, 21 Dec 2026; `ML_EVIDENCE_OVERRIDE_CLASSES` default `crypto,stocks,indices`). Crypto's ML-refused setups were `blocking_winners` over 12 days (48,141 setups, +0.13R). Same rules, fail-closed, paper only; FX and commodities stay excluded (their refused setups lost).
- ML sample weights are rescaled to mean 1 before every fit (`ml.train_model.unit_mean_weights`; `ML_NORMALIZE_SAMPLE_WEIGHTS=0` turns it off). Production weights below 1 shrank every split's gain under the edge model's absolute `gamma`/`min_child_weight`, so the 21 Dec crypto and FX class specialists made no split (validation AUC exactly 0.5). Gates unchanged.
- Signal funnel outcome scan: ids are read in fixed 50k blocks that are kept between runs; blocks older than the newest `SIGNAL_FUNNEL_FRESH_IDS` (200k) are re-read every `SIGNAL_FUNNEL_BLOCK_REUSE_SECONDS` (6 h), a failed block is retried as halves and then falls back to its last good copy, and failures are reported by type (`failed_reasons`, `stale_blocks`, `reused_blocks`). Production had 17 of 26 chunks time out every run, even split in halves.
- Yahoo symbols: US2000 -> ^RUT, NTH25 -> ^AEX, SWI20 -> ^SSMI, XPTUSD -> PL=F (each returned nothing under its own name); a test now checks every registered index and commodity.
- `docs/FRD.md`: functional requirements document; QA against it in `docs/QA_REPORT_20261221.md`. Fixes found by that QA:
  "sign out everywhere" failed on PostgreSQL (500, nothing revoked); Telegram delivered stock, index and commodity signals to FREE users (plan is crypto and FX); the public track record rebuilt for ~15 s on a visitor's request and concurrent cold requests each rebuilt it; `/analytics/events` returned 500 on a non-object body; optional alert emails had no link to turn them off; invalid escape sequences in the Paystack welcome message.
- Test coverage: about 220 real-PostgreSQL platform tests had been skipped in local runs (no isolated `DATABASE_URL`); they now run in QA and two stale tests were corrected.

### 28 Dec 2026: Claude in analysis, daily pick (shadow), research and code-fix review (no schema change)

- `/analyze` (Telegram) and `POST /ai/analyze`: the invented "AI" stop/targets (fixed ATR multiples) are gone. The engine's plan is replayed on the market's own past bars (win rate vs break-even, expectancy) and Claude (effort `low`, `CLAUDE_ANALYZE_EFFORT`) gives take/wait/avoid with reasons and invalidation. `services/setup_analysis.py`.
- Trade checker (`/trade-ideas`): Claude's plain-language read for paid plans (`TRADE_CHECK_CLAUDE_ENABLED`); the numeric verdict stays authoritative.
- Daily pick (`services/daily_pick.py`, analytics, hourly): the day's best soft-refused setup by replayed win rate (>= 55%) and expectancy (>= +0.10R), any risk/reward; hard refusals never qualify; Claude can veto. Shadow only, labelled from real candles. `ready_for_live` needs 300+ independent setups (one per asset/timeframe/direction per 6 h) since 28 Dec with a cautious (95% lower bound) expectancy >= +0.05R. On 26-27 Dec data the rule scored 607 setups, 45.6% won at 1.56R, +0.13R realised (in-sample; not counted). `GET /operator/daily-pick`, owner card.
- Weekly Claude research (`services/claude_research.py`): web search (capped) on the weaknesses the evidence shows, then hypotheses with sources, shadow tests and fixed success metrics. Advisory. `GET /operator/claude-research`, owner card. `services.claude_ai.research_call` handles `pause_turn`.
- Code-fix proposals: Claude proposes; when Gemini is not configured a separate reject-first Claude review decides; recommendations are labelled `claude` and dispatchable. The workflow passes `ANTHROPIC_API_KEY`, checks out and targets `feat/frontend-rebuild-and-stage1-hardening` (`vars.CONTINUOUS_REFACTOR_BASE`), still draft PR only.

### 28 Dec 2026: Claude daily brief and dependency security refresh (no schema change)

- Daily teaser, gate scorecard, trade-review lessons and the last-training-run record now wait for a busy database instead of being refused; a failed trade review retries in 30 minutes, not six hours. `ML_DRIFT_REPORT_PATH` (optional) moves the training drift report.
- New analytics job `claude-brief` (`CLAUDE_BRIEF_ENABLED`, default on; once a day, first run 30 min after start): Claude (effort `high`) reads the gate scorecard, 30-day replay evidence, the public track record and the 24 h decision funnel (aggregates only, no user data or symbols in the track record part) and writes an owner report: signal flow, health, findings with strength, shadow-only experiments with success metrics, what to keep. Stored in Redis; `GET /operator/claude-brief` and an owner card. Advisory only. Needs `ANTHROPIC_API_KEY`.
- Database admission: a freed slot goes to critical or interactive work already waiting for it, ahead of analytics. The adaptive health check waits up to 30 s (`ADAPTIVE_HEALTH_DB_TIMEOUT_SECONDS`) and renews approval leases as critical work. On 28 Dec about three quarters of checks failed on the analytics service; no profile was approved at the time.
- Replay evidence: setups logged since 28 Dec (`REPLAY_SHADOW_FORWARD_SINCE`) are replayed before the older backfill, which on 29 Dec was 19 days behind and would have delayed the daily pick evidence by over a week. Replays wait for a busy database instead of being discarded, and position commits with results. On 25 Nov-10 Dec data the daily pick rule scored 1,787 separate setups at 41% won and +0.013R before costs: about break-even, so it stays shadow only.
- Daily pick owner preview (`services/daily_pick_preview.py`, owner request 29 Dec): the main owner alone gets a private Telegram message, marked as an unproven test, with the pick, its result, or an evening note when nothing qualified. Never stored as a signal; no user, channel or other operator receives it. Off switch: `DAILY_PICK_OWNER_PREVIEW=0`.
- ML evidence (30 Dec, owner request to fix overfitting and the other bottlenecks): the strategy track record no longer sees unfinished trades; challengers are judged per trade on separate windows with a day-clustered lower bound above zero, and need at least 3 effective days of forward proof; wins and losses weigh the same in training and public-history rows cannot outweigh the bot's own; the drift baseline uses own rows. Every promotion check is as strict as before or stricter. Details: docs/ML_BOTTLENECK_CONTROLS.md.
- Model inputs, repeated setups, live probability correction, Monthly Trend Hold (shadow first) and a
  random-entry benchmark in strategy discovery: docs/research/STRATEGY_AND_INPUT_RESEARCH_20261230.md
- `/edge` (owner): each setup over years of history next to its last 60 days; trading cost in R on signal cards;
  replay of the 60-day filter: docs/research/EVIDENCE_FILTER_REPLAY_20261230.md
- Crypto Trend (30 Dec 2026): a daily paper model portfolio with `/trend` (`services/trend_book.py`, results in `docs/research/CRYPTO_TREND_20261230.md`; promising, not proven, no orders). Signal cards state how each setup did over years (`SIGNAL_PROOF_LINE_ENABLED`). The Wednesday and Friday news pauses now need a real high-impact US release within two hours, and stay as before when the calendar has no times. Optional `LONG_RUN_VETO_ENABLED` (off) refuses setups that lost over years.
- Other markets (30 Dec 2026, `docs/research/OTHER_MARKETS_20261230.md`): one short old hole no longer takes a whole chart out of the scan (gold, silver, oil, gas and every coin's 4h chart were affected), stored index charts are recognised as cash indices, and stored charts with holes are refetched and refilled. No signal gate was loosened. The paper Trend book also follows gold, silver and eight stock indices.
- Funding rate and open interest for the model load for every scanned coin in one refresh (up to 30 seconds) instead of four coins per refresh.
- All broker asset classes (30 Dec 2026, `docs/research/ALL_ASSET_CLASSES_20261230.md`): softs, grains, more metals, indices, exotic forex, ETFs and shares are scanned in one extra slot per cycle (`core/market_catalog.py`, `ENGINE_EXTENDED_SLOTS`). Metals, oil and grain charts are restated from futures to spot prices (`data/spot_basis.py`; gold was 0.38% off). New markets are refused when the spread is over 20% of the risk; no gate was loosened.
- setuptools 84.0.0 -> 84.1.0 (GHSA-xmj3-9gf7-h52w; build-time only, the runtime image removes setuptools). Pillow 13.0.0 has CVE-2026-137940 (ImageMath divide on crafted TIFF) with no fixed release; SignalRank only draws its own charts and never uses ImageMath. The owner approved an audit exception for that one ID on 28 Dec (`docs/security/PYTHON_AUDIT_EXCEPTIONS.md`). npm production audit: 0.

### 27 Dec 2026: Claude is the AI backend (no schema change)

- `AI_BACKEND` (default `claude`): every structured AI request in `services/openai_ai.py` (signal review, explanations, news sentiment, regime and risk reviews, questions, performance reviews, evolution proposals, `/ai_test`) plus refactor patches and governance reviews go to Claude via `services/claude_ai.py`. `AI_BACKEND=openai` restores the OpenAI path. Default order `claude,gemini,local`; an `openai` entry in `AI_PROVIDER_ORDER` is served by Claude once.
- Model `claude-opus-5-6` (needs 30-day data retention on the Anthropic organization; set `CLAUDE_REVIEW_MODEL=claude-opus-5-5` under zero retention). Effort `low` for reviews, `medium` for deep tasks (`CLAUDE_DEEP_EFFORT`), `high` for patches; server-side refusal fallback on; `schema_enforcement_failed` responses are discarded.
- `anthropic` SDK 2.6.0 -> 2.25.0 (same major and API version; lock otherwise unchanged). Needs `ANTHROPIC_API_KEY` on the server.

### 27 Dec 2026: gate scorecard (no schema change)

- New analytics job `gate-scorecard` (`GATE_SCORECARD_ENABLED`, default on; every 12 h): samples setups each rule gate turned away 2-9 days earlier and labels them from `market_candles` (own target vs stop within 48 bars; same bar counts as the stop; also 1R/1.5R/2R targets). Stored in Redis only. Shadow: it never gates, scores, sizes or delivers a signal.
- `GET /operator/gate-scorecard` (owner/admin) and an owner card "What each filter blocks". `GET /public/filter-check` gives an aggregate (no symbols or levels) shown on the track record.
- Research: on 6,588 setups from 13-25 Dec, no strategy/timeframe kept a positive result at any target distance (1R-3R) in both halves of the period, so targets and gates were not changed.

### 25 Dec 2026: shadow trade replays and design pass (no schema change)

- **Shadow trade replays** (`services/replay_shadow.py`, analytics task `replay-shadow`, `REPLAY_SHADOW_ENABLED=1` by default). Every `decision_log` row with a tracked outcome and a plan is replayed (1,000 paths) on stored `market_candles` that closed **before the row was created**, so there is no look-ahead. Results go to `ml_shadow_predictions` with `model_name='trade_replay_shadow'` and no `signal_id`, so no existing reader treats them as model predictions. Rows younger than `REPLAY_SHADOW_LAG_HOURS` (72) wait; backfill covers `REPLAY_SHADOW_BACKFILL_DAYS` (30). CPU is capped: 30 s passes, then 60 s pauses (about 10 ms a row). Nothing gates, scores, sizes or delivers a signal from this.
- **Evidence**: `GET /api/v1/platform/operator/replay-evidence?days=30` (owner/admin, read only) and a "Trade replay evidence" card on the owner page. It reports the replay AUC with a 95% interval, the ML probability's AUC on the same rows, the replay's AUC **inside ML-probability quintiles** (does it add anything the model does not know?), calibration buckets with Wilson ranges and a per-class view. No verdict before 500 decided setups. Using it in scoring remains the owner's decision.
- **Design**: home page section for the three trade tools (labelled examples); track record gets an all-markets summary, win/loss bars, ranked lists and result pills; workspace fixes (Check a trade breadcrumb, capitalised plan names, "None needed" subscription on Free, paper cash "Not opened", no empty pagination line, header alignment, checkbox labels no longer force Title Case).

### 24-25 Dec 2026 (no schema change)

- Learning-history retention sweeps `decision_log` in fixed id windows with a saved cursor and a per-pass time budget (`LEARNING_HISTORY_RETENTION_PASS_SECONDS`, `LEARNING_HISTORY_RETENTION_CATCHUP_SECONDS`). Every production pass had timed out; the table held 11 GB back to 11 Sep despite the 30-day setting. Retention windows unchanged.
- Server tools: `sr disk` (read-only disk report) and `sr prune-backups`; each deploy keeps the newest 5 pre-deploy dumps (122 dumps had filled 120 GB, disk at 93 %).
- Trade replays (`engine/trade_replay.py`): seeded time-of-day Monte Carlo of a plan from the market's own bars that closed before it, with odds of target first / stop first / neither, the price range at the end, average R, the real record of the same distances, and a verdict weighed against the break-even rate 1/(1+R). On Check a trade (web, `/check_trade`) and per delivered signal (`GET /signals/{id}/replay`, "Replay this signal" on the signal page). Advisory only; no gate, size or order uses it.
- Position size (`engine/position_sizer.py`): fixed fractional, ATR stop or half Kelly; floors units, longs and shorts, value per point for lots and contracts, position and class caps (strictest named), portfolio-heat warnings above 6 % and 8 %, risk above 5 % refused. Telegram `/size`, web card on Check a trade, `POST /tools/position-size`. Arithmetic only.
- Company news (`services/filings_monitor.py`): SEC EDGAR 8-K filings (important items 1.03, 1.05, 2.02, 2.04, 2.06, 3.01, 4.02, 5.01, 5.02 flagged) and tagged Yahoo Finance headlines for a US stock. Telegram `/news TSLA`, `GET /news/{symbol}`. SEC filings need `SEC_USER_AGENT` (a name and contact email); without it only headlines are shown. Read only; never trades or predicts.
- The three ideas above are adapted from MIT-licensed trading skills the owner shared (trader-timemachine and trader-news by Jake Schincariol, position-sizer by TraderMonty).

## Certification boundary

This release candidate is **not** production/live-money certified until all
required gates in `certification/release_manifest.yaml` pass for one immutable
SHA. Required external/runtime evidence includes:

1. clean-room compile/schema/targeted regression pass;
2. GitHub/static security and frontend/mobile build gates or equivalent
   independent evidence;
3. isolated Railway staging using separate PostgreSQL and Redis state;
4. current-head migration and restore drill;
5. provider freshness certification for each enabled asset class;
6. demo broker lifecycle and reconciliation certification;
7. database storage headroom and session-hold SLOs;
8. Telegram/web delivery and outcome reconciliation SLOs;
9. 24–72 hour immutable-SHA staging soak;
10. explicit human approval for any controlled live-money pilot.

No successful build or deployment by itself changes this boundary.

The [3 October master audit](docs/MASTER_AUDIT_20261003.md) records P0
corrections, local PostgreSQL evidence, the GitHub billing blocker, active
branch governance and remaining dependency/runtime certification gaps.
No local result grants exact-SHA staging or live-money certification.

## Historical evidence retained

The following remain useful historical references but apply only to the older
release they document:

- `FINAL_COMPLETION_REPORT_20260926.md`
- `BLOCKED_EXTERNAL_REQUIREMENTS_20260926.md`
- `docs/security/THREAT_MODEL.md`
- `docs/architecture/REQUIREMENTS_TRACEABILITY_MATRIX.md`
- `docs/evidence/STAGING_0045_CREDENTIAL_RETIREMENT_20260926.md`
- `docs/evidence/STAGING_PROVIDER_CERTIFICATION_20260926.md`

Production promotion remains a separate controlled operation. Real execution,
automatic execution, copy trading, prop execution and real payouts must remain
disabled until the exact release candidate is certified and the user explicitly
authorizes a controlled pilot.
