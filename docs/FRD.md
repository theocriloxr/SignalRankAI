# SignalRankAI — Functional Requirements Document (FRD)

Version 1.0 · 21 Dec 2026 · release line 1.5.1 · branch `feat/frontend-rebuild-and-stage1-hardening`

This FRD describes what SignalRankAI must do, as built and as decided by the owner. Each
requirement has an ID, a statement, acceptance criteria (AC) that a tester can check, and the
modules that implement it. The QA pass that verified it is in
`docs/QA_REPORT_20261221.md`. Machine-readable release slices stay in
`requirements/requirements.yaml` (SRA-*); this document is the human-readable superset.

Requirement priority: **P0** safety, money or data integrity; **P1** core product; **P2** supporting.

---

## 1. Purpose and scope

SignalRankAI scans crypto, forex, commodities, indices and stocks. It generates trade setups
with entry, stop and targets, filters them through evidence-based quality and risk gates,
delivers them by tier over Telegram, the web app and email, and tracks every setup to its real
outcome. Those outcomes improve the system: they feed the ML model, strategy discovery and the
setup-evidence filter.

**In scope:** market data, signal engine, ML, outcome tracking, delivery, Telegram bot, web
platform (API and Next.js front end), billing (Paystack), paper trading, notifications and
email, operator tooling, observability and security.

**Out of scope by owner policy:**
* real-money broker execution;
* payouts in live mode;
* any automatic change of risk gates to restore volume.

The code exists, but it stays disabled until the owner explicitly activates it (SRA-EXEC-001,
SRA-PAY-001 payouts).

## 2. Actors and tiers

| Actor | Description |
|---|---|
| Visitor | Unauthenticated web user: public pages, track record, legal pages |
| FREE user | Registered. 3 signals a day, 10-minute delay, TP1 only, crypto and FX, 7-day history, paper trading |
| PREMIUM user | Paid. 15 a day, no delay, TP1–TP2, all classes and profiles, 30-day history, analytics, alerts, API tokens, broker linking |
| VIP user | Paid. 30 a day, priority delivery, TP1–TP3, 365-day history, risk sizing, webhooks, execution preflight |
| PROFESSIONAL / INSTITUTIONAL | Paid. Higher limits, REST/WebSocket API, organisations (tenancy) |
| ADMIN | Operator: diagnostics, user lookup, broadcast, AI tools (63 commands) |
| OWNER | Everything ADMIN has, plus the kill switch, ML promotion, ledger and outcome rebuilds, revenue (37 commands) |
| System | Engine, workers, schedulers, outcome trackers, ML trainer |

Source of truth for entitlements: `core/tier_policy.py`; commands by tier:
`requirements/command_registry.yaml`.

---

## 3. Functional requirements

### 3.1 Market data (FR-MD)

| ID | Pri | Requirement | Acceptance criteria | Modules |
|---|---|---|---|---|
| FR-MD-01 | P0 | Candles come from ranked providers with fallback. Crypto: Binance/OKX/Bybit/Coinbase; FX, stocks and indices: Yahoo/TradingView; others as configured | AC1 a provider failure falls through to the next. AC2 USDT pairs are priced in USD via the Coinbase book when Binance is unreachable. AC3 the provider used is recorded | `data/fetcher.py`, `market/`, `services/` providers |
| FR-MD-02 | P0 | Stale or gapped candles never produce a signal | AC1 candles older than the timeframe freshness budget are rejected. AC2 a "no usable candles" gate is recorded per asset | `engine/core.py`, `engine/delivery_freshness.py` |
| FR-MD-03 | P1 | Crypto assets with repeated empty data back off | AC1 5 failed cycles in a row → skip 15 min, doubling to at most 6 h. AC2 one success clears the backoff. AC3 `NO_CANDLE_BACKOFF_ENABLED` switch | `engine/core.py` `_no_candle_backoff_active` |
| FR-MD-04 | P1 | Markets are only scanned when open (stocks and indices on their sessions; FX on weekdays) | AC no stock candidates on weekends or holidays | market-hours guards |
| FR-MD-05 | P1 | Live price endpoint for the UI | AC `GET /live-price` returns a price and source, or an error code — never a fabricated value | `web/platform_api.py` |

### 3.2 Signal engine (FR-SE)

