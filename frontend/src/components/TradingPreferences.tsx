"use client";

import { useRef, useState, type FormEvent } from "react";
import client from "../lib/client";
import { optimistic } from "../lib/optimistic";
import { display, finite, record, numberLabel, type Row } from "../lib/presentation";

function allowedValues(raw: unknown): string[] {
  if (!Array.isArray(raw)) return [];
  return Array.from(new Set(raw.filter((item): item is string =>
    typeof item === "string" && item.trim().length > 0)));
}

export function TradingPreferences({ data, onSaved }: { data: Row; onSaved: () => void }) {
  const prefs = record(data.preferences);
  const options = record(data.options);
  const policy = record(data.tier_policy);
  const allowedProfiles = allowedValues(options.trade_profiles);
  const allowedRiskProfiles = allowedValues(options.risk_profiles);
  const allowedClasses = allowedValues(options.asset_classes);
  const [profile, setProfile] = useState(display(prefs.trade_profile, "all"));
  const [risk, setRisk] = useState(display(prefs.risk_profile, "balanced"));
  const [score, setScore] = useState(String(finite(prefs.min_signal_score) ?? ""));
  const [daily, setDaily] = useState(String(finite(prefs.max_signals_per_day) ?? ""));
  const [classes, setClasses] = useState<string[]>(allowedValues(prefs.asset_classes));
  const [saving, setSaving] = useState(false);
  // Last values the server confirmed, restored if an optimistic save is refused (28 Dec 2026).
  const saved = useRef({profile, risk, score, daily, classes});
  const [result, setResult] = useState("");
  const [isError, setIsError] = useState(false);
  const floor = finite(policy.minimum_signal_score);
  const ceiling = finite(policy.daily_signal_limit);
  const supported = allowedProfiles.length > 0 && allowedRiskProfiles.length > 0 &&
    floor !== null && ceiling !== null && allowedClasses.length > 0;

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (saving || !supported) return;
    const minScore = Number(score), maxDaily = Number(daily);
    if (!Number.isFinite(minScore) || minScore < floor! || minScore > 100 ||
        !Number.isInteger(maxDaily) || maxDaily < 1 || maxDaily > ceiling! ||
        !allowedProfiles.includes(profile) || !allowedRiskProfiles.includes(risk) ||
        classes.length === 0 || classes.some(c => !allowedClasses.includes(c))) {
      setIsError(true);
      setResult("Pick values within your plan's limits.");
      return;
    }

    const before = saved.current;
    setSaving(true);
    await optimistic({
      apply: () => { setIsError(false); setResult("Saved."); },
      rollback: () => {
        setProfile(before.profile); setRisk(before.risk); setScore(before.score);
        setDaily(before.daily); setClasses(before.classes);
      },
      send: async () => {
        const response = await client.PUT("/api/v1/platform/trading-profile",{
          body:{
            trade_profile:profile,
            risk_profile:risk,
            min_signal_score:minScore,
            max_signals_per_day:maxDaily,
            asset_classes:classes,
          },
        });
        if (!response.response.ok || !response.data) return {ok:false, message:
          response.response.status===403?"One of these isn't on your plan, so we've put your settings back.":
          response.response.status===401?"Your session has expired. Sign in again.":"That didn't save, so we've put your settings back. Try again."};
        // The server may adjust values to the plan; show what it actually stored.
        const confirmed = record(response.data.preferences);
        const gotScore = finite(confirmed.min_signal_score);
        const gotDaily = finite(confirmed.max_signals_per_day);
        if (gotScore === null || gotDaily === null) {
          setIsError(true);
          setResult("Saved, but we couldn't read back your limits. Refresh to check.");
          return {ok:true};
        }
        const next = {profile: display(confirmed.trade_profile, profile), risk: display(confirmed.risk_profile, risk),
          score: String(gotScore), daily: String(gotDaily), classes: allowedValues(confirmed.asset_classes)};
        saved.current = next;
        setScore(next.score); setDaily(next.daily); setProfile(next.profile); setRisk(next.risk); setClasses(next.classes);
        return {ok:true};
      },
      onSuccess: onSaved,
      onFailure: message => { setIsError(true); setResult(message); },
    });
    setSaving(false);
  }

  return <section className="ui-card" aria-labelledby="sr-pref-title">
    
    <h2 id="sr-pref-title">Which signals you get</h2>
    <p>These only change which signals reach you. They don&rsquo;t change how signals are chosen.</p>
    <div className="ws-grid-2">
      <div className="ui-stat"><span>Lowest score</span><strong>{numberLabel(floor)}</strong><small>The lowest your plan allows</small></div>
      <div className="ui-stat"><span>Most signals a day</span><strong>{numberLabel(ceiling,0)}</strong><small>The most your plan allows</small></div>
    </div>
    {!supported&&<p className="ui-feedback ui-feedback--error" role="alert">We couldn&rsquo;t load your plan&rsquo;s limits, so changes are switched off for now. Refresh to try again.</p>}
    <form method="post" className="ui-form" onSubmit={save}>
      <div className="ui-form-grid">
        <label className="ui-field">Trading style
          <select className="ui-select" value={profile} onChange={event=>setProfile(event.target.value)} disabled={!supported||saving}>
            {allowedProfiles.map(value=><option key={value} value={value}>{value.replaceAll("_"," ").replace(/^./,c=>c.toUpperCase())}</option>)}
          </select>
        </label>
        <label className="ui-field">Risk style
          <select className="ui-select" value={risk} onChange={event=>setRisk(event.target.value)} disabled={!supported||saving}>
            {allowedRiskProfiles.map(value=><option key={value} value={value}>{value.replaceAll("_"," ").replace(/^./,c=>c.toUpperCase())}</option>)}
          </select>
        </label>
        <label className="ui-field">Minimum signal score
          <input className="ui-input" type="number" inputMode="decimal" min={floor??0} max={100} step="0.1" value={score}
            onChange={e=>setScore(e.target.value)} disabled={!supported||saving} required />
        </label>
        <label className="ui-field">Maximum signals per day
          <input className="ui-input" type="number" inputMode="numeric" min={1} max={ceiling??500} step={1} value={daily}
            onChange={e=>setDaily(e.target.value)} disabled={!supported||saving} required />
        </label>
      </div>
      <fieldset className="ui-fieldset" disabled={!supported||saving}>
        <legend>Markets</legend>
        <p>Pick at least one.</p>
        <div className="ui-check-row">{allowedClasses.map(c=><label className="ui-check" key={c}><input type="checkbox" checked={classes.includes(c)}
          onChange={e=>setClasses(current=>e.target.checked?[...current,c]:current.filter(x=>x!==c))}/><span>{c}</span></label>)}</div>
      </fieldset>
      <button type="submit" className="ui-btn ui-btn--primary" disabled={!supported||saving}>Save</button>
      {result&&<p className={isError?"ui-feedback ui-feedback--error":"ui-feedback"} role={isError?"alert":"status"}>{result}</p>}
    </form>
  </section>;
}
