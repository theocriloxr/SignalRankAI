"use client";

import { useEffect, useState, type FormEvent } from "react";
import client from "../lib/client";
import { display, finite, numberLabel, record, rows, statusText, timeLabel, type Row } from "../lib/presentation";
import { Badge, Card, Empty, Feedback, KV, KVList, Notice, Stat, TableWrap } from "./ui/primitives";

/** Owner screens for the controls added on 27–28 Oct. Presentation only: the backend
 * enforces owner authority, explicit confirmation and a recent sign-in on every change. */

const FRESH_SIGN_IN = "For your protection this needs a fresh sign-in. Sign out, sign back in, then retry within 15 minutes.";
const SCOPES = [
  { value: "strategy", label: "Strategy", example: "e.g. ORDER-BLOCK-ABC-V1" },
  { value: "instrument", label: "Instrument", example: "e.g. BTCUSDT" },
  { value: "asset_class", label: "Asset class", example: "e.g. CRYPTO" },
] as const;
type Scope = typeof SCOPES[number]["value"];

function refusal(status: number | undefined, error: unknown): string {
  const detail = record(error).detail;
  if (status === 403 && typeof detail === "string" && /recent authentication/i.test(detail)) return FRESH_SIGN_IN;
  if (status === 403) return "Only the owner account can do this.";
  if ((status === 409 || status === 422 || status === 503) && typeof detail === "string") return detail;
  return statusText(status);
}

function epochLabel(value: unknown): string {
  const n = finite(value);
  return n === null ? "Unavailable" : timeLabel(new Date(n * 1000).toISOString());
}

function usd(value: unknown): string {
  const n = finite(value);
  return n === null ? "Unavailable" : "$" + n.toFixed(n !== 0 && Math.abs(n) < 1 ? 4 : 2);
}

export function OwnerControls({ authority }: { authority: string }) {
  const owner = authority === "OWNER";
  return <div className="ws-stack">
    <ScopedKillSwitches owner={owner}/>
    <AccountMergeReview owner={owner}/>
    <ClaudeBrief/>
    <DailyPick/>
    <ClaudeResearch/>
    <ReplayEvidence/>
    <GateScorecard/>
    <AiSpend/>
  </div>;
}