| ID | Pri | Requirement | Acceptance criteria | Modules |
|---|---|---|---|---|
| FR-SE-01 | P1 | Rule strategies generate candidates per asset and timeframe: trend, momentum, structure, liquidity sweep, Fibonacci confluence, zone rejection, ICC, candle range, IBS (shadow), news setups and discovered strategies | AC every candidate has asset, timeframe, direction, entry, stop, ≥1 target and strategy_name | `strategies/*` |
| FR-SE-02 | P0 | Geometry is valid | AC long: stop < entry < targets; short: the reverse; TP1 R:R ≥ 1; final R:R ≥ the class minimum (default 1.5–2) | `core/signal_quality_gate.py`, `engine/core.py` |
| FR-SE-03 | P0 | Gate pipeline in order: strict candidates → ML filter → ML hard floor → scoring → Ultra quality → quality gate (score, stop %, R:R, confluence, ADX, AI review) → news window → expectancy → segment evidence → risk/correlation/daily loss → dedup | AC1 each refusal is written to `decision_log` with a reason. AC2 no gate is skipped silently | `engine/core.py`, `engine/expectancy_gate.py`, `engine/news*`, `services/segment_evidence.py` |
| FR-SE-04 | P0 | News blackout around high-impact events | AC a candidate in an event window is refused with `news_window <event>` | `engine/news_guard*` |
| FR-SE-05 | P1 | Expectancy gate benches a strategy cell only on a meaningful sample | AC minimum sample `EXPECTANCY_MIN_SAMPLE` = 30 (owner, 21 Dec 2026) | `engine/expectancy_gate.py`, `engine/expectancy_shadow.py` |
| FR-SE-06 | P0 | Crypto, stock and index ML override is evidence-based (owner decisions, 21 Dec 2026) | AC1 the override applies only to crypto, stocks and indices (not FX or commodities) whose ml_filter verdict is `blocking_winners` with ≥10 distinct days, ≥100 setups, mean R > 0, lower bound > break-even, and a snapshot < 6 h old. AC2 otherwise the ML veto stands. AC3 the refusal is still logged as `ml_filter`. AC4 the score floor, Ultra and quality gates are unchanged. AC5 the signal is paper-only | `engine/ml_evidence_override.py`, `engine/core.py` |
| FR-SE-07 | P1 | Signal scoring and confluence are stored on the signal | AC score, confluence, ML probability (raw and calibrated) and gate mode are persisted | `db/repository.py` |
| FR-SE-08 | P0 | Kill switch stops new signals globally or per scope | AC after `/kill_switch` or `POST /operator/kill-switch`, no new signal is delivered until it is cleared | `web/platform_api.py`, owner commands |

### 3.3 Machine learning (FR-ML)

| ID | Pri | Requirement | Acceptance criteria | Modules |
|---|---|---|---|---|
| FR-ML-01 | P0 | Training uses point-in-time data with embargoed fit, calibration and validation windows | AC no validation row precedes a fit row plus the embargo; a leakage audit is recorded | `ml/train_model.py` |
| FR-ML-02 | P0 | Promotion needs: the quality gate, overfit gap ≤ `ML_MAX_OVERFIT_GAP`, valid calibration (Brier ≤ 0.25, ECE ≤ 0.10, ≥100 validation rows), champion comparison, forward proof, and the owner's `/ml_candidate_promote CONFIRM` | AC a candidate that fails any of these is saved but not served | `ml/train_model.py`, `ml/candidate_forward.py`, `ml/model_registry.py` |
| FR-ML-03 | P1 | Daily retrain; a stale champion (> 14 days) is reported | AC readyz `ml_lifecycle.stale` and `why_not_replaced` are set | `runtime/analytics.py`, `ml/lifecycle_status.py` |
| FR-ML-04 | P1 | Asset-class and per-asset specialists, each with the same gate | AC the status names the failing reason, and for calibration the limit missed (`calibration_failed_on`) | `ml/specialists.py` |
| FR-ML-05 | P1 | Challenger is scored in shadow beside the champion | AC `ml_challenger` metadata on every scored candidate; never served without promotion | `engine/ml*` |

### 3.4 Outcome tracking and learning (FR-OT)

