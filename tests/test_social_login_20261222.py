"""Sign in with Google / Apple / Microsoft (22 Dec 2026)."""
from __future__ import annotations

import asyncio
import base64
import json
import os
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import pytest

from services.platform import social_auth as sa

_PG_DSN = os.getenv("SIGNALRANK_TEST_PG_DSN", "")


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


class _Keys:
    def __init__(self) -> None:
        from cryptography.hazmat.primitives.asymmetric import rsa

        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        numbers = self.key.public_key().public_numbers()
        self.jwks = {"keys": [{"kty": "RSA", "kid": "k1", "alg": "RS256",
                               "n": _b64(numbers.n.to_bytes(256, "big")), "e": _b64(numbers.e.to_bytes(3, "big"))}]}

    def token(self, claims: dict, *, kid: str = "k1", alg: str = "RS256") -> str:
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import padding

        head = _b64(json.dumps({"alg": alg, "kid": kid}).encode())
        body = _b64(json.dumps(claims).encode())
        sig = self.key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
        return f"{head}.{body}.{_b64(sig)}"


@pytest.fixture()
def google(monkeypatch):
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "client-123")
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "s" * 24)
    monkeypatch.setenv("PLATFORM_AUTH_SECRET", "x" * 48)
    keys = _Keys()
    sa._JWKS_CACHE[sa.PROVIDERS["google"].jwks_url] = (time.time(), keys.jwks)
    yield keys
    sa._JWKS_CACHE.clear()


def _claims(**over):
    now = time.time()
    base = {"iss": "https://accounts.google.com", "aud": "client-123", "sub": "g-1", "iat": now, "exp": now + 600,
            "nonce": "n1", "email": "Person@Example.com", "email_verified": True, "name": "Pat Person"}
    base.update(over)
    return base


def test_providers_switch_on_only_with_keys(monkeypatch):
    for name in ("GOOGLE_OAUTH_CLIENT_ID", "GOOGLE_OAUTH_CLIENT_SECRET", "APPLE_OAUTH_CLIENT_ID", "APPLE_TEAM_ID",
                 "APPLE_KEY_ID", "APPLE_PRIVATE_KEY", "MICROSOFT_OAUTH_CLIENT_ID", "MICROSOFT_OAUTH_CLIENT_SECRET"):
        monkeypatch.delenv(name, raising=False)
    assert sa.configured_providers() == []
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "id")
    assert sa.configured_providers() == []  # secret missing
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_SECRET", "secret")
    monkeypatch.setenv("APPLE_OAUTH_CLIENT_ID", "com.example.web")
    assert [p["id"] for p in sa.configured_providers()] == ["google"]  # Apple needs team, key id and key
    with pytest.raises(sa.SocialAuthError):
        sa.begin("apple", base_url="https://x", return_to="/app", consent=False, marketing=False)
    with pytest.raises(sa.SocialAuthError):
        sa.begin("github", base_url="https://x", return_to="/app", consent=False, marketing=False)


def test_begin_uses_pkce_and_signed_state(google):
    url, sealed = sa.begin("google", base_url="https://site.example", return_to="/app/signals", consent=True,
                           marketing=False)
    query = parse_qs(urlsplit(url).query)
    assert url.startswith("https://accounts.google.com/")
    assert query["redirect_uri"] == ["https://site.example/api/v1/platform/auth/oauth/google/callback"]
    assert query["code_challenge_method"] == ["S256"] and query["nonce"] and query["state"]
    data = sa.check_callback_state("google", sealed, query["state"][0])
    assert data["r"] == "/app/signals" and data["c"] is True and data["v"]
    with pytest.raises(sa.SocialAuthError):  # another browser's or a forged state
        sa.check_callback_state("google", sealed, "other")
    with pytest.raises(sa.SocialAuthError):
        sa.check_callback_state("apple", sealed, query["state"][0])
    body, _, mac = sealed.partition(".")
    tampered = _b64(json.dumps({**data, "c": True, "r": "//evil"}).encode()) + "." + mac
    with pytest.raises(sa.SocialAuthError):
        sa.open_state(tampered)
    with pytest.raises(sa.SocialAuthError):
        sa.open_state(sealed, now=time.time() + sa.STATE_TTL_SECONDS + 5)