function ScopedKillSwitches({ owner }: { owner: boolean }) {
  const [document, setDocument] = useState<Row | null>(null);
  const [loadError, setLoadError] = useState("");
  const [scope, setScope] = useState<Scope>("strategy");
  const [key, setKey] = useState("");
  const [reason, setReason] = useState("");
  const [phrase, setPhrase] = useState("");
  const [releasing, setReleasing] = useState("");
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState<{ text: string; error: boolean } | null>(null);

  async function send(action: "status" | "on" | "off", body: { scope?: Scope; key?: string; reason?: string } = {}) {
    const result = await client.POST("/api/v1/platform/operator/kill-switch/scoped", {
      body: { action, scope: body.scope, key: body.key, reason: body.reason ?? "", confirm: action !== "status" },
    });
    if (result.response.ok && result.data) { setDocument(record(result.data)); return ""; }
    return refusal(result.response.status, result.error);
  }

  useEffect(() => {
    if (!owner) return;
    let cancelled = false;
    void client.POST("/api/v1/platform/operator/kill-switch/scoped", { body: { action: "status", reason: "", confirm: false } })
      .then(result => {
        if (cancelled) return;
        if (result.response.ok && result.data) setDocument(record(result.data));
        else setLoadError(refusal(result.response.status, result.error));
      })
      .catch(() => { if (!cancelled) setLoadError(statusText(0)); });
    return () => { cancelled = true; };
  }, [owner]);

  async function engage(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saving) return;
    const cleanKey = key.trim(), cleanReason = reason.trim();
    if (!cleanKey || cleanReason.length < 8 || phrase !== "ENGAGE") {
      setNotice({ text: "Enter a key, a reason of at least eight characters, and type ENGAGE to confirm.", error: true });
      return;
    }
    setSaving(true); setNotice(null);
    try {
      const failure = await send("on", { scope, key: cleanKey, reason: cleanReason });
      if (failure) setNotice({ text: failure, error: true });
      else {
        setNotice({ text: `Execution is now blocked for ${scope.replace("_", " ")} ${cleanKey.toUpperCase()}. Signals still publish; only execution is stopped.`, error: false });
        setKey(""); setReason(""); setPhrase("");
      }
    } catch { setNotice({ text: "The response was interrupted. Refresh to confirm the switch state before retrying.", error: true }); }
    finally { setSaving(false); }
  }

  async function release(target: Scope, targetKey: string) {
    if (saving) return;
    setSaving(true); setNotice(null);
    try {
      const failure = await send("off", { scope: target, key: targetKey, reason: "released from the owner screen" });
      setNotice(failure ? { text: failure, error: true } : { text: `Released ${targetKey}. Other switches, including the global one, still apply.`, error: false });
      setReleasing("");
    } catch { setNotice({ text: "The response was interrupted. Refresh to confirm the switch state before retrying.", error: true }); }
    finally { setSaving(false); }
  }

  const switches = record(document?.switches);
  const engaged = SCOPES.flatMap(item => Object.entries(record(switches[item.value])).map(([name, value]) => ({ scope: item.value, label: item.label, key: name, info: record(value) })));
  const audit = rows(document?.audit).slice().reverse();
  return <Card title="Scoped kill switches" 
    description="Stop orders for one strategy, instrument or market without stopping everything. Releasing a switch leaves every other control as it was.">
    {!owner && <Notice tone="neutral">Only the owner account can view and change scoped kill switches.</Notice>}
    {owner && loadError && <Feedback error>{loadError} Execution stays blocked while the switch store is unreadable.</Feedback>}
    {owner && document && <>
      {engaged.length === 0 ? <Empty title="No scoped switches engaged" icon="shield">The global kill switch and per-account policies still apply.</Empty> :
        <TableWrap compact label="Engaged scoped kill switches"><thead><tr><th>Blocked</th><th>Reason</th><th><span className="visually-hidden">Action</span></th></tr></thead>
          <tbody>{engaged.map(item => {
            const id = `${item.scope}:${item.key}`;
            return <tr key={id}><th><span className="ui-eyebrow">{item.label}</span><br/><span className="mono">{item.key}</span></th>
              <td>{display(item.info.reason, "No reason recorded")}<br/><small className="ui-muted">Since {epochLabel(item.info.since)}</small></td>
              <td>{releasing === id ?
                <span className="ui-actions"><button type="button" className="ui-btn ui-btn--primary" disabled={saving} onClick={() => release(item.scope, item.key)}>{saving ? "Releasing…" : "Confirm release"}</button>
                  <button type="button" className="ui-btn" disabled={saving} onClick={() => setReleasing("")}>Cancel</button></span> :
                <button type="button" className="ui-btn" onClick={() => setReleasing(id)}>Release</button>}</td></tr>;
          })}</tbody></TableWrap>}
      <form method="post" className="ui-form" onSubmit={engage}>
        <div className="ui-form-grid">
          <label className="ui-field">Scope<select className="ui-select" value={scope} onChange={e => setScope(e.target.value as Scope)}>
            {SCOPES.map(item => <option key={item.value} value={item.value}>{item.label}</option>)}</select></label>
          <label className="ui-field">Key<input className="ui-input mono" required maxLength={64} autoComplete="off" value={key}
            placeholder={SCOPES.find(item => item.value === scope)?.example} onChange={e => setKey(e.target.value)}/></label>
        </div>
        <label className="ui-field">Reason<input className="ui-input" required minLength={8} maxLength={200} value={reason}
          placeholder="Why orders must stop (no passwords)" onChange={e => setReason(e.target.value)}/></label>
        <label className="ui-field">Type ENGAGE to confirm<input className="ui-input" required autoComplete="off" value={phrase} onChange={e => setPhrase(e.target.value)}/></label>
        <div className="ui-actions"><button className="ui-btn ui-btn--primary" type="submit" disabled={saving}>{saving ? "Saving…" : "Engage switch"}</button></div>
      </form>
      {audit.length > 0 && <details><summary>Recent changes ({audit.length})</summary>
        <TableWrap label="Switch history"><thead><tr><th>When</th><th>Action</th><th>Scope</th><th>Key</th><th>By</th></tr></thead>
          <tbody>{audit.map((entry, i) => <tr key={i}><td>{epochLabel(entry.at)}</td><td>{display(entry.action)}</td><td>{display(entry.scope)}</td><th className="mono">{display(entry.key)}</th><td>{display(entry.actor)}</td></tr>)}</tbody></TableWrap></details>}
    </>}
    {notice && <Feedback error={notice.error}>{notice.text}</Feedback>}
  </Card>;
}

function CountTable({ label, values, empty }: { label: string; values: unknown; empty: string }) {
  const entries = Object.entries(record(values));
  if (!entries.length) return <p className="ui-muted">{empty}</p>;
  return <TableWrap compact label={label}><thead><tr><th>Table and column</th><th>Rows</th></tr></thead>
    <tbody>{entries.map(([name, count]) => <tr key={name}><th className="mono">{name}</th><td>{typeof count === "number" ? numberLabel(count, 0) : display(count)}</td></tr>)}</tbody></TableWrap>;
}