| ID | Pri | Requirement | Acceptance criteria | Modules |
|---|---|---|---|---|
| FR-OT-01 | P0 | Every delivered signal is tracked to tp1/tp2/tp3/sl/expired/missed_entry/time_stop from real prices | AC1 the outcome is persisted once. AC2 MFE/MAE are recorded. AC3 the performance ledger is updated | `engine/realtime_outcome_tracker.py` |
| FR-OT-02 | P1 | Refused candidates are labelled in shadow from candles after creation | AC labels tp1/tp2/tp3/sl/ambiguous/unverifiable; layers ml, expectancy, news, beyond_limit | `engine/shadow_outcome_worker.py` |
| FR-OT-03 | P1 | Signals past their time limit keep being tracked | AC expired, missed-entry and time-stop endings create a `beyond_limit_*` row that is labelled later | `engine/beyond_limit.py` |
| FR-OT-04 | P1 | Shadow rows without candles on their timeframe use the next coarser series | AC an unverifiable 5m row is labelled from 1h | `engine/shadow_outcome_worker.py` |
| FR-OT-05 | P1 | The funnel reports refused-setup outcomes per class and gate, de-duplicated by setup, with days and 99% bounds | AC1 each setup counts once. AC2 no verdict under 10 days. AC3 non-crypto rows are read back ~30 days | `observability/signal_funnel.py` |
| FR-OT-06 | P1 | Strategy discovery: walk-forward search with multiple-testing control; specs stay in shadow until forward-approved (z ≥ 3.09) | AC approval or retirement comes only from forward outcomes | `ml/strategy_discovery.py`, `strategies/discovered.py` |

### 3.5 Delivery (FR-DL)

| ID | Pri | Requirement | Acceptance criteria | Modules |
|---|---|---|---|---|
| FR-DL-01 | P0 | Tier entitlements are enforced at delivery: daily limit, delay, minimum score, TP levels, asset classes, profiles | AC1 a FREE user never gets TP2/TP3, a 4th signal in a day, or stocks. AC2 FREE delivery is ≥10 min late | `core/tier_policy.py`, `signalrank_telegram/tier_delivery.py` |
| FR-DL-02 | P0 | 4-hour same-user, same-asset lock | AC a second signal on the same asset to the same user within 4 h is suppressed (SRA-DEDUP-001) | delivery dedup |
| FR-DL-03 | P0 | Delivery truth is proof-backed | AC "delivered" is recorded only on a Telegram/email success receipt; failures go to the dead-letter queue and can be replayed | `delivery/`, SRA-DEL-001 |
| FR-DL-04 | P0 | Freshness check before send | AC a signal whose price moved past entry, or that is older than its budget, is not sent | `engine/delivery_freshness.py` |
| FR-DL-05 | P0 | Paper-only signals are labelled and never executable | AC1 signals in ML recovery, advisory, evidence-override or score-floor-advisory mode show "PAPER ONLY". AC2 the execution service refuses them | formatters, `execution/service.py` |
| FR-DL-06 | P1 | Signal cards give levels first, a risk line, and small-account sizing | AC1 MT5 symbols show 0.01-lot risk and the balance needed for 2%. AC2 crypto and stocks show a $10/2% size with leverage or minimum-order warnings | `signalrank_telegram/tier_signal_formatter.py` |
| FR-DL-07 | P1 | User preferences filter delivery: asset classes, profiles, timezone, quiet/travel mode, language | AC a muted class or quiet hours suppress delivery | settings and preferences |

### 3.6 Telegram bot (FR-TG)

| ID | Pri | Requirement | Acceptance criteria | Modules |
|---|---|---|---|---|
| FR-TG-01 | P0 | 208 commands are registered; each enforces its minimum tier and role | AC a lower tier gets an upgrade or deny message, never the data | `signalrank_telegram/bot.py`, registry |
| FR-TG-02 | P1 | Every callback button has a handler; unknown callbacks answer gracefully | AC callback registry has no orphans (SRA-TG-001/002) | `requirements/callback_registry.yaml` |
| FR-TG-03 | P1 | Account link between Telegram and web (link code, `/login_code`, mini-app auth) | AC one account per Telegram ID; merges go through an operator | web auth, `/link` |
| FR-TG-04 | P1 | Paper trading commands (`/paper_*`) mirror the web paper desk | AC positions, balance and history agree with `GET /paper` | paper services |
| FR-TG-05 | P1 | Owner and admin diagnostics (`/why_no_signals`, `/funnel`, `/ml_status`, `/queue_status`, …) | AC owner-only commands refuse ADMIN and below | bot |

### 3.7 Web platform: authentication and account (FR-AU)

