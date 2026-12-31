"use client";

import { useEffect, useState } from "react";
import client from "../lib/client";
import { record, rows, timeLabel, type Row } from "../lib/presentation";

const classNames: Record<string, string> = { crypto: "Crypto", fx: "Forex", forex: "Forex", index: "Indices",
  stock: "Stocks", equity: "Stocks", commodity: "Commodities", other: "Other" };

function signed(value: unknown): string {
  const n = typeof value === "number" ? value : Number(value);
  return Number.isFinite(n) ? `${n >= 0 ? "+" : ""}${n.toFixed(2)}R` : "—";
}

function percent(value: unknown): string {
  const n = typeof value === "number" ? value : Number(value);
  return Number.isFinite(n) ? `${Math.round(n * 100)}%` : "—";
}

function side(value: unknown): string {
  const v = String(value ?? "").toLowerCase();
  return v === "long" || v === "buy" ? "Long" : v === "short" || v === "sell" ? "Short" : String(value ?? "");
}

function num(value: unknown): number {
  const n = typeof value === "number" ? value : Number(value);
  return Number.isFinite(n) ? n : 0;
}

/** All markets together, from the per-class rows (25 Dec 2026). */
function Overall({ classes }: { classes: Row[] }) {
  const closed = classes.reduce((a, c) => a + num(c.closed), 0);
  if (!closed) return null;
  const tp1 = classes.reduce((a, c) => a + num(c.reached_tp1), 0);
  const stopped = classes.reduce((a, c) => a + num(c.stopped), 0);
  const total = classes.reduce((a, c) => a + num(c.total_r), 0);
  return <section className="tr-overall" aria-label="All markets">
    <div><span>All markets</span><strong className={total >= 0 ? "tr-up" : "tr-down"}>{signed(total)}</strong></div>
    <div><span>Closed</span><strong>{closed}</strong></div>
    <div><span>Reached TP1</span><strong>{percent(tp1 / closed)}</strong></div>
    <div><span>Stopped out</span><strong>{stopped}</strong></div>
    <div><span>Average</span><strong>{signed(total / closed)}</strong></div>
  </section>;
}

function Split({ c }: { c: Row }) {
  const closed = num(c.closed);
  if (!closed) return null;
  const up = num(c.reached_tp1) / closed * 100, down = num(c.stopped) / closed * 100;
  return <div className="tr-split" aria-hidden="true">
    <span className="is-up" style={{ width: `${up}%` }}/><span className="is-down" style={{ width: `${down}%` }}/>
  </div>;
}

/** Top three delivered setups per asset class in the last 24h, no levels (10 Nov 2026). */
function DailyTop() {
  const [top, setTop] = useState<Row | null>(null);
  useEffect(() => {
    let off = false;
    void (async () => {
      try {
        const r = await client.GET("/api/v1/platform/public/daily-top");
        if (!off && r.response.ok && r.data) setTop(record(record(r.data).classes));
      } catch { /* the record below still renders */ }
    })();
    return () => { off = true; };
  }, []);
  const entries = top ? Object.entries(top) : [];
  if (!entries.length) return null;
  return <section className="tr-top" aria-label="Today's top-ranked setups">
    <h2 className="tr-sub">Today&rsquo;s top-ranked setups</h2>
    <div className="tr-grid">{entries.map(([cls, items]) => <div key={cls} className="tr-card">
      <h3>{classNames[cls] ?? cls}</h3>
      <ol>{rows(items).map((x, i) => <li key={i}>
        <span className="tr-rank-name"><strong>{String(x.asset ?? "")}</strong><span className="tr-muted">{side(x.side)} · {String(x.timeframe ?? "")}</span></span>
        <span className="tr-score" title="Rank score, not a chance of winning">{Math.round(Number(x.score) || 0)}</span>
      </li>)}</ol>
    </div>)}</div>
    <p className="tr-empty">Last 24 hours, at least an hour old. Scores rank setups; they are not a chance of winning. Levels go to Premium and VIP in real time.</p>
  </section>;
}