function AccountMergeReview({ owner }: { owner: boolean }) {
  const [pending, setPending] = useState<Row[] | null>(null);
  const [listError, setListError] = useState("");
  const [selected, setSelected] = useState("");
  const [plan, setPlan] = useState<Row | null>(null);
  const [planError, setPlanError] = useState("");
  const [typed, setTyped] = useState("");
  const [checked, setChecked] = useState(false);
  const [saving, setSaving] = useState(false);
  const [notice, setNotice] = useState<{ text: string; error: boolean } | null>(null);
  const [version, setVersion] = useState(0);

  useEffect(() => {
    let cancelled = false;
    void client.GET("/api/v1/platform/operator/account-merges").then(result => {
      if (cancelled) return;
      if (result.response.ok && result.data) { setPending(rows(record(result.data).pending)); setListError(""); }
      else setListError(refusal(result.response.status, result.error));
    }).catch(() => { if (!cancelled) setListError(statusText(0)); });
    return () => { cancelled = true; };
  }, [version]);

  useEffect(() => {
    if (!selected) return;
    let cancelled = false;
    void client.GET("/api/v1/platform/operator/account-merges/{merge_id}", { params: { path: { merge_id: selected } } }).then(result => {
      if (cancelled) return;
      if (result.response.ok && result.data) { setPlan(record(record(result.data).plan)); setPlanError(""); }
      else { setPlan(null); setPlanError(refusal(result.response.status, result.error)); }
    }).catch(() => { if (!cancelled) { setPlan(null); setPlanError(statusText(0)); } });
    return () => { cancelled = true; };
  }, [selected]);

  function choose(id: string) {
    setPlan(null); setPlanError(""); setTyped(""); setChecked(false); setNotice(null); setSelected(id);
  }

  async function apply(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!selected || saving) return;
    if (!checked || typed.trim() !== selected) { setNotice({ text: "Tick the confirmation and type the merge id exactly.", error: true }); return; }
    setSaving(true); setNotice(null);
    try {
      const result = await client.POST("/api/v1/platform/operator/account-merges/{merge_id}/apply", {
        params: { path: { merge_id: selected } }, body: { confirm: true, confirm_merge_id: typed.trim() },
      });
      if (result.response.ok && result.data) {
        setNotice({ text: "Merge completed in one transaction. The person now has one account; the archived account keeps what could not move.", error: false });
        setSelected(""); setPlan(null); setTyped(""); setChecked(false); setVersion(v => v + 1);
      } else setNotice({ text: refusal(result.response.status, result.error), error: true });
    } catch { setNotice({ text: "The response was interrupted. Refresh the queue before retrying; a completed merge cannot run twice.", error: true }); }
    finally { setSaving(false); }
  }

  const failed = Object.keys(record(plan?.failed)).length > 0;
  return <Card title="Account merges awaiting review" eyebrow="Telegram and web"
    description="When a web account links a Telegram identity that already has a bot account, both are kept until a reviewed merge moves the data. Preview first; nothing moves until the owner confirms."
    actions={<button type="button" className="ui-btn" onClick={() => setVersion(v => v + 1)}>Refresh queue</button>}>
    {listError && <Feedback error>{listError}</Feedback>}
    {pending !== null && pending.length === 0 && <Empty title="No merges waiting" icon="check">Linked accounts with nothing to merge complete automatically.</Empty>}
    {pending !== null && pending.length > 0 && <div className="ws-split">
      <nav className="ws-select-list" aria-label="Merges awaiting review">
        {pending.map((item, i) => {
          const id = display(item.merge_id, "");
          return <button type="button" key={id || i} disabled={!id} aria-pressed={id === selected} className="ws-select-item" onClick={() => choose(id)}>
            <span className="ui-eyebrow">Keep #{display(item.canonical_user_id)} · archive #{display(item.merged_user_id)}</span>
            <strong className="mono">{id || "Unidentified merge"}</strong>
            <small>Requested {timeLabel(item.created_at)}</small>
          </button>;
        })}
      </nav>
      <div className="ws-stack">
        {!selected && <p className="ui-muted">Select a merge to preview what would move.</p>}
        {selected && !plan && !planError && <p className="ui-loading" role="status">Building the preview…</p>}
        {planError && <Feedback error>{planError}</Feedback>}
        {plan && <>
          <KVList>
            <KV label="Kept account" value={`#${display(plan.canonical_user_id)}`}/>
            <KV label="Archived account" value={`#${display(plan.merged_user_id)}`}/>
            <KV label="Telegram identity" value={display(plan.telegram_user_id, "Not reported")}/>
          </KVList>
          {failed && <Notice tone="danger" role="alert">Part of the preview could not be computed. Do not merge until it is resolved.</Notice>}
          <h3>Moves to the kept account</h3>
          <CountTable label="Rows that would move" values={plan.movable} empty="No rows reference the archived account."/>
          <h3>Stays on the archived account</h3>
          <CountTable label="Rows kept on the archived account" values={plan.kept_on_archived_account} empty="Nothing is held back."/>
          <h3>Never moved</h3>
          <CountTable label="Rows never moved" values={plan.never_moved} empty="No protected records."/>
          {owner ? <form method="post" className="ui-form" onSubmit={apply}>
            <label className="ui-check"><input type="checkbox" checked={checked} onChange={e => setChecked(e.target.checked)}/>I reviewed this preview and want to merge these accounts</label>
            <label className="ui-field">Type the merge id to confirm<input className="ui-input mono" required autoComplete="off" value={typed} onChange={e => setTyped(e.target.value)}/></label>
            <div className="ui-actions"><button className="ui-btn ui-btn--primary" type="submit" disabled={saving || failed}>{saving ? "Merging…" : "Complete merge"}</button></div>
          </form> : <Notice tone="neutral">Administrators can preview merges; only the owner can complete one.</Notice>}
        </>}
      </div>
    </div>}
    {notice && <Feedback error={notice.error}>{notice.text}</Feedback>}
  </Card>;
}

