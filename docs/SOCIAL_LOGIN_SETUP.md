# Sign in with Google, Apple and Microsoft

Code: `services/platform/social_auth.py`, routes in `web/platform_api.py` (`/api/v1/platform/auth/oauth/...`),
buttons in `frontend/src/components/SocialSignIn.tsx`. Each button appears on the sign-in and Create account
pages only once that provider's keys are set on the server; nothing else needs deploying.

Callback URLs to register (replace the host if `APP_BASE_URL` differs):

| Provider  | Redirect / Return URL |
|-----------|------------------------|
| Google    | `https://www.signalrank.criloxsolutions.com/api/v1/platform/auth/oauth/google/callback` |
| Apple     | `https://www.signalrank.criloxsolutions.com/api/v1/platform/auth/oauth/apple/callback` |
| Microsoft | `https://www.signalrank.criloxsolutions.com/api/v1/platform/auth/oauth/microsoft/callback` |

Server keys (set with `sudo sr env-set NAME`, hidden prompt):

* Google: `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET`
* Microsoft: `MICROSOFT_OAUTH_CLIENT_ID`, `MICROSOFT_OAUTH_CLIENT_SECRET`
* Apple: `APPLE_OAUTH_CLIENT_ID` (the Services ID), `APPLE_TEAM_ID`, `APPLE_KEY_ID`, `APPLE_PRIVATE_KEY`
  (the whole .p8 file; `\n` for line breaks is accepted)

## Security design

* Authorization-code flow; PKCE (Google, Microsoft); state + nonce in a signed, 10-minute, HttpOnly cookie
  bound to the browser that started (stops login CSRF and code injection).
* ID token signature checked against the provider's published keys (RS256 only), plus issuer, audience,
  expiry and nonce.
* Accounts: a known provider identity signs in to its account. Google/Apple verified emails link to an
  existing account only if that account's email is already verified (an unverified account may have been
  pre-registered by someone else). Microsoft's email claim is never used to match or claim an address.
* New accounts need the same Terms, Privacy and age confirmations as email sign-up; Google/Apple emails
  start verified.
* Two-step verification still applies: the code is asked for after the provider sign-in.
* Every link and sign-up is written to the security event log.
