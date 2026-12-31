"use client";

import { useEffect, useState } from "react";
import { socialStartUrl, type SocialProvider } from "../lib/social-auth";

/** Brand marks drawn inline (no third-party scripts, so the CSP stays strict). */
function Mark({ id }: { id: string }) {
  if (id === "google") return <svg aria-hidden="true" width="18" height="18" viewBox="0 0 48 48">
    <path fill="#FFC107" d="M43.6 20.5H42V20H24v8h11.3C33.7 32.7 29.3 36 24 36c-6.6 0-12-5.4-12-12s5.4-12 12-12c3.1 0 5.8 1.2 7.9 3l5.7-5.7C34 6.1 29.3 4 24 4 12.9 4 4 12.9 4 24s8.9 20 20 20 20-8.9 20-20c0-1.3-.1-2.4-.4-3.5z"/>
    <path fill="#FF3D00" d="m6.3 14.7 6.6 4.8C14.7 15.1 19 12 24 12c3.1 0 5.8 1.2 7.9 3l5.7-5.7C34 6.1 29.3 4 24 4 16.3 4 9.7 8.3 6.3 14.7z"/>
    <path fill="#4CAF50" d="M24 44c5.2 0 9.9-2 13.4-5.2l-6.2-5.2C29.2 35.1 26.7 36 24 36c-5.2 0-9.6-3.3-11.3-8l-6.5 5C9.5 39.6 16.2 44 24 44z"/>
    <path fill="#1976D2" d="M43.6 20.5H42V20H24v8h11.3c-.8 2.2-2.2 4.2-4.1 5.6l6.2 5.2C37 39.2 44 34 44 24c0-1.3-.1-2.4-.4-3.5z"/></svg>;
  if (id === "apple") return <svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24" fill="currentColor">
    <path d="M16.37 12.6c-.02-2.3 1.88-3.4 1.97-3.46-1.07-1.57-2.74-1.78-3.34-1.8-1.42-.15-2.77.84-3.5.84-.72 0-1.83-.82-3.01-.8-1.55.02-2.98.9-3.78 2.29-1.61 2.8-.41 6.94 1.16 9.21.77 1.11 1.68 2.36 2.88 2.31 1.16-.05 1.6-.75 3-.75s1.79.75 3.01.72c1.25-.02 2.04-1.13 2.8-2.25.88-1.29 1.24-2.54 1.26-2.6-.03-.01-2.42-.93-2.45-3.71zM14.08 5.85c.64-.78 1.07-1.85.95-2.93-.92.04-2.04.61-2.7 1.39-.59.69-1.11 1.79-.97 2.85 1.03.08 2.07-.52 2.72-1.31z"/></svg>;
  return <svg aria-hidden="true" width="18" height="18" viewBox="0 0 24 24">
    <path fill="#F25022" d="M2 2h9.5v9.5H2z"/><path fill="#7FBA00" d="M12.5 2H22v9.5h-9.5z"/>
    <path fill="#00A4EF" d="M2 12.5h9.5V22H2z"/><path fill="#FFB900" d="M12.5 12.5H22V22h-9.5z"/></svg>;
}

/**
 * "Continue with Google / Apple / Microsoft". Only providers the server has keys for are shown,
 * so nothing appears until they are configured. On Create account the agreements in the form
 * must be ticked first; they are carried through the provider round trip.
 */
export function SocialSignIn({ mode, returnTo, form, onBlocked }: {
  mode: "login" | "register"; returnTo: string; form: () => HTMLFormElement | null; onBlocked: (message: string) => void;
}) {
  const [providers, setProviders] = useState<SocialProvider[]>([]);
  useEffect(() => {
    let live = true;
    fetch("/api/v1/platform/auth/oauth/providers", { cache: "no-store" })
      .then(r => (r.ok ? r.json() : { providers: [] }))
      .then(body => { if (live && Array.isArray(body?.providers)) setProviders(body.providers); })
      .catch(() => {});
    return () => { live = false; };
  }, []);
  if (!providers.length) return null;

  function go(id: string) {
    const element = form();
    let marketing = false;
    if (mode === "register" && element) {
      const ticked = (name: string) => (element.elements.namedItem(name) as HTMLInputElement | null)?.checked === true;
      if (!["platform_terms_accepted", "privacy_acknowledged", "age_eligibility_confirmed"].every(ticked)) {
        onBlocked("Tick the three account agreements below first, then continue.");
        return;
      }
      marketing = ticked("marketing_consent");
    }
    window.location.assign(socialStartUrl(id, { mode, returnTo, marketing }));
  }

  return <div className="auth-social">
    {providers.map(p => <button key={p.id} type="button" className="ui-btn ui-btn--lg ui-btn--block auth-social-btn"
      onClick={() => go(p.id)}><Mark id={p.id}/> Continue with {p.label}</button>)}
    <p className="auth-or" role="separator"><span>or use your email</span></p>
  </div>;
}
