"use client";

import Link from "next/link";
import { useState, type FormEvent } from "react";
import client from "../lib/client";
import { display, finite, numberLabel, record, rows, timeLabel, type Row } from "../lib/presentation";

/** Check a trade you plan to take (10 Nov 2026), the same analysis as /check_trade in Telegram.
 *  Every check is saved and tracked; you're told how it ended, and resolved ideas feed the learning. */

const verdicts: Record<string, { label: string; tone: string }> = {
  favourable: { label: "Favourable", tone: "positive" },
  marginal: { label: "Marginal", tone: "warning" },
  unfavourable: { label: "Unfavourable", tone: "negative" },
  unrated: { label: "Not enough history", tone: "info" },
};
const outcomeLabels: Record<string, string> = {
  tp1: "Reached TP1", tp2: "Reached TP2", tp3: "Final target", sl: "Stopped out",
  missed_entry: "Entry never reached", expired: "No result in time", ambiguous: "Same-bar touch (no result)",
};

function pct(value: unknown, digits = 0): string {
  const n = finite(value);
  return n === null ? "—" : `${(n * 100).toFixed(digits)}%`;
}

type Levels = { entry: number; stop_loss: number; take_profit: number[]; direction?: string };

/** Advice that changes the trade (11 Nov 2026): better stop/target levels from recent history. */
function Suggestion({ data, onUse }: { data: Row; onUse?: (levels: Levels) => void }) {
  const s = record(data.suggestion);
  const advice = Array.isArray(s.advice) ? (s.advice as unknown[]).map(String) : [];
  const lockedAdvice = display(s.locked_advice, "") === "premium";
  const lockedLevels = display(s.locked_levels, "") === "vip";
  if (!advice.length && !lockedAdvice && !lockedLevels) return null;
  const tps = Array.isArray(s.take_profit) ? (s.take_profit as unknown[]).map(finite).filter((v): v is number => v !== null) : [];
  const entry = finite(s.entry), stop = finite(s.stop_loss);
  return <div className="ui-card tc-suggestion" aria-label="How to improve this trade">
    <h3>How to improve this trade</h3>
    {advice.length > 0 && <ul>{advice.map((a, i) => <li key={i}>{a}</li>)}</ul>}
    {lockedAdvice && <p className="ws-aside">A better stop and target were found for this trade. The advice is on Premium: see the <Link className="ui-link" href="/pricing">plans</Link>.</p>}
    {lockedLevels && <p className="ws-aside">The exact suggested stop and targets are on VIP: see the <Link className="ui-link" href="/pricing">plans</Link>.</p>}
    {s.changed === true && entry !== null && stop !== null && tps.length > 0 && <>
      <dl className="ui-kv">
        {display(s.direction, "") && <div className="ui-kv-row"><dt>Suggested side</dt><dd>{display(s.direction) === "long" ? "Buy" : "Sell"}</dd></div>}
        <div className="ui-kv-row"><dt>Suggested stop</dt><dd>{numberLabel(stop, 5)}</dd></div>
        <div className="ui-kv-row"><dt>Suggested targets</dt><dd>{tps.map(t => numberLabel(t, 5)).join(" / ")}</dd></div>
        <div className="ui-kv-row"><dt>Expected per trade (cautious)</dt><dd>{numberLabel(finite(s.expected_r_suggested), 2)}R vs {numberLabel(finite(s.expected_r_now), 2)}R now</dd></div>
      </dl>
      {onUse && <button type="button" className="ui-btn ui-btn--secondary" onClick={() => onUse({ entry, stop_loss: stop, take_profit: tps, direction: display(s.direction, "") || undefined })}>Check these levels</button>}
    </>}
  </div>;
}

