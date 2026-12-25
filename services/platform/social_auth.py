"""Sign in with Google, Apple and Microsoft (OpenID Connect), 22 Dec 2026.

Authorization-code flow. Google and Microsoft also use PKCE; Apple relies on state, nonce and
its signed client secret. The state, nonce and PKCE verifier travel in a short-lived HMAC-signed
cookie bound to the browser that started the flow (login CSRF protection); the ID token's
signature is checked against the provider's published keys, with issuer, audience, expiry and
nonce. A provider is enabled only when its keys are configured:

* Google:    GOOGLE_OAUTH_CLIENT_ID, GOOGLE_OAUTH_CLIENT_SECRET
* Microsoft: MICROSOFT_OAUTH_CLIENT_ID, MICROSOFT_OAUTH_CLIENT_SECRET
* Apple:     APPLE_OAUTH_CLIENT_ID (the Services ID), APPLE_TEAM_ID, APPLE_KEY_ID,
             APPLE_PRIVATE_KEY (the .p8 key; literal "\\n" sequences are accepted)

Redirect URI to register with each provider: ``{site}/api/v1/platform/auth/oauth/{provider}/callback``.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

STATE_COOKIE = "sr_oauth"
STATE_TTL_SECONDS = 600
_JWKS_TTL_SECONDS = 3600
_JWKS_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}


class SocialAuthError(ValueError):
    """A sign-in attempt that must stop; the message is a short code safe to show in a URL."""


@dataclass(frozen=True)
class Provider:
    name: str
    label: str
    authorize_url: str
    token_url: str
    jwks_url: str
    scope: str
    pkce: bool
    trusted_email: bool  # the provider vouches for the address (safe to match existing accounts)
    form_post: bool = False


PROVIDERS: dict[str, Provider] = {
    "google": Provider("google", "Google", "https://accounts.google.com/o/oauth2/v2/auth",
                       "https://oauth2.googleapis.com/token", "https://www.googleapis.com/oauth2/v3/certs",
                       "openid email profile", pkce=True, trusted_email=True),
    "apple": Provider("apple", "Apple", "https://appleid.apple.com/auth/authorize",
                      "https://appleid.apple.com/auth/token", "https://appleid.apple.com/auth/keys",
                      "name email", pkce=False, trusted_email=True, form_post=True),
    # Microsoft's email claim is not verified for every tenant ("nOAuth"): never used to match accounts.
    "microsoft": Provider("microsoft", "Microsoft", "https://login.microsoftonline.com/common/oauth2/v2.0/authorize",
                          "https://login.microsoftonline.com/common/oauth2/v2.0/token",
                          "https://login.microsoftonline.com/common/discovery/v2.0/keys",
                          "openid email profile", pkce=True, trusted_email=False),
}


def _env(name: str) -> str:
    return str(os.getenv(name) or "").strip()


def client_id(provider: str) -> str:
    return _env(f"{provider.upper()}_OAUTH_CLIENT_ID")


def is_configured(provider: str) -> bool:
    if provider not in PROVIDERS or not client_id(provider):
        return False
    if provider == "apple":
        return all(_env(name) for name in ("APPLE_TEAM_ID", "APPLE_KEY_ID", "APPLE_PRIVATE_KEY"))
    return bool(_env(f"{provider.upper()}_OAUTH_CLIENT_SECRET"))


def configured_providers() -> list[dict[str, str]]:
    return [{"id": p.name, "label": p.label} for p in PROVIDERS.values() if is_configured(p.name)]


def redirect_uri(base_url: str, provider: str) -> str:
    return f"{base_url.rstrip('/')}/api/v1/platform/auth/oauth/{provider}/callback"


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


def _secret() -> bytes:
    from services.platform.identity import _auth_secret

    return hashlib.sha256(b"social-auth-state|" + _auth_secret()).digest()


def seal_state(data: dict[str, Any]) -> str:
    body = _b64url(json.dumps(data, separators=(",", ":"), sort_keys=True).encode())
    mac = _b64url(hmac.new(_secret(), body.encode(), hashlib.sha256).digest())
    return f"{body}.{mac}"


def open_state(cookie: str | None, *, now: float | None = None) -> dict[str, Any]:
    body, _, mac = str(cookie or "").partition(".")
    if not body or not mac:
        raise SocialAuthError("session_expired")
    expected = _b64url(hmac.new(_secret(), body.encode(), hashlib.sha256).digest())
    if not hmac.compare_digest(mac, expected):
        raise SocialAuthError("session_expired")
    data = json.loads(_b64url_decode(body))
    if float(data.get("exp") or 0) < (time.time() if now is None else now):
        raise SocialAuthError("session_expired")
    return data


def begin(provider: str, *, base_url: str, return_to: str, consent: bool, marketing: bool) -> tuple[str, str]:
    """Return (authorization URL, sealed state cookie value)."""
    spec = PROVIDERS.get(provider)
    if spec is None or not is_configured(provider):
        raise SocialAuthError("provider_unavailable")
    state, nonce, verifier = secrets.token_urlsafe(32), secrets.token_urlsafe(32), secrets.token_urlsafe(48)
    params = {
        "client_id": client_id(provider),
        "redirect_uri": redirect_uri(base_url, provider),
        "response_type": "code",
        "scope": spec.scope,
        "state": state,
        "nonce": nonce,
    }
    if spec.pkce:
        params["code_challenge"] = _b64url(hashlib.sha256(verifier.encode()).digest())
        params["code_challenge_method"] = "S256"
    if spec.form_post:
        params["response_mode"] = "form_post"
    if provider == "google":
        params["prompt"] = "select_account"
    if provider == "microsoft":
        params["prompt"] = "select_account"
    sealed = seal_state({
        "p": provider, "s": state, "n": nonce, "v": verifier if spec.pkce else "",
        "r": return_to, "c": bool(consent), "m": bool(marketing), "exp": time.time() + STATE_TTL_SECONDS,
    })
    return f"{spec.authorize_url}?{urlencode(params)}", sealed


def check_callback_state(provider: str, sealed: str | None, state: str | None) -> dict[str, Any]:
    data = open_state(sealed)
    if data.get("p") != provider or not state or not hmac.compare_digest(str(data.get("s")), str(state)):
        raise SocialAuthError("session_expired")
    return data


def apple_client_secret(*, now: int | None = None) -> str:
    """ES256 JWT Apple requires as the client secret (valid 5 minutes)."""
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    issued = int(time.time() if now is None else now)
    header = {"alg": "ES256", "kid": _env("APPLE_KEY_ID")}
    claims = {"iss": _env("APPLE_TEAM_ID"), "iat": issued, "exp": issued + 300,
              "aud": "https://appleid.apple.com", "sub": client_id("apple")}
    signing_input = (_b64url(json.dumps(header, separators=(",", ":")).encode()) + "."
                     + _b64url(json.dumps(claims, separators=(",", ":")).encode()))
    pem = _env("APPLE_PRIVATE_KEY").replace("\\n", "\n").encode()
    key = serialization.load_pem_private_key(pem, password=None)
    if not isinstance(key, ec.EllipticCurvePrivateKey):
        raise SocialAuthError("provider_misconfigured")
    r, s = decode_dss_signature(key.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256())))
    return signing_input + "." + _b64url(r.to_bytes(32, "big") + s.to_bytes(32, "big"))


async def exchange_code(provider: str, *, code: str, verifier: str, base_url: str,
                        http: Any | None = None) -> dict[str, Any]:
    import httpx

    spec = PROVIDERS[provider]
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri(base_url, provider),
            "client_id": client_id(provider)}
    form["client_secret"] = apple_client_secret() if provider == "apple" else _env(f"{provider.upper()}_OAUTH_CLIENT_SECRET")
    if spec.pkce:
        form["code_verifier"] = verifier
    client = http or httpx.AsyncClient(timeout=10.0)
    try:
        response = await client.post(spec.token_url, data=form, headers={"Accept": "application/json"})
    except Exception as exc:
        raise SocialAuthError("provider_unreachable") from exc
    finally:
        if http is None:
            await client.aclose()
    if response.status_code != 200:
        raise SocialAuthError("code_rejected")
    payload = response.json()
    if not isinstance(payload, dict) or not payload.get("id_token"):
        raise SocialAuthError("code_rejected")
    return payload


async def _jwks(provider: str, *, refresh: bool = False, http: Any | None = None) -> dict[str, Any]:
    import httpx

    url = PROVIDERS[provider].jwks_url
    cached = _JWKS_CACHE.get(url)
    if cached and not refresh and time.time() - cached[0] < _JWKS_TTL_SECONDS:
        return cached[1]
    client = http or httpx.AsyncClient(timeout=10.0)
    try:
        response = await client.get(url)
        keys = response.json()
    except Exception as exc:
        raise SocialAuthError("provider_unreachable") from exc
    finally:
        if http is None:
            await client.aclose()
    _JWKS_CACHE[url] = (time.time(), keys)
    return keys


def _verify_rs256(signing_input: bytes, signature: bytes, jwk: dict[str, Any]) -> bool:
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    if jwk.get("kty") != "RSA":
        return False
    numbers = rsa.RSAPublicNumbers(int.from_bytes(_b64url_decode(jwk["e"]), "big"),
                                   int.from_bytes(_b64url_decode(jwk["n"]), "big"))
    try:
        numbers.public_key().verify(signature, signing_input, padding.PKCS1v15(), hashes.SHA256())
        return True
    except InvalidSignature:
        return False


def _issuer_ok(provider: str, claims: dict[str, Any]) -> bool:
    issuer = str(claims.get("iss") or "")
    if provider == "google":
        return issuer in {"https://accounts.google.com", "accounts.google.com"}
    if provider == "apple":
        return issuer == "https://appleid.apple.com"
    tenant = str(claims.get("tid") or "")
    return bool(tenant) and issuer == f"https://login.microsoftonline.com/{tenant}/v2.0"


async def verify_id_token(provider: str, token: str, *, nonce: str, now: float | None = None,
                          http: Any | None = None) -> dict[str, Any]:
    try:
        header_b64, claims_b64, signature_b64 = token.split(".")
        header = json.loads(_b64url_decode(header_b64))
        claims = json.loads(_b64url_decode(claims_b64))
        signature = _b64url_decode(signature_b64)
    except Exception as exc:
        raise SocialAuthError("token_invalid") from exc
    if header.get("alg") != "RS256" or not header.get("kid"):
        raise SocialAuthError("token_invalid")
    signing_input = f"{header_b64}.{claims_b64}".encode()
    keys = await _jwks(provider, http=http)
    match = [k for k in keys.get("keys", []) if k.get("kid") == header["kid"]]
    if not match:  # keys rotate: refresh once
        keys = await _jwks(provider, refresh=True, http=http)
        match = [k for k in keys.get("keys", []) if k.get("kid") == header["kid"]]
    if not match or not _verify_rs256(signing_input, signature, match[0]):
        raise SocialAuthError("token_invalid")
    current = time.time() if now is None else now
    audience = claims.get("aud")
    audiences = audience if isinstance(audience, list) else [audience]
    if client_id(provider) not in audiences or not _issuer_ok(provider, claims):
        raise SocialAuthError("token_invalid")
    if float(claims.get("exp") or 0) < current - 60 or float(claims.get("iat") or 0) > current + 300:
        raise SocialAuthError("token_expired")
    if not nonce or not hmac.compare_digest(str(claims.get("nonce") or ""), nonce):
        raise SocialAuthError("token_invalid")
    if not claims.get("sub"):
        raise SocialAuthError("token_invalid")
    return claims


def profile_from_claims(provider: str, claims: dict[str, Any], apple_user: str | None = None) -> dict[str, Any]:
    """Subject, email, whether the provider vouches for it, and a display name."""
    email = str(claims.get("email") or claims.get("preferred_username") or "").strip().lower()
    verified_raw = claims.get("email_verified")
    verified = verified_raw is True or str(verified_raw).lower() == "true"
    name = str(claims.get("name") or "").strip()
    if provider == "apple" and apple_user:
        try:
            parsed = json.loads(apple_user)
            parts = parsed.get("name") or {}
            name = " ".join(str(parts.get(k) or "").strip() for k in ("firstName", "lastName")).strip()
        except Exception:
            name = ""
    if "@" not in email:
        email, verified = "", False
    return {
        "subject": str(claims["sub"])[:255],
        "email": email[:320],
        "email_trusted": bool(email) and verified and PROVIDERS[provider].trusted_email,
        "display_name": name[:160] or (email.split("@")[0] if email else PROVIDERS[provider].label + " user"),
    }


async def resolve_social_account(session: Any, provider: str, profile: dict[str, Any], *, consent: bool,
                                 marketing: bool, terms_version: str, ip_address: str | None = None) -> tuple[int, bool]:
    """Find, link or create the account for a verified provider identity; returns (user_id, created).

    * A known provider identity signs in to its account.
    * A provider that vouches for the email (Google, Apple) links to the account holding that
      email only when that account's email is already verified: an unverified account could
      have been registered by someone else in advance to capture the real owner's sign-in.
    * Microsoft's email is never used to match or claim an address.
    * A new account needs the same Terms, Privacy and age confirmations as email sign-up.
    """
    from sqlalchemy import text

    from services.platform.identity import record_security_event

    found = (await session.execute(text(
        "SELECT ai.user_id, ai.disabled_at FROM auth_identities ai WHERE ai.provider=:p AND ai.provider_subject_id=:s"
    ), {"p": provider, "s": profile["subject"]})).first()
    if found:
        if found[1] is not None:
            raise SocialAuthError("identity_disabled")
        await session.execute(text(
            "UPDATE auth_identities SET last_used_at=NOW() WHERE provider=:p AND provider_subject_id=:s"
        ), {"p": provider, "s": profile["subject"]})
        return int(found[0]), False

    email = profile.get("email") or ""
    metadata = json.dumps({"email": email, "email_trusted": bool(profile.get("email_trusted"))}, separators=(",", ":"))
    existing = None
    if email:
        existing = (await session.execute(text(
            "SELECT id, email_verified_at FROM users WHERE LOWER(primary_email)=:e"
        ), {"e": email})).first()
    if existing is not None:
        if not profile.get("email_trusted"):
            raise SocialAuthError("email_in_use")
        if existing[1] is None:
            raise SocialAuthError("verify_email_first")
        user_id = int(existing[0])
        await session.execute(text(
            "INSERT INTO auth_identities(identity_id,user_id,provider,provider_subject_id,verified,verified_at,metadata,last_used_at) "
            "VALUES(gen_random_uuid()::text,:uid,:p,:s,TRUE,NOW(),CAST(:m AS JSONB),NOW())"
        ), {"uid": user_id, "p": provider, "s": profile["subject"], "m": metadata})
        await record_security_event(session, user_id=user_id, event_type=f"{provider}_identity_linked",
                                    ip_address=ip_address, metadata={"provider": provider})
        return user_id, False

    if not consent:
        raise SocialAuthError("consent_required")
    trusted = bool(profile.get("email_trusted"))
    user_id = int((await session.execute(text(
        "INSERT INTO users(telegram_user_id,username,tier,primary_email,email_verified_at,display_name,public_user_id,"
        "account_status,onboarding_status,auto_renew,marketing_consent,privacy_consent_at,terms_version,terms_accepted_at,"
        "created_at,updated_at) VALUES(NULL,NULL,'free',:email,CASE WHEN :trusted THEN NOW() ELSE NULL END,:name,"
        "gen_random_uuid()::text,'active','started',FALSE,:marketing,NOW(),:tv,NOW(),NOW(),NOW()) RETURNING id"
    ), {"email": email if trusted else None, "trusted": trusted, "name": profile["display_name"],
        "marketing": bool(marketing), "tv": terms_version})).scalar_one())
    await session.execute(text(
        "INSERT INTO auth_identities(identity_id,user_id,provider,provider_subject_id,verified,verified_at,metadata,last_used_at) "
        "VALUES(gen_random_uuid()::text,:uid,:p,:s,TRUE,NOW(),CAST(:m AS JSONB),NOW())"
    ), {"uid": user_id, "p": provider, "s": profile["subject"], "m": metadata})
    await session.execute(text(
        "INSERT INTO user_acquisition(user_id,signup_channel,signup_origin,landing_path,client_type,metadata) "
        "VALUES(:uid,:ch,'web','/app','web',CAST(:m AS JSONB)) ON CONFLICT(user_id) DO NOTHING"
    ), {"uid": user_id, "ch": provider, "m": json.dumps({"age_eligibility_confirmed": True,
                                                         "age_eligibility_version": terms_version})})
    await record_security_event(session, user_id=user_id, event_type=f"{provider}_signup",
                                ip_address=ip_address, metadata={"provider": provider})
    return user_id, True


__all__ = [
    "PROVIDERS", "STATE_COOKIE", "STATE_TTL_SECONDS", "SocialAuthError", "apple_client_secret", "begin",
    "check_callback_state", "client_id", "configured_providers", "exchange_code", "is_configured",
    "open_state", "profile_from_claims", "redirect_uri", "resolve_social_account", "seal_state", "verify_id_token",
]