def test_id_token_checks(google):
    verify = lambda tok, nonce="n1": asyncio.run(sa.verify_id_token("google", tok, nonce=nonce))  # noqa: E731
    assert verify(google.token(_claims()))["sub"] == "g-1"
    for bad in (_claims(aud="someone-else"), _claims(iss="https://evil.example"), _claims(exp=time.time() - 3600),
                _claims(nonce="replayed"), _claims(sub="")):
        with pytest.raises(sa.SocialAuthError):
            verify(google.token(bad))
    with pytest.raises(sa.SocialAuthError):  # algorithm confusion
        verify(google.token(_claims(), alg="HS256"))
    other = _Keys()  # signed by a key the provider never published
    sa._JWKS_CACHE[sa.PROVIDERS["google"].jwks_url] = (time.time(), google.jwks)

    class _NoRefresh:
        async def get(self, url):
            class R:
                def json(self_inner):
                    return google.jwks
            return R()

    with pytest.raises(sa.SocialAuthError):
        asyncio.run(sa.verify_id_token("google", other.token(_claims()), nonce="n1", http=_NoRefresh()))
    with pytest.raises(sa.SocialAuthError):
        verify("not.a.jwt")


def test_profiles_and_email_trust():
    g = sa.profile_from_claims("google", _claims())
    assert g == {"subject": "g-1", "email": "person@example.com", "email_trusted": True, "display_name": "Pat Person"}
    assert sa.profile_from_claims("google", _claims(email_verified=False))["email_trusted"] is False
    apple = sa.profile_from_claims("apple", {"sub": "a-1", "email": "x@privaterelay.appleid.com",
                                             "email_verified": "true"},
                                   json.dumps({"name": {"firstName": "Ada", "lastName": "L"}}))
    assert apple["email_trusted"] is True and apple["display_name"] == "Ada L"
    ms = sa.profile_from_claims("microsoft", {"sub": "m-1", "email": "ceo@bank.example", "email_verified": True})
    assert ms["email_trusted"] is False  # Microsoft's email claim is never trusted to match accounts


def test_apple_client_secret_is_es256(monkeypatch):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()).decode()
    monkeypatch.setenv("APPLE_PRIVATE_KEY", pem.replace("\n", "\\n"))
    monkeypatch.setenv("APPLE_TEAM_ID", "TEAM123456")
    monkeypatch.setenv("APPLE_KEY_ID", "KEY1234567")
    monkeypatch.setenv("APPLE_OAUTH_CLIENT_ID", "com.example.web")
    token = sa.apple_client_secret(now=1_800_000_000)
    head, body, sig = token.split(".")
    pad = lambda v: v + "=" * (-len(v) % 4)  # noqa: E731
    assert json.loads(base64.urlsafe_b64decode(pad(head))) == {"alg": "ES256", "kid": "KEY1234567"}
    claims = json.loads(base64.urlsafe_b64decode(pad(body)))
    assert claims["iss"] == "TEAM123456" and claims["sub"] == "com.example.web" and claims["exp"] - claims["iat"] == 300
    assert len(base64.urlsafe_b64decode(pad(sig))) == 64


def test_callback_post_is_exempt_from_csrf_but_nothing_else():
    import inspect

    import web.app as webapp

    source = inspect.getsource(webapp.platform_csrf_middleware)
    assert '"/api/v1/platform/auth/oauth/"' in source and '.endswith("/callback")' in source


def test_return_path_is_local_only():
    from web.platform_api import _oauth_safe_next

    assert _oauth_safe_next("/app/signals?x=1") == "/app/signals?x=1"
    for bad in ("https://evil.example", "//evil.example", "/\\evil.example", "", None, "javascript:alert(1)"):
        assert _oauth_safe_next(bad) == "/app"