/** Seeded replays of the plan from the market's own past bars (25 Dec 2026). Advisory only. */
function Replay({ data }: { data: Row }) {
  const r = record(data.replay);
  if (r.available !== true) return null;
  const odds = record(r.odds);
  const end = record(r.end_price);
  const hist = record(r.history);
  const verdict = Array.isArray(r.verdict) ? (r.verdict as unknown[]).map(String) : [];
  return <div className="ui-card tc-replay" aria-label="Replays of this trade">
    <h3>{numberLabel(finite(r.replays))} replays of the next {display(r.horizon_bars)} bars</h3>
    <dl className="ui-kv">
      <div className="ui-kv-row"><dt>TP1 first</dt><dd>{pct(odds.target_first, 1)}</dd></div>
      <div className="ui-kv-row"><dt>Stop first</dt><dd>{pct(odds.stop_first, 1)}</dd></div>
      <div className="ui-kv-row"><dt>Neither by the end</dt><dd>{pct(odds.neither, 1)}</dd></div>
      <div className="ui-kv-row"><dt>Price at the end (5–95%)</dt><dd>{numberLabel(finite(end.p05), 5)} – {numberLabel(finite(end.p95), 5)} (median {numberLabel(finite(end.median), 5)})</dd></div>
      <div className="ui-kv-row"><dt>Average result</dt><dd>{numberLabel(finite(r.average_r), 2)}R</dd></div>
      {(finite(hist.trials) ?? 0) > 0 && <div className="ui-kv-row"><dt>Same distances, every past bar at this time</dt>
        <dd>{display(hist.trials)} cases: {display(hist.target)} target, {display(hist.stop)} stop, {display(hist.neither)} neither ({numberLabel(finite(hist.average_r), 2)}R average)</dd></div>}
    </dl>
    {verdict.map((line, i) => <p key={i} className={i === 0 ? "tc-replay-verdict" : "ws-aside"}>{line}</p>)}
    <p className="ws-aside">Built from this market&rsquo;s own recent bars at the same time of day (seed {display(r.seed)}, so it can be repeated). A simulation, not a prediction.</p>
  </div>;
}

/** Risk-based position size (25 Dec 2026): arithmetic only, nothing is ordered. */
export function PositionSize({ entry, stop }: { entry?: string; stop?: string }) {
  const [form, setForm] = useState({ account: "", risk: "1", entry: "", stop: "", pv: "1", fractional: false });
  const [out, setOut] = useState<Row | null>(null);
  const [error, setError] = useState("");
  const set = (key: "account" | "risk" | "entry" | "stop" | "pv") => (e: { target: { value: string } }) => setForm({ ...form, [key]: e.target.value });
  async function size(e: FormEvent) {
    e.preventDefault(); setError(""); setOut(null);
    try {
      const r = await client.POST("/api/v1/platform/tools/position-size", { body: {
        account_size: Number(form.account), risk_pct: Number(form.risk), entry: Number(form.entry), stop: Number(form.stop),
        value_per_point: Number(form.pv) || 1, fractional: form.fractional, precision: form.fractional ? 2 : 0,
      } });
      if (r.response.ok && r.data) setOut(record(r.data));
      else setError(display(record(r.error).detail, "Check the numbers and try again."));
    } catch { setError("Sizing is unavailable right now. Try again shortly."); }
  }
  const warnings = out && Array.isArray(out.warnings) ? (out.warnings as unknown[]).map(String) : [];
  return <form method="post" className="ui-card ui-form" onSubmit={size} aria-label="Position size">
    <h3>Position size</h3>
    <div className="ui-form-grid">
      <label className="ui-field">Account balance<input className="ui-input" type="number" step="any" min="0" inputMode="decimal" required value={form.account} onChange={set("account")}/></label>
      <label className="ui-field">Risk per trade (%)<input className="ui-input" type="number" step="any" min="0.01" max="5" inputMode="decimal" required value={form.risk} onChange={set("risk")}/></label>
      <label className="ui-field">Entry<input className="ui-input" type="number" step="any" min="0" inputMode="decimal" required value={form.entry} onChange={set("entry")}/></label>
      <label className="ui-field">Stop loss<input className="ui-input" type="number" step="any" min="0" inputMode="decimal" required value={form.stop} onChange={set("stop")}/></label>
      <label className="ui-field">Value per 1.0 move per unit<input className="ui-input" type="number" step="any" min="0" inputMode="decimal" value={form.pv} onChange={set("pv")}/></label>
      <label className="ui-field ui-check"><input type="checkbox" checked={form.fractional} onChange={e => setForm({ ...form, fractional: e.target.checked })}/> Fractional units (2 decimals)</label>
    </div>
    <div className="ui-actions"><button className="ui-btn ui-btn--secondary" type="submit">Size it</button>
      {entry && stop ? <button type="button" className="ui-btn ui-btn--ghost" onClick={() => setForm({ ...form, entry, stop })}>Use the trade above</button> : null}</div>
    {error && <p role="alert" className="ui-feedback ui-feedback--error">{error}</p>}
    {out && <dl className="ui-kv" aria-live="polite">
      <div className="ui-kv-row"><dt>Units</dt><dd>{numberLabel(finite(out.units), 4)}</dd></div>
      <div className="ui-kv-row"><dt>Position value</dt><dd>{numberLabel(finite(out.position_value), 2)}</dd></div>
      <div className="ui-kv-row"><dt>Loss if the stop is hit</dt><dd>{numberLabel(finite(out.final_risk), 2)} ({numberLabel(finite(out.final_risk_pct), 2)}%)</dd></div>
    </dl>}
    {warnings.length > 0 && <ul className="tc-warnings">{warnings.map((w, i) => <li key={i}>{w}</li>)}</ul>}
    <p className="ws-aside">Always rounded down. For FX lots or contracts, set the value of a 1.0 price move for one unit (e.g. 100000 for a standard EURUSD lot). Spreads, fees and slippage can make a real loss bigger.</p>
  </form>;
}

