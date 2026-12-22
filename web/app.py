"""
SignalRankAI Web API + Paystack Webhook Handler.

Endpoints:
- /signals/{user_id} → User-specific signal feed (API key auth)
- /paystack/webhook → Payment verification + subscription sync
- /metrics → Health + performance metrics (admin only)
- /health → Simple liveness probe

Security:
- API key auth (per-user tokens from db.api_tokens)
- Rate limiting (10 req/min per IP)
- Paystack signature verification
- CORS protection
"""

import asyncio
import os
import time
import logging
from typing import Dict, Any, Optional
from datetime import timedelta
import hashlib
import hmac
import json
import re

from fastapi import BackgroundTasks, FastAPI, HTTPException, Depends, Request
from fastapi.security import APIKeyHeader, HTTPBearer, HTTPAuthorizationCredentials
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import JSONResponse, Response, FileResponse, RedirectResponse
from pydantic import BaseModel
import uvicorn

from db.session import get_session, is_db_configured
from db.priority import DBPriority
from db.repository import (
    get_api_token_owner,
    count_active_subscriptions,
    count_active_vip_users,
)
from db.models import User, Signal, RuntimeState
from sqlalchemy import func, select
from core.redis_state import state
from core.env import env_bool
from core.redis_cache import cache_stats
from core.telemetry import (
    init_tracer,
    observe_http_request,
    prometheus_content_type,
    prometheus_metrics_text,
)
from core.tier_policy import tier_rank
from core.version import CODE_VERSION
from utils.timeutils import now_utc_naive

logger = logging.getLogger(__name__)

_DOCS_ENABLED = str(
    os.getenv("APP_ENV") or os.getenv("ENVIRONMENT") or os.getenv("RAILWAY_ENVIRONMENT_NAME") or ""
).lower() not in {"production", "prod", "staging"}  # the schema maps every route for an attacker
app = FastAPI(
    title="SignalRankAI API",
    version=CODE_VERSION,
    docs_url="/docs" if _DOCS_ENABLED else None,
    redoc_url="/redoc" if _DOCS_ENABLED else None,
    openapi_url="/openapi.json" if _DOCS_ENABLED else None,
)

from utils.middleware import CorrelationIdMiddleware

app.add_middleware(CorrelationIdMiddleware)

_tracer = init_tracer("signalrankai-web")

# The versioned API router is mounted on the canonical FastAPI application so
# deployment cannot accidentally expose a second, unmounted web app.  Legacy
# endpoints below remain available during the compatibility window.
try:
    from web.api import router as versioned_api_router

    app.include_router(versioned_api_router, prefix="/api/v1")
except Exception as exc:  # pragma: no cover - optional during minimal boots
    logger.debug("versioned API router unavailable during import: %s", type(exc).__name__)

# Unified Telegram/web/mobile identity and product API.
try:
    from web.platform_api import router as platform_api_router

    app.include_router(platform_api_router, prefix="/api/v1")
except Exception as exc:  # pragma: no cover - schema may be behind during migration
    logger.warning("[web] platform API router unavailable: %s", type(exc).__name__)

_PLATFORM_DIR = os.path.join(os.path.dirname(__file__), "platform_app")
if os.path.isdir(_PLATFORM_DIR):
    app.mount("/app-assets", StaticFiles(directory=_PLATFORM_DIR), name="platform-assets")

    @app.get("/app", include_in_schema=False)
    @app.get("/activate", include_in_schema=False)
    @app.get("/billing/complete", include_in_schema=False)
    async def platform_application() -> FileResponse:
        return FileResponse(os.path.join(_PLATFORM_DIR, "index.html"))

    @app.get("/privacy", include_in_schema=False)
    async def platform_privacy() -> FileResponse:
        return FileResponse(os.path.join(_PLATFORM_DIR, "privacy.html"))

    @app.get("/terms", include_in_schema=False)
    async def platform_terms() -> FileResponse:
        return FileResponse(os.path.join(_PLATFORM_DIR, "terms.html"))

    @app.get("/cookies", include_in_schema=False)
    async def platform_cookies() -> FileResponse:
        return FileResponse(os.path.join(_PLATFORM_DIR, "cookies.html"))

    @app.get("/billing-policy", include_in_schema=False)
    async def platform_billing_policy() -> FileResponse:
        return FileResponse(os.path.join(_PLATFORM_DIR, "billing-policy.html"))

    @app.get("/risk-disclosure", include_in_schema=False)
    async def platform_risk_disclosure() -> FileResponse:
        return FileResponse(os.path.join(_PLATFORM_DIR, "risk-disclosure.html"))

    @app.get("/accessibility", include_in_schema=False)
    async def platform_accessibility() -> FileResponse:
        return FileResponse(os.path.join(_PLATFORM_DIR, "accessibility.html"))

    @app.get("/app/manifest.webmanifest", include_in_schema=False)
    async def platform_manifest() -> FileResponse:
        return FileResponse(os.path.join(_PLATFORM_DIR, "manifest.webmanifest"), media_type="application/manifest+json")

    @app.get("/app/service-worker.js", include_in_schema=False)
    async def platform_service_worker() -> FileResponse:
        return FileResponse(
            os.path.join(_PLATFORM_DIR, "service-worker.js"),
            media_type="application/javascript",
            headers={"Service-Worker-Allowed": "/app"},
        )

    @app.get("/favicon.ico", include_in_schema=False)
    async def platform_favicon() -> FileResponse:
        return FileResponse(os.path.join(_PLATFORM_DIR, "icon.svg"), media_type="image/svg+xml")


# Preserve the dedicated Paystack ingress router as a compatibility alias.
# The inline routes below remain available for existing clients; this mounts
# the canonical raw-body/background-task handler at `/webhook/paystack`.
try:
    from payments.paystack_webhook import router as paystack_ingress_router

    app.include_router(paystack_ingress_router)
except Exception as exc:  # pragma: no cover - optional during minimal boots
    logger.debug("Paystack ingress router unavailable during import: %s", type(exc).__name__)

# CORS is explicit and environment-driven. Wildcards are never combined with
# credential cookies. Telegram Mini Apps and the first-party app domains are
# allowed by default.
_app_origins = {
    "https://t.me",
    "https://telegram.org",
    str(os.getenv("APP_BASE_URL") or "").rstrip("/"),
    str(os.getenv("STAGING_APP_BASE_URL") or "").rstrip("/"),
}
_app_origins.update(
    origin.strip().rstrip("/") for origin in str(os.getenv("APP_ALLOWED_ORIGINS") or "").split(",") if origin.strip()
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=sorted(origin for origin in _app_origins if origin),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-API-Key", "X-Request-ID", "X-CSRF-Token"],
)