| ID | Pri | Requirement | Acceptance criteria | Modules |
|---|---|---|---|---|
| FR-AU-01 | P0 | Register with email and password (10–256 characters), verify email | AC1 duplicate email is refused. AC2 password is stored hashed. AC3 verification email is sent through the outbox, at most once per 10 min | `web/platform_api.py`, email outbox |
| FR-AU-02 | P0 | Login with access and refresh tokens; refresh rotation; logout, logout-all, token revoke | AC1 a revoked or rotated refresh token cannot be reused. AC2 logout-all ends every session | auth routes |
| FR-AU-03 | P0 | Magic link, password reset, Telegram login, mini-app login | AC tokens are single-use and expire; no account enumeration in responses | auth routes |
| FR-AU-04 | P0 | MFA (TOTP) setup, enable, disable, complete | AC with MFA on, login needs the second factor | `/security/mfa*` |
| FR-AU-05 | P0 | Brute-force and abuse protection | AC repeated failed logins or resets are rate-limited | auth throttles |
| FR-AU-06 | P1 | Profile, trading profile, devices, export, deletion request | AC1 export returns only the caller's data. AC2 deletion is recorded and confirmed | `/profile`, `/account/*`, `/devices` |
| FR-AU-07 | P0 | Authorisation on every user route | AC user A cannot read or modify user B's signals, journal, watchlists, alerts, tickets, API keys or broker connections (IDOR) | all routes |

### 3.8 Web platform: product features (FR-WB)

| ID | Pri | Requirement | Acceptance criteria | Modules |
|---|---|---|---|---|
| FR-WB-01 | P1 | Signals list and detail with candles, review and feedback, tier-limited history | AC history beyond the tier's days is not returned | `/signals*` |
| FR-WB-02 | P1 | Watchlists, alerts, journal, trade ideas, notifications (read state, preferences), push devices | AC CRUD works for the owner of each item only | routes, components |
| FR-WB-03 | P1 | Paper desk: positions, equity, settings, reset, close-all, retry | AC paper balance never goes negative from rounding; reset restores the starting balance | `/paper*`, `PaperDesk.tsx` |
| FR-WB-04 | P1 | Performance, quality, portfolio, recap, strategy leaderboard, shadow report | AC figures come from the performance ledger, not from delivery counts | routes |
| FR-WB-05 | P1 | Support tickets with messages | AC a user sees only their own tickets | `/support/*` |
| FR-WB-06 | P1 | Referrals and leaderboard | AC a referral credit is granted once per referred paid user | `/referrals*` |
| FR-WB-07 | P1 | Public pages: home, track record, daily top, legal (terms, privacy, cookies, risk disclosure, billing policy, accessibility) | AC available without login; the track record shows real outcomes, including losses | public routes, `frontend/` |
| FR-WB-08 | P2 | API keys, webhooks and execution webhook for entitled tiers | AC key secrets shown once; webhooks signed | `/api-keys`, `/webhooks` |
| FR-WB-09 | P1 | Front end (Next.js): login, magic login, recovery, app workspace, track record; responsive and accessible | AC1 builds without type or lint errors. AC2 every page works at 360 px. AC3 keyboard navigation works | `frontend/src` |

### 3.9 Billing and payments (FR-PY)

| ID | Pri | Requirement | Acceptance criteria | Modules |
|---|---|---|---|---|
| FR-PY-01 | P0 | Paystack checkout for PREMIUM and VIP (weekly to yearly) in NGN | AC the amount comes from server-side prices, never from the client | `payments/paystack.py`, `/billing/checkout` |
| FR-PY-02 | P0 | Webhook verified by HMAC-SHA512 and idempotent | AC1 a bad signature gets 401 and changes nothing. AC2 a replayed event grants once | `payments/paystack_policy.py`, `/paystack/webhook` |
| FR-PY-03 | P0 | Subscription grant, expiry, cancel auto-renew, refund request | AC the tier drops back to FREE at expiry; a refund request is recorded for the operator | billing services |
| FR-PY-04 | P0 | Payouts stay disabled unless the owner activates them | AC payout routes refuse when financial activation is off | `/payout/*`, readyz `financial_activation` |
| FR-PY-05 | P1 | Receipts and invoices | AC `/receipts` lists only the caller's paid transactions | payments |

### 3.10 Broker and execution (FR-EX), disabled by policy