function SpendTable({ label, keyLabel, values }: { label: string; keyLabel: string; values: Row[] }) {
  if (!values.length) return null;
  return <TableWrap label={label}><thead><tr><th>{keyLabel}</th><th>Calls</th><th>Failed</th><th>Tokens in / out</th><th>Estimated cost</th></tr></thead>
    <tbody>{values.map((row, i) => <tr key={display(row.key, String(i))}><th className="mono">{display(row.key)}</th>
      <td>{numberLabel(row.calls, 0)}{finite(row.unsettled) ? ` (+${numberLabel(row.unsettled, 0)} open)` : ""}</td><td>{numberLabel(row.failed, 0)}</td>
      <td>{numberLabel(row.prompt_tokens, 0)} / {numberLabel(row.completion_tokens, 0)}</td><td>{usd(row.cost_usd)}</td></tr>)}</tbody></TableWrap>;
}

function AiSpend() {
  const [days, setDays] = useState(30);
  const [data, setData] = useState<Row | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    let cancelled = false;
    void client.GET("/api/v1/platform/operator/ai-spend", { params: { query: { days } } }).then(result => {
      if (cancelled) return;
      if (result.response.ok && result.data) { setData(record(result.data)); setError(""); }
      else { setData(null); setError(refusal(result.response.status, result.error)); }
    }).catch(() => { if (!cancelled) { setData(null); setError(statusText(0)); } });
    return () => { cancelled = true; };
  }, [days]);

  const totals = record(data?.totals);
  const budgets = rows(data?.budgets);
  const alerts = rows(data?.alerts);
  const unpriced = Array.isArray(data?.unpriced_models) ? (data?.unpriced_models as unknown[]).map(String) : [];
  return <Card title="AI spend" eyebrow="Claude, OpenAI and Gemini"
    description={display(data?.basis, "Estimated cost of AI calls, from the usage log.")}
    actions={<label className="ui-field">Window<select className="ui-select" value={days} onChange={e => setDays(Number(e.target.value))}>
      {[1, 7, 30, 90].map(n => <option key={n} value={n}>{n === 1 ? "Last 24 hours" : `Last ${n} days`}</option>)}</select></label>}>
    {error && <Feedback error>{error}</Feedback>}
    {data && <>
      {data.ledger_enabled === false && <Notice tone="warning">The usage ledger is switched off, so new AI calls are not being recorded or budgeted.</Notice>}
      <div className="ws-grid-3">
        <Stat label="Estimated cost" value={usd(totals.cost_usd)} detail={`${display(data.window_days)} days`} icon="sparkle"/>
        <Stat label="Settled calls" value={numberLabel(totals.calls, 0)}/>
        <Stat label="Open reservations" value={numberLabel(totals.unsettled, 0)} detail="Counted at worst case"/>
      </div>
      {budgets.length > 0 ? <TableWrap label="AI budgets"><thead><tr><th>Scope</th><th>Period</th><th>Used</th><th>Spend / limit</th><th>Status</th></tr></thead>
        <tbody>{budgets.map((b, i) => {
          const ratio = finite(b.used_ratio);
          return <tr key={i}><th className="mono">{display(b.scope)}</th><td>{display(b.period)}</td>
            <td>{ratio === null ? "Unavailable" : <span className="ui-meter" role="meter" aria-valuemin={0} aria-valuemax={100} aria-valuenow={Math.round(Math.min(1, ratio) * 100)} aria-label={`${display(b.scope)} ${display(b.period)} budget used`}><span style={{ width: `${Math.min(100, ratio * 100)}%` }}/></span>}</td>
            <td>{usd(b.spend_usd)} / {usd(b.limit_usd)}</td>
            <td>{b.valid === false ? <Badge tone="negative">Invalid setting</Badge> : b.exhausted === true ? <Badge tone="negative">Exhausted</Badge> : (ratio ?? 0) >= 0.8 ? <Badge tone="warning">Near limit</Badge> : <Badge tone="positive">Within budget</Badge>}</td></tr>;
        })}</tbody></TableWrap> : <p className="ui-muted">No AI budgets are configured. Spend is recorded but not capped.</p>}
      <SpendTable label="Spend by provider" keyLabel="Provider" values={rows(data.by_provider)}/>
      <SpendTable label="Spend by workload" keyLabel="Workload" values={rows(data.by_workload)}/>
      <SpendTable label="Spend by model" keyLabel="Model" values={rows(data.by_model)}/>
      <SpendTable label="Top users by spend" keyLabel="User id" values={rows(data.by_user)}/>
      {unpriced.length > 0 && <Notice tone="warning">No price is configured for {unpriced.join(", ")}; their cost uses a deliberately high fallback.</Notice>}
      {alerts.length > 0 && <details><summary>Budget alerts ({alerts.length})</summary>
        <TableWrap label="AI budget alerts"><thead><tr><th>When</th><th>Scope</th><th>Period</th><th>Threshold</th><th>Spend / limit</th></tr></thead>
          <tbody>{alerts.map((a, i) => <tr key={i}><td>{timeLabel(a.created_at)}</td><th className="mono">{display(a.scope)}</th><td>{display(a.period)}</td>
            <td>{finite(a.threshold) === null ? "Unavailable" : `${Math.round((finite(a.threshold) ?? 0) * 100)}%`}</td><td>{usd(a.spend_usd)} / {usd(a.limit_usd)}</td></tr>)}</tbody></TableWrap></details>}
      {typeof data.pricing_note === "string" && <p className="ui-muted">{data.pricing_note}</p>}
    </>}
  </Card>;
}

