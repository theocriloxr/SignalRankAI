"""Static, self-contained HTML dashboard for a replay report. Every value is HTML-escaped, so token
names, evidence and posts (untrusted) cannot inject markup or script."""
from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

LIMITS = ("Memecoins can lose all value and a token may be impossible to sell. A 10-of-12 vote does not "
          "guarantee independent analysis or prevent fraud or rug pulls. These are simulated paper results, "
          "not actual earnings, and not financial advice.")


def _e(value: Any) -> str:
    return html.escape(str(value if value is not None else "—"), quote=True)


def render(report: dict[str, Any]) -> str:
    synthetic = report.get("synthetic_rows", 0)
    parts = [
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>",
        "<meta name='viewport' content='width=device-width, initial-scale=1'><title>VOTE committee replay</title>",
        "<style>body{font:14px/1.45 system-ui,sans-serif;margin:16px;max-width:1200px}"
        "table{border-collapse:collapse;width:100%;margin:8px 0}td,th{border:1px solid #ccc;padding:4px 6px;"
        "text-align:left;vertical-align:top}.APPROVE{color:#05631f}.REJECT{color:#a40000}.ABSTAIN{color:#666}"
        ".banner{padding:8px;border:2px solid #a40000;background:#fff3f3;margin:8px 0;font-weight:600}"
        "details{margin:6px 0;border:1px solid #ddd;padding:4px 8px}</style></head><body>",
        "<h1>VOTE — 12-role research committee (simulation)</h1>",
        f"<div class='banner'>SIMULATED PAPER RESULTS — NOT ACTUAL EARNINGS."
        f"{' ' + _e(synthetic) + ' of ' + _e(report.get('rows')) + ' rows are SYNTHETIC test fixtures.' if synthetic else ''}</div>",
        f"<p>{_e(LIMITS)}</p>",
        f"<p>Thresholds hash <code>{_e(report.get('config_hash'))}</code> · virtual capital "
        f"{_e(report.get('capital'))} · failed tokens in data: {_e(report.get('failed_tokens'))}</p>",
        "<h2>Disclosures</h2><ul>" + "".join(f"<li>{_e(d)}</li>" for d in report.get("disclosures", [])) + "</ul>",
    ]
    for period, entry in (report.get("periods") or {}).items():
        parts.append(f"<h2>Period: {_e(period)}</h2><table><tr><th>Strategy</th><th>Candidates</th><th>Approval rate</th>"
                     "<th>Trades</th><th>False positives</th><th>Failed exits</th><th>Failed tx</th>"
                     "<th>Net simulated P&amp;L after costs</th><th>Net %</th><th>Max drawdown %</th></tr>")
        for name in ("committee_10_of_12", "baseline_risk_gate_only", "baseline_take_all"):
            r = entry.get(name) or {}
            parts.append("<tr>" + "".join(f"<td>{_e(x)}</td>" for x in (
                name, r.get("candidates"), r.get("approval_rate"), r.get("trades"), r.get("false_positives"),
                r.get("failed_exits"), r.get("failed_txs"), r.get("net_pnl"), r.get("net_return_pct"),
                r.get("max_drawdown_pct"))) + "</tr>")
        parts.append("</table><h3>Every candidate (approved and rejected)</h3>")
        for item in entry.get("decisions", []):
            d, t = item["decision"], item.get("trade")
            status = "APPROVED" if d["approved"] else "REJECTED"
            label = " [SYNTHETIC]" if item.get("synthetic") else ""
            parts.append(f"<details><summary>{_e(d['identifier'])}{_e(label)} · {_e(d['decision_time'])} · "
                         f"<b>{status}</b> · {d['approvals']}/12 approve · veto: {_e(d.get('veto_reason') or 'none')} · "
                         f"simulated balance {_e(item.get('balance_after'))}</summary>")
            parts.append("<table><tr><th>#</th><th>Role</th><th>Vote</th><th>Reason</th><th>Evidence</th><th>Data time</th></tr>")
            for v in d["votes"]:
                parts.append(f"<tr><td>{v['role_id']}</td><td>{_e(v['role'])}</td><td class='{_e(v['vote'])}'>{_e(v['vote'])}</td>"
                             f"<td>{_e(v['reason'])}</td><td>{'<br>'.join(_e(x) for x in v['evidence'])}</td>"
                             f"<td>{_e(v['data_timestamp'])}</td></tr>")
            parts.append("</table>")
            if d.get("reasons"):
                parts.append("<p>Rejection reasons: " + "; ".join(_e(r) for r in d["reasons"]) + "</p>")
            if t:
                parts.append(f"<p>Hypothetical trade: {_e(t['side'])} notional {_e(round(t['notional'], 2))}, "
                             f"entry fill {_e(t['entry_fill'])}, exit {_e(t['exit_reason'])} at {_e(t['exit_fill'])}, "
                             f"costs {_e(round(t['costs'], 2))}, net simulated P&amp;L {_e(round(t['net_pnl'], 2))}</p>")
            parts.append("</details>")
    parts.append("</body></html>")
    return "".join(parts)


def write(report: dict[str, Any], out_dir: str | Path) -> tuple[Path, Path]:
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.json").write_text(json.dumps(report, indent=2, default=str))
    (out / "dashboard.html").write_text(render(report))
    return out / "report.json", out / "dashboard.html"