const claudeVerdicts: Record<string, { label: string; tone: string }> = {
  take: { label: "Take", tone: "positive" }, wait: { label: "Wait", tone: "warning" }, avoid: { label: "Avoid", tone: "negative" },
};

/** Claude's plain-language read of the check (28 Dec 2026, paid plans). The numbers above stay authoritative. */
function ClaudeRead({ data }: { data: Row }) {
  const c = record(data.claude);
  if (!c.summary) return null;
  const v = claudeVerdicts[display(c.verdict, "")];
  const list = (key: string) => (Array.isArray(c[key]) ? (c[key] as unknown[]).map(String) : []);
  return <section className="tc-claude" aria-label="Claude's read">
    <h3>Claude&rsquo;s read {v && <span className={`ui-badge ui-badge--${v.tone}`}>{v.label}</span>}</h3>
    <p>{display(c.summary)}</p>
    {list("reasons_for").length > 0 && <p><strong>For:</strong> {list("reasons_for").join(" · ")}</p>}
    {list("reasons_against").length > 0 && <p><strong>Against:</strong> {list("reasons_against").join(" · ")}</p>}
    {display(c.invalidation, "") && <p><strong>Invalid if:</strong> {display(c.invalidation)}</p>}
    {display(c.verdict, "") === "wait" && display(c.wait_for, "") && <p><strong>Wait for:</strong> {display(c.wait_for)}</p>}
  </section>;
}