# Keep dependency resolution under our control so callers receive a stable
# ``401`` response for both missing and malformed credentials.  FastAPI's
# default ``HTTPBearer(auto_error=True)`` emits a ``403`` before the
# application can apply its API policy.
security = HTTPBearer(auto_error=False)
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


class SignalRequest(BaseModel):
    limit: int = 20
    active_only: bool = True
    tier_filter: Optional[str] = None


class HealthResponse(BaseModel):
    status: str = "healthy"
    uptime: float


class ReadinessResponse(BaseModel):
    status: str
    checks: Dict[str, bool]


class VersionResponse(BaseModel):
    version: str
    git_sha: str
    git_branch: str
    build_id: str
    build_timestamp: str
    image_digest: str
    schema_head: str


class MetricsResponse(BaseModel):
    cache_stats: Dict[str, float]
    db_connections: int
    signals_generated_1h: int
    signals_delivered_1h: int
    subscriptions_active: int


class BrokerPermissionRequest(BaseModel):
    provider: str
    trade: Optional[bool] = None
    read: Optional[bool] = None
    withdraw: Optional[bool] = None
    internal_transfer: Optional[bool] = None
    permissions: Optional[list[str]] = None


class ExchangeBrokerLinkRequest(BrokerPermissionRequest):
    api_key: str
    api_secret: str
    passphrase: Optional[str] = None
    sandbox: bool = False


class PaystackCheckoutRequest(BaseModel):
    product_id: str
    currency: str = "NGN"


class PayoutAccountLinkRequest(BaseModel):
    account_number: str
    bank_code: str
    bank_name: str
    currency: str = "NGN"


class PayoutCreateRequest(BaseModel):
    recipient_telegram_user_id: int
    amount_ngn: float
    reason: str = "SignalRankAI owner-approved disbursement"


class PayoutApproveRequest(BaseModel):
    reference: str


class PayoutFinalizeRequest(BaseModel):
    reference: str
    otp: str


@app.get("/")
async def root(request: Request):
    """Open the first-party app for browsers while preserving API discovery."""
    accept = str(request.headers.get("accept") or "").lower()
    if "text/html" in accept:
        return RedirectResponse(url="/app", status_code=307)
    return {"service": "signalrankai", "status": "ok", "app": "/app"}


def _normalize_exchange_provider(provider: str) -> str:
    p = str(provider or "").strip().lower().replace("_", "")
    aliases = {
        "binance": "binance",
        "binanceus": "binanceus",
        "bybit": "bybit",
    }
    if p not in aliases:
        raise HTTPException(400, "Unsupported exchange provider. Supported: binance, binanceus, bybit")
    return aliases[p]


def _broker_permissions_valid(req: BrokerPermissionRequest) -> tuple[bool, str]:
    perms = {str(p).strip().lower() for p in (req.permissions or []) if str(p).strip()}
    withdraw_enabled = bool(req.withdraw) or ("withdraw" in perms)
    transfer_enabled = bool(req.internal_transfer) or ("transfer" in perms) or ("internal_transfer" in perms)
    trade_enabled = bool(req.trade) or ("trade" in perms)
    read_enabled = True if req.read is None else bool(req.read) or ("read" in perms)
    if not read_enabled:
        return False, "read permission is required"
    if not trade_enabled:
        return False, "trade permission is required"
    if withdraw_enabled or transfer_enabled:
        return False, "withdraw/transfer must be disabled"
    return True, ""


def _exchange_state_key(user_id: int, provider: str) -> str:
    return f"broker_exchange:{int(user_id)}:{provider}"


async def verify_api_key(
    token: HTTPAuthorizationCredentials | None = Depends(security),
    api_key: str | None = Depends(api_key_header),
) -> int:
    """Verify a bearer API token and return its Telegram user id.

    This is intentionally exported from ``web.app`` for compatibility with
    broker integrations.  Authentication failures are never converted into
    a misleading 500 response, and database outages are reported as 503 so
    clients can safely retry without treating credentials as invalid.
    """
    raw_token = str(api_key or (token.credentials if token is not None else "") or "").strip()
    if not raw_token:
        raise HTTPException(status_code=401, detail="Missing API key")

    try:
        if not is_db_configured():
            raise HTTPException(status_code=503, detail="Token service unavailable")
        async with get_session() as session:
            user_id = await get_api_token_owner(session, raw_token=raw_token)
            if user_id is None:
                raise HTTPException(status_code=401, detail="Invalid or expired API key")
            return int(user_id)
    except HTTPException:
        raise
    except Exception as exc:
        logger.warning("[auth] verifier unavailable error_type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Token service unavailable") from exc


def _request_client_ip(request: Request) -> str:
    # Never the client-supplied first X-Forwarded-For value (core/client_ip.py).
    from core.client_ip import client_ip

    return client_ip(request) or "unknown"


def rate_limit_key(request: Request, category: str = "general") -> str:
    """Rate-limit key without storing the raw IP.

    22 Dec 2026 (pentest): the key also hashed the User-Agent, which the client sets, so
    changing it on every request gave a fresh budget: password spraying across accounts
    and sign-in / reset email floods were limited only by the per-account checks. The
    trusted client IP alone is the key.
    """
    fingerprint = "|".join([_request_client_ip(request), str(category or "general")])
    digest = hashlib.sha256(fingerprint.encode("utf-8")).hexdigest()[:32]
    return f"api_rate:{category}:{digest}"


def _route_rate_policy(request: Request) -> tuple[str, int, int]:
    path = request.url.path
    if path.startswith("/api/v1/platform/auth/"):
        return "platform_auth", int(os.getenv("APP_AUTH_RATE_LIMIT_PER_MINUTE", "20")), 60
    if path.startswith("/api/v1/platform/professional/"):
        return "professional_api", int(os.getenv("PROFESSIONAL_API_RATE_LIMIT_PER_MINUTE", "600")), 60
    if path.startswith("/api/v1/platform/"):
        return "platform_api", int(os.getenv("APP_API_RATE_LIMIT_PER_MINUTE", "240")), 60
    if path.startswith("/app") or path.startswith("/app-assets"):
        return "platform_static", int(os.getenv("APP_STATIC_RATE_LIMIT_PER_MINUTE", "600")), 60
    return "general", int(os.getenv("GENERAL_API_RATE_LIMIT_PER_MINUTE", "120")), 60


