/** Sign in with Google / Apple / Microsoft: URLs and messages (backend: services/platform/social_auth.py). */
export type SocialProvider = { id: string; label: string };

export function socialStartUrl(provider: string, options: { mode: "login" | "register"; returnTo: string; marketing?: boolean }): string {
  const params = new URLSearchParams({ intent: options.mode, next: options.returnTo || "/app" });
  if (options.mode === "register") { params.set("consent", "1"); params.set("marketing", options.marketing ? "1" : "0"); }
  return `/api/v1/platform/auth/oauth/${encodeURIComponent(provider)}/start?${params.toString()}`;
}

const SOCIAL_ERRORS: Record<string, string> = {
  consent_required: "No account uses that sign-in yet. Tick the agreements below to create one, then continue again.",
  verify_email_first: "An account with this email exists but its email isn't verified. Sign in with your password (or reset it) to finish, then you can use this sign-in.",
  email_in_use: "An account already uses this email. Sign in with your password first.",
  cancelled: "Sign-in was cancelled.",
  session_expired: "That sign-in took too long or started in another browser. Please try again.",
  identity_disabled: "This sign-in has been disabled for your account. Contact support.",
  account_unavailable: "This account is unavailable. Contact support.",
  provider_unavailable: "That sign-in option isn't available right now.",
};

export function socialErrorMessage(code: string | null): string {
  if (!code) return "";
  return SOCIAL_ERRORS[code] || "We couldn't finish signing you in with that provider. Please try again or use your email.";
}

/** An MFA challenge handed back in the URL fragment after a provider sign-in (never sent to servers). */
export function mfaTokenFromHash(hash: string): string {
  const match = /^#mfa=([A-Za-z0-9_\-.]{16,512})$/.exec(hash || "");
  return match ? match[1] : "";
}