function Result({ data, onUse }: { data: Row; onUse?: (levels: Levels) => void }) {
  const verdict = verdicts[display(data.verdict, "unrated")] ?? verdicts.unrated;
  const hist = rows(data.historical);
  const rr = Array.isArray(data.risk_reward) ? (data.risk_reward as unknown[]).map(finite) : [];
  const ev = record(data.evidence);
  const plan = record(data.order_plan);
  const order = record(plan.order);
  return <article className="ui-card tc-result" aria-live="polite">
    <div className="ui-card-head"><div>
      <p className="ui-eyebrow">{display(data.asset)} {display(data.direction) === "long" ? "BUY" : "SELL"} · {display(data.timeframe)}</p>
      <h2>Chance of TP1 before the stop: {pct(data.probability_tp1)}</h2></div>
      <span className={`ui-badge ui-badge--${verdict.tone}`}>{verdict.label}</span></div>
    <dl className="ui-kv">
      {Array.isArray(data.probability_range) && finite((data.probability_range as unknown[])[0]) !== null &&
        <div className="ui-kv-row"><dt>Likely range (~{display(data.independent_cases)} independent past cases)</dt>
          <dd>{pct((data.probability_range as unknown[])[0])} – {pct((data.probability_range as unknown[])[1])}</dd></div>}
      <div className="ui-kv-row"><dt>Break-even win rate (TP1 at {numberLabel(rr[0], 2)}R)</dt><dd>{pct(data.breakeven_win_rate)}</dd></div>
      {finite(data.cost_r) !== null && <div className="ui-kv-row"><dt>After typical costs ({numberLabel(finite(data.cost_r), 2)}R)</dt>
        <dd>break-even {pct(data.breakeven_win_rate_after_costs)}{finite(data.expected_r_after_costs) !== null ?
          ` · cautious expectancy ${numberLabel(finite(data.expected_r_after_costs), 2)}R per trade` : ""}</dd></div>}
      {record(record(data.calibration).this_bucket).ideas ? (() => { const b = record(record(data.calibration).this_bucket);
        return <div className="ui-kv-row"><dt>Our track record at this estimate</dt>
          <dd>TP1 came first {pct(b.actual)} of {display(b.ideas)} resolved checks estimated {pct(b.from)}–{pct(b.to)}</dd></div>; })() : null}
      <div className="ui-kv-row"><dt>Price now</dt><dd>{numberLabel(finite(data.current_price), 5)}</dd></div>
      {order.type ? <div className="ui-kv-row"><dt>Order type</dt><dd>{display(order.type)} ({display(order.why, "")})</dd></div> : null}
      {finite(plan.stop_pips) !== null && <div className="ui-kv-row"><dt>Stop distance</dt><dd>{numberLabel(finite(plan.stop_pips), 1)} {display(plan.unit, "pips")}</dd></div>}
      {finite(plan.lots) !== null && <div className="ui-kv-row"><dt>Lots for ${numberLabel(finite(plan.risk_amount))} risk</dt><dd>{numberLabel(finite(plan.lots))}</dd></div>}
    </dl>
    {hist.length > 0 && <div className="ui-table-wrap"><table className="ui-table tc-table"><thead><tr><th>Target</th><th>R/R</th><th>Hit first</th><th>Worst case</th><th>Samples</th></tr></thead>
      <tbody>{hist.map((h, i) => <tr key={i}><th>TP{display(h.target)}</th><td>{numberLabel(rr[i], 2)}</td><td>{pct(h.rate)}</td>
        <td>{pct(h.lower_95)}</td><td>{display(h.samples)}</td></tr>)}</tbody></table></div>}
    <ClaudeRead data={data}/>
    <Replay data={data}/>
    <Suggestion data={data} onUse={onUse}/>
    {Array.isArray(data.warnings) && data.warnings.length > 0 && <ul className="tc-warnings">
      {(data.warnings as unknown[]).map((w, i) => <li key={i}>{String(w)}</li>)}</ul>}
    {Array.isArray(data.notes) && data.notes.length > 0 && <ul className="tc-notes">{(data.notes as unknown[]).map((n, i) => <li key={i}>{String(n)}</li>)}</ul>}
    {(finite(ev.engine_closed_60d) ?? 0) > 0 && <p className="ws-aside">SignalRank signals on {display(data.asset)} in the last 60 days: {display(ev.engine_closed_60d)} closed, TP1 {pct(ev.engine_tp1_rate_60d)}.</p>}
    {(finite(ev.ideas_resolved_90d) ?? 0) > 0 && <p className="ws-aside">Users&rsquo; checked ideas on {display(data.asset)} in the last 90 days: {display(ev.ideas_resolved_90d)} resolved, TP1 {pct(ev.ideas_tp1_rate_90d)}.</p>}
    <p className="ws-aside">&ldquo;Hit first&rdquo; is how often, from every recent {display(data.timeframe)} bar, price moved your target distance before your stop distance within {display(data.horizon_bars)} bars. {display(data.disclaimer, "")}</p>
    {display(data.idea_id, "") && <p className="ws-aside">Saved and tracked. You&rsquo;ll get a notification when it ends. {display(data.used_today)}/{display(data.daily_limit)} checks used today.</p>}
  </article>;
}