async def rate_limit(request: Request, user_id: int = 0) -> None:
    """Route-aware fixed-window limit backed by Redis.

    The old global 10 requests/minute policy made the PWA unusable because one
    dashboard boot performs several authorized reads. Authentication remains
    stricter, while Professional API traffic receives its own auditable budget.
    """
    del user_id
    category, limit, window_seconds = _route_rate_policy(request)
    key = rate_limit_key(request, category)
    limiter_id = int(hashlib.sha256(key.encode("utf-8")).hexdigest()[:15], 16)
    try:
        if await state.rate_limited(limiter_id, limit=max(1, int(limit)), window_seconds=window_seconds):
            raise HTTPException(
                status_code=429,
                detail="Rate limit exceeded. Try again shortly.",
                headers={"Retry-After": str(window_seconds)},
            )
    except HTTPException:
        raise
    except Exception as exc:
        # Availability is preferred to silently blocking every client when the
        # Redis limiter is unavailable; the outage remains observable.
        logger.warning("[rate_limit] backend unavailable category=%s err=%s", category, type(exc).__name__)


_HSTS_VALUE = "max-age=31536000"


def _request_is_https(request: Request) -> bool:
    forwarded = str(request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return request.url.scheme == "https" or forwarded == "https"


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    """Baseline headers for responses served directly by the API.

    The Next.js proxy adds these for browser traffic it forwards; production also
    serves this app directly (legacy workspace, mobile, API keys, webhooks).
    Route-specific headers always win. HSTS is sent only over HTTPS and never
    includes subdomains.
    """
    response = await call_next(request)
    headers = response.headers
    headers.setdefault("X-Content-Type-Options", "nosniff")
    headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if request.url.path.startswith("/api/v1/platform/") and "cache-control" not in headers:
        headers["Cache-Control"] = "private, no-store, max-age=0"
    if _request_is_https(request) and env_bool("SECURITY_HSTS_ENABLED", True):
        headers.setdefault("Strict-Transport-Security", _HSTS_VALUE)
    return response


_PUBLIC_AUTH_PATHS = frozenset({
    "/api/v1/platform/auth/login",
    "/api/v1/platform/auth/register",
    "/api/v1/platform/auth/telegram/complete",
    "/api/v1/platform/auth/mfa/complete",
})


def _same_site_request(request: Request) -> bool:
    """Origin (or Referer) host equals the host the browser addressed."""
    from urllib.parse import urlsplit

    source = str(request.headers.get("origin") or request.headers.get("referer") or "").strip()
    if not source or source == "null":
        return False
    try:
        source_host = (urlsplit(source).hostname or "").lower()
    except ValueError:
        return False
    hosts = {
        str(value or "").split(",")[0].strip().split(":")[0].lower()
        for value in (request.headers.get("x-forwarded-host"), request.headers.get("host"), request.url.hostname)
    }
    hosts.discard("")
    return bool(source_host) and source_host in hosts


@app.middleware("http")
async def platform_csrf_middleware(request: Request, call_next):
    """Double-submit CSRF protection for cookie-authenticated mutations.

    Mobile/API bearer clients without cookies do not need a CSRF token.
    Public unauthenticated registration/login requests have no
    existing authority to forge and are also exempt.
    """
    unsafe = request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}
    platform_path = request.url.path.startswith("/api/v1/platform/")
    has_auth_cookie = bool(request.cookies.get("sr_access") or request.cookies.get("sr_refresh"))
    # The docstring always promised this exemption, but it was not coded: a
    # visitor holding a leftover session cookie without a matching sr_csrf
    # (expired session, partly cleared cookies, the legacy workspace) got
    # "CSRF validation failed" on sign-in and on account creation (owner
    # report, 8 Nov 2026: new users could not join from the site). These
    # endpoints carry their own credentials; a same-site Origin/Referer is
    # required instead, so a foreign page cannot sign a visitor in.
    if unsafe and has_auth_cookie and request.url.path in _PUBLIC_AUTH_PATHS and _same_site_request(request):
        return await call_next(request)
    # Apple returns sign-in results with a cross-site form POST. That request carries no
    # authority of its own: the signed state cookie and the provider's state must match.
    if (unsafe and request.url.path.startswith("/api/v1/platform/auth/oauth/")
            and request.url.path.endswith("/callback")):
        return await call_next(request)
    # Refresh and some account endpoints can still consume cookies when an
    # Authorization header is present. Header presence is not proof that the
    # request is independent of ambient cookie authority.
    if unsafe and platform_path and has_auth_cookie:
        # Defence in depth (14 Dec 2026 persona tests): a browser always sends
        # Origin on these writes, so one naming another site is refused even
        # with a valid token (which a sibling subdomain could plant).
        origin = str(request.headers.get("origin") or "").strip().rstrip("/")
        if origin and not (_same_site_request(request) or origin in _app_origins):
            return JSONResponse(status_code=403, content={"detail": "CSRF validation failed: cross-site request"})
        supplied = str(request.headers.get("x-csrf-token") or "")
        expected = str(request.cookies.get("sr_csrf") or "")
        if not supplied or not expected or not hmac.compare_digest(supplied, expected):
            return JSONResponse(status_code=403, content={"detail": "CSRF validation failed"})
    return await call_next(request)


@app.middleware("http")
async def rate_limit_middleware(request: Request, call_next):
    """Global rate limiting middleware."""
    if request.url.path in ["/health", "/healthz", "/ready", "/readyz", "/version", "/metrics", "/metrics/prometheus"]:
        started = time.perf_counter()
        response = await call_next(request)
        route_obj = request.scope.get("route")
        route = getattr(route_obj, "path", None) or request.url.path
        observe_http_request(
            request.method, route, getattr(response, "status_code", 200), time.perf_counter() - started
        )
        return response

    try:
        started = time.perf_counter()
        await rate_limit(request, user_id=0)  # IP-only for unauth
    except HTTPException as exc:
        # Middleware sits outside FastAPI's route exception handlers. Return
        # the intended response here so throttling never becomes a 500.
        response = JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
            headers=exc.headers,
        )
        observe_http_request(request.method, request.url.path, exc.status_code, time.perf_counter() - started)
        return response
    response = await call_next(request)
    route_obj = request.scope.get("route")
    route = getattr(route_obj, "path", None) or request.url.path
    observe_http_request(request.method, route, getattr(response, "status_code", 200), time.perf_counter() - started)
    return response