const REPLAY_VERDICTS: Record<string, { tone: "positive" | "warning" | "negative" | "neutral"; label: string }> = {
  collecting: { tone: "neutral", label: "Collecting" },
  adds_information: { tone: "positive", label: "Adds information" },
  predictive_but_redundant: { tone: "warning", label: "Predicts, but the model already knows" },
  not_predictive: { tone: "negative", label: "Not predictive" },
};

function auc(value: unknown, range?: unknown): string {
  const n = finite(value);
  if (n === null) return "Unavailable";
  const r = Array.isArray(range) && range.length === 2 ? ` (${Number(range[0]).toFixed(2)}–${Number(range[1]).toFixed(2)})` : "";
  return n.toFixed(3) + r;
}

/** Shadow trade replays (25 Dec 2026): do their odds predict tracked outcomes? Read only. */
function ReplayEvidence() {
  const [days, setDays] = useState(30);
  const [data, setData] = useState<Row | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      setError("");
      try {
        const result = await client.GET("/api/v1/platform/operator/replay-evidence", { params: { query: { days } } });
        if (cancelled) return;
        if (result.response.ok && result.data) setData(record(result.data));
        else setError(refusal(result.response.status, result.error));
      } catch { if (!cancelled) setError("The replay evidence could not be loaded."); }
    })();
    return () => { cancelled = true; };
  }, [days]);
  const verdict = REPLAY_VERDICTS[display(data?.verdict, "collecting")] ?? REPLAY_VERDICTS.collecting;
  const buckets = rows(data?.calibration);
  const classes = Object.entries(record(data?.per_class));
  return <Card title="Trade replay evidence" eyebrow="Shadow only"
    description="Every tracked candidate is replayed on the prices it could see at the time. This compares the replay's odds with how the setup really ended. It never changes a signal."
    actions={<label className="ui-field">Window<select className="ui-select" value={days} onChange={e => setDays(Number(e.target.value))}>
      {[7, 30, 90].map(n => <option key={n} value={n}>{`Last ${n} days`}</option>)}</select></label>}>
    {error && <Feedback error>{error}</Feedback>}
    {data && <>
      <p><Badge tone={verdict.tone}>{verdict.label}</Badge> <span className="ui-muted">{display(data.line)}</span></p>
      <div className="ws-grid-3">
        <Stat label="Decided setups" value={numberLabel(data.decided, 0)} detail={`${numberLabel(data.rows, 0)} replayed`}/>
        <Stat label="Replay AUC" value={auc(data.replay_auc, data.replay_auc_95)} detail="0.5 is a coin flip; range is 95%"/>
        <Stat label="Inside ML quintiles" value={auc(data.replay_auc_within_ml_quintiles, data.replay_auc_within_ml_quintiles_95)} detail={`ML alone on the same rows: ${auc(data.ml_auc_same_rows)}`}/>
      </div>
      {buckets.length > 0 && <TableWrap label="Replay calibration"><thead><tr><th>Replay odds</th><th>Setups</th><th>Actually won</th><th>95% range</th></tr></thead>
        <tbody>{buckets.map((b, i) => {
          const range = Array.isArray(b.range_95) ? b.range_95.map(Number) : null;
          return <tr key={i}><th className="mono">{Math.round((finite(b.from) ?? 0) * 100)}–{Math.round((finite(b.to) ?? 0) * 100)}%</th>
            <td>{numberLabel(b.n, 0)}</td><td>{Math.round((finite(b.actual) ?? 0) * 100)}%</td>
            <td>{range ? `${Math.round(range[0] * 100)}–${Math.round(range[1] * 100)}%` : "Unavailable"}</td></tr>;
        })}</tbody></TableWrap>}
      {classes.length > 0 && <KVList>{classes.map(([name, v]) => <KV key={name} label={name} value={`${auc(record(v).auc)} on ${numberLabel(record(v).n, 0)}`}/>)}</KVList>}
      <p className="ui-muted">Whether to use replay odds in scoring is your decision, and only after the verdict holds on enough setups.</p>
    </>}
    {!data && !error && <Empty title="Loading the replay evidence…">This reads the shadow records only.</Empty>}
  </Card>;
}