/** What the filters turned away and how it went (27 Dec 2026). Aggregate only: no symbols or levels. */
function FilterCheck() {
  const [summary, setSummary] = useState<Row | null>(null);
  useEffect(() => {
    let off = false;
    void (async () => {
      try {
        const r = await client.GET("/api/v1/platform/public/filter-check");
        const body = record(r.data);
        if (!off && r.response.ok && body.available) setSummary(record(body.summary));
      } catch { /* optional panel */ }
    })();
    return () => { off = true; };
  }, []);
  if (!summary) return null;
  const decided = num(summary.target_first) + num(summary.stop_first);
  return <section className="tr-card tr-filter" aria-label="What our filters turned away">
    <h2>What our filters turned away</h2>
    <p>We checked {String(summary.checked ?? 0)} setups our filters rejected between {String(summary.from_days_ago)} and {String(summary.to_days_ago)} days ago against what price did next.
      {" "}{decided ? `${Math.round((num(summary.target_first) / decided) * 100)}% reached their target before their stop` : ""}, averaging <strong className={num(summary.avg_r) >= 0 ? "tr-up" : "tr-down"}>{signed(summary.avg_r)}</strong> per setup.
      {" "}{String(summary.gates_blocking_losers ?? 0)} of {String(summary.gates ?? 0)} filters are clearly blocking losing trades.</p>
    <p className="tr-empty">This is why some days bring few or no signals: we would rather send nothing than send these. Before fees.</p>
  </section>;
}

/** Public live track record (9 Nov 2026), the same data as /track_record in Telegram. */
export function TrackRecord() {
  const [data, setData] = useState<Row | null>(null);
  const [failed, setFailed] = useState(false);
  const [range, setRange] = useState<"7d" | "30d">("30d");
  useEffect(() => {
    let off = false;
    const load = async () => {
      try {
        const r = await client.GET("/api/v1/platform/public/track-record");
        if (off) return;
        if (r.response.ok && r.data) setData(record(r.data)); else setFailed(true);
      } catch { if (!off) setFailed(true); }
    };
    void load();
    const timer = window.setInterval(() => { void load(); }, 300000);
    return () => { off = true; window.clearInterval(timer); };
  }, []);
  if (failed && !data) return <p className="tr-empty">The record is unavailable right now. Please try again shortly.</p>;
  if (!data) return <p className="tr-empty">Loading the record…</p>;
  const windows = record(data.windows);
  const classes = rows(windows[range]);
  const recent = rows(data.recent);
  return <div className="tr-body">
    <DailyTop/>
    <div className="tr-tabs" role="tablist" aria-label="Period">
      {(["7d", "30d"] as const).map(key => <button key={key} type="button" role="tab" aria-selected={range === key}
        className={`ui-btn ui-btn--sm${range === key ? " ui-btn--primary" : ""}`} onClick={() => setRange(key)}>
        {key === "7d" ? "Last 7 days" : "Last 30 days"}</button>)}
    </div>
    <Overall classes={classes}/>
    {classes.length ? <div className="tr-grid">{classes.map(c => <section key={String(c.asset_class)} className="tr-card">
      <h2>{classNames[String(c.asset_class)] ?? String(c.asset_class)}</h2>
      <p className={`tr-big ${num(c.total_r) >= 0 ? "tr-up" : "tr-down"}`}>{signed(c.total_r)}</p>
      <Split c={c}/>
      <dl>
        <div><dt>Closed</dt><dd>{String(c.closed ?? 0)}</dd></div>
        <div><dt>Reached TP1</dt><dd>{String(c.reached_tp1 ?? 0)} ({percent(c.tp1_rate)})</dd></div>
        <div><dt>Stopped out</dt><dd>{String(c.stopped ?? 0)}</dd></div>
        <div><dt>Average</dt><dd>{signed(c.avg_r)}</dd></div>
      </dl>
    </section>)}</div> : <p className="tr-empty">No signal closed in this period.</p>}
    <FilterCheck/>
    <h2 className="tr-sub">Latest closed calls</h2>
    {recent.length ? <div className="tr-table-wrap"><table className="tr-table">
      <thead><tr><th scope="col">Instrument</th><th scope="col">Result</th><th scope="col">Side</th><th scope="col">Chart</th><th scope="col">Strategy</th><th scope="col">Closed</th></tr></thead>
      <tbody>{recent.map((r, i) => <tr key={i}>
        {/* Result second (22 Dec 2026): on phones the table scrolls and the last columns start off-screen. */}
        <th scope="row">{String(r.asset ?? "")}</th>
        <td><span className={`tr-pill ${Number(r.r) > 0 ? "is-up" : Number(r.r) < 0 ? "is-down" : ""}`}>{signed(r.r)}</span></td>
        <td>{side(r.direction)}</td><td>{String(r.timeframe ?? "")}</td>
        <td>{String(r.strategy ?? "")}</td>
        <td>{timeLabel(r.closed_at)}</td></tr>)}</tbody>
    </table></div> : <p className="tr-empty">No closed calls yet.</p>}
  </div>;
}