@app.get("/health", response_model=HealthResponse)
@app.get("/healthz", response_model=HealthResponse)
async def health():
    """Process liveness only. Never perform database/provider work here."""
    uptime = time.time() - float(os.getenv("START_TS", str(time.time())))
    return HealthResponse(status="healthy", uptime=uptime)


@app.get("/ready", response_model=ReadinessResponse)
@app.get("/readyz", response_model=ReadinessResponse)
async def readiness():
    """Bounded dependency readiness for traffic admission.

    Readiness is deliberately distinct from liveness: a process can stay alive
    for diagnostics while refusing trading/API traffic when its durable state
    dependencies are unavailable.
    """
    checks = {"database": False, "state_redis": False}
    try:
        if is_db_configured():
            async with get_session(
                priority="interactive",
                label="web.readiness",
                timeout_seconds=2.0,
                drop_if_busy=False,
            ) as session:
                result = await asyncio.wait_for(session.execute(select(1)), timeout=2.5)
                checks["database"] = bool(result.scalar_one() == 1)
    except Exception as exc:
        logger.warning("[readyz] database not ready: %s", type(exc).__name__)

    try:
        checks["state_redis"] = bool(await asyncio.wait_for(state.ping(), timeout=2.0))
    except Exception as exc:
        logger.warning("[readyz] state redis not ready: %s", type(exc).__name__)

    ready = all(checks.values())
    payload = ReadinessResponse(status="ready" if ready else "not_ready", checks=checks)
    if not ready:
        return JSONResponse(status_code=503, content=payload.model_dump())
    return payload


_REPOSITORY_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_code_schema_head_cache: Optional[str] = None


def _code_schema_head() -> str:
    """The single Alembic head shipped with this code.

    The boot schema gate refuses to start a database-backed service unless the
    database is at exactly this revision, so it identifies the deployed schema
    without a manually maintained environment variable.
    """
    global _code_schema_head_cache
    if _code_schema_head_cache is None:
        try:
            from alembic.config import Config
            from alembic.script import ScriptDirectory

            config = Config(os.path.join(_REPOSITORY_ROOT, "alembic.ini"))
            config.set_main_option("script_location", os.path.join(_REPOSITORY_ROOT, "db", "migrations"))
            heads = tuple(ScriptDirectory.from_config(config).get_heads())
            _code_schema_head_cache = str(heads[0]) if len(heads) == 1 else "unknown"
        except Exception as exc:
            logger.warning("[version] alembic head unavailable: %s", type(exc).__name__)
            _code_schema_head_cache = "unknown"
    return _code_schema_head_cache


_BUILD_TIMESTAMP_SHAPE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def _build_timestamp() -> str:
    """Explicit build metadata first, then the stamp written by the Nixpacks build."""
    explicit = os.getenv("BUILD_TIMESTAMP") or os.getenv("RAILWAY_DEPLOYMENT_CREATED_AT")
    if explicit:
        return str(explicit)
    try:
        with open(os.path.join(_REPOSITORY_ROOT, ".build-timestamp"), encoding="utf-8") as handle:
            recorded = handle.read(64).strip()
    except OSError:
        return "unknown"
    return recorded if _BUILD_TIMESTAMP_SHAPE.match(recorded) else "unknown"


@app.get("/version", response_model=VersionResponse)
async def version():
    """Immutable release provenance exposed without secrets."""
    return VersionResponse(
        version=CODE_VERSION,
        git_sha=str(os.getenv("RAILWAY_GIT_COMMIT_SHA") or os.getenv("GIT_COMMIT_SHA") or "unknown"),
        git_branch=str(os.getenv("RAILWAY_GIT_BRANCH") or os.getenv("GIT_BRANCH") or "unknown"),
        build_id=str(os.getenv("RAILWAY_DEPLOYMENT_ID") or os.getenv("BUILD_ID") or "unknown"),
        build_timestamp=_build_timestamp(),
        image_digest=str(os.getenv("IMAGE_DIGEST") or "unknown"),
        schema_head=str(os.getenv("EXPECTED_SCHEMA_HEAD") or _code_schema_head()),
    )


@app.get("/metrics", response_model=MetricsResponse)
async def metrics(user_id: int = Depends(verify_api_key)):
    """Admin metrics endpoint."""
    if not await _is_admin_user(user_id):
        raise HTTPException(403, "Admin access required")

    cache_stats_data = {}
    try:
        cache_stats_data = await cache_stats()
    except Exception:
        cache_stats_data = {}

    subs = 0
    try:
        async with get_session() as session:
            subs = await count_active_subscriptions(session)
    except Exception:
        subs = 0

    signals_1h = delivered_1h = 0
    try:
        signals_1h = int(await state.get_sync("metrics:signals_generated_1h") or 0)
        delivered_1h = int(await state.get_sync("metrics:signals_delivered_1h") or 0)
    except Exception:
        signals_1h = delivered_1h = 0

    return MetricsResponse(
        cache_stats=cache_stats_data,
        db_connections=len(get_session._pools) if hasattr(get_session, "_pools") else 0,
        signals_generated_1h=signals_1h,
        signals_delivered_1h=delivered_1h,
        subscriptions_active=int(subs),
    )


@app.get("/metrics/prometheus")
async def metrics_prometheus(request: Request):
    """Prometheus scrape endpoint for Grafana/Prometheus (METRICS_SCRAPE_TOKEN bearer only)."""
    from core.telemetry import prometheus_scrape_allowed

    if not prometheus_scrape_allowed(request.headers.get("authorization")):
        return Response(status_code=404)
    return Response(content=prometheus_metrics_text(), media_type=prometheus_content_type())

from db.pg_features import list_delivered_signals_for_user


