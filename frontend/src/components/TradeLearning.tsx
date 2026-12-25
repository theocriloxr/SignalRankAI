"use client";

import { useEffect, useState } from "react";
import client from "../lib/client";
import { Card } from "./ui/primitives";

type Review = { headline?: string; why?: string[]; improve?: string[]; text?: string };
type Lesson = { text?: string };
type Lessons = { resolved_trades?: number; generated_at?: string; lessons?: Lesson[]; harmful?: Lesson[]; text?: string };

function list(value: unknown): string[] {
  return Array.isArray(value) ? value.filter((v): v is string => typeof v === "string" && v.trim().length > 0) : [];
}

/** Why this signal worked or failed, from the lessons of every resolved trade. */
export function SignalReview({ signalId }: { signalId: string }) {
  const [review, setReview] = useState<Review | null>(null);
  useEffect(() => {
    let live = true;
    if (!signalId) return;
    client.GET("/api/v1/platform/signals/{signal_id}/review", { params: { path: { signal_id: signalId } } })
      .then((r) => { if (live && r.response.ok && r.data) setReview(r.data as Review); })
      .catch(() => undefined);
    return () => { live = false; };
  }, [signalId]);
  if (!review) return null;
  const why = list(review.why);
  const improve = list(review.improve);
  return <Card id="ws-review" title="Why it worked — or didn't"
    description="Measured against every resolved trade the bot has tracked. A context only counts when its effect survives a multiple-testing correction.">
    {review.headline && <p><strong>{review.headline}</strong></p>}
    {why.length > 0 && <p>Why: {why.join("; ")}.</p>}
    {improve.length > 0 && <p>Next time: {improve.join("; ")}.</p>}
  </Card>;
}

/** What the bot has learned across all trades; harmful contexts are now avoided automatically. */
export function LessonsPanel() {
  const [data, setData] = useState<Lessons | null>(null);
  useEffect(() => {
    let live = true;
    client.GET("/api/v1/platform/learning/lessons", {})
      .then((r) => { if (live && r.response.ok && r.data) setData(r.data as Lessons); })
      .catch(() => undefined);
    return () => { live = false; };
  }, []);
  if (!data) return null;
  const lessons = (Array.isArray(data.lessons) ? data.lessons : []).map((l) => l?.text).filter(Boolean) as string[];
  const avoided = (Array.isArray(data.harmful) ? data.harmful : []).map((l) => l?.text).filter(Boolean) as string[];
  return <Card id="ws-lessons" title="What the bot has learned"
    description={`From ${data.resolved_trades ?? 0} resolved trades, re-checked every few hours.`}>
    {lessons.length ? <ul>{lessons.slice(0, 8).map((t, i) => <li key={i}>{t}</li>)}</ul>
      : <p>No context has a statistically reliable effect yet.</p>}
    {avoided.length > 0 && <>
      <p><strong>Now avoided automatically</strong> (still tracked, so a lesson that stops being true drops out):</p>
      <ul>{avoided.slice(0, 5).map((t, i) => <li key={i}>{t}</li>)}</ul>
    </>}
  </Card>;
}

type ReplayOdds = { target_first?: number; stop_first?: number; neither?: number };
type ReplayHistory = { trials?: number; target?: number; stop?: number; neither?: number; average_r?: number | null };
type Replay = {
  available?: boolean; reason?: string; replays?: number; seed?: number; horizon_bars?: number;
  odds?: ReplayOdds; average_r?: number; history?: ReplayHistory; verdict?: string[];
};

function pct1(value: unknown): string {
  return typeof value === "number" && Number.isFinite(value) ? `${(value * 100).toFixed(1)}%` : "—";
}

/** Replay a delivered signal's plan from bars that closed before it (25 Dec 2026). Loaded on request. */
export function SignalReplay({ signalId }: { signalId: string }) {
  const [replay, setReplay] = useState<Replay | null>(null);
  const [busy, setBusy] = useState(false);
  if (!signalId) return null;
  async function run() {
    setBusy(true);
    try {
      const r = await client.GET("/api/v1/platform/signals/{signal_id}/replay", { params: { path: { signal_id: signalId } } });
      setReplay(r.response.ok && r.data ? (r.data as Replay) : { available: false, reason: "The replay is unavailable right now." });
    } catch {
      setReplay({ available: false, reason: "The replay is unavailable right now." });
    } finally {
      setBusy(false);
    }
  }
  const h = replay?.history;
  return <Card id="ws-replay" title="Replay this signal"
    description="Thousands of seeded replays from this market's own bars that closed before the signal: how often the first target came first, the stop came first, or neither before expiry. A simulation, not a prediction.">
    {!replay && <button type="button" className="ui-btn ui-btn--secondary" disabled={busy} onClick={() => void run()}>{busy ? "Replaying…" : "Run the replay"}</button>}
    {replay && replay.available === false && <p>{replay.reason ?? "Not enough past bars for a fair replay."}</p>}
    {replay?.available && <>
      <p>{(replay.replays ?? 0).toLocaleString()} replays over {replay.horizon_bars} bars (seed {replay.seed}): TP1 first {pct1(replay.odds?.target_first)}, stop first {pct1(replay.odds?.stop_first)}, neither {pct1(replay.odds?.neither)}. Average {typeof replay.average_r === "number" ? replay.average_r.toFixed(2) : "—"}R.</p>
      {list(replay.verdict).map((line, i) => <p key={i}>{i === 0 ? <strong>{line}</strong> : line}</p>)}
      {h && (h.trials ?? 0) > 0 && <p>Same distances from every past bar at this time of day: {h.trials} cases, {h.target} target, {h.stop} stop, {h.neither} neither.</p>}
    </>}
  </Card>;
}