| ID | Pri | Requirement | Acceptance criteria | Modules |
|---|---|---|---|---|
| FR-EX-01 | P0 | Broker credentials encrypted at rest; never returned in responses or logs | AC GET responses mask secrets | `/broker/*` |
| FR-EX-02 | P0 | Live execution refused unless every gate passes: kill switch off, reconciliation ready, tier entitled, not paper-only, calibrated ML, broker-native stop | AC each missing condition yields a named refusal reason | `execution/service.py`, `core/live_execution_integrity.py` |
| FR-EX-03 | P0 | Real-money execution stays off by policy | AC with the default environment, no order reaches a live broker | policy |

### 3.11 Notifications and email (FR-NT)

| ID | Pri | Requirement | Acceptance criteria | Modules |
|---|---|---|---|---|
| FR-NT-01 | P1 | Transactional email through a durable outbox with lease and retry | AC1 each email is sent once. AC2 a stuck "sending" lease is reclaimed | email outbox |
| FR-NT-02 | P1 | Emails use the branded template; marketing respects the opt-out | AC every outgoing email has an unsubscribe or preferences link | email templates |

### 3.12 Operator and observability (FR-OP)

| ID | Pri | Requirement | Acceptance criteria | Modules |
|---|---|---|---|---|
| FR-OP-01 | P0 | `/health`, `/healthz`, `/ready`, `/readyz`, `/version` | AC1 readyz never blocks on heavy queries (cached snapshots). AC2 version reports the deployed git SHA | `web/app.py` |
| FR-OP-02 | P0 | Operator endpoints require operator auth | AC anonymous or user tokens get 401/403 on `/operator/*`, `/metrics` (if protected) and `/admin/*` | routes |
| FR-OP-03 | P1 | Signal funnel per class: candidates, issued, top rejections, refused-setup outcomes | AC readyz `checks.signal_funnel` populated | `observability/signal_funnel.py` |
| FR-OP-04 | P1 | Owner alerts and daily pulse | AC a drought, provider failure or stale model raises an owner alert | `observability/owner_alerts.py` |

### 3.13 Security (FR-SC)

| ID | Pri | Requirement | Acceptance criteria |
|---|---|---|---|
| FR-SC-01 | P0 | No secrets in the repository, logs or responses | AC secret scan clean; env examples have placeholders only |
| FR-SC-02 | P0 | Dependencies without known high or critical vulnerabilities | AC pip-audit clean; production `npm audit` clean |
| FR-SC-03 | P0 | Static analysis: no high-severity bandit findings in service code | AC bandit -lll clean |
| FR-SC-04 | P0 | HTTP security headers, CORS restricted to configured origins, secure cookies | AC response headers present on public pages |
| FR-SC-05 | P0 | Input validation on every body (pydantic limits); SQL only parameterised | AC no string-formatted SQL with user input |
| FR-SC-06 | P0 | Third-party content (Telegram chats, web pages, uploads) is data, never instructions | AC AI prompts quote external text as data |

### 3.14 Data and deployment (FR-DB)

| ID | Pri | Requirement | Acceptance criteria |
|---|---|---|---|
| FR-DB-01 | P0 | One linear Alembic migration graph; upgrade from legacy is proven | AC single head (`0064_economic_event_history`); upgrade on an empty database succeeds |
| FR-DB-02 | P0 | PgBouncer-safe sessions, each labelled | AC no prepared-statement reuse; SRA-DB-001/002 tests |
| FR-DB-03 | P0 | Deploys fast-forward only; the image gate passes | AC `run_release_manifest --group image` PASS |

---

## 4. Non-functional requirements

| ID | Requirement |
|---|---|
| NFR-01 | Readiness and health endpoints answer in < 1 s; heavy diagnostics are cached |
| NFR-02 | Each engine cycle is bounded; one slow provider cannot stall the cycle |
| NFR-03 | Statistical claims carry sample size, distinct days and confidence bounds; no gate is lowered without evidence and owner approval |
| NFR-04 | Accessibility: keyboard focus, labelled controls, contrast (see `docs/ACCESSIBILITY_SPEC.md`) |
| NFR-05 | Every behaviour change ships with a test; the full suite passes before deploy |

## 5. Owner constraints that are requirements

1. No real-money trading, payouts or broker calls without an explicit owner activation.
2. No migrations, test suites, restore drills or destructive operations against production.
3. Risk and ML gates are never loosened to restore volume; changes need evidence and owner approval.
4. Telegram data is read-only and only from trading chats; nothing is sent.