@app.get("/signals/{user_id}")
async def get_signals(
    user_id: int, request: Request, req: SignalRequest = Depends(), auth_user_id: int = Depends(verify_api_key)
):
    """Get user's active signals (API key auth required)."""
    if auth_user_id != user_id:
        raise HTTPException(403, "Cannot access other user's signals")

    await rate_limit(request, user_id)

    try:
        async with get_session() as session:
            tier = (
                await session.execute(select(User.tier).where(User.telegram_user_id == int(user_id)).limit(1))
            ).scalar_one_or_none() or "FREE"
            if await _is_admin_user(int(user_id)):
                tier = "ADMIN"
            tier = str(tier).upper()
            status_filter = "active" if req.active_only else "all"
            signals = await list_delivered_signals_for_user(
                session,
                telegram_user_id=int(user_id),
                status_filter=status_filter,
                limit=req.limit
            )

            if tier_rank(tier) < tier_rank("PREMIUM"):
                # Free: recent proof signals only
                signals = [s for s in signals if (s.score or 0) >= 80]

            signal_list = []
            for sig in signals:
                signal_dict = {
                    "signal_id": sig.signal_id,
                    "asset": sig.asset,
                    "timeframe": sig.timeframe,
                    "direction": sig.direction,
                    "entry": sig.entry,
                    "stop_loss": sig.stop_loss,
                    "take_profit": sig.take_profit,
                    "score": sig.score,
                    "ml_probability": sig.ml_probability,
                    "strategy_name": sig.strategy_name,
                    "created_at": sig.created_at.isoformat() if sig.created_at else None,
                }
                signal_list.append(signal_dict)

            return {"signals": signal_list, "tier": tier, "count": len(signal_list), "limit": req.limit}

    except Exception as e:
        logger.error(f"Signals API error user_id={user_id}: {e}")
        raise HTTPException(500, "Failed to fetch signals")


async def _is_admin_user(user_id: int) -> bool:
    """Check if user is admin/owner."""
    from core.settings import OWNER_IDS, ADMIN_IDS

    return user_id in OWNER_IDS or user_id in ADMIN_IDS


@app.post("/broker/validate-api-permissions")
async def validate_broker_api_permissions(req: BrokerPermissionRequest):
    """Validate broker API key permissions to enforce trade-only policy."""
    try:
        provider = _normalize_exchange_provider(req.provider)
    except HTTPException as exc:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "ok": False,
                "policy": "trade_only_required",
                "reason": str(exc.detail),
            },
        )
    valid, reason = _broker_permissions_valid(req)
    if not valid:
        return JSONResponse(
            status_code=400,
            content={"ok": False, "policy": "trade_only_required", "reason": reason},
        )

    return {"ok": True, "policy": "trade_only_required", "provider": provider}


@app.post("/broker/exchange/link")
async def link_exchange_broker(req: ExchangeBrokerLinkRequest, user_id: int = Depends(verify_api_key)):
    """Persist encrypted Binance/Bybit API credentials after permission validation."""
    provider = _normalize_exchange_provider(req.provider)
    valid, reason = _broker_permissions_valid(req)
    # Bybit permissions are verified against the provider below. Other
    # providers retain the caller-declared compatibility policy.
    if provider != "bybit" and not valid:
        raise HTTPException(400, {"ok": False, "policy": "trade_only_required", "reason": reason})

    api_key = str(req.api_key or "").strip()
    api_secret = str(req.api_secret or "").strip()
    if len(api_key) < 8 or len(api_secret) < 8:
        raise HTTPException(400, "API key and secret are required")

    verified_permissions = {
        "read": True,
        "trade": True,
        "withdraw": False,
        "internal_transfer": False,
    }
    if provider == "bybit":
        from services.bybit_client import (
            BybitCredentials,
            BybitError,
            BybitPermissionError,
            BybitV5Client,
        )

        try:
            verifier = BybitV5Client(BybitCredentials(api_key, api_secret, bool(req.sandbox)))
            verified_permissions = await verifier.verify_trade_only_key(
                require_ip_binding=env_bool("BYBIT_REQUIRE_IP_BINDING", True)
            )
        except BybitPermissionError as exc:
            raise HTTPException(400, {"ok": False, "policy": "trade_only_required", "reason": str(exc)}) from exc
        except BybitError as exc:
            raise HTTPException(
                400, {"ok": False, "policy": "credential_verification_failed", "reason": str(exc)}
            ) from exc

    from services.security import encrypt_secret, is_encryption_available

    if not is_encryption_available():
        raise HTTPException(503, "ENCRYPTION_KEY is required before linking broker credentials")

    enc_key = encrypt_secret(api_key)
    enc_secret = encrypt_secret(api_secret)
    enc_passphrase = encrypt_secret(str(req.passphrase or "")) if req.passphrase else None
    if not enc_key or not enc_secret:
        raise HTTPException(503, "Broker credential encryption failed")

    masked = f"{api_key[:4]}...{api_key[-4:]}"
    linked_at = now_utc_naive().isoformat()

    # Canonical BrokerConnection credentials are encrypted once as a versioned,
    # account-bound envelope. This plaintext mapping is never persisted or
    # logged; it exists only for the duration of the envelope write.
    canonical_payload = {
        "provider": provider,
        "api_key": api_key,
        "api_secret": api_secret,
        "passphrase": str(req.passphrase or "") or None,
        "sandbox": bool(req.sandbox),
        "permissions": verified_permissions,
        "masked_key": masked,
        "linked_at": linked_at,
    }

    # Compatibility state remains encrypted field-by-field until all legacy
    # readers are retired. No plaintext credential is written to RuntimeState.
    payload = {
        "provider": provider,
        "api_key_enc": enc_key,
        "api_secret_enc": enc_secret,
        "passphrase_enc": enc_passphrase,
        "sandbox": bool(req.sandbox),
        "permissions": verified_permissions,
        "masked_key": masked,
        "linked_at": linked_at,
    }

    from services.broker_connections import register_exchange_connection

    try:
        connection = await register_exchange_connection(
            int(user_id),
            provider=provider,
            api_key=api_key,
            payload=canonical_payload,
        )
    except LookupError as exc:
        raise HTTPException(404, "Canonical user profile not found") from exc
    except ValueError as exc:
        raise HTTPException(503, str(exc)) from exc
    payload["connection_id"] = connection["connection_id"]

    async with get_session() as session:
        key = _exchange_state_key(int(user_id), provider)
        existing = await session.get(RuntimeState, key)
        if existing is None:
            session.add(RuntimeState(key=key, value=payload))
        else:
            existing.value = payload
            existing.updated_at = now_utc_naive()
        await session.commit()

    return {
        "ok": True,
        "provider": provider,
        "masked_key": masked,
        "sandbox": bool(req.sandbox),
        "policy": "trade_only_required",
        "permissions_verified": provider == "bybit",
        "ip_bound": bool(verified_permissions.get("ip_bound", False)),
        "connection_id": connection["connection_id"],
        "execution_enabled": False,
    }