export function TradeCheck({ data, onChanged }: { data: Row; onChanged: () => void }) {
  const [form, setForm] = useState({ asset: "", direction: "long", entry: "", stop_loss: "", tp1: "", tp2: "", tp3: "", timeframe: "1h", notes: "" });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [result, setResult] = useState<Row | null>(null);
  const set = (key: keyof typeof form) => (e: { target: { value: string } }) => setForm({ ...form, [key]: e.target.value });

  async function check(values: typeof form) {
    setBusy(true); setError(""); setResult(null);
    try {
      const take_profit = [values.tp1, values.tp2, values.tp3].map(Number).filter(v => Number.isFinite(v) && v > 0);
      const r = await client.POST("/api/v1/platform/trade-ideas", { body: {
        asset: values.asset.trim().toUpperCase(), direction: values.direction, entry: Number(values.entry),
        stop_loss: Number(values.stop_loss), take_profit, timeframe: values.timeframe, notes: values.notes,
      } });
      if (r.response.ok && r.data) { setResult(record(r.data)); onChanged(); }
      else setError(display(record(r.error).detail, "That trade couldn't be checked. Check the numbers and try again."));
    } catch { setError("That trade couldn't be checked right now. Try again shortly."); }
    finally { setBusy(false); }
  }

  function submit(e: FormEvent) {
    e.preventDefault();
    void check(form);
  }

  function applyLevels(levels: Levels) {
    const next = { ...form, direction: levels.direction ?? form.direction, entry: String(levels.entry), stop_loss: String(levels.stop_loss),
      tp1: String(levels.take_profit[0] ?? ""), tp2: String(levels.take_profit[1] ?? ""), tp3: String(levels.take_profit[2] ?? "") };
    setForm(next);
    void check(next);
  }

  const ideas = rows(data.ideas);
  return <section className="ws-stack">
    <form method="post" className="ui-card ui-form" onSubmit={submit} aria-label="Check a trade">
      <div className="ui-form-grid">
        <label className="ui-field">Instrument
          <input className="ui-input" required maxLength={32} autoComplete="off" placeholder="EURUSD, XAUUSD, BTCUSDT…" value={form.asset} onChange={set("asset")}/></label>
        <label className="ui-field">Side
          <select className="ui-select" value={form.direction} onChange={set("direction")}><option value="long">Buy</option><option value="short">Sell</option></select></label>
        <label className="ui-field">Timeframe
          <select className="ui-select" value={form.timeframe} onChange={set("timeframe")}>{["5m", "15m", "30m", "1h", "4h", "1d"].map(t => <option key={t}>{t}</option>)}</select></label>
        <label className="ui-field">Entry
          <input className="ui-input" type="number" step="any" min="0" inputMode="decimal" required value={form.entry} onChange={set("entry")}/></label>
        <label className="ui-field">Stop loss
          <input className="ui-input" type="number" step="any" min="0" inputMode="decimal" required value={form.stop_loss} onChange={set("stop_loss")}/></label>
        <label className="ui-field">Take profit 1
          <input className="ui-input" type="number" step="any" min="0" inputMode="decimal" required value={form.tp1} onChange={set("tp1")}/></label>
        <label className="ui-field">Take profit 2 (optional)
          <input className="ui-input" type="number" step="any" min="0" inputMode="decimal" value={form.tp2} onChange={set("tp2")}/></label>
        <label className="ui-field">Take profit 3 (optional)
          <input className="ui-input" type="number" step="any" min="0" inputMode="decimal" value={form.tp3} onChange={set("tp3")}/></label>
        <label className="ui-field">Notes (optional)
          <input className="ui-input" maxLength={500} value={form.notes} onChange={set("notes")} placeholder="Why you like it"/></label>
      </div>
      <div className="ui-actions"><button className="ui-btn ui-btn--primary" disabled={busy} type="submit">{busy ? "Checking…" : "Check this trade"}</button>
        <span className="ws-aside">{display(data.used_today, "0")}/{display(data.daily_limit, "—")} checks used today</span></div>
      {error && <p role="alert" className="ui-feedback ui-feedback--error">{error}</p>}
    </form>
    {result && <Result data={result} onUse={applyLevels}/>}
    <PositionSize entry={form.entry} stop={form.stop_loss}/>
    <h2 className="tc-sub">Your checked ideas</h2>
    {finite(data.resolved) ? <p className="ws-aside">Resolved: {display(data.resolved)} · TP1 or better: {display(data.tp1_or_better)} ({pct(data.hit_rate)})</p> : null}
    {ideas.length ? <div className="ui-table-wrap"><table className="ui-table tc-table">
      <thead><tr><th>Instrument</th><th>Side</th><th>Entry</th><th>Estimate</th><th>Verdict</th><th>Result</th><th>Checked</th></tr></thead>
      <tbody>{ideas.map((i, n) => <tr key={n}><th>{display(i.asset)} <small>{display(i.timeframe)}</small></th>
        <td>{display(i.direction) === "long" ? "Buy" : "Sell"}</td><td>{numberLabel(finite(i.entry), 5)}</td>
        <td>{pct(i.probability)}</td><td>{verdicts[display(i.verdict, "unrated")]?.label ?? display(i.verdict)}</td>
        <td>{i.outcome ? `${outcomeLabels[display(i.outcome)] ?? display(i.outcome)}${finite(i.outcome_r) !== null ? ` (${(finite(i.outcome_r) as number) >= 0 ? "+" : ""}${numberLabel(finite(i.outcome_r), 2)}R)` : ""}` : "Tracking"}</td>
        <td>{timeLabel(i.created_at)}</td></tr>)}</tbody></table></div>
      : <div className="ui-empty"><strong>No checked trades yet.</strong><p>Fill in the form above, or send /check_trade in Telegram.</p></div>}
  </section>;
}