@pytest.mark.skipif(not _PG_DSN, reason="set SIGNALRANK_TEST_PG_DSN to an owned scratch PostgreSQL at head")
def test_full_google_flow_on_postgres(monkeypatch, google):
    """Start -> provider -> callback signs in; account matching refuses the unsafe cases."""
    from fastapi.testclient import TestClient
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from db.session import _normalize_database_url

    url = _normalize_database_url(_PG_DSN, async_driver=True)
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setenv("APP_BASE_URL", "https://testserver")
    for key in ("GENERAL_API_RATE_LIMIT_PER_MINUTE", "APP_API_RATE_LIMIT_PER_MINUTE", "APP_AUTH_RATE_LIMIT_PER_MINUTE"):
        monkeypatch.setenv(key, "100000")
    tag = uuid4().hex[:8]
    state: dict = {}

    async def fake_exchange(provider, *, code, verifier, base_url, http=None):
        assert provider == "google" and code == "good-code" and verifier
        assert base_url == "https://testserver"
        return {"id_token": google.token(_claims(sub=state["sub"], nonce=state["nonce"], email=state["email"],
                                                 email_verified=state.get("verified", True)))}

    monkeypatch.setattr(sa, "exchange_code", fake_exchange)

    async def sql(statement, params=None):
        engine = create_async_engine(url)
        try:
            async with engine.begin() as conn:
                return (await conn.execute(text(statement), params or {})).all() if statement.lstrip().upper().startswith("SELECT") else await conn.execute(text(statement), params or {})
        finally:
            await engine.dispose()

    from web.app import app

    def run(client, *, intent="login", consent=0, sub, email, verified=True):
        start = client.get(f"/api/v1/platform/auth/oauth/google/start?intent={intent}&consent={consent}&next=/app/signals",
                           follow_redirects=False)
        assert start.status_code == 303, start.text
        cookie = start.headers["set-cookie"]
        assert "HttpOnly" in cookie and "Path=/api/v1/platform/auth/oauth" in cookie
        q = parse_qs(urlsplit(start.headers["location"]).query)
        state.update(sub=sub, email=email, verified=verified, nonce=q["nonce"][0])
        return client.get(f"/api/v1/platform/auth/oauth/google/callback?code=good-code&state={q['state'][0]}",
                          follow_redirects=False)

    with TestClient(app, base_url="https://testserver") as client:
        # 1. New person signing in without having accepted the terms: sent to Create account.
        res = run(client, sub=f"new-{tag}", email=f"new-{tag}@example.com")
        assert res.status_code == 303 and res.headers["location"].endswith("oauth_error=consent_required")
        # 2. With consent: account created, email verified, signed in, lands where they were going.
        res = run(client, intent="register", consent=1, sub=f"new-{tag}", email=f"new-{tag}@example.com")
        assert res.headers["location"] == "/app/signals", res.headers["location"]
        assert "sr_access=" in res.headers.get("set-cookie", "")
        me = client.get("/api/v1/platform/me")
        assert me.status_code == 200 and me.json()["user"]["primary_email"] == f"new-{tag}@example.com"
        client.cookies.clear()
        # 3. Same Google account again: signs in to the same account, no new one.
        res = run(client, sub=f"new-{tag}", email=f"new-{tag}@example.com")
        assert res.headers["location"] == "/app/signals"
        rows = asyncio.run(sql("SELECT COUNT(*) FROM users WHERE primary_email=:e", {"e": f"new-{tag}@example.com"}))
        assert rows[0][0] == 1
        client.cookies.clear()
        # 4. A forged callback (no state cookie from this browser) is refused.
        assert "oauth_error=session_expired" in client.get(
            "/api/v1/platform/auth/oauth/google/callback?code=good-code&state=abc", follow_redirects=False
        ).headers["location"]

        # 5. Pre-registered, unverified email/password account: never linked (pre-hijack defence).
        victim = f"victim-{tag}@example.com"
        reg = client.post("/api/v1/platform/auth/register", json={
            "email": victim, "password": "Sq!uatter-Pass-99", "client_type": "web", "platform_terms_accepted": True,
            "privacy_acknowledged": True, "age_eligibility_confirmed": True}, headers={"origin": "https://testserver"})
        assert reg.status_code == 201, reg.text
        client.cookies.clear()
        res = run(client, sub=f"victim-{tag}", email=victim)
        assert res.headers["location"].endswith("oauth_error=verify_email_first")
        # 6. Once that email is verified, the Google account links to it.
        asyncio.run(sql("UPDATE users SET email_verified_at=NOW() WHERE primary_email=:e", {"e": victim}))
        res = run(client, sub=f"victim-{tag}", email=victim)
        assert res.headers["location"] == "/app/signals"
        linked = asyncio.run(sql("SELECT COUNT(*) FROM auth_identities ai JOIN users u ON u.id=ai.user_id "
                                 "WHERE u.primary_email=:e AND ai.provider='google'", {"e": victim}))
        assert linked[0][0] == 1
        client.cookies.clear()
        # 7. Google says the email is NOT verified: it can't claim an existing account.
        res = run(client, sub=f"other-{tag}", email=victim, verified=False)
        assert res.headers["location"].endswith("oauth_error=email_in_use")


def test_owner_diagnostics_include_full_readiness(monkeypatch):
    """24 Dec 2026: owners can read the readyz detail from the signed-in diagnostics page."""
    import sys
    import types

    import pytest as _pytest
    from fastapi import HTTPException

    import web.platform_api as api

    fake = types.ModuleType("railway_main")

    async def _readyz_endpoint(response):
        return {"status": "ready", "checks": {"signal_funnel": {"ok": True, "by_class": {"crypto": {"issued": 0}}}}}

    fake._readyz_endpoint = _readyz_endpoint
    monkeypatch.setitem(sys.modules, "railway_main", fake)
    monkeypatch.setattr(api, "_platform_operator_authority", lambda user: "OWNER")
    out = asyncio.run(api.operator_diagnostics(user={"id": 1}))
    assert out["readiness"]["checks"]["signal_funnel"]["by_class"]["crypto"]["issued"] == 0
    monkeypatch.setattr(api, "_platform_operator_authority", lambda user: None)
    with _pytest.raises(HTTPException) as refused:
        asyncio.run(api.operator_diagnostics(user={"id": 2}))
    assert refused.value.status_code == 403