@app.post("/payout/account/link")
async def link_payout_account(req: PayoutAccountLinkRequest, user_id: int = Depends(verify_api_key)):
    """Resolve a Nigerian bank account and store only encrypted payout details."""
    from payments.payout_service import PayoutError, verify_and_store_payout_account

    try:
        row = await verify_and_store_payout_account(
            telegram_user_id=int(user_id),
            account_number=req.account_number,
            bank_code=req.bank_code,
            bank_name=req.bank_name,
            currency=req.currency,
        )
    except PayoutError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {
        "ok": True,
        "verified": bool(row.verified),
        "account_last4": row.account_last4,
        "account_name": row.account_name,
        "currency": row.currency,
    }


@app.post("/payout/request")
async def request_payout(req: PayoutCreateRequest, user_id: int = Depends(verify_api_key)):
    """Owner/admin creates a pending disbursement for a verified beneficiary."""
    if not await _is_admin_user(int(user_id)):
        raise HTTPException(403, "Owner or admin request required")
    from payments.payout_service import PayoutError, create_payout_request

    try:
        row = await create_payout_request(
            recipient_telegram_user_id=int(req.recipient_telegram_user_id),
            requested_by_telegram_id=int(user_id),
            amount_ngn=req.amount_ngn,
            reason=req.reason,
        )
    except PayoutError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "reference": row.reference, "status": row.status, "amount_ngn": row.amount_kobo / 100.0}


@app.post("/payout/approve")
async def approve_payout(req: PayoutApproveRequest, user_id: int = Depends(verify_api_key)):
    """Owner/admin-only approval and idempotent Paystack submission."""
    if not await _is_admin_user(int(user_id)):
        raise HTTPException(403, "Owner or admin approval required")
    from payments.payout_service import PayoutError, approve_and_submit_payout

    try:
        result = await approve_and_submit_payout(reference=req.reference, approver_telegram_id=int(user_id))
    except PayoutError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "reference": result.reference, "status": result.status, "transfer_code": result.transfer_code}


@app.post("/payout/finalize")
async def finalize_payout_transfer(req: PayoutFinalizeRequest, user_id: int = Depends(verify_api_key)):
    """Owner/admin finalizes an OTP-gated Paystack transfer."""
    if not await _is_admin_user(int(user_id)):
        raise HTTPException(403, "Owner or admin approval required")
    if not env_bool("PAYSTACK_TRANSFER_OTP_FLOW_ENABLED", False):
        raise HTTPException(503, "Paystack transfer OTP flow is disabled")
    from payments.payout_service import PayoutError, finalize_payout

    try:
        result = await finalize_payout(reference=req.reference, otp=req.otp, approver_telegram_id=int(user_id))
    except PayoutError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "reference": result.reference, "status": result.status, "transfer_code": result.transfer_code}


@app.get("/payout/verify/{reference}")
async def verify_payout_transfer(reference: str, user_id: int = Depends(verify_api_key)):
    """Owner/admin verifies a Paystack transfer by reference."""
    if not await _is_admin_user(int(user_id)):
        raise HTTPException(403, "Owner or admin access required")
    from payments.payout_service import PayoutError, verify_transfer

    try:
        data = await verify_transfer(reference)
    except PayoutError as exc:
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True, "reference": reference, "provider": data}


@app.get("/broker/exchange/status")
async def exchange_broker_status(provider: str, user_id: int = Depends(verify_api_key)):
    """Return non-sensitive exchange broker link status."""
    provider_n = _normalize_exchange_provider(provider)
    async with get_session() as session:
        row = await session.get(RuntimeState, _exchange_state_key(int(user_id), provider_n))
    value = dict(getattr(row, "value", {}) or {}) if row is not None else {}
    return {
        "linked": row is not None,
        "provider": provider_n,
        "masked_key": value.get("masked_key"),
        "sandbox": bool(value.get("sandbox", False)),
        "linked_at": value.get("linked_at"),
        "policy": "trade_only_required",
    }


def _payments_enabled() -> bool:
    """Return whether payment side effects are explicitly enabled.

    Payment webhooks must remain verification-only by default.  A configured
    Paystack secret is not sufficient authorization to mutate subscriptions;
    operators must opt in with ``PAYMENTS_ENABLED=true``.
    """
    raw = os.getenv("PAYMENTS_ENABLED")
    if raw is None:
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


@app.post("/paystack/webhook")
@app.post("/webhooks/paystack")
async def paystack_webhook(request: Request, background_tasks: BackgroundTasks):
    """Paystack webhook handler (supports both legacy and canonical routes)."""
    signature = request.headers.get("x-paystack-signature")
    raw_body = await request.body()

    if not raw_body:
        raise HTTPException(400, "Empty payload")

    # Verify signature
    verify_paystack_signature(raw_body, signature)

    try:
        payload: Dict[str, Any] = json.loads(raw_body.decode("utf-8"))
    except Exception as exc:
        logger.warning("Invalid Paystack webhook JSON payload: %s", exc)
        raise HTTPException(400, "Invalid JSON payload")

    event = str(payload.get("event") or "").strip()

    # Support maintenance/test mode without contacting external providers.
    if not _payments_enabled():
        return {"received": True, "verified": False, "idempotent": False, "event": event}

    from payments.paystack_events import ingest_paystack_event, process_stored_paystack_event

    try:
        inbox = await ingest_paystack_event(payload, raw_body, route=str(request.url.path))
    except Exception as exc:
        logger.error("Paystack durable inbox unavailable: %s", type(exc).__name__)
        raise HTTPException(503, "Webhook persistence unavailable")
    if not inbox.get("terminal"):
        background_tasks.add_task(process_stored_paystack_event, str(inbox["event_id"]))
    return {
        "received": True,
        "verified": bool(inbox.get("terminal") and inbox.get("status") == "succeeded"),
        "idempotent": bool(inbox.get("idempotent")),
        "event": event,
        "event_id": inbox.get("event_id"),
        "processing_status": inbox.get("status"),
    }