const GATE_VERDICTS: Record<string, { tone: "positive" | "warning" | "negative" | "neutral"; label: string }> = {
  blocks_losers: { tone: "positive", label: "Blocks losers" },
  near_break_even: { tone: "warning", label: "Near break-even" },
  blocks_winners: { tone: "negative", label: "Blocks winners" },
  too_few: { tone: "neutral", label: "Too few yet" },
};

function pct(value: unknown): string {
  const n = finite(value);
  return n === null ? "Unavailable" : `${Math.round(n * 100)}%`;
}

/** Gate scorecard (27 Dec 2026): how the setups each gate turned away turned out. Read only. */
function GateScorecard() {
  const [data, setData] = useState<Row | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const result = await client.GET("/api/v1/platform/operator/gate-scorecard");
        if (cancelled) return;
        if (result.response.ok && result.data) setData(record(result.data));
        else setError(refusal(result.response.status, result.error));
      } catch { if (!cancelled) setError("The gate scorecard could not be loaded."); }
    })();
    return () => { cancelled = true; };
  }, []);
  const gates = rows(data?.gates);
  return <Card title="What each filter blocks" eyebrow="Shadow only"
    description="Random setups each filter turned away, checked against later prices: did the target or the stop come first? A filter that blocks winners is worth reviewing; one that blocks losers is doing its job. It never changes a signal."
  >
    {error && <Feedback error>{error}</Feedback>}
    {data && gates.length === 0 && <p className="ui-muted">{display(data.note, "Collecting.")}</p>}
    {gates.length > 0 && <>
      <p className="ui-muted">{`Setups from ${display(record(data?.window).from_days_ago)} to ${display(record(data?.window).to_days_ago)} days ago. Updated ${display(data?.generated_at).slice(0, 16).replace("T", " ")} UTC. Before fees.`}</p>
      <TableWrap label="Gate scorecard"><thead><tr><th>Filter</th><th>Checked</th><th>Target first</th><th>Needed</th><th>Avg result</th><th>At 1R / 1.5R / 2R</th><th>Verdict</th></tr></thead>
        <tbody>{gates.map((g, i) => {
          const v = GATE_VERDICTS[display(g.verdict, "too_few")] ?? GATE_VERDICTS.too_few;
          const range = Array.isArray(g.hit_rate_95) ? ` (${g.hit_rate_95.map(x => Math.round(Number(x) * 100)).join("–")}%)` : "";
          const alt = record(g.avg_r_at);
          return <tr key={i}><th>{display(g.label)}</th><td>{numberLabel(g.sampled, 0)}</td>
            <td>{pct(g.hit_rate)}{range}</td><td>{pct(g.break_even)}</td>
            <td className="mono">{`${(finite(g.avg_r) ?? 0) >= 0 ? "+" : ""}${(finite(g.avg_r) ?? 0).toFixed(2)}R`}</td>
            <td className="mono">{["1R", "1.5R", "2R"].map(k => (finite(alt[k]) ?? 0).toFixed(2)).join(" / ")}</td>
            <td><Badge tone={v.tone}>{v.label}</Badge></td></tr>;
        })}</tbody>
      </TableWrap>
    </>}
  </Card>;
}

