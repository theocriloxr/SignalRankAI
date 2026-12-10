"""Chronological replay of a recorded dataset through the committee and the paper ledger.

Rules that keep the replay honest:

* rows are processed in decision-time order and the file must already be in that order (an
  out-of-order row is an error, not silently sorted: it usually means a lookahead join);
* a row is point-in-time: its price, second source and posts must not be dated after its decision
  time, and only price bars after the decision can fill;
* the dataset should contain failed tokens as well as survivors; the report counts both and warns
  when no failures are present (survivorship bias);
* thresholds are frozen (hash) before the untouched test period; replaying the test period with
  different thresholds raises;
* the same rows are replayed through two baselines (take every candidate; risk gate only) so the
  committee's effect is measured, not assumed;
* results are simulated. When rows are synthetic or cost data is missing the report says so and
  makes no performance claim.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

from committee.aggregate import evaluate
from committee.config import CommitteeConfig, DEFAULT, check_frozen
from committee.ledger import PaperLedger
from committee.models import Candidate, SocialPost, Vote, utc

_CANDIDATE_FIELDS = set(Candidate.__dataclass_fields__)


class ChronologyError(ValueError):
    pass


def candidate_from_row(row: dict[str, Any]) -> Candidate:
    data = {k: v for k, v in row.items() if k in _CANDIDATE_FIELDS}
    for key in ("decision_time", "price_time", "second_source_time", "pool_created_at"):
        data[key] = utc(data.get(key))
    if data.get("decision_time") is None:
        raise ChronologyError(f"row {row.get('identifier')!r}: decision_time missing or malformed")
    data["social_posts"] = [SocialPost(str(p.get("source", ""))[:80], str(p.get("text", ""))[:2000],
                                       utc(p.get("timestamp")) or datetime.min.replace(tzinfo=data["decision_time"].tzinfo),
                                       str(p.get("url", ""))[:300])
                            for p in (row.get("social_posts") or []) if isinstance(p, dict)]
    return Candidate(**data)


def load_rows(path: str | Path) -> list[dict[str, Any]]:
    rows = []
    for n, line in enumerate(Path(path).read_text().splitlines(), start=1):
        if line.strip():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise ChronologyError(f"line {n}: not valid JSON ({exc.msg})") from exc
    return rows


def validate_chronology(rows: list[dict[str, Any]]) -> list[str]:
    """Problems that make a replay invalid. Empty list = point-in-time and ordered."""
    problems, last = [], None
    for row in rows:
        ident = str(row.get("identifier"))[:64]
        decided = utc(row.get("decision_time"))
        if decided is None:
            problems.append(f"{ident}: decision_time missing")
            continue
        if last is not None and decided < last:
            problems.append(f"{ident}: decision {decided.isoformat()} before previous row {last.isoformat()} (out of order)")
        last = decided if last is None else max(last, decided)
        for key in ("price_time", "second_source_time"):
            t = utc(row.get(key))
            if t is not None and t > decided:
                problems.append(f"{ident}: {key} {t.isoformat()} after decision (lookahead)")
        path = (row.get("outcome") or {}).get("path") or []
        first = utc(path[0].get("t")) if path and isinstance(path[0], dict) else None
        if first is not None and first <= decided:
            problems.append(f"{ident}: outcome path starts at/before the decision (lookahead)")
    return problems


@dataclass
class StrategyResult:
    name: str
    candidates: int
    approved: int
    trades: int
    wins: int
    false_positives: int
    failed_exits: int
    failed_txs: int
    net_pnl: float
    net_return_pct: float
    max_drawdown_pct: float
    final_balance: float

    def to_json(self) -> dict[str, Any]:
        out = dict(self.__dict__)
        out["approval_rate"] = round(self.approved / self.candidates, 4) if self.candidates else None
        return out


def _run(name: str, rows: list[dict[str, Any]], decide, capital: float, config: CommitteeConfig) -> tuple[StrategyResult, list[dict]]:
    ledger = PaperLedger(capital, config)
    log, approved = [], 0
    for row in rows:
        cand = candidate_from_row(row)
        decision = decide(cand, ledger)
        trade = None
        if decision.approved:
            approved += 1
            trade = ledger.simulate(cand, (row.get("outcome") or {}).get("path") or [])
        log.append({"decision": decision.to_json(), "trade": trade.to_json() if trade else None,
                    "balance_after": round(ledger.balance, 2), "synthetic": cand.synthetic,
                    "token_failed": bool((row.get("outcome") or {}).get("token_failed"))})
    trades = ledger.trades
    result = StrategyResult(
        name=name, candidates=len(rows), approved=approved, trades=len(trades),
        wins=sum(1 for t in trades if t.net_pnl > 0),
        false_positives=sum(1 for t in trades if t.net_pnl <= 0),
        failed_exits=sum(1 for t in trades if t.failed_exit),
        failed_txs=sum(1 for t in trades if t.failed_tx),
        net_pnl=round(ledger.balance - capital, 2),
        net_return_pct=round((ledger.balance - capital) / capital * 100.0, 2),
        max_drawdown_pct=round(ledger.max_drawdown_pct(), 2), final_balance=round(ledger.balance, 2),
    )
    return result, log


def replay(rows: Iterable[dict[str, Any]], *, config: CommitteeConfig = DEFAULT, capital: float = 10_000.0,
           test_period_start: str | None = None, freeze_file: str | Path | None = None,
           strict: bool = True) -> dict[str, Any]:
    rows = list(rows)
    problems = validate_chronology(rows)
    if problems and strict:
        raise ChronologyError("; ".join(problems[:10]))
    split = utc(test_period_start) if test_period_start else None
    if split is not None and freeze_file is not None:
        check_frozen(config, freeze_file)

    def committee(c: Candidate, ledger: PaperLedger):
        return evaluate(c, config=config, capital_usd=ledger.balance)

    def take_all(c: Candidate, ledger: PaperLedger):
        d = evaluate(c, config=config, capital_usd=ledger.balance,
                     forced_votes={i: Vote.APPROVE for i in range(1, 13)})
        return d

    def risk_gate_only(c: Candidate, ledger: PaperLedger):
        return evaluate(c, config=config, capital_usd=ledger.balance,
                        forced_votes={i: Vote.APPROVE for i in range(1, 12)})

    periods = {"all": rows}
    if split is not None:
        periods = {"calibration": [r for r in rows if utc(r.get("decision_time")) < split],
                   "test_untouched": [r for r in rows if utc(r.get("decision_time")) >= split]}
    synthetic = sum(1 for r in rows if r.get("synthetic"))
    failed_tokens = sum(1 for r in rows if (r.get("outcome") or {}).get("token_failed"))
    missing_costs = sum(1 for r in rows if r.get("asset_class") == "memecoin"
                        and (r.get("liquidity_usd") is None or not (r.get("outcome") or {}).get("path")))
    report: dict[str, Any] = {
        "config_hash": config.hash(), "capital": capital, "rows": len(rows),
        "synthetic_rows": synthetic, "failed_tokens": failed_tokens, "chronology_problems": problems,
        "disclosures": [], "periods": {},
    }
    if synthetic:
        report["disclosures"].append(f"{synthetic}/{len(rows)} rows are SYNTHETIC fixtures: results test the "
                                     "mechanics only and are not evidence of performance.")
    if failed_tokens == 0:
        report["disclosures"].append("No failed tokens in the dataset: results suffer from survivorship bias.")
    if missing_costs:
        report["disclosures"].append(f"{missing_costs} rows lack liquidity or price paths: costs are incomplete; "
                                     "no performance claim is made for them.")
    report["disclosures"].append("All results are simulated paper results, not actual earnings.")
    for period, subset in periods.items():
        entry: dict[str, Any] = {}
        for name, fn in (("committee_10_of_12", committee), ("baseline_take_all", take_all),
                         ("baseline_risk_gate_only", risk_gate_only)):
            result, log = _run(name, subset, fn, capital, config)
            entry[name] = result.to_json()
            if name == "committee_10_of_12":
                entry["decisions"] = log
        report["periods"][period] = entry
    return report