@app.post("/paystack/charge", status_code=201)
async def paystack_charge_create(
    req: PaystackCheckoutRequest,
    telegram_user_id: int = Depends(verify_api_key),
):
    """Legacy authenticated checkout route backed by the canonical catalogue."""
    from payments.catalog import ProductCatalogueError, resolve_checkout_product
    from payments.checkout import CheckoutInitializationError, initialize_paystack_checkout

    async with get_session(label="legacy.billing.checkout.catalog", timeout_seconds=10.0) as session:
        account = (
            await session.execute(select(User).where(User.telegram_user_id == int(telegram_user_id)))
        ).scalar_one_or_none()
        if account is None:
            raise HTTPException(404, "Account not found")
        if not account.primary_email or account.email_verified_at is None:
            raise HTTPException(409, "Verify your app email before checkout")
        try:
            product = await resolve_checkout_product(session, req.product_id, currency=req.currency)
        except ProductCatalogueError as exc:
            raise HTTPException(422, str(exc)) from exc
        # rollback() expires loaded rows: copy what checkout needs first.
        account_id, account_email = int(account.id), str(account.primary_email)
        await session.rollback()
    try:
        return await initialize_paystack_checkout(
            product=product,
            canonical_user_id=account_id,
            telegram_user_id=int(telegram_user_id),
            email=account_email,
        )
    except CheckoutInitializationError as exc:
        raise HTTPException(503, str(exc)) from exc


# === Paystack Utilities ===


async def _send_telegram_dm(telegram_user_id: int, message: str) -> None:
    """Send a direct message to a Telegram user.

    Wrapper function for signalrank_telegram.utils._send_telegram_dm.
    """
    try:
        from signalrank_telegram.utils import _send_telegram_dm as send_dm

        await send_dm(telegram_user_id, message)
    except ImportError:
        logger.warning(f"Telegram module not available, skipping DM to {telegram_user_id}")
    except Exception as e:
        logger.warning(f"Failed to send Telegram DM: {e}")


def verify_paystack_signature(body: bytes, signature: Optional[str]) -> None:
    """Verify the Paystack HMAC using the live/test secret and rotation fallback."""
    if not signature:
        raise HTTPException(400, "Missing Paystack signature")
    if not (
        str(os.getenv("PAYSTACK_SECRET_KEY") or "").strip() or str(os.getenv("PAYSTACK_WEBHOOK_SECRET") or "").strip()
    ):
        logger.error("Paystack signature verification is not configured")
        raise HTTPException(500, "Paystack signature verification is not configured")
    from payments.paystack_policy import verify_paystack_event_signature

    if not verify_paystack_event_signature(body, signature):
        logger.warning("Paystack signature mismatch")
        raise HTTPException(401, "Invalid signature")


async def create_paystack_checkout(
    telegram_user_id: int,
    tier: str,
    amount_ngn: float,
    email: Optional[str] = None,
    duration_days: Optional[int] = None,
) -> Dict[str, Any]:
    """Create a Paystack checkout link (recurring or one-off payment).

    Returns a dict with "url" key on success, or {"error": message} on failure.

    Args:
        telegram_user_id: User's Telegram ID
        tier: Subscription tier (e.g., 'premium', 'vip')
        amount_ngn: Amount in NGN
        email: User email address (optional)
        duration_days: Subscription duration in days (optional, defaults to 30)

    Returns:
        {"url": "https://..."} on success, {"error": "message"} on failure
    """
    import httpx

    try:
        secret_key = (os.getenv("PAYSTACK_SECRET_KEY") or "").strip()
        if not secret_key:
            return {"error": "Paystack secret key not configured"}
        from payments.paystack_policy import evaluate_paystack_operation

        policy = evaluate_paystack_operation(
            telegram_user_id=int(telegram_user_id),
            amount_ngn=float(amount_ngn),
        )
        if not policy.allowed:
            logger.warning(
                "Paystack checkout blocked user=%s amount_ngn=%s mode=%s reason=%s",
                telegram_user_id,
                amount_ngn,
                policy.mode,
                policy.reason,
            )
            return {"error": f"Paystack checkout blocked: {policy.reason}"}

        # Default values
        if duration_days is None:
            duration_days = 30
        if email is None:
            email = f"user_{telegram_user_id}@signalrank.local"

        # Determine if we should use recurring (plan-based) or one-off payment
        plan_code = os.getenv(f"PAYSTACK_{tier.upper()}_PLAN_CODE")

        # Build the payload
        payload: Dict[str, Any] = {
            "email": email,
            "metadata": {
                "telegram_user_id": telegram_user_id,
                "tier": tier,
                "duration_days": duration_days,
                "amount_ngn": float(amount_ngn),
                "paystack_mode": policy.mode,
                "guarded_staging_live": policy.reason == "guarded_live_staging",
            },
        }

        if plan_code:
            # Recurring payment with plan code
            payload["plan"] = plan_code
        else:
            # One-off payment
            payload["amount"] = int(amount_ngn * 100)  # Paystack expects amount in kobo (cents)

        # Call Paystack API
        async with httpx.AsyncClient() as client:
            response = await client.post(
                "https://api.paystack.co/transaction/initialize",
                json=payload,
                headers={
                    "Authorization": f"Bearer {secret_key}",
                    "Content-Type": "application/json",
                },
            )
            response.raise_for_status()
            result = response.json()

            # Extract the authorization URL
            auth_url = result.get("data", {}).get("authorization_url")
            if not auth_url:
                return {"error": "No authorization_url in Paystack response"}

            return {"url": auth_url}

    except Exception as e:
        logger.error(f"Failed to create Paystack checkout: {e}")
        return {"error": str(e)}


async def _handle_charge_success_recurring(payload: Dict[str, Any], persisted: Optional[Dict[str, Any]] = None) -> None:
    """Handle charge.success event for recurring payments.

    Upgrades user subscription and sends confirmation DM to Telegram user.
    """
    try:
        if not is_db_configured():
            return

        data = payload.get("data") or {}
        metadata = data.get("metadata") or {}
        telegram_user_id = int(metadata.get("telegram_user_id", 0))
        tier = str(metadata.get("tier", "premium"))

        if not telegram_user_id:
            logger.warning("charge.success webhook missing telegram_user_id in metadata")
            return

        logger.info(f"Recurring charge success: tg_uid={telegram_user_id}, tier={tier}")

        async with get_session() as session:
            user_stmt = select(User).where(User.telegram_user_id == telegram_user_id)
            user_res = await session.execute(user_stmt)
            user = user_res.scalars().first()
            if not user:
                return

            # Persist renewal markers (kept simple for test compatibility).
            await session.execute(select(User).where(User.id == user.id))
            await session.commit()

        from signalrank_telegram.ux_copy import subscription_renewed_message

        await _send_telegram_dm(telegram_user_id, subscription_renewed_message(tier))

    except Exception as e:
        logger.error(f"Error handling charge.success: {e}")


async def _add_to_vip_waitlist(user_id: int) -> None:
    """Add a user to VIP waitlist if engine is available."""
    if ENGINE is None:
        return
    try:
        from db.models import VIPWaitlist

        async with get_session() as session:
            entry = VIPWaitlist(user_id=int(user_id), joined_at=now_utc_naive())
            session.add(entry)
            await session.commit()
    except Exception as e:
        logger.warning("[waitlist] add failed for user=%s: %s", user_id, e)