const BRIEF_HEALTH: Record<string, { tone: "positive" | "warning" | "negative" | "neutral"; label: string }> = {
  healthy: { tone: "positive", label: "Healthy" },
  watch: { tone: "warning", label: "Watch" },
  problem: { tone: "negative", label: "Problem" },
};
const STRENGTH_TONE: Record<string, "positive" | "warning" | "neutral"> = { strong: "positive", moderate: "warning", weak: "neutral" };

/** Daily Claude system brief (28 Dec 2026): advisory only, never changes a setting. */
function ClaudeBrief() {
  const [data, setData] = useState<Row | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const result = await client.GET("/api/v1/platform/operator/claude-brief");
        if (cancelled) return;
        if (result.response.ok && result.data) setData(record(result.data));
        else setError(refusal(result.response.status, result.error));
      } catch { if (!cancelled) setError("The Claude brief could not be loaded."); }
    })();
    return () => { cancelled = true; };
  }, []);
  const brief = record(data?.brief);
  const health = BRIEF_HEALTH[display(brief.health, "")];
  const findings = rows(brief.findings);
  const experiments = rows(brief.experiments);
  const keep = Array.isArray(brief.keep_as_is) ? brief.keep_as_is.map(String) : [];
  const missing = Array.isArray(brief.missing_data) ? brief.missing_data.map(String) : [];
  return <Card title="Claude's daily brief" eyebrow="Advisory only"
    description="Once a day Claude reads the filter scorecard, the trade-replay evidence, the track record and the decision funnel, and writes this report. It suggests; it never changes a setting or a signal."
  >
    {error && <Feedback error>{error}</Feedback>}
    {data && !data.brief && <p className="ui-muted">{display(data.note, data.error ? `The last brief failed (${display(data.error)}).` : "No brief yet.")}</p>}
    {data?.brief ? <>
      <p>{health && <Badge tone={health.tone}>{health.label}</Badge>} <strong>{display(brief.headline)}</strong></p>
      <p>{display(brief.signal_flow)}</p>
      <p className="ui-muted">{`Written ${display(data.generated_at).slice(0, 16).replace("T", " ")} UTC by ${display(data.model)}.`}</p>
      {findings.length > 0 && <TableWrap label="Findings"><thead><tr><th>Finding</th><th>Evidence</th><th>Strength</th></tr></thead>
        <tbody>{findings.map((f, i) => <tr key={i}><th>{display(f.title)}</th><td>{display(f.evidence)}</td>
          <td><Badge tone={STRENGTH_TONE[display(f.strength, "weak")] ?? "neutral"}>{display(f.strength)}</Badge></td></tr>)}</tbody>
      </TableWrap>}
      {experiments.length > 0 && <TableWrap label="Shadow experiments to consider"><thead><tr><th>Idea</th><th>How to test in shadow</th><th>Counts as success</th></tr></thead>
        <tbody>{experiments.map((x, i) => <tr key={i}><th>{display(x.hypothesis)}</th><td>{display(x.shadow_test)}</td><td>{display(x.success_metric)}</td></tr>)}</tbody>
      </TableWrap>}
      {keep.length > 0 && <p><strong>Keep as is:</strong> {keep.join(" · ")}</p>}
      {missing.length > 0 && <p className="ui-muted">Missing data: {missing.join(" · ")}</p>}
    </> : null}
  </Card>;
}

const PICK_OUTCOME: Record<string, string> = { tp1: "Target first", sl: "Stopped", neither: "Neither" };