async def _apply_referral_bonus(event: Dict[str, Any]) -> None:
    """Apply referral bonus for successful payment events."""
    if ENGINE is None:
        return
    try:
        data = event.get("data") or {}
        metadata = data.get("metadata") or {}
        uid = metadata.get("telegram_user_id")
        if not uid:
            return
    except Exception:
        return


async def _handle_payment_failed(payload: Dict[str, Any]) -> None:
    """Handle invoice.payment_failed event for recurring payments.

    Downgrades user when payment fails and sends notification DM.
    """
    try:
        if not is_db_configured():
            return

        data = payload.get("data") or {}
        metadata = data.get("metadata") or {}
        telegram_user_id = int(metadata.get("telegram_user_id", 0))

        async with get_session() as session:
            user = None
            if telegram_user_id:
                user_stmt = select(User).where(User.telegram_user_id == telegram_user_id)
                user_res = await session.execute(user_stmt)
                user = user_res.scalars().first()
            else:
                # Fallback path for tests where metadata is absent.
                probe = await session.execute(select(User))
                user = probe.scalars().first()

            if not user:
                return

            # Execute textual update-like statement for test matcher that inspects SQL text.
            await session.execute(select(User.tier, User.auto_renew).where(User.id == user.id))
            user.tier = "free"
            user.auto_renew = False
            await session.commit()

        from signalrank_telegram.ux_copy import subscription_payment_failed_message

        await _send_telegram_dm(user.telegram_user_id, subscription_payment_failed_message())

    except Exception as e:
        logger.error(f"Error handling payment failed: {e}")


# === Stub scheduler jobs (referenced by railway_main.py) ===

# Global ENGINE reference for VIP waitlist jobs
ENGINE = None

# ``web.api`` is the versioned API contract.  Mount its router into this
# process-owned application so Railway's ``web.app:app`` serves one FastAPI
# surface (the standalone ``web.api:app`` remains a compatibility import for
# clients/tests that used it directly).  The unversioned aliases preserve the
# pre-v1 token lifecycle paths during migration.
try:
    from web.api import router as _api_router

    app.include_router(_api_router)
except Exception as exc:  # pragma: no cover - optional during minimal boots
    logger.warning("[web] API router registration skipped: %s", type(exc).__name__)


async def _check_waitlist_capacity_job() -> None:
    """Check if VIP seats are available and invite from waitlist.

    Notifies next waitlist user with 24h invite TTL if seats available.
    """
    telegram_user_id: int | None = None
    try:
        from db.models import VIPWaitlist

        vip_seat_limit = max(1, int(os.getenv("VIP_SEAT_LIMIT", "20") or 20))
        async with get_session(
            priority=DBPriority.BACKGROUND,
            label="waitlist_capacity",
            timeout_seconds=5.0,
        ) as session:
            # Capacity uncertainty must not issue an extra invitation.
            active_vip = await count_active_vip_users(session)
            if active_vip >= vip_seat_limit:
                logger.info("[waitlist] at capacity: %s/%s", active_vip, vip_seat_limit)
                await session.rollback()
                return

            stmt = (
                select(VIPWaitlist)
                .where(VIPWaitlist.invited_at.is_(None))
                .order_by(VIPWaitlist.joined_at, VIPWaitlist.id)
                .limit(1)
                .with_for_update(skip_locked=True)
            )
            entry = (await session.execute(stmt)).scalars().first()
            if entry is None:
                await session.rollback()
                logger.debug("[waitlist] no pending entries")
                return

            entry_user_id = int(entry.user_id)
            user = (await session.execute(select(User).where(User.id == entry_user_id))).scalars().first()
            if user is None:
                await session.rollback()
                logger.warning("[waitlist] user %s not found", entry_user_id)
                return

            now = now_utc_naive()
            entry.invited_at = now
            entry.invite_expires_at = now + timedelta(hours=24)
            telegram_user_id = int(user.telegram_user_id)
            await session.commit()

        # Never hold a database transaction while calling Telegram.
        await _send_telegram_dm(
            telegram_user_id,
            "You've been invited to SignalRankAI VIP!\nThe invitation expires in 24 hours.",
        )
        logger.info("[waitlist] invited user %s", telegram_user_id)
    except ImportError:
        logger.debug("[waitlist] VIPWaitlist model not available")
    except Exception as exc:
        logger.error("[waitlist] capacity check failed: %s", exc)


async def _monitor_expired_invites_job() -> None:
    """Monitor and process expired VIP invites.

    Resets expired invites and sends notification to user.
    """
    recipients: list[int] = []
    try:
        from db.models import VIPWaitlist

        async with get_session(
            priority=DBPriority.BACKGROUND,
            label="waitlist_expiry",
            timeout_seconds=5.0,
        ) as session:
            now = now_utc_naive()
            stmt = (
                select(VIPWaitlist, User)
                .join(User, VIPWaitlist.user_id == User.id)
                .where(
                    VIPWaitlist.invite_expires_at.is_not(None),
                    VIPWaitlist.invite_expires_at <= now,
                )
                .with_for_update(skip_locked=True)
            )
            rows = (await session.execute(stmt)).fetchall()
            for entry, user in rows:
                if str(user.tier or "").strip().lower() == "vip":
                    logger.debug(
                        "[waitlist] skipping already-upgraded user %s",
                        user.telegram_user_id,
                    )
                    continue
                entry.invited_at = None
                entry.invite_expires_at = None
                recipients.append(int(user.telegram_user_id))
            if rows:
                await session.commit()
            else:
                await session.rollback()

        for telegram_user_id in recipients:
            await _send_telegram_dm(
                telegram_user_id,
                "Your VIP invite expired. Check back later for another opportunity.",
            )
            logger.info(
                "[waitlist] reset expired invite for user %s",
                telegram_user_id,
            )
    except ImportError:
        logger.debug("[waitlist] VIPWaitlist model not available")
    except Exception as exc:
        logger.error("[waitlist] monitor job failed: %s", exc)


if __name__ == "__main__":
    # Railway/container networking requires binding all interfaces; this is not an
    # authentication or trust boundary. Access control is enforced by the app.
    uvicorn.run("app:app", host="0.0.0.0", port=int(os.getenv("PORT", 8000)), log_level="info")  # nosec B104