/** Shadow daily pick (28 Dec 2026): the day's best setup by measured win rate; never delivered. */
function DailyPick() {
  const [data, setData] = useState<Row | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const result = await client.GET("/api/v1/platform/operator/daily-pick");
        if (cancelled) return;
        if (result.response.ok && result.data) setData(record(result.data));
        else setError(refusal(result.response.status, result.error));
      } catch { if (!cancelled) setError("The daily pick could not be loaded."); }
    })();
    return () => { cancelled = true; };
  }, []);
  const rule = record(data?.rule);
  const ev = record(data?.rule_evidence);
  const own = record(data?.picks_record);
  const picks = rows(data?.picks);
  const pct = (v: unknown) => (typeof v === "number" ? `${(v * 100).toFixed(0)}%` : "—");
  const range = (v: unknown) => (Array.isArray(v) ? `${pct(v[0])}–${pct(v[1])}` : "—");
  return <Card title="Daily pick (shadow)" eyebrow="One setup a day"
    description={`Each day the best turned-away setup whose replayed win rate is at least ${pct(rule.min_win)} with expectancy of at least ${display(rule.min_expectancy_r)}R, any risk/reward. Recorded and scored, never sent. It is ready for live only when real outcomes beat break-even on ${display(rule.min_independent)}+ setups.`}
  >
    {error && <Feedback error>{error}</Feedback>}
    {data && <dl className="ui-kv">
      <div className="ui-kv-row"><dt>Rule on all qualifying setups since {display(ev.since, "28 Dec")}</dt>
        <dd>{ev.independent_setups ? `${display(ev.independent_setups)} setups, won ${pct(ev.win_rate)} (${range(ev.win_rate_95)}), ${display(ev.realised_r_per_trade)}R per trade` : "Collecting"}</dd></div>
      <div className="ui-kv-row"><dt>Ready for live</dt><dd>{ev.ready_for_live
        ? <Badge tone="positive">Yes: evidence beats break-even</Badge>
        : <Badge tone="neutral">Not yet</Badge>}</dd></div>
      <div className="ui-kv-row"><dt>Daily picks so far</dt>
        <dd>{own.independent_setups ? `${display(own.independent_setups)} decided, won ${pct(own.win_rate)}, ${display(own.realised_r_per_trade)}R per pick` : "No decided picks yet"}</dd></div>
    </dl>}
    {picks.length > 0 && <TableWrap label="Recent daily picks"><thead><tr><th>Day</th><th>Setup</th><th>Replay win</th><th>R</th><th>Claude</th><th>Result</th></tr></thead>
      <tbody>{picks.map((p, i) => <tr key={i}><th>{display(p.day)}</th>
        <td>{`${display(p.asset)} ${display(p.timeframe)} ${display(p.direction).toUpperCase()}`}</td>
        <td>{pct(p.win)}</td><td>{display(p.target_r)}</td><td>{display(p.claude, "—")}</td>
        <td>{PICK_OUTCOME[display(p.outcome, "")] ?? "Open"}</td></tr>)}</tbody>
    </TableWrap>}
  </Card>;
}

/** Weekly Claude trading research (28 Dec 2026): hypotheses with sources; nothing is applied. */
function ClaudeResearch() {
  const [data, setData] = useState<Row | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let cancelled = false;
    void (async () => {
      try {
        const result = await client.GET("/api/v1/platform/operator/claude-research");
        if (cancelled) return;
        if (result.response.ok && result.data) setData(record(result.data));
        else setError(refusal(result.response.status, result.error));
      } catch { if (!cancelled) setError("The research could not be loaded."); }
    })();
    return () => { cancelled = true; };
  }, []);
  const res = record(data?.result);
  const hyps = rows(res.hypotheses);
  const sources = Array.isArray(data?.sources) ? (data?.sources as unknown[]).map(String) : [];
  return <Card title="Claude's trading research" eyebrow="Weekly · advisory"
    description="Each week Claude reads the system's evidence, studies published research on its weak spots, and proposes ideas to test in shadow. Nothing is applied without your decision."
  >
    {error && <Feedback error>{error}</Feedback>}
    {data && !data.result && <p className="ui-muted">{display(data.note, data.error ? `The last pass failed (${display(data.error)}).` : "No research yet.")}</p>}
    {data?.result ? <>
      <p>{display(res.summary)}</p>
      {hyps.length > 0 && <TableWrap label="Ideas to test in shadow"><thead><tr><th>Idea</th><th>Shadow test</th><th>Success if</th><th>Overfit risk</th></tr></thead>
        <tbody>{hyps.map((h, i) => <tr key={i}><th>{display(h.title)}<br/><span className="ui-muted">{display(h.idea)}</span></th>
          <td>{display(h.shadow_test)}</td><td>{display(h.success_metric)}</td><td>{display(h.overfitting_risk)}</td></tr>)}</tbody>
      </TableWrap>}
      {sources.length > 0 && <details><summary>{`Sources (${sources.length})`}</summary><ul>
        {sources.map((u) => <li key={u}><a href={u} target="_blank" rel="noopener noreferrer nofollow">{u}</a></li>)}</ul></details>}
    </> : null}
  </Card>;
}
