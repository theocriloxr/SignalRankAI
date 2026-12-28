"""Unified web/mobile account and product API.

All endpoints resolve the existing ``users.id`` canonical account. Telegram,
web, mobile, subscriptions, deliveries and paper positions therefore share one
identity instead of maintaining parallel user stores.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import time
from decimal import Decimal
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping
from urllib.parse import quote
from uuid import uuid4

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import StrictBool, BaseModel, Field
from sqlalchemy import text

from db.session import get_session, is_db_configured
from services.security import encrypt_secret, is_encryption_available
from services.platform.webhooks import validate_webhook_destination
from services.platform.decision_quality import quality_breakdowns as _quality_breakdowns
from services.platform.privacy import (
    ACCOUNT_DELETION_CATEGORY,
    ACCOUNT_DELETION_PHRASE,
    ACCOUNT_RETAINED_RECORDS,
)
from core.tier_policy import evaluate_command_access, evaluate_feature_access, get_entitlements, policy_snapshot
from services.user_intelligence import (
    get_platform_user_trading_preferences,
    preferences_from_payload,
    preferences_to_payload,
    set_platform_user_trading_preferences,
)
from services.platform.identity import (
    AuthenticationError,
    IdentityConflict,
    authenticate_email_password,
    begin_totp_setup,
    complete_mfa_login,
    complete_password_reset,
    complete_telegram_activation,
    consume_magic_login,
    create_email_account,
    create_mfa_login_challenge,
    create_session_tokens,
    create_telegram_link_request,
    decode_access_token,
    disable_totp,
    enable_totp,
    ensure_telegram_user,
    mfa_status,
    request_email_verification,
    request_magic_login,
    request_password_reset,
    revoke_all_sessions,
    revoke_session,
    revoke_refresh_session_family,
    rotate_refresh_token,
    user_snapshot,
    validate_telegram_login_payload,
    validate_telegram_mini_app_init_data,
    verify_email_challenge,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/platform", tags=["platform"])
_bearer = HTTPBearer(auto_error=False)

ACCESS_COOKIE = "sr_access"
REFRESH_COOKIE = "sr_refresh"
SESSION_COOKIE = "sr_session"
CSRF_COOKIE = "sr_csrf"


CURRENT_PLATFORM_TERMS_VERSION = "2026-10-03"


class RegisterRequest(BaseModel):
    email: str = Field(min_length=5, max_length=320)
    password: str = Field(min_length=10, max_length=256)
    display_name: str | None = Field(default=None, max_length=160)
    platform_terms_accepted: StrictBool = False
    privacy_acknowledged: StrictBool = False
    age_eligibility_confirmed: StrictBool = False
    marketing_consent: StrictBool = False
    client_type: str = Field(default="web", pattern=r"^(web|mobile|pwa)$")
    device_id: str | None = Field(default=None, max_length=64)
    referral_code: str | None = Field(default=None, max_length=64)
    signup_source: str | None = Field(default=None, max_length=32)
    landing_path: str | None = Field(default=None, max_length=512)
    http_referrer: str | None = Field(default=None, max_length=1024)
    utm_source: str | None = Field(default=None, max_length=160)
    utm_medium: str | None = Field(default=None, max_length=160)
    utm_campaign: str | None = Field(default=None, max_length=200)
    utm_content: str | None = Field(default=None, max_length=200)
    utm_term: str | None = Field(default=None, max_length=200)


class OperatorKillSwitchRequest(BaseModel):
    action: str = Field(pattern=r"^(status|on|off)$")
    confirm: bool = False


class OperatorAccountMergeRequest(BaseModel):
    confirm: bool = False
    confirm_merge_id: str = Field(min_length=8, max_length=64)


class OperatorScopedKillSwitchRequest(BaseModel):
    action: str = Field(pattern=r"^(status|on|off)$")
    scope: str | None = Field(default=None, pattern=r"^(strategy|instrument|asset_class)$")
    key: str | None = Field(default=None, max_length=64)
    reason: str = Field(default="", max_length=200)
    confirm: bool = False


class OperatorRebuildRequest(BaseModel):
    action: str = Field(pattern=r"^(status|dry_run|apply)$")
    confirm: bool = False
    days: int = Field(default=30, ge=1, le=3650)
    limit: int = Field(default=100, ge=1, le=500)


class OperatorReplayRequest(BaseModel):
    target: str = Field(default="dead_letter", pattern=r"^(dead_letter|performance)$")
    confirm: bool = False


class OperatorAdaptiveRequest(BaseModel):
    action: str = Field(pattern=r"^(status|pause|resume)$")
    asset: str | None = Field(default=None, max_length=32)
    confirm: bool = False


class OperatorHealthBaselineRequest(BaseModel):
    profile_id: str = Field(min_length=1, max_length=128)
    profile_version: int = Field(strict=True, ge=1)
    conditions: dict[str, Any]
    confirm: bool = Field(default=False, strict=True)


class OperatorMarketScanRequest(BaseModel):
    confirm: bool = False
    hours: int = Field(default=4, ge=1, le=24)
    limit: int = Field(default=50, ge=1, le=200)


class OperatorForceSignalRequest(BaseModel):
    asset: str | None = Field(default=None, max_length=32)
    timeframe: str | None = Field(default=None, max_length=8)
    override_quality: bool = False
    confirm: bool = False
    override_confirmation: str | None = Field(default=None, max_length=64)
    delivery_scope: str = Field(default="operator_only", pattern=r"^operator_only$")


class LoginRequest(BaseModel):
    email: str = Field(min_length=5, max_length=320)
    password: str = Field(min_length=1, max_length=256)
    client_type: str = Field(default="web", pattern=r"^(web|mobile|pwa)$")
    device_id: str | None = Field(default=None, max_length=64)


class RefreshRequest(BaseModel):
    refresh_token: str | None = Field(default=None, min_length=20, max_length=512)
    client_type: str = Field(default="web", pattern=r"^(web|mobile|pwa)$")


class MobileLogoutRequest(BaseModel):
    refresh_token: str = Field(min_length=20, max_length=512)


class TelegramActivationCompleteRequest(BaseModel):
    token_or_code: str = Field(min_length=6, max_length=256)
    email: str = Field(min_length=5, max_length=320)
    password: str = Field(min_length=10, max_length=256)
    platform_terms_accepted: StrictBool = False
    privacy_acknowledged: StrictBool = False
    age_eligibility_confirmed: StrictBool = False
    marketing_consent: StrictBool = False
    client_type: str = Field(default="web", pattern=r"^(web|mobile|pwa)$")
    device_id: str | None = Field(default=None, max_length=64)


class TelegramLoginRequest(BaseModel):
    payload: dict[str, Any]
    client_type: str = Field(default="web", pattern=r"^(web|mobile|pwa)$")
    device_id: str | None = Field(default=None, max_length=64)


class TelegramMiniAppLoginRequest(BaseModel):
    init_data: str = Field(min_length=10, max_length=8192)
    client_type: str = Field(default="web", pattern=r"^(web|mobile|pwa)$")
    device_id: str | None = Field(default=None, max_length=64)


class TelegramLinkCreateRequest(BaseModel):
    return_path: str | None = Field(default=None, max_length=256)


class PushDeviceRequest(BaseModel):
    provider: str = Field(default="expo", pattern=r"^(expo|fcm|apns|webpush)$")
    # A Web Push subscription is stored as its JSON (endpoint + keys), longer than a device token.
    push_token: str = Field(min_length=10, max_length=2048)
    platform: str = Field(pattern=r"^(android|ios|web)$")
    device_id: str | None = Field(default=None, max_length=64)
    app_version: str | None = Field(default=None, max_length=32)


class CheckoutCreateRequest(BaseModel):
    product_id: str = Field(min_length=3, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]+$")
    currency: str = Field(default="NGN", pattern=r"^NGN$")
    recurring_acknowledged: StrictBool = False


class BillingConfirmRequest(BaseModel):
    reference: str = Field(min_length=3, max_length=160, pattern=r"^[A-Za-z0-9._:-]+$")


class SubscriptionCancelRequest(BaseModel):
    confirm: bool = False


class RefundSupportRequest(BaseModel):
    payment_reference: str = Field(min_length=3, max_length=128)
    reason: str = Field(min_length=3, max_length=4000)


class SimulationRequest(BaseModel):
    starting_capital: float | None = Field(default=None, ge=50.0, le=100_000_000.0)
    risk_pct: float | None = Field(default=None, ge=0.1, le=10.0)


class PaperSettingsUpdateRequest(BaseModel):
    auto_trade_enabled: bool | None = None
    risk_pct: float | None = Field(default=None, ge=0.1, le=10.0)
    max_open_positions: int | None = Field(default=None, ge=1, le=100)
    min_signal_score: float | None = Field(default=None, ge=0.0, le=100.0)
    spread_bps: float | None = Field(default=None, ge=0.0, le=500.0)
    slippage_bps: float | None = Field(default=None, ge=0.0, le=500.0)
    fee_bps: float | None = Field(default=None, ge=0.0, le=500.0)
    target_mode: str | None = Field(default=None, pattern=r"^(?i:tp1|tp2|tp3|plan)$")
    allowed_directions: str | None = Field(default=None, pattern=r"^(both|long|short)$")
    allowed_asset_classes: list[str] | None = Field(default=None, max_length=5)


class PaperResetRequest(BaseModel):
    starting_balance: float = Field(ge=50.0, le=100_000_000.0)
    confirm: bool = False


class PaperCloseAllRequest(BaseModel):
    confirm: bool = False
    allow_last_mark_fallback: bool = False


class PaperRetryRequest(BaseModel):
    signal_reference: str = Field(min_length=4, max_length=64)


class WatchlistCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)


class WatchlistItemRequest(BaseModel):
    instrument_id: str = Field(min_length=2, max_length=128)


class NotificationPreferenceRequest(BaseModel):
    telegram_enabled: bool | None = None
    web_enabled: bool | None = None
    email_enabled: bool | None = None
    push_enabled: bool | None = None
    webhook_enabled: bool | None = None
    quiet_hours_start: str | None = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    quiet_hours_end: str | None = Field(default=None, pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    timezone: str | None = Field(default=None, max_length=64)


class JournalEntryRequest(BaseModel):
    title: str | None = Field(default=None, max_length=180)
    notes: str = Field(default="", max_length=20000)
    signal_id: str | None = Field(default=None, max_length=36)
    paper_position_id: str | None = Field(default=None, max_length=36)
    emotion: str | None = Field(default=None, max_length=64)
    mistake_category: str | None = Field(default=None, max_length=96)
    plan_adherence: int | None = Field(default=None, ge=0, le=100)
    result_r: float | None = Field(default=None, ge=-1000, le=1000)
    tags: list[str] = Field(default_factory=list, max_length=20)
    occurred_at: datetime | None = None


class ApiKeyCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    scopes: list[str] = Field(default_factory=lambda: ["signals:read"], max_length=20)
    expires_in_days: int | None = Field(default=90, ge=1, le=3650)


class WebhookCreateRequest(BaseModel):
    url: str = Field(min_length=8, max_length=2048)
    events: list[str] = Field(default_factory=lambda: ["signal.generated", "signal.closed"], max_length=30)


class ExecutionWebhookUpdateRequest(BaseModel):
    url: str = Field(min_length=8, max_length=2048)


class OrganizationCreateRequest(BaseModel):
    name: str = Field(min_length=2, max_length=180)
    slug: str | None = Field(default=None, min_length=2, max_length=100, pattern=r"^[a-z0-9][a-z0-9-]+$")


class SupportTicketCreateRequest(BaseModel):
    subject: str = Field(min_length=3, max_length=180)
    category: str = Field(default="general", max_length=64)
    message: str = Field(min_length=3, max_length=20000)


class SupportMessageCreateRequest(BaseModel):
    message: str = Field(min_length=1, max_length=20000)


class EmailRequest(BaseModel):
    email: str = Field(min_length=5, max_length=320)


class TokenRequest(BaseModel):
    token: str = Field(min_length=20, max_length=512)
    client_type: str = Field(default="web", pattern=r"^(web|mobile|pwa)$")
    device_id: str | None = Field(default=None, max_length=64)


class PasswordResetCompleteRequest(BaseModel):
    token: str = Field(min_length=20, max_length=512)
    new_password: str = Field(min_length=10, max_length=256)


class MFACompleteRequest(BaseModel):
    token: str = Field(min_length=20, max_length=512)
    code: str = Field(min_length=6, max_length=32)
    client_type: str = Field(default="web", pattern=r"^(web|mobile|pwa)$")
    device_id: str | None = Field(default=None, max_length=64)


class MFACodeRequest(BaseModel):
    code: str = Field(min_length=6, max_length=32)


class ProfileUpdateRequest(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=160)
    country: str | None = Field(default=None, min_length=2, max_length=2, pattern=r"^[A-Za-z]{2}$")
    timezone: str | None = Field(default=None, max_length=64)
    locale: str | None = Field(default=None, max_length=16)
    preferred_currency: str | None = Field(default=None, min_length=3, max_length=8, pattern=r"^[A-Za-z0-9]+$")
    max_risk_percentage: float | None = Field(default=None, ge=0.1, le=10.0)
    max_daily_drawdown_pct: float | None = Field(default=None, ge=0.5, le=50.0)
    timezone_auto_update: bool | None = None
    marketing_consent: bool | None = None


class AIAnalyzeRequest(BaseModel):
    asset: str = Field(min_length=2, max_length=32)
    timeframe: str = Field(default="1h", pattern=r"^(1m|3m|5m|15m|30m|1h|2h|4h|6h|8h|12h|1d|1w)$")


class TradingProfileUpdateRequest(BaseModel):
    trade_profile: str | None = Field(default=None, max_length=32)
    risk_profile: str | None = Field(default=None, max_length=32)
    asset_classes: list[str] | None = Field(default=None, max_length=5)
    preferred_assets: list[str] | None = Field(default=None, max_length=100)
    blocked_assets: list[str] | None = Field(default=None, max_length=100)
    preferred_timeframes: list[str] | None = Field(default=None, max_length=13)
    preferred_strategies: list[str] | None = Field(default=None, max_length=50)
    sessions: list[str] | None = Field(default=None, max_length=12)
    notification_style: str | None = Field(default=None, max_length=32)
    min_signal_score: float | None = Field(default=None, ge=0.0, le=100.0)
    min_reward_risk: float | None = Field(default=None, ge=0.0, le=20.0)
    preferred_regimes: list[str] | None = Field(default=None, max_length=20)
    reports_optin: bool | None = None
    max_signals_per_day: int | None = Field(default=None, ge=1, le=500)
    risk_per_trade_pct: float | None = Field(default=None, ge=0.0, le=10.0)
    max_daily_trades: int | None = Field(default=None, ge=0, le=500)
    max_concurrent_positions: int | None = Field(default=None, ge=1, le=100)
    max_daily_loss_pct: float | None = Field(default=None, ge=0.0, le=50.0)
    notify_on_entry: bool | None = None
    notify_on_exit: bool | None = None
    notify_on_tp: bool | None = None
    notify_on_sl: bool | None = None


class SignalExecutionRequest(BaseModel):
    confirm: bool
    provider: str = Field(default="mt5", pattern=r"^(mt4|mt5|bybit|binance)$")
    connection_id: str | None = Field(default=None, min_length=1, max_length=64)


class SignalFeedbackRequest(BaseModel):
    rating: int | None = Field(default=None, ge=1, le=5)
    issue: str | None = Field(default=None, max_length=64)
    comment: str | None = Field(default=None, max_length=4000)


class ExchangeBrokerLinkRequest(BaseModel):
    provider: str = Field(pattern=r"^(bybit|binance|binanceus)$")
    api_key: str = Field(min_length=8, max_length=512)
    api_secret: str = Field(min_length=8, max_length=512)
    passphrase: str | None = Field(default=None, max_length=512)
    sandbox: bool
    read: bool = True
    trade: bool = True
    withdraw: bool = False
    internal_transfer: bool = False
    account_label: str | None = Field(default=None, max_length=128)


class MetaTraderBrokerLinkRequest(BaseModel):
    platform: str = Field(pattern=r"^(mt4|mt5)$")
    login: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    server: str = Field(min_length=2, max_length=128)
    broker_name: str | None = Field(default=None, max_length=128)
    account_label: str | None = Field(default=None, max_length=128)
    environment: str = Field(default="unknown", pattern=r"^(unknown|demo|live)$")
    provisioning_transaction_id: str | None = Field(default=None, min_length=8, max_length=64)


class MetaTraderSecureLinkRequest(BaseModel):
    platform: str = Field(pattern=r"^(mt4|mt5)$")
    server: str = Field(min_length=2, max_length=128)
    broker_name: str | None = Field(default=None, max_length=128)
    account_label: str | None = Field(default=None, max_length=128)
    environment: str = Field(default="unknown", pattern=r"^(unknown|demo|live)$")
    ttl_days: int = Field(default=3, ge=1, le=14)


class BrokerExecutionToggleRequest(BaseModel):
    enabled: bool
    confirm: bool


class BrokerDefaultRequest(BaseModel):
    confirm: bool


class TradingAccountPolicyUpdateRequest(BaseModel):
    """Per-account hard-risk policy. Percentage values are decimal fractions."""

    confirm: bool
    account_mode: str = Field(pattern=r"^(PAPER|DEMO|LIVE_PERSONAL|PROP)$")
    execution_permission: str = Field(
        pattern=r"^(READ_ONLY|SIGNALS_ONLY|PAPER_ONLY|MANUAL|ASSISTED_EXECUTION|AUTO_EXECUTION)$"
    )
    reset_timezone: str = Field(default="UTC", min_length=1, max_length=64)
    currency: str = Field(default="USD", min_length=3, max_length=8)
    max_risk_per_trade_pct: Decimal = Field(default=Decimal("0.005"), ge=0, le=Decimal("0.20"))
    max_daily_loss_pct: Decimal = Field(default=Decimal("0.02"), ge=0, le=Decimal("0.50"))
    max_weekly_loss_pct: Decimal = Field(default=Decimal("0.04"), ge=0, le=Decimal("0.90"))
    max_total_drawdown_pct: Decimal = Field(default=Decimal("0.06"), ge=0, le=Decimal("0.90"))
    max_open_positions: int = Field(default=3, ge=0, le=1000)
    max_leverage: Decimal = Field(default=Decimal("1"), ge=0, le=Decimal("200"))
    max_spread_bps: Decimal = Field(default=Decimal("50"), ge=0, le=Decimal("10000"))
    max_slippage_bps: Decimal = Field(default=Decimal("25"), ge=0, le=Decimal("10000"))
    min_confidence: Decimal = Field(default=Decimal("0"), ge=0, le=Decimal("1"))
    min_expected_rr: Decimal = Field(default=Decimal("0"), ge=0, le=Decimal("100"))
    safety_buffer_pct: Decimal = Field(default=Decimal("0"), ge=0, le=Decimal("0.50"))
    external_max_daily_loss_pct: Decimal | None = Field(default=None, gt=0, le=Decimal("0.50"))
    external_max_weekly_loss_pct: Decimal | None = Field(default=None, gt=0, le=Decimal("0.90"))
    external_max_total_drawdown_pct: Decimal | None = Field(default=None, gt=0, le=Decimal("0.90"))
    allowed_instruments: list[str] = Field(default_factory=list, max_length=500)
    allowed_asset_classes: list[str] = Field(default_factory=list, max_length=30)
    allowed_strategies: list[str] = Field(default_factory=list, max_length=100)
    trading_windows: list[dict[str, Any]] = Field(default_factory=list, max_length=50)
    news_trading_allowed: bool = True
    weekend_holding_allowed: bool = True
    prop_firm: str | None = Field(default=None, max_length=128)
    prop_phase: str | None = Field(default=None, max_length=64)
    prop_rules_version: str | None = Field(default=None, max_length=128)
    external_rules: dict[str, Any] = Field(default_factory=dict)


class AccountFreezeRequest(BaseModel):
    frozen: bool
    confirm: bool
    reason: str | None = Field(default=None, max_length=256)


class DemoCertificationPrepareRequest(BaseModel):
    confirm: bool


class PropPolicyCertificationRequest(BaseModel):
    confirm: bool
    expected_policy_version: int = Field(ge=1)
    certification_ref: str = Field(min_length=6, max_length=160)


class BrokerCredentialRotationRequest(BaseModel):
    confirm: bool


class BrokerLinkRequest(BaseModel):
    mt5_login: str = Field(min_length=1, max_length=64)
    mt5_password: str = Field(min_length=1, max_length=256)
    mt5_server: str = Field(min_length=2, max_length=128)


class ExecutionSettingsUpdateRequest(BaseModel):
    execution_mode: str | None = Field(
        default=None,
        pattern=r"^(signals_only|none|manual|manual_confirmed|semi_auto|auto|copy|copy_trade)$",
    )
    trading_mode: str | None = Field(default=None, pattern=r"^(paper|live|both)$")
    execution_provider: str | None = Field(default=None, pattern=r"^(auto|mt4|mt5|bybit|binance)$")
    fixed_lot_size: float | None = Field(default=None, ge=0.001, le=1.0)
    auto_signals_daily_limit: int | None = Field(default=None, ge=-1, le=100)


class ExecutionTermsAcceptRequest(BaseModel):
    confirm: bool


class OrganizationInviteRequest(BaseModel):
    email: str = Field(min_length=5, max_length=320)
    role: str = Field(
        default="viewer", pattern=r"^(administrator|trader|analyst|risk_manager|viewer|developer|billing|auditor)$"
    )


class OrganizationInvitationAcceptRequest(BaseModel):
    token: str = Field(min_length=20, max_length=512)


class AlertCreateRequest(BaseModel):
    instrument_id: str | None = Field(default=None, max_length=128)
    asset: str | None = Field(default=None, max_length=32)
    alert_type: str = Field(
        pattern=r"^(price_above|price_below|signal_generated|entry_triggered|outcome|provider_status)$"
    )
    condition: dict[str, Any] = Field(default_factory=dict)
    channels: list[str] = Field(default_factory=lambda: ["telegram", "web"], max_length=5)


def _signal_targets_for_presentation(raw: Any) -> list[float]:
    value = raw
    if value in (None, ""):
        return []
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except Exception:
            value = [part.strip() for part in value.split(",") if part.strip()]
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, (list, tuple)):
        value = [value]

    targets: list[float] = []
    for item in value:
        candidate = item
        if isinstance(item, dict):
            candidate = item.get("price") or item.get("tp") or item.get("target") or item.get("value")
        try:
            parsed = float(candidate)
        except (TypeError, ValueError):
            continue
        if parsed > 0:
            targets.append(parsed)
    return targets


def _present_signal_for_tier(
    row: dict[str, Any] | Any,
    tier: str,
) -> dict[str, Any]:
    """Project one signal through the same server-side tier visibility contract."""
    payload = dict(row or {})
    policy = get_entitlements(tier)
    targets = _signal_targets_for_presentation(payload.get("take_profit"))
    # Where the trade stands and what it has made, from the lifecycle first
    # (services.trade_status). Computed before tier projection hides levels.
    try:
        from services.trade_status import describe_trade

        payload["trade_status"] = describe_trade(
            lifecycle_state=payload.get("lifecycle_state"), outcome_status=payload.get("outcome_status"),
            canonical_outcome=payload.get("canonical_outcome"), r_multiple=payload.get("r_multiple"),
            pnl_pct=payload.get("pnl_pct"), highest_tp_hit=payload.get("highest_tp_hit"),
            entry=payload.get("entry"), stop_loss=payload.get("stop_loss"), take_profit=targets,
            direction=payload.get("direction"),
        ).as_dict()
    except Exception:
        payload["trade_status"] = None
    # Compute canonical geometry from the complete stored trade before tier
    # projection truncates target depth. This keeps web and Telegram R:R/pip
    # values consistent.
    try:
        from engine.signal_calculations import format_enhanced_signal_data

        enhanced = format_enhanced_signal_data(payload)
    except Exception:
        enhanced = {}
    payload["take_profit"] = targets[: int(policy.max_tp_levels)]
    payload["max_tp_levels"] = int(policy.max_tp_levels)
    payload["exact_levels_locked"] = not bool(policy.has("exact_levels"))
    payload["rr_tp1"] = enhanced.get("rr_tp1")
    payload["rr_final"] = enhanced.get("rr_final")
    payload["expected_profit_pct"] = enhanced.get("expected_profit_pct")
    payload["expected_loss_pct"] = enhanced.get("expected_loss_pct")
    payload["pips_to_tp"] = enhanced.get("pips_to_tp")
    payload["pips_to_sl"] = enhanced.get("pips_to_sl")

    if not policy.has("exact_levels"):
        # Match the Telegram Free preview: TP1 may be illustrative, but the
        # complete trade ticket and confidence are never exposed by the API.
        payload["entry"] = None
        payload["stop_loss"] = None
        payload["rr_estimate"] = None
        payload["score"] = None
        payload["ml_probability"] = None
        payload["ml_probability_calibrated"] = None
        payload["expires_at"] = None
        payload["rr_tp1"] = None
        payload["rr_final"] = None
        payload["expected_profit_pct"] = None
        payload["expected_loss_pct"] = None
        payload["pips_to_tp"] = None
        payload["pips_to_sl"] = None

    for index in range(int(policy.max_tp_levels) + 1, 4):
        payload[f"tp{index}_hit_at"] = None
    if not policy.has("performance_analytics"):
        for key in (
            "r_multiple",
            "pnl_pct",
            "duration_seconds",
            "mfe_pct",
            "mae_pct",
            "mfe_r",
            "mae_r",
        ):
            payload[key] = None
    if not policy.has("detailed_provenance"):
        payload["outcome_provenance"] = None
    if not policy.has("lifecycle_updates"):
        for key in (
            "entry_touched_at",
            "breakeven_at",
            "last_price",
            "last_checked_at",
        ):
            payload[key] = None
    return payload


def _present_signal_events_for_tier(
    rows: list[dict[str, Any]] | Any,
    tier: str,
) -> list[dict[str, Any]]:
    policy = get_entitlements(tier)
    visible: list[dict[str, Any]] = []
    for row in rows or []:
        item = dict(row)
        event_type = str(item.get("event_type") or "").strip().lower()
        tp_level = 0
        for index in (1, 2, 3):
            if f"tp{index}" in event_type:
                tp_level = index
                break
        if tp_level > int(policy.max_tp_levels):
            continue
        if not policy.has("lifecycle_updates"):
            item["price"] = None
            item["r_multiple"] = None
            item["meta"] = {}
        visible.append(item)
    return visible


def _assert_feature(user: dict[str, Any], feature: str) -> None:
    decision = evaluate_feature_access(str(user.get("tier") or "free"), feature)
    if not decision.allowed:
        raise HTTPException(
            status_code=403,
            detail={
                "code": decision.code,
                "feature": feature,
                "required_tier": decision.required_tier.value,
                "current_tier": decision.current_tier.value,
                "message": decision.reason,
            },
        )


def _assert_command(user: dict[str, Any], command: str) -> None:
    decision = evaluate_command_access(command, str(user.get("tier") or "free"))
    if not decision.allowed:
        raise HTTPException(
            status_code=403,
            detail={
                "code": decision.code,
                "command": command,
                "required_tier": decision.required_tier.value,
                "current_tier": decision.current_tier.value,
                "message": decision.reason,
            },
        )


def _platform_operator_authority(user: dict[str, Any]) -> str | None:
    from services.platform.operator_authority import operator_authority

    return operator_authority(telegram_user_id=user.get("telegram_user_id"), tier=user.get("tier"))


def _normalized_scopes(values: list[str]) -> list[str]:
    allowed = {
        "signals:read",
        "instruments:read",
        "portfolio:read",
        "paper:read",
        "journal:read",
        "webhooks:write",
        "organization:read",
    }
    result = sorted({str(value).strip().lower() for value in values if str(value).strip().lower() in allowed})
    if not result:
        raise HTTPException(status_code=422, detail="At least one supported API scope is required")
    return result


async def professional_api_user(
    bearer: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> dict[str, Any]:
    """Authenticate a scoped Professional API key without treating it as a web session."""
    raw = str(getattr(bearer, "credentials", "") or "")
    if not raw.startswith("srk_"):
        raise HTTPException(status_code=401, detail="Professional API key required")
    parts = raw.split("_", 2)
    if len(parts) != 3:
        raise HTTPException(status_code=401, detail="Invalid API key")
    key_prefix = "_".join(parts[:2])
    secret_hash = __import__("hashlib").sha256(raw.encode("utf-8")).hexdigest()
    async with get_session() as session:
        row = (
            (
                await session.execute(
                    text(
                        "SELECT key_id,user_id,scopes,expires_at FROM api_keys "
                        "WHERE key_prefix=:prefix AND secret_hash=:secret_hash AND active=TRUE "
                        "AND revoked_at IS NULL AND (expires_at IS NULL OR expires_at>NOW()) FOR UPDATE"
                    ),
                    {"prefix": key_prefix, "secret_hash": secret_hash},
                )
            )
            .mappings()
            .first()
        )
        if not row:
            raise HTTPException(status_code=401, detail="Invalid or expired API key")
        user = await user_snapshot(session, int(row["user_id"]))
        if not user or user.get("account_status") != "active":
            raise HTTPException(status_code=401, detail="Account unavailable")
        _assert_feature(user, "rest_api")
        await session.execute(
            text("UPDATE api_keys SET last_used_at=NOW() WHERE key_id=:key_id"),
            {"key_id": row["key_id"]},
        )
        await session.commit()
    user["auth_type"] = "api_key"
    user["api_key_id"] = row["key_id"]
    user["api_scopes"] = list(row["scopes"] or [])
    return user


def _require_api_scope(user: dict[str, Any], scope: str) -> None:
    scopes = {str(value) for value in (user.get("api_scopes") or [])}
    if scope not in scopes and "*" not in scopes:
        raise HTTPException(status_code=403, detail=f"API key scope required: {scope}")


def _client_ip(request: Request) -> str | None:
    # Signed proxy address, then the edge-set header, then the socket (core/client_ip.py).
    from core.client_ip import client_ip

    return client_ip(request)


def _app_base_url_from_env() -> str:
    configured = (
        str(os.getenv("APP_BASE_URL") or os.getenv("RAILWAY_PUBLIC_DOMAIN") or "")
        .strip()
        .rstrip("/")
    )
    from core.env import runtime_environment_name

    if runtime_environment_name("dev") == "staging":
        # A copied production APP_BASE_URL must never receive staging auth links.
        configured = str(os.getenv("STAGING_APP_BASE_URL") or os.getenv("RAILWAY_PUBLIC_DOMAIN") or "").strip().rstrip("/")
    if configured and not configured.startswith(("http://", "https://")):
        configured = f"https://{configured}"
    return configured


_CANONICAL_APP_HOSTS = ("www.signalrank.criloxsolutions.com", "signalrank.criloxsolutions.com")


def _app_base_url(request: Request) -> str:
    """Base URL for links sent by email (sign-in, reset, verification).

    Configuration wins. The request's Host header is used only for a host we
    serve: otherwise a forged Host would put the victim's reset token on
    someone else's site.
    """
    configured = _app_base_url_from_env()
    if configured:
        return configured
    host = str(request.url.hostname or "").lower()
    extra = {h.strip().lower() for h in str(os.getenv("APP_ALLOWED_HOSTS") or "").split(",") if h.strip()}
    from core.env import runtime_environment_name

    local = runtime_environment_name("dev") not in {"production", "staging"} and host in {
        "localhost", "127.0.0.1", "testserver", "test"}
    if host in _CANONICAL_APP_HOSTS or host in extra or local:
        return str(request.base_url).rstrip("/")
    logger.warning("[auth_links] untrusted host for email link; using canonical domain")
    return "https://" + _CANONICAL_APP_HOSTS[0]


def _cookie_secure() -> bool:
    raw = str(os.getenv("APP_COOKIE_SECURE", "1")).lower()
    return raw in {"1", "true", "yes", "on"}


def _set_session_cookies(response: Response, *, access: str, refresh: str, session_id: str) -> str:
    domain = str(os.getenv("APP_COOKIE_DOMAIN") or "").strip() or None
    common = {
        "httponly": True,
        "secure": _cookie_secure(),
        "samesite": "lax",
        "domain": domain,
        "path": "/",
    }
    refresh_max_age = max(86400, int(os.getenv("APP_REFRESH_TOKEN_TTL_DAYS", "30")) * 86400)
    response.set_cookie(
        ACCESS_COOKIE, access, max_age=max(120, int(os.getenv("APP_ACCESS_TOKEN_TTL_MINUTES", "15")) * 60), **common
    )
    response.set_cookie(REFRESH_COOKIE, refresh, max_age=refresh_max_age, **common)
    response.set_cookie(SESSION_COOKIE, session_id, max_age=refresh_max_age, **common)
    csrf = secrets.token_urlsafe(32)
    response.set_cookie(
        CSRF_COOKIE,
        csrf,
        max_age=refresh_max_age,
        httponly=False,
        secure=_cookie_secure(),
        samesite="lax",
        domain=domain,
        path="/",
    )
    return csrf


def _clear_session_cookies(response: Response) -> None:
    domain = str(os.getenv("APP_COOKIE_DOMAIN") or "").strip() or None
    for name in (ACCESS_COOKIE, REFRESH_COOKIE, SESSION_COOKIE, CSRF_COOKIE):
        response.delete_cookie(name, domain=domain, path="/")


def _token_response(tokens, client_type: str) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "authenticated": True,
        "session_id": tokens.session_id,
        "access_expires_at": tokens.access_expires_at.isoformat(),
        "refresh_expires_at": tokens.refresh_expires_at.isoformat(),
    }
    if client_type == "mobile":
        payload["access_token"] = tokens.access_token
        payload["refresh_token"] = tokens.refresh_token
        payload["token_type"] = "bearer"
    return payload


def _auth_token(request: Request, bearer: HTTPAuthorizationCredentials | None) -> str:
    # An explicit but malformed Authorization header must never fall back to
    # ambient browser cookies.
    if request.headers.get("authorization") and not bearer:
        raise HTTPException(status_code=401, detail="Invalid authorization header")
    return str((bearer.credentials if bearer else None) or request.cookies.get(ACCESS_COOKIE) or "").strip()


async def current_user(
    request: Request,
    bearer: HTTPAuthorizationCredentials | None = Depends(_bearer),
) -> dict[str, Any]:
    token = _auth_token(request, bearer)
    if not token:
        raise HTTPException(status_code=401, detail="Authentication required")
    try:
        claims = decode_access_token(token)
    except AuthenticationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    if not is_db_configured():
        raise HTTPException(status_code=503, detail="Database unavailable")
    async with get_session() as session:
        session_id = str(claims.get("sid") or "")
        active_session = None
        if session_id:
            active_session = (
                await session.execute(
                    text(
                        "SELECT 1 FROM user_sessions "
                        "WHERE session_id=:sid AND user_id=:uid AND revoked_at IS NULL AND expires_at>NOW()"
                    ),
                    {"sid": session_id, "uid": int(claims["user_id"])},
                )
            ).first()
        if not active_session:
            raise HTTPException(status_code=401, detail="Session is no longer active")
        user = await user_snapshot(session, int(claims["user_id"]))
        await session.rollback()
    if not user or user.get("account_status") != "active":
        raise HTTPException(status_code=401, detail="Account unavailable")
    user["session_id"] = claims.get("sid")
    try:
        issued_at = int(claims.get("iat"))
        # Both sides are POSIX epoch seconds; a naive utcnow().timestamp() would
        # be shifted by the host's UTC offset.
        user["auth_age_seconds"] = max(0.0, time.time() - float(issued_at))
    except (TypeError, ValueError, OverflowError):
        # Missing/invalid signed issuance time is intentionally fail-closed by
        # _require_recent_auth for security-sensitive actions.
        user["auth_age_seconds"] = None
    return user


def _require_recent_auth(user: dict[str, Any]) -> None:
    """Require a freshly issued authenticated session for credential creation."""
    max_age = max(
        60.0,
        min(
            3600.0,
            float(os.getenv("SENSITIVE_ACTION_RECENT_AUTH_SECONDS", "900") or 900),
        ),
    )
    try:
        age = float(user.get("auth_age_seconds"))
    except (TypeError, ValueError):
        age = max_age + 1.0
    if age < 0 or age > max_age:
        raise HTTPException(
            status_code=403,
            detail="Recent authentication is required for this security-sensitive action",
        )


async def _create_login_response(
    response: Response,
    request: Request,
    *,
    user_id: int,
    client_type: str,
    device_id: str | None,
    mfa_verified: bool = False,
) -> dict[str, Any]:
    async with get_session() as session:
        user = await user_snapshot(session, int(user_id))
        if not user or user.get("account_status") != "active":
            raise HTTPException(status_code=401, detail="Account unavailable")
        # Every first-factor path (including Telegram and activation) passes
        # through the same MFA gate before any session or cookie is issued.
        status = await mfa_status(session, user_id=int(user_id))
        if status["enabled"] and not mfa_verified:
            challenge = await create_mfa_login_challenge(session, user_id=int(user_id))
            await session.commit()
            return {
                "authenticated": False,
                "mfa_required": True,
                "mfa_token": challenge.token,
                "expires_at": challenge.expires_at.isoformat(),
            }
        tokens = await create_session_tokens(
            session,
            user_id=int(user_id),
            user_agent=request.headers.get("user-agent"),
            ip_address=_client_ip(request),
            device_id=device_id,
        )
        await session.commit()
    payload = {**_token_response(tokens, client_type), "user": user}
    if client_type != "mobile":
        payload["csrf_token"] = _set_session_cookies(
            response, access=tokens.access_token, refresh=tokens.refresh_token, session_id=tokens.session_id
        )
    return payload


# --- Sign in with Google / Apple / Microsoft (22 Dec 2026) -------------------------------
def _social_login_providers() -> list[dict[str, str]]:
    from services.platform.social_auth import configured_providers

    return configured_providers()


_OAUTH_COOKIE_PATH = "/api/v1/platform/auth/oauth"


def _oauth_safe_next(value: str | None) -> str:
    target = str(value or "").strip()
    if not target.startswith("/") or target.startswith("//") or "\\" in target or len(target) > 300:
        return "/app"
    return target


def _oauth_redirect(location: str, *, clear_state: bool = True) -> Response:
    from fastapi.responses import RedirectResponse

    redirect = RedirectResponse(location, status_code=303)
    redirect.headers["Cache-Control"] = "no-store"
    redirect.headers["Referrer-Policy"] = "no-referrer"
    if clear_state:
        redirect.delete_cookie("sr_oauth", path=_OAUTH_COOKIE_PATH, secure=_cookie_secure(), httponly=True,
                               samesite="none" if _cookie_secure() else "lax")
    return redirect


@router.get("/auth/oauth/providers")
async def oauth_providers() -> dict[str, Any]:
    from services.platform.social_auth import configured_providers

    return {"providers": configured_providers()}


@router.get("/auth/oauth/{provider}/start")
async def oauth_start(provider: str, request: Request, intent: str = "login", consent: int = 0,
                      marketing: int = 0, next: str | None = None) -> Response:
    from services.platform import social_auth

    mode = "register" if intent == "register" else "login"
    try:
        url, sealed = social_auth.begin(provider, base_url=_app_base_url(request), return_to=_oauth_safe_next(next),
                                        consent=bool(consent) and mode == "register", marketing=bool(marketing))
    except social_auth.SocialAuthError as exc:
        return _oauth_redirect(f"/login?mode={mode}&oauth_error={exc}")
    redirect = _oauth_redirect(url, clear_state=False)
    # SameSite=None: Apple returns with a cross-site POST. The value is signed and only
    # useful together with the matching state the provider echoes back.
    redirect.set_cookie("sr_oauth", sealed, max_age=social_auth.STATE_TTL_SECONDS, path=_OAUTH_COOKIE_PATH,
                        secure=_cookie_secure(), httponly=True, samesite="none" if _cookie_secure() else "lax")
    return redirect


async def _oauth_callback(provider: str, request: Request, params: dict[str, str]) -> Response:
    from services.platform import social_auth

    try:
        data = social_auth.check_callback_state(provider, request.cookies.get("sr_oauth"), params.get("state"))
    except social_auth.SocialAuthError as exc:
        return _oauth_redirect(f"/login?oauth_error={exc}")
    mode = "register" if data.get("c") else "login"
    if params.get("error"):
        code = "cancelled" if params["error"] in {"access_denied", "user_cancelled_authorize"} else "provider_error"
        return _oauth_redirect(f"/login?mode={mode}&oauth_error={code}")
    try:
        tokens = await social_auth.exchange_code(provider, code=str(params.get("code") or ""),
                                                 verifier=str(data.get("v") or ""), base_url=_app_base_url(request))
        claims = await social_auth.verify_id_token(provider, str(tokens["id_token"]), nonce=str(data.get("n") or ""))
        profile = social_auth.profile_from_claims(provider, claims, params.get("user"))
        async with get_session() as session:
            user_id, _created = await social_auth.resolve_social_account(
                session, provider, profile, consent=bool(data.get("c")), marketing=bool(data.get("m")),
                terms_version=CURRENT_PLATFORM_TERMS_VERSION, ip_address=_client_ip(request))
            await session.commit()
    except social_auth.SocialAuthError as exc:
        target = "register" if str(exc) == "consent_required" else mode
        return _oauth_redirect(f"/login?mode={target}&oauth_error={exc}")
    except Exception as exc:
        logger.warning("[oauth] %s sign-in failed error=%s", provider, type(exc).__name__)
        return _oauth_redirect(f"/login?mode={mode}&oauth_error=unavailable")
    landing = _oauth_redirect(str(data.get("r") or "/app"))
    try:
        result = await _create_login_response(landing, request, user_id=user_id, client_type="web", device_id=None)
    except HTTPException:
        return _oauth_redirect("/login?oauth_error=account_unavailable")
    if result.get("mfa_required"):
        # The fragment never reaches a server or a Referer header.
        return _oauth_redirect(f"/login?returnTo={quote(str(data.get('r') or '/app'), safe='')}#mfa={result['mfa_token']}")
    return landing


@router.get("/auth/oauth/{provider}/callback")
async def oauth_callback_get(provider: str, request: Request) -> Response:
    return await _oauth_callback(provider, request, {k: str(v) for k, v in request.query_params.items()})


@router.post("/auth/oauth/{provider}/callback")
async def oauth_callback_post(provider: str, request: Request) -> Response:
    from urllib.parse import parse_qsl

    body = await request.body()
    if len(body) > 64 * 1024:
        return _oauth_redirect("/login?oauth_error=provider_error")
    params = dict(parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True))
    return await _oauth_callback(provider, request, params)


@router.get("/public/track-record")
async def public_track_record() -> dict[str, Any]:
    """Live record of delivered signals, misses included; no login needed (9 Nov 2026)."""
    from services.public_track_record import cached_track_record

    try:
        return await cached_track_record(
            lambda: get_session(label="platform.public_track_record", timeout_seconds=10.0)
        )
    except Exception as exc:
        logger.warning("[public_track_record] unavailable error=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Track record is temporarily unavailable") from exc


class TradeIdeaRequest(BaseModel):
    asset: str = Field(min_length=2, max_length=32)
    direction: str = Field(min_length=3, max_length=8)
    entry: float = Field(gt=0)
    stop_loss: float = Field(gt=0)
    take_profit: list[float] = Field(min_length=1, max_length=3)
    timeframe: str = Field(default="1h", max_length=4)
    notes: str = Field(default="", max_length=500)


@router.post("/trade-ideas")
async def trade_idea_analyse(
    payload: TradeIdeaRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Analyse a trade the user plans to take, save it and track how it ends (10 Nov 2026)."""
    from services.trade_ideas import IdeaError, submit

    try:
        async with get_session(label="platform.trade_idea", timeout_seconds=40.0) as session:
            result = await submit(session, user_id=int(user["id"]), tier=str(user.get("tier") or "free"),
                                  raw=payload.model_dump(), source="web")
            await session.commit()
    except IdeaError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    result.pop("features", None)
    return result


@router.get("/trade-ideas")
async def trade_idea_history(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """The user's analysed ideas, how each ended, and their hit rate."""
    from services.trade_ideas import daily_limit, history, used_today

    async with get_session(label="platform.trade_idea_history", timeout_seconds=10.0) as session:
        out = await history(session, int(user["id"]))
        out["used_today"] = await used_today(session, int(user["id"]))
        await session.rollback()
    out["daily_limit"] = daily_limit(str(user.get("tier") or "free"))
    return out


@router.get("/learning/lessons")
async def learning_lessons(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """What the bot has learned from every resolved trade (ml/trade_review.py)."""
    from ml.trade_review import lessons_text, load_snapshot

    snap = await load_snapshot() or {}
    keep = ("generated_at", "resolved_trades", "overall", "by_class", "lessons", "harmful", "trends", "method")
    return {**{k: snap.get(k) for k in keep}, "text": lessons_text(snap or None)}


@router.get("/signals/{signal_id}/review")
async def signal_review(signal_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """Why this signal worked or failed, what helped, what hurt, and what to change."""
    from ml.trade_review import load_snapshot

    ref = str(signal_id or "").strip()
    if not ref or len(ref) > 64:
        raise HTTPException(status_code=422, detail="Invalid signal reference")
    reviews = (await load_snapshot() or {}).get("reviews") or {}
    operator = _platform_operator_authority(user) in {"OWNER", "ADMIN"}
    async with get_session(label="platform.signal_review", timeout_seconds=5.0) as session:
        row = (await session.execute(
            text("SELECT signal_id FROM signals WHERE display_id = :r OR signal_id = :r LIMIT 1"),
            {"r": ref},
        )).first()
        received = operator
        if row is not None and not operator:
            # Same rule as the signal page: only a signal this account received.
            received = (await session.execute(
                text(
                    "SELECT 1 FROM signal_deliveries WHERE user_id=:uid AND sent_ok=TRUE AND signal_id=:sid "
                    "UNION ALL SELECT 1 FROM notification_events WHERE user_id=:uid AND event_type='signal' "
                    "AND channel_data->>'signal_id'=:sid LIMIT 1"
                ),
                {"uid": int(user["id"]), "sid": str(row[0])},
            )).first() is not None
        await session.rollback()
    review = reviews.get(str(row[0])) if row is not None and received else None
    if review is None:
        raise HTTPException(status_code=404, detail="No review yet: reviews are written once a trade resolves.")
    return review


_DAILY_TOP_CACHE: dict[str, Any] = {}


@router.get("/public/filter-check")
async def public_filter_check() -> dict[str, Any]:
    """Aggregate only: how the setups our filters turned away went afterwards (no symbols or levels)."""
    from services.gate_scorecard import latest, public_summary

    summary = public_summary(latest())
    return {"available": bool(summary), "summary": summary,
            "note": "Setups the filters turned away, checked against later prices. Before fees; past results do not guarantee future ones."}


@router.get("/public/daily-top")
async def public_daily_top() -> dict[str, Any]:
    """Top three delivered signals per asset class in the last 24h, no levels (10 Nov 2026)."""
    import time as _time

    from services.daily_teaser import daily_top

    cached = _DAILY_TOP_CACHE.get("value")
    if cached and _time.monotonic() - float(_DAILY_TOP_CACHE.get("at") or 0) < 300:
        return cached
    try:
        async with get_session(label="platform.public_daily_top", timeout_seconds=10.0) as session:
            top = await daily_top(session)
            await session.rollback()
    except Exception as exc:
        logger.warning("[public_daily_top] unavailable error=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Daily top list is temporarily unavailable") from exc
    value = {"window_hours": 24, "classes": top,
             "note": "Scores rank setups; they are not a chance of winning. Levels go to paid tiers in real time."}
    _DAILY_TOP_CACHE.update(value=value, at=_time.monotonic())
    return value


@router.get("/capabilities")
async def capabilities() -> dict[str, Any]:
    return {
        "account_model": "canonical_user_multi_identity",
        "login_methods": [
            "email_password",
            "email_magic_link",
            "telegram_activation",
            "telegram_login",
            "telegram_mini_app",
            "totp_mfa",
        ],
        "planned_login_methods": ["passkey", "institutional_sso"],
        "social_login_providers": _social_login_providers(),
        "clients": ["telegram", "web", "pwa", "android", "ios", "api"],
        "live_execution_enabled": False,
    }


@router.get("/command-catalog")
async def command_catalog(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """Expose the canonical Telegram capability catalogue with web destinations.

    The catalogue is filtered by the same tier/owner authority used by Telegram,
    so the website can present one complete cross-channel capability map without
    inventing a second entitlement model.
    """
    from core.tier_policy import tier_rank
    from signalrank_telegram.command_catalog import COMMANDS, normalized_tier

    authority = _platform_operator_authority(user)
    effective_tier = normalized_tier(authority or str(user.get("tier") or "FREE").upper())
    effective_rank = tier_rank(effective_tier)
    section_views = {
        "Getting started": "overview",
        "Account": "account",
        "Signals": "signals",
        "Market": "markets",
        "Preferences": "account",
        "Paper trading": "paper",
        "Referrals": "account",
        "Support": "support",
        "Analytics": "performance",
        "Broker": "account",
        "VIP analytics": "performance",
        "VIP controls": "account",
        "VIP signals": "signals",
        "Admin": "ops",
        "Adaptive": "ops",
        "Owner": "ops",
        "Admin diagnostics": "ops",
        "Owner diagnostics": "ops",
    }
    command_views = {
        "liveprice": "tools",
        "analyze": "tools",
        "alerts": "tools",
        "notify": "tools",
        "dashboard": "overview",
        "portfolio": "portfolio",
        "mission": "overview",
        "history": "signals",
        "proof": "evidence",
        "performance": "performance",
        "stats": "performance",
        "report": "performance",
        "simulate": "performance",
        "connect_broker": "account",
        "mt5_link": "account",
        "mt5_status": "account",
        "verifybroker": "account",
        "execution": "account",
        "setlot": "account",
        "setrisk": "account",
        "mystats": "account",
        "pricing": "account",
        "upgrade": "account",
        "tiers": "account",
        "devices": "account",
        "security": "account",
        "settings": "account",
        "profile": "account",
        "risk": "account",
        "filter": "account",
        "language": "account",
        "timezone": "account",
        "feedback": "support",
        "faq": "support",
        "disclaimer": "support",
        "myid": "account",
        "invite": "account",
        "referral": "account",
        "referral_rewards": "account",
        "referral_leaderboard": "account",
        "cancel": "account",
        "quality": "markets",
        "privacy": "account",
        "apikey": "account",
    }
    items = []
    for spec in COMMANDS:
        if tier_rank(spec.tier) > effective_rank:
            continue
        view = command_views.get(spec.name) or section_views.get(spec.section) or "tools"
        items.append(
            {
                "name": spec.name,
                "description": spec.description,
                "minimum_tier": spec.tier,
                "section": spec.section,
                "web_view": view,
                "operator_only": view == "ops",
            }
        )
    return {
        "effective_tier": effective_tier,
        "authority": authority,
        "count": len(items),
        "telegram_menu_limit": 100,
        "commands": items,
        "sections": sorted({item["section"] for item in items}),
        "parity_model": "shared_services_same_entitlements",
    }


def _claude_provider_status() -> dict[str, Any]:
    try:
        from services.claude_ai import provider_status

        return dict(provider_status())
    except Exception:
        return {"provider": "claude", "available": False}


@router.get("/operator/overview")
async def operator_overview(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    authority = _platform_operator_authority(user)
    if authority not in {"OWNER", "ADMIN"}:
        raise HTTPException(status_code=403, detail="Operator access required")
    from core.env import env_bool
    from services.openai_ai import provider_status as openai_provider_status

    return {
        "authority": authority,
        "release": {
            "branch": str(os.getenv("RAILWAY_GIT_BRANCH") or os.getenv("GIT_BRANCH") or ""),
            "commit": str(os.getenv("RAILWAY_GIT_COMMIT_SHA") or os.getenv("GIT_COMMIT") or ""),
            "environment": str(os.getenv("RAILWAY_ENVIRONMENT_NAME") or os.getenv("SIGNALRANK_ENV_PROFILE") or ""),
        },
        "ai": {**dict(openai_provider_status() or {}), "claude": _claude_provider_status()},
        "execution": {
            "live_financial_features_enabled": env_bool("LIVE_FINANCIAL_FEATURES_ENABLED", False),
            "real_execution_enabled": env_bool("REAL_EXECUTION_ENABLED", False),
            "auto_execution_enabled": env_bool("AUTO_EXECUTION_ENABLED", False),
            "kill_switch": env_bool("GLOBAL_EXECUTION_KILL_SWITCH", True),
        },
    }


@router.get("/operator/replay-evidence")
async def operator_replay_evidence(
    days: int = Query(30, ge=1, le=365),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Do shadow trade-replay odds predict tracked outcomes? Owner/admin only; read only."""
    if _platform_operator_authority(user) not in {"OWNER", "ADMIN"}:
        raise HTTPException(status_code=403, detail="Operator access required")
    from services.replay_shadow import evidence

    async with get_session(label="platform.replay_evidence", timeout_seconds=60.0) as session:
        await session.execute(text("SELECT set_config('statement_timeout', '45000', true)"))
        data = await evidence(session, days=days)
        await session.rollback()
    return data


@router.get("/operator/claude-research")
async def operator_claude_research(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """Weekly Claude trading research: hypotheses with sources and shadow tests (owner/admin only)."""
    if _platform_operator_authority(user) not in {"OWNER", "ADMIN"}:
        raise HTTPException(status_code=403, detail="Operator access required")
    from services.claude_research import latest

    return latest() or {"ok": False, "result": None, "sources": [],
                        "note": "The first research pass runs about two hours after the analytics service starts, "
                                "once ANTHROPIC_API_KEY is set; then weekly."}


@router.get("/operator/daily-pick")
async def operator_daily_pick(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """Shadow daily pick: the day's best setup by measured win rate and how the picks ended (owner/admin)."""
    if _platform_operator_authority(user) not in {"OWNER", "ADMIN"}:
        raise HTTPException(status_code=403, detail="Operator access required")
    from services.daily_pick import summary

    return summary()


@router.get("/operator/claude-brief")
async def operator_claude_brief(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """Daily Claude system brief: advisory reading of the system's own evidence (owner/admin only)."""
    if _platform_operator_authority(user) not in {"OWNER", "ADMIN"}:
        raise HTTPException(status_code=403, detail="Operator access required")
    from services.claude_ai import claude_available
    from services.claude_brief import latest

    document = latest()
    if document:
        return document
    return {"ok": False, "brief": None, "history": [],
            "status": "collecting" if claude_available() else "claude_not_configured",
            "note": ("The first brief is written about 30 minutes after the analytics service starts."
                     if claude_available() else
                     "Add ANTHROPIC_API_KEY on the server (sudo sr env-set ANTHROPIC_API_KEY) to turn on the daily brief.")}


@router.get("/operator/gate-scorecard")
async def operator_gate_scorecard(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """How setups each gate turned away actually turned out (shadow; owner/admin only; from Redis)."""
    if _platform_operator_authority(user) not in {"OWNER", "ADMIN"}:
        raise HTTPException(status_code=403, detail="Operator access required")
    from services.gate_scorecard import latest

    document = latest()
    return document or {"gates": [], "status": "collecting",
                        "note": "The first scorecard is built about 15 minutes after the analytics service starts."}


@router.get("/operator/diagnostics")
async def operator_diagnostics(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    authority = _platform_operator_authority(user)
    if authority not in {"OWNER", "ADMIN"}:
        raise HTTPException(status_code=403, detail="Operator access required")

    from core.circuit_breaker import get_provider_breaker_snapshot
    from core.env import runtime_environment_name
    from core.redis_state import state as redis_state
    from data import fetcher
    from services.outcome_reconciliation import outcome_projection_health
    from services.performance_ledger import performance_ledger_health
    from engine.adaptive.lifecycle import health_monitor_snapshot

    environment = str(runtime_environment_name("development") or "development").lower()
    unhealthy = []
    try:
        unhealthy = [
            {"provider": str(name), "down_minutes": float(minutes)}
            for name, minutes in fetcher.get_unhealthy_providers()
        ]
    except Exception:
        unhealthy = []
    try:
        provider_circuits = dict(get_provider_breaker_snapshot() or {})
    except Exception:
        provider_circuits = {}

    db_ok = True
    db_error = None
    performance = {}
    outcomes = {}
    payment = {}
    try:
        async with get_session(label="platform.operator.diagnostics", timeout_seconds=12.0) as session:
            await session.execute(text("SELECT 1"))
            performance = await performance_ledger_health(session, days=30, environment=environment)
            outcomes = await outcome_projection_health(session, days=30)
            from sqlalchemy import func, select
            from db.models import PaymentEvent, PaymentReceipt, ProcessedWebhookEvent

            event_count = int((await session.execute(select(func.count(PaymentEvent.id)))).scalar_one() or 0)
            receipt_count = int((await session.execute(select(func.count(PaymentReceipt.id)))).scalar_one() or 0)
            pending_hooks = int(
                (
                    await session.execute(
                        select(func.count(ProcessedWebhookEvent.id)).where(
                            func.lower(ProcessedWebhookEvent.status).in_(("pending", "failed"))
                        )
                    )
                ).scalar_one()
                or 0
            )
            payment = {
                "payment_events": event_count,
                "payment_receipts": receipt_count,
                "pending_or_failed_webhooks": pending_hooks,
                "receipt_gap": max(0, event_count - receipt_count),
            }
            await session.rollback()
    except Exception as exc:
        db_ok = False
        db_error = f"{type(exc).__name__}: {exc}"

    engine_cycle: dict[str, Any] = {}
    try:
        import asyncio as _asyncio

        raw_cycle = await _asyncio.to_thread(redis_state.get_sync, "engine:last_cycle")
        parsed_cycle = raw_cycle if isinstance(raw_cycle, dict) else json.loads(str(raw_cycle)) if raw_cycle else {}
        if isinstance(parsed_cycle, dict):
            pipeline = parsed_cycle.get("pipeline_stats")
            pipeline = pipeline if isinstance(pipeline, dict) else {}

            def _cycle_value(key: str, default: Any = None) -> Any:
                value = parsed_cycle.get(key)
                if value is None:
                    value = pipeline.get(key)
                return default if value is None else value

            engine_cycle = {
                "status": str(_cycle_value("status", "unknown") or "unknown"),
                "cycle": _cycle_value("cycle"),
                "round": _cycle_value("round"),
                "started_at": _cycle_value("started_at"),
                "completed_at": _cycle_value("completed_at"),
                "duration_ms": _cycle_value("duration_ms"),
                "class_counts": dict(_cycle_value("class_counts", {}) or {}),
                "market_data_assets": int(_cycle_value("market_data_assets", 0) or 0),
                "strategy_signals": int(_cycle_value("strategy_signals", 0) or 0),
                "strict_candidates": int(_cycle_value("strict_candidates", 0) or 0),
                "ml_passed": int(_cycle_value("ml_passed", 0) or 0),
                "ml_recovery_passed": int(_cycle_value("ml_recovery_passed", 0) or 0),
                "risk_passed": int(_cycle_value("risk_passed", 0) or 0),
                "final_signals": int(_cycle_value("final_signals", 0) or 0),
                "stored": int(_cycle_value("stored", 0) or 0),
                "dispatched": int(_cycle_value("dispatched", 0) or 0),
                "ml_raw_probability_max": _cycle_value("ml_raw_probability_max"),
                "ml_calibrated_probability_max": _cycle_value("ml_calibrated_probability_max"),
                "ml_threshold_raw": _cycle_value("ml_threshold_raw"),
                "max_score_pre_threshold": _cycle_value("max_score_pre_threshold"),
                "max_score": _cycle_value("max_score"),
                "quality_rejected": int(_cycle_value("quality_rejected", 0) or 0),
                "advanced_filter_failed": int(_cycle_value("advanced_filter_failed", 0) or 0),
                "risk_failed": int(_cycle_value("risk_failed", 0) or 0),
                "score_rejected": int(_cycle_value("score_rejected", 0) or 0),
                "top_rejections": {
                    "quality": list(_cycle_value("quality_rejected_top", []) or [])[:5],
                    "structure": list(_cycle_value("advanced_filter_top", []) or [])[:5],
                    "risk": list(_cycle_value("risk_failed_top", []) or [])[:5],
                    "score": list(_cycle_value("score_rejected_top", []) or [])[:5],
                    "market_data": list(_cycle_value("market_data_failure_top", []) or [])[:5],
                },
            }
    except Exception as exc:
        engine_cycle = {"status": "unavailable", "error": f"{type(exc).__name__}: {exc}"}

    kill = await redis_state.get_killswitch()
    # 24 Dec 2026: the full /readyz detail (signal funnel, ML gates, rejection reasons) for a
    # signed-in owner, so diagnosis does not depend on server access or READYZ_DETAIL_TOKEN.
    readiness: dict[str, Any] | None = None
    try:
        import sys

        front = sys.modules.get("railway_main")
        if front is not None and hasattr(front, "_readyz_endpoint"):
            readiness = await asyncio.wait_for(front._readyz_endpoint(Response()), timeout=25.0)
    except Exception as exc:
        readiness = {"status": "unavailable", "error": type(exc).__name__}
    return {
        "readiness": readiness,
        "authority": authority,
        "environment": environment,
        "database": {"ok": db_ok, "error": db_error},
        "redis": {"configured": bool(redis_state.has_redis_sync())},
        "kill_switch": {
            "enabled": bool(getattr(kill, "enabled", True)),
            "reason": str(getattr(kill, "reason", "") or ""),
        },
        "providers": {
            "unhealthy": unhealthy,
            "circuits": provider_circuits,
        },
        "engine": engine_cycle,
        "adaptive_health": health_monitor_snapshot(redis_state),
        "performance": performance,
        "outcomes": outcomes,
        "payments": payment,
    }


@router.post("/operator/ai-test")
async def operator_ai_test(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    authority = _platform_operator_authority(user)
    if authority not in {"OWNER", "ADMIN"}:
        raise HTTPException(status_code=403, detail="Operator access required")
    from services.ai_cost_ledger import ai_usage_attribution
    from services.openai_ai import provider_status, test_connection

    status = dict(provider_status() or {})
    if not bool(status.get("key_configured")):
        raise HTTPException(status_code=409, detail="AI backend API key is not configured")
    with ai_usage_attribution(user_id=int(user["id"]), workload="diagnostics"):
        result = await test_connection()
    return {"authority": authority, "status": status, "test": result}


@router.get("/operator/request-identity")
async def operator_request_identity(request: Request, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """Owner check after deployment: which client address the server derived, and from where.

    Echoes only the caller's own request. Open it in a browser and compare
    ``client_ip`` with your public address; a forged X-Forwarded-For must not change it.
    """
    authority = _platform_operator_authority(user)
    if authority != "OWNER":
        raise HTTPException(status_code=403, detail="Strict owner access required")
    from core.client_ip import resolve_client_ip, trusted_header

    ip, source = resolve_client_ip(request)
    return {
        "client_ip": ip,
        "source": source,
        "trusted_header": trusted_header() or None,
        "signed_proxy_configured": len(str(os.getenv("SIGNALRANK_CLIENT_IP_SECRET") or "")) >= 32,
        "x_forwarded_for_received": request.headers.get("x-forwarded-for"),
        "x_real_ip_received": request.headers.get("x-real-ip"),
        "railway_edge": request.headers.get("x-railway-edge"),
    }


@router.get("/operator/ai-spend")
async def operator_ai_spend(
    days: int = Query(30, ge=1, le=366),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Estimated Claude/OpenAI/Gemini spend by provider, workload, model and user, with budgets and alerts."""
    authority = _platform_operator_authority(user)
    if authority not in {"OWNER", "ADMIN"}:
        raise HTTPException(status_code=403, detail="Operator access required")
    from services.ai_cost_ledger import spend_summary

    try:
        summary = await spend_summary(days=days)
    except Exception as exc:
        logger.warning("[operator] ai spend summary failed err=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="AI spend ledger unavailable")
    return {"authority": authority, **summary}


async def _audit_operator_action(user: dict[str, Any], event_type: str, metadata: dict[str, Any]) -> bool:
    """Best effort: a control action must never fail because its audit row could not be written."""
    try:
        from services.platform.identity import record_security_event

        async with get_session(label="platform.operator.audit", timeout_seconds=5.0) as session:
            await record_security_event(session, user_id=int(user["id"]), event_type=event_type,
                                        severity="warning", session_id=user.get("session_id"), metadata=metadata)
            await session.commit()
        return True
    except Exception as exc:
        logger.error("[operator] audit write failed event=%s err=%s", event_type, type(exc).__name__)
        return False


@router.post("/operator/kill-switch")
async def operator_kill_switch(
    payload: OperatorKillSwitchRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    authority = _platform_operator_authority(user)
    if authority != "OWNER":
        raise HTTPException(status_code=403, detail="Strict owner access required")
    from core.redis_state import state as redis_state

    action = str(payload.action or "status").lower()
    if action in {"on", "off"} and payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Explicit confirmation is required")
    if action == "on":
        await redis_state.set_killswitch(True, reason="platform_owner_kill_switch")
    elif action == "off":
        await redis_state.set_killswitch(False, reason="platform_owner_release")
    if action in {"on", "off"}:
        await _audit_operator_action(user, "operator.kill_switch_" + action, {"scope": "global"})
    status = await redis_state.get_killswitch()
    return {
        "authority": authority,
        "enabled": bool(getattr(status, "enabled", True)),
        "reason": str(getattr(status, "reason", "") or ""),
    }


@router.post("/operator/kill-switch/scoped")
async def operator_scoped_kill_switch(
    payload: OperatorScopedKillSwitchRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Engage or release one strategy, instrument or asset-class execution switch."""
    authority = _platform_operator_authority(user)
    if authority != "OWNER":
        raise HTTPException(status_code=403, detail="Strict owner access required")
    from core.redis_state import state as redis_state
    from core.scoped_kill_switch import apply_change

    action = str(payload.action or "status").lower()
    try:
        document = await redis_state.get_scoped_killswitches()
    except Exception:
        raise HTTPException(status_code=503, detail="Kill-switch store unavailable; execution stays blocked")
    if action in {"on", "off"}:
        if payload.confirm is not True:
            raise HTTPException(status_code=422, detail="Explicit confirmation is required")
        if not payload.scope or not payload.key:
            raise HTTPException(status_code=422, detail="scope and key are required")
        _require_recent_auth(user)
        actor = f"owner:{user.get('public_user_id') or user.get('id') or 'unknown'}"
        try:
            document = apply_change(
                document, scope=payload.scope, key=payload.key, active=(action == "on"),
                actor=actor, reason=payload.reason,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
        await redis_state.set_scoped_killswitches(document)
        logger.warning("[operator] scoped kill switch %s %s:%s by %s", action, payload.scope, payload.key, actor)
        await _audit_operator_action(user, "operator.kill_switch_" + action,
                                     {"scope": payload.scope, "key": document["audit"][-1]["key"],
                                      "reason": payload.reason})
    return {
        "authority": authority,
        "switches": document.get("switches") or {},
        "audit": list(document.get("audit") or [])[-20:],
    }


@router.get("/operator/account-merges")
async def operator_account_merges(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """Telegram/web merges waiting for review (owners and admins)."""
    authority = _platform_operator_authority(user)
    if authority not in {"OWNER", "ADMIN"}:
        raise HTTPException(status_code=403, detail="Operator access required")
    async with get_session(label="platform.operator.account_merges", timeout_seconds=8.0) as session:
        rows = (await session.execute(text(
            "SELECT merge_id, canonical_user_id, merged_user_id, created_at FROM account_merge_records "
            "WHERE status = 'pending_review' ORDER BY created_at ASC LIMIT 200"
        ))).mappings().all()
        await session.rollback()
    return {"authority": authority, "pending": [dict(row) for row in rows]}


@router.get("/operator/account-merges/{merge_id}")
async def operator_account_merge_preview(merge_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """Read-only preview of what a merge would move, keep and never move."""
    authority = _platform_operator_authority(user)
    if authority not in {"OWNER", "ADMIN"}:
        raise HTTPException(status_code=403, detail="Operator access required")
    from services.platform.account_merge import MergeRefused, plan_account_merge

    async with get_session(label="platform.operator.account_merge_preview", timeout_seconds=15.0) as session:
        try:
            plan = await plan_account_merge(session, merge_id)
        except MergeRefused as exc:
            raise HTTPException(status_code=409, detail=str(exc))
        finally:
            await session.rollback()
    return {"authority": authority, "plan": plan}


@router.post("/operator/account-merges/{merge_id}/apply")
async def operator_account_merge_apply(
    merge_id: str,
    payload: OperatorAccountMergeRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Complete a reviewed merge; owner only, confirmed, recent sign-in, single transaction."""
    authority = _platform_operator_authority(user)
    if authority != "OWNER":
        raise HTTPException(status_code=403, detail="Strict owner access required")
    if payload.confirm is not True or payload.confirm_merge_id != merge_id:
        raise HTTPException(status_code=422, detail="Confirm by repeating the merge id")
    _require_recent_auth(user)
    from services.platform.account_merge import MergeRefused, apply_account_merge

    async with get_session(label="platform.operator.account_merge_apply", timeout_seconds=60.0) as session:
        try:
            evidence = await apply_account_merge(session, merge_id, reviewer_user_id=int(user["id"]))
        except MergeRefused as exc:
            await session.rollback()
            raise HTTPException(status_code=409, detail=str(exc))
        await session.commit()
    logger.warning("[operator] account merge %s completed by user %s", merge_id, user.get("id"))
    return {"authority": authority, "merge": evidence}


@router.get("/operator/maintenance")
async def operator_maintenance(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    authority = _platform_operator_authority(user)
    if authority != "OWNER":
        raise HTTPException(status_code=403, detail="Strict owner access required")

    import asyncio
    from core.env import runtime_environment_name
    from core.redis_state import state as redis_state
    from sqlalchemy import func, select
    from db.models import (
        OutcomeNotification,
        PaperAccount,
        PaperLedgerEntry,
        PaperPosition,
        PaperTradeAttempt,
        SignalDelivery,
    )

    environment = str(runtime_environment_name("development") or "development").lower()
    retry_key = f"performance_reconciliation:retry:{environment}"
    dlq_key = f"performance_reconciliation:dlq:{environment}"
    status_key = f"performance_reconciliation:status:{environment}"

    retry_raw, dlq_raw, status_raw = await asyncio.gather(
        asyncio.to_thread(redis_state.get_sync, retry_key),
        asyncio.to_thread(redis_state.get_sync, dlq_key),
        asyncio.to_thread(redis_state.get_sync, status_key),
    )
    retry_items = json.loads(retry_raw) if retry_raw else []
    dlq_items = json.loads(dlq_raw) if dlq_raw else []
    last_batch = json.loads(status_raw) if status_raw else {}

    async with get_session(label="platform.operator.maintenance", timeout_seconds=15.0) as session:
        notification_rows = (
            await session.execute(
                select(OutcomeNotification.delivery_state, func.count(OutcomeNotification.id)).group_by(
                    OutcomeNotification.delivery_state
                )
            )
        ).all()
        duplicate_attempts = int(
            (
                await session.execute(
                    select(func.count(OutcomeNotification.id)).where(OutcomeNotification.attempt_count > 1)
                )
            ).scalar_one()
            or 0
        )
        missing_message_proof = int(
            (
                await session.execute(
                    select(func.count(SignalDelivery.id)).where(
                        SignalDelivery.sent_ok.is_(True),
                        SignalDelivery.telegram_message_id.is_(None),
                    )
                )
            ).scalar_one()
            or 0
        )
        paper_accounts = int((await session.execute(select(func.count(PaperAccount.id)))).scalar_one() or 0)
        paper_open = int(
            (
                await session.execute(
                    select(func.count(PaperPosition.position_id)).where(func.lower(PaperPosition.status) == "open")
                )
            ).scalar_one()
            or 0
        )
        paper_closed = int(
            (
                await session.execute(
                    select(func.count(PaperPosition.position_id)).where(func.lower(PaperPosition.status) == "closed")
                )
            ).scalar_one()
            or 0
        )
        paper_attempts = int((await session.execute(select(func.count(PaperTradeAttempt.id)))).scalar_one() or 0)
        paper_skipped = int(
            (
                await session.execute(
                    select(func.count(PaperTradeAttempt.id)).where(
                        func.lower(PaperTradeAttempt.decision).in_(("skip", "rejected", "retry"))
                    )
                )
            ).scalar_one()
            or 0
        )
        paper_ledger = int((await session.execute(select(func.count(PaperLedgerEntry.id)))).scalar_one() or 0)

        adaptive_rows = (
            (
                await session.execute(
                    text(
                        "SELECT profile_id,asset,version,state,is_current,sample_size "
                        "FROM adaptive_asset_profiles ORDER BY is_current DESC,asset,version DESC LIMIT 24"
                    )
                )
            )
            .mappings()
            .all()
        )
        await session.rollback()

    paused = str(redis_state.get_sync("adaptive:optimisation:paused") or "0").lower() in {"1", "true", "yes", "on"}
    return {
        "authority": authority,
        "environment": environment,
        "queues": {
            "performance_retry": len(retry_items),
            "performance_dead_letter": len(dlq_items),
            "dead_letter_sample": dlq_items[-5:],
            "last_performance_batch": last_batch,
        },
        "notifications": {
            "states": {str(name or "unknown"): int(count or 0) for name, count in notification_rows},
            "duplicate_attempt_rows": duplicate_attempts,
            "missing_delivery_proof_rows": missing_message_proof,
        },
        "paper": {
            "accounts": paper_accounts,
            "open_positions": paper_open,
            "closed_positions": paper_closed,
            "trade_attempts": paper_attempts,
            "skipped_or_retry_attempts": paper_skipped,
            "ledger_rows": paper_ledger,
        },
        "adaptive": {
            "paused": paused,
            "profiles": [dict(row) for row in adaptive_rows],
        },
    }


@router.post("/operator/performance-rebuild")
async def operator_performance_rebuild(
    payload: OperatorRebuildRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    authority = _platform_operator_authority(user)
    if authority != "OWNER":
        raise HTTPException(status_code=403, detail="Strict owner access required")
    if payload.action == "apply" and payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Explicit confirmation is required")

    import asyncio
    from core.env import runtime_environment_name
    from core.redis_state import state as redis_state
    from services.performance_ledger import (
        performance_ledger_health,
        reconcile_all_performance_ledgers,
        persist_performance_reconciliation_result,
    )

    environment = str(runtime_environment_name("development") or "development").lower()
    status_key = f"performance_reconciliation:status:{environment}"
    if payload.action == "status":
        raw = await asyncio.to_thread(redis_state.get_sync, status_key)
        async with get_session(label="platform.operator.performance.status", timeout_seconds=15.0) as session:
            health = await performance_ledger_health(session, days=int(payload.days), environment=environment)
            await session.rollback()
        return {
            "action": "status",
            "environment": environment,
            "last_batch": json.loads(raw) if raw else None,
            "health": health,
        }

    async with get_session(label="platform.operator.performance.rebuild", timeout_seconds=45.0) as session:
        result = await reconcile_all_performance_ledgers(
            session,
            environment=environment,
            limit_users=int(payload.limit),
            dry_run=(payload.action == "dry_run"),
            reset_cursor=True,
            persist_cursor=(payload.action == "apply"),
            wrap_cursor=False,
        )
        if payload.action == "apply":
            await session.commit()
        else:
            await session.rollback()
    await persist_performance_reconciliation_result(
        result,
        environment=environment,
        persist_cursor=(payload.action == "apply"),
    )
    return {"action": payload.action, "environment": environment, "result": result.as_dict()}


@router.post("/operator/outcome-rebuild")
async def operator_outcome_rebuild(
    payload: OperatorRebuildRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    authority = _platform_operator_authority(user)
    if authority != "OWNER":
        raise HTTPException(status_code=403, detail="Strict owner access required")
    if payload.action == "apply" and payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Explicit confirmation is required")

    from services.outcome_reconciliation import (
        ensure_outcome_projections,
        outcome_projection_health,
        repair_outcome_notification_outbox,
    )

    if payload.action == "status":
        async with get_session(label="platform.operator.outcome.status", timeout_seconds=15.0) as session:
            health = await outcome_projection_health(session, days=int(payload.days))
            await session.rollback()
        return {"action": "status", "health": health}

    async with get_session(label="platform.operator.outcome.projections", timeout_seconds=45.0) as session:
        projection = await ensure_outcome_projections(session, queue_notifications=False)
        if payload.action == "apply":
            await session.commit()
        else:
            await session.rollback()

    # Notification repair remains independent so a delivery backlog can never
    # erase or block canonical outcome projection truth.
    async with get_session(label="platform.operator.outcome.outbox", timeout_seconds=45.0) as session:
        outbox = await repair_outcome_notification_outbox(
            session,
            limit=max(1, min(int(payload.limit), 100)),
        )
        if payload.action == "apply":
            await session.commit()
        else:
            await session.rollback()
    return {
        "action": payload.action,
        "projection": projection.as_dict(),
        "outbox": outbox.as_dict(),
    }


@router.post("/operator/queue-replay")
async def operator_queue_replay(
    payload: OperatorReplayRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    authority = _platform_operator_authority(user)
    if authority != "OWNER":
        raise HTTPException(status_code=403, detail="Strict owner access required")
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Explicit confirmation is required")

    import asyncio
    from core.env import runtime_environment_name
    from core.redis_state import state as redis_state

    environment = str(runtime_environment_name("development") or "development").lower()
    if payload.target == "dead_letter":
        dlq_key = f"performance_reconciliation:dlq:{environment}"
        retry_key = f"performance_reconciliation:retry:{environment}"
        dlq_raw = await asyncio.to_thread(redis_state.get_sync, dlq_key)
        retry_raw = await asyncio.to_thread(redis_state.get_sync, retry_key)
        dlq_items = json.loads(dlq_raw) if dlq_raw else []
        retry_items = json.loads(retry_raw) if retry_raw else []
        moved = 0
        for item in dlq_items:
            if not isinstance(item, dict):
                continue
            retry_items.append(
                {
                    "internal_user_id": int(item.get("internal_user_id") or 0),
                    "telegram_user_id": int(item.get("telegram_user_id") or 0),
                    "attempts": 1,
                    "last_error_code": str(item.get("last_error_code") or "replay"),
                    "last_failed_at": datetime.now().isoformat(),
                }
            )
            moved += 1
        await asyncio.to_thread(redis_state.set_sync, retry_key, json.dumps(retry_items, sort_keys=True))
        await asyncio.to_thread(redis_state.set_sync, dlq_key, json.dumps([], sort_keys=True))
        return {"target": "dead_letter", "moved": moved}

    from services.performance_ledger import (
        reconcile_all_performance_ledgers,
        persist_performance_reconciliation_result,
    )

    async with get_session(label="platform.operator.queue_replay", timeout_seconds=45.0) as session:
        result = await reconcile_all_performance_ledgers(
            session,
            environment=environment,
            dry_run=False,
            reset_cursor=False,
            persist_cursor=True,
            wrap_cursor=False,
        )
        await session.commit()
    await persist_performance_reconciliation_result(result, environment=environment, persist_cursor=True)
    return {"target": "performance", "result": result.as_dict()}


@router.post("/operator/adaptive")
async def operator_adaptive(
    payload: OperatorAdaptiveRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    authority = _platform_operator_authority(user)
    if authority != "OWNER":
        raise HTTPException(status_code=403, detail="Strict owner access required")
    from core.redis_state import state as redis_state

    action = str(payload.action).lower()
    if action in {"pause", "resume"} and payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Explicit confirmation is required")
    if action == "pause":
        redis_state.set_sync("adaptive:optimisation:paused", "1")
    elif action == "resume":
        redis_state.set_sync("adaptive:optimisation:paused", "0")

    paused = str(redis_state.get_sync("adaptive:optimisation:paused") or "0").lower() in {"1", "true", "yes", "on"}
    asset = str(payload.asset or "").strip().upper() or None
    async with get_session(label="platform.operator.adaptive", timeout_seconds=10.0) as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT profile_id,asset,version,state,is_current,sample_size,data_sufficiency_score,metadata "
                        "FROM adaptive_asset_profiles WHERE (CAST(:asset AS TEXT) IS NULL OR asset=:asset) "
                        "ORDER BY asset,is_current DESC,version DESC LIMIT 24"
                    ),
                    {"asset": asset},
                )
            )
            .mappings()
            .all()
        )
        await session.rollback()
    return {"action": action, "paused": paused, "profiles": [dict(row) for row in rows]}


@router.get("/operator/research")
async def operator_research(asset: str | None = None, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if _platform_operator_authority(user) not in {"OWNER", "ADMIN"}:
        raise HTTPException(status_code=403, detail="Operator access required")
    from engine.adaptive.research_ledger import research_snapshot
    async with get_session(label="platform.operator.research", timeout_seconds=6.0) as session:
        return await research_snapshot(session, asset=str(asset).strip().upper() if asset else None)


@router.get("/operator/health-baseline")
async def operator_health_baseline(profile_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if _platform_operator_authority(user) not in {"OWNER", "ADMIN"}:
        raise HTTPException(status_code=403, detail="Operator access required")
    if not 1 <= len(profile_id) <= 128:
        raise HTTPException(status_code=422, detail="Invalid profile identity")
    from engine.adaptive.health_baselines import health_baseline_snapshot
    async with get_session(label="platform.operator.health_baseline", timeout_seconds=6) as session:
        return await health_baseline_snapshot(session, profile_id)


@router.post("/operator/health-baseline")
async def operator_approve_health_baseline(payload: OperatorHealthBaselineRequest,
        user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if _platform_operator_authority(user) != "OWNER":
        raise HTTPException(status_code=403, detail="Strict owner access required")
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Explicit confirmation is required")
    from engine.adaptive.health_baselines import HealthConditions, approve_health_baseline
    try:
        conditions = HealthConditions(**payload.conditions)
        async with get_session(label="platform.operator.health_baseline.approve", timeout_seconds=6) as session:
            result = await approve_health_baseline(session, profile_id=payload.profile_id,
                profile_version=payload.profile_version, approved_by=user["id"], conditions=conditions)
            await session.commit()
            return result
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/operator/business")
async def operator_business(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    authority = _platform_operator_authority(user)
    if authority != "OWNER":
        raise HTTPException(status_code=403, detail="Strict owner access required")
    from sqlalchemy import func, select
    from db.models import PaymentEvent, Subscription, User

    async with get_session(label="platform.operator.business", timeout_seconds=15.0) as session:
        total_users = int((await session.execute(select(func.count(User.id)))).scalar_one() or 0)
        active_rows = (
            await session.execute(
                select(Subscription.tier, func.count(Subscription.id))
                .where(
                    Subscription.status == "active",
                    Subscription.expires_at.is_not(None),
                    Subscription.expires_at > func.now(),
                )
                .group_by(Subscription.tier)
            )
        ).all()
        revenue_rows = (
            await session.execute(
                select(
                    PaymentEvent.kind,
                    PaymentEvent.tier,
                    func.coalesce(func.sum(PaymentEvent.amount_ngn), 0),
                ).group_by(PaymentEvent.kind, PaymentEvent.tier)
            )
        ).all()
        plan_rows = (
            await session.execute(
                select(
                    PaymentEvent.tier,
                    PaymentEvent.duration_days,
                    PaymentEvent.plan_code,
                    func.coalesce(func.sum(PaymentEvent.amount_ngn), 0),
                )
                .where(PaymentEvent.kind == "subscription")
                .group_by(PaymentEvent.tier, PaymentEvent.duration_days, PaymentEvent.plan_code)
                .order_by(func.coalesce(func.sum(PaymentEvent.amount_ngn), 0).desc())
                .limit(10)
            )
        ).all()
        await session.rollback()

    active = {str(tier or "unknown").lower(): int(count or 0) for tier, count in active_rows}
    by_kind: dict[str, int] = {}
    by_tier: dict[str, int] = {}
    for kind, tier, amount in revenue_rows:
        by_kind[str(kind or "unknown")] = by_kind.get(str(kind or "unknown"), 0) + int(amount or 0)
        by_tier[str(tier or "unknown").lower()] = by_tier.get(str(tier or "unknown").lower(), 0) + int(amount or 0)
    return {
        "authority": authority,
        "users": {"total": total_users, "active_subscriptions_by_tier": active},
        "revenue_ngn": {
            "total": sum(by_kind.values()),
            "by_kind": by_kind,
            "by_tier": by_tier,
            "top_plans": [
                {
                    "tier": str(tier or "unknown"),
                    "duration_days": int(days) if days is not None else None,
                    "plan_code": str(plan_code or "") or None,
                    "amount_ngn": int(amount or 0),
                }
                for tier, days, plan_code, amount in plan_rows
            ],
        },
    }


@router.post("/operator/market-scan")
async def operator_market_scan(
    payload: OperatorMarketScanRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    authority = _platform_operator_authority(user)
    if authority not in {"OWNER", "ADMIN"}:
        raise HTTPException(status_code=403, detail="Operator access required")
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Explicit confirmation is required")

    from datetime import timedelta
    from sqlalchemy import select
    from db.models import AdminEvent, Signal
    from ml.features import extract_features
    from ml.inference import MLFilter
    from utils.timeutils import now_utc_naive

    ml_filter = MLFilter()
    if not bool(getattr(ml_filter, "active", False)):
        raise HTTPException(status_code=409, detail="ML model is not loaded")
    threshold_raw = str(os.getenv("ML_PROB_THRESHOLD") or "").strip()
    threshold = float(threshold_raw) if threshold_raw else None
    cutoff = now_utc_naive() - timedelta(hours=int(payload.hours))

    async with get_session(label="platform.operator.market_scan", timeout_seconds=20.0) as session:
        rows = await session.execute(
            select(Signal)
            .where(
                Signal.created_at >= cutoff,
                Signal.ml_probability.is_(None),
                Signal.expired.is_(False),
            )
            .limit(int(payload.limit))
        )
        signals = rows.scalars().all()

        approved = rejected = errors = 0
        for signal_row in signals:
            try:
                signal_dict = {column.name: getattr(signal_row, column.name) for column in signal_row.__table__.columns}
                features = extract_features(signal_dict, {})
                ok, _prob = ml_filter.ml_filter(features, threshold=threshold)
                if ok:
                    approved += 1
                else:
                    rejected += 1
            except Exception:
                errors += 1

        session.add(
            AdminEvent(
                event_type="platform_force_market_scan",
                actor_telegram_user_id=int(user.get("telegram_user_id") or 0) or None,
                details={
                    "canonical_user_id": int(user["id"]),
                    "total": len(signals),
                    "approved": approved,
                    "rejected": rejected,
                    "errors": errors,
                    "threshold": threshold,
                    "hours": int(payload.hours),
                },
            )
        )
        await session.commit()
    return {
        "authority": authority,
        "total": len(signals),
        "approved": approved,
        "rejected": rejected,
        "errors": errors,
        "threshold": threshold,
        "hours": int(payload.hours),
    }


@router.post("/operator/force-signal")
async def operator_force_signal(
    payload: OperatorForceSignalRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Generate one controlled diagnostic signal using the Telegram owner path's
    market-state and strategy primitives.

    Delivery is restricted to the requesting operator's linked Telegram account.
    This endpoint never broad-fanouts the forced signal and never places a broker
    order. Core quality gates remain active unless the owner supplies the explicit
    override phrase.
    """
    authority = _platform_operator_authority(user)
    if authority not in {"OWNER", "ADMIN"}:
        raise HTTPException(status_code=403, detail="Operator access required")
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Explicit confirmation is required")
    if payload.override_quality:
        if authority != "OWNER":
            raise HTTPException(status_code=403, detail="Only the owner can override diagnostic quality gates")
        if str(payload.override_confirmation or "").strip().upper() != "OVERRIDE QUALITY GATES":
            raise HTTPException(status_code=422, detail="Type OVERRIDE QUALITY GATES to confirm the quality override")

    import asyncio
    from datetime import timedelta
    from uuid import uuid4
    from config import config
    from db.models import AdminEvent, Signal
    from engine.market_state import get_market_state_async
    from engine.strategies.signal_generator import SignalGenerator
    from utils.timeutils import now_utc_naive

    requested_asset = str(payload.asset or "").upper().replace("/", "").strip()
    requested_tf = str(payload.timeframe or "").lower().strip()
    candidate_assets = (
        [requested_asset]
        if requested_asset
        else [
            value.strip().upper().replace("/", "")
            for value in str(getattr(config, "FORCE_SIGNAL_ASSETS", "BTCUSDT,ETHUSDT,XAUUSD,EURUSD") or "").split(",")
            if value.strip()
        ]
    )
    candidate_timeframes = [requested_tf] if requested_tf else ["15m", "1h", "4h"]
    generator = SignalGenerator()
    best_signal = None
    best_asset = None
    best_tf = None
    best_ml_prob = None
    best_regime = "NEUTRAL"
    timeout_s = max(2.0, float(os.getenv("FORCE_SIGNAL_FETCH_TIMEOUT_SECONDS", "8") or 8))

    for asset in candidate_assets:
        for timeframe in candidate_timeframes:
            try:
                market_state = await asyncio.wait_for(
                    get_market_state_async(asset, [timeframe], include_ml=True),
                    timeout=timeout_s,
                )
                tf_data = (market_state.get("timeframes") or {}).get(timeframe) or {}
                candles = tf_data.get("candles") or []
                indicators = tf_data.get("indicators") or {}
                ml_prob = tf_data.get("ml_score")
                if len(candles) < 50:
                    continue
                generated = generator.generate_signals(
                    asset,
                    timeframe,
                    {
                        "candles": candles,
                        "indicators": indicators,
                        "ml_probability": ml_prob,
                    },
                )
                if not generated:
                    continue
                current_best = max(
                    generated,
                    key=lambda item: float(getattr(item, "score", 0) or 0),
                )
                if best_signal is None or float(current_best.score or 0) > float(best_signal.score or 0):
                    best_signal = current_best
                    best_asset = asset
                    best_tf = timeframe
                    best_ml_prob = ml_prob
                    best_regime = str(indicators.get("regime") or "NEUTRAL")
            except Exception:
                continue

    if best_signal is None or best_asset is None or best_tf is None:
        raise HTTPException(
            status_code=409,
            detail={
                "message": "No fresh diagnostic signal could be generated right now",
                "assets_checked": candidate_assets,
                "timeframes_checked": candidate_timeframes,
            },
        )

    score_value = float(getattr(best_signal, "score", 0) or 0)
    try:
        ml_value = None if best_ml_prob is None else float(best_ml_prob)
    except Exception:
        ml_value = None
    min_score = float(getattr(config, "FORCE_SIGNAL_MIN_SCORE", 55.0) or 55.0)
    min_ml = float(getattr(config, "FORCE_SIGNAL_MIN_ML_PROB", 0.0) or 0.0)
    strict_mode = str(getattr(config, "FORCE_SIGNAL_STRICT_MODE", "1") or "1").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    if strict_mode and not payload.override_quality:
        quality_ok = score_value >= min_score and (ml_value is None or ml_value >= min_ml)
        if not quality_ok:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": "Diagnostic force-signal blocked by strict quality gates",
                    "score": score_value,
                    "minimum_score": min_score,
                    "ml_probability": ml_value,
                    "minimum_ml_probability": min_ml,
                    "override_available_to_owner": authority == "OWNER",
                },
            )

    tp_levels: list[float] = []
    try:
        tp_levels = [
            float(level.get("price"))
            for level in (best_signal.take_profit or [])
            if isinstance(level, dict) and level.get("price") is not None
        ]
    except Exception:
        tp_levels = []
    rr_ratio = None
    try:
        if tp_levels:
            risk = abs(float(best_signal.entry) - float(best_signal.stop_loss))
            reward = abs(float(tp_levels[0]) - float(best_signal.entry))
            rr_ratio = reward / risk if risk > 0 else None
    except Exception:
        rr_ratio = None

    signal_id = str(uuid4())
    expires_at = now_utc_naive() + timedelta(hours=12)
    async with get_session(label="platform.operator.force_signal", timeout_seconds=20.0) as session:
        session.add(
            Signal(
                signal_id=signal_id,
                asset=best_asset,
                timeframe=best_tf,
                direction=best_signal.direction,
                entry=float(best_signal.entry),
                stop_loss=float(best_signal.stop_loss),
                take_profit=json.dumps(best_signal.take_profit or []),
                rr_estimate=rr_ratio,
                score=score_value,
                regime=best_regime,
                ml_probability=ml_value,
                strategy_name=str(best_signal.strategy_name),
                strategy_group=str(best_signal.strategy_group),
                strength=float(best_signal.confidence or 0.0),
                fingerprint=f"{best_asset}_{best_tf}_{best_signal.direction}_{int(float(best_signal.entry) or 0)}",
                archived=False,
                expired=False,
                expires_at=expires_at,
            )
        )
        session.add(
            AdminEvent(
                event_type="platform_force_signal",
                actor_telegram_user_id=int(user.get("telegram_user_id") or 0) or None,
                details={
                    "canonical_user_id": int(user["id"]),
                    "signal_id": signal_id,
                    "asset": best_asset,
                    "timeframe": best_tf,
                    "score": score_value,
                    "override_quality": bool(payload.override_quality),
                    "delivery_scope": "operator_only",
                },
            )
        )
        await session.commit()

    signal_payload = {
        "signal_id": signal_id,
        "asset": best_asset,
        "timeframe": best_tf,
        "direction": best_signal.direction,
        "entry": best_signal.entry,
        "stop_loss": best_signal.stop_loss,
        "take_profit": best_signal.take_profit,
        "tp_levels": tp_levels,
        "rr_ratio": rr_ratio,
        "score": score_value,
        "regime": best_regime,
        "ml_probability": ml_value,
        "strategy_name": best_signal.strategy_name,
        "strategy_group": best_signal.strategy_group,
        "strength": best_signal.confidence,
        "confidence": best_signal.confidence,
        "created_at": now_utc_naive(),
        "expires_at": expires_at,
    }

    delivered = False
    delivery_error = None
    telegram_user_id = int(user.get("telegram_user_id") or 0)
    if telegram_user_id > 0:
        try:
            from telegram import Bot
            from signalrank_telegram.bot import _deliver_or_update_signal_sync, _require_telegram_token

            delivered = bool(
                await asyncio.to_thread(
                    _deliver_or_update_signal_sync,
                    Bot(token=_require_telegram_token()),
                    telegram_user_id=telegram_user_id,
                    signal=dict(signal_payload),
                    display_tier="vip",
                )
            )
        except Exception as exc:
            delivery_error = f"{type(exc).__name__}: {exc}"

    return {
        "signal_id": signal_id,
        "asset": best_asset,
        "timeframe": best_tf,
        "direction": str(best_signal.direction),
        "score": score_value,
        "ml_probability": ml_value,
        "rr_ratio": rr_ratio,
        "quality_override": bool(payload.override_quality),
        "delivery_scope": "operator_only",
        "telegram_linked": telegram_user_id > 0,
        "telegram_delivered": delivered,
        "delivery_error": delivery_error,
        "broker_execution_triggered": False,
    }


@router.post("/auth/register", status_code=201)
async def register(payload: RegisterRequest, request: Request, response: Response) -> dict[str, Any]:
    if not is_db_configured():
        raise HTTPException(status_code=503, detail="Database unavailable")
    if payload.platform_terms_accepted is not True:
        raise HTTPException(status_code=422, detail="Accept the Terms of Use before creating an account")
    if payload.privacy_acknowledged is not True:
        raise HTTPException(status_code=422, detail="Acknowledge the Privacy Notice before creating an account")
    if payload.age_eligibility_confirmed is not True:
        raise HTTPException(status_code=422, detail="Confirm that you are at least 18 and legally able to use the service")
    try:
        async with get_session() as session:
            user_id = await create_email_account(
                session,
                email=payload.email,
                password=payload.password,
                display_name=payload.display_name,
            )
            await session.execute(
                text(
                    "UPDATE users SET marketing_consent=:marketing, privacy_consent_at=NOW(), "
                    "terms_version=:terms_version, terms_accepted_at=NOW(), updated_at=NOW() WHERE id=:uid"
                ),
                {
                    "uid": int(user_id),
                    "marketing": bool(payload.marketing_consent),
                    "terms_version": CURRENT_PLATFORM_TERMS_VERSION,
                },
            )
            signup_origin = str(request.headers.get("origin") or request.base_url).rstrip("/")[:255]
            signup_channel = str(payload.signup_source or payload.client_type or "web").strip().lower()[:32] or "web"
            await session.execute(
                text(
                    "INSERT INTO user_acquisition("
                    "user_id,signup_channel,signup_origin,landing_path,http_referrer,referral_code,"
                    "utm_source,utm_medium,utm_campaign,utm_content,utm_term,client_type,metadata"
                    ") VALUES(:uid,:channel,:origin,:path,:referrer,:referral_code,:utm_source,:utm_medium,"
                    ":utm_campaign,:utm_content,:utm_term,:client_type,CAST(:metadata AS JSONB)) "
                    "ON CONFLICT(user_id) DO NOTHING"
                ),
                {
                    "uid": int(user_id),
                    "channel": signup_channel,
                    "origin": signup_origin,
                    "path": str(payload.landing_path or "/app")[:512],
                    "referrer": str(payload.http_referrer or "")[:1024] or None,
                    "referral_code": str(payload.referral_code or "").strip()[:64] or None,
                    "utm_source": str(payload.utm_source or "").strip()[:160] or None,
                    "utm_medium": str(payload.utm_medium or "").strip()[:160] or None,
                    "utm_campaign": str(payload.utm_campaign or "").strip()[:200] or None,
                    "utm_content": str(payload.utm_content or "").strip()[:200] or None,
                    "utm_term": str(payload.utm_term or "").strip()[:200] or None,
                    "client_type": payload.client_type,
                    "metadata": json.dumps(
                        {
                            "host": str(request.url.hostname or "")[:255],
                            "web_first": payload.client_type in {"web", "pwa"},
                            "age_eligibility_confirmed": bool(payload.age_eligibility_confirmed),
                            "age_eligibility_version": CURRENT_PLATFORM_TERMS_VERSION,
                        },
                        separators=(",", ":"),
                    ),
                },
            )
            if payload.referral_code:
                from db.pg_features import process_referral_signup_for_user

                referral_result = await process_referral_signup_for_user(
                    session,
                    referred_user_id=int(user_id),
                    referral_code=payload.referral_code,
                    signup_channel=signup_channel,
                )
                if referral_result.get("status") == "invalid_code":
                    logger.info("[web_signup] invalid referral code ignored user_id=%s", user_id)
            await request_email_verification(session, user_id=user_id, base_url=_app_base_url(request))
            await session.commit()
    except IdentityConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return await _create_login_response(
        response,
        request,
        user_id=user_id,
        client_type=payload.client_type,
        device_id=payload.device_id,
    )


@router.post("/auth/login")
async def login(payload: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
    import asyncio

    from services.platform import login_throttle

    # Keyed on the account, not the client-supplied forwarded address.
    if await asyncio.to_thread(login_throttle.is_locked, payload.email):
        raise HTTPException(
            status_code=429,
            detail="Too many failed sign-in attempts. Wait 15 minutes, or sign in with an email link or reset your password.",
            headers={"Retry-After": str(login_throttle.window_seconds())},
        )
    try:
        async with get_session() as session:
            user_id = await authenticate_email_password(session, email=payload.email, password=payload.password)
            await session.commit()
    except (AuthenticationError, ValueError) as exc:
        await asyncio.to_thread(login_throttle.record_failure, payload.email)
        raise HTTPException(status_code=401, detail="Invalid credentials") from exc
    return await _create_login_response(
        response,
        request,
        user_id=user_id,
        client_type=payload.client_type,
        device_id=payload.device_id,
    )


@router.post("/auth/refresh")
async def refresh(payload: RefreshRequest, request: Request, response: Response) -> dict[str, Any]:
    # Mobile refresh is explicit proof, never authority from a cookie jar.
    cookie_proof = request.cookies.get(REFRESH_COOKIE) if payload.client_type != "mobile" else None
    raw = str(payload.refresh_token or cookie_proof or "").strip()
    if not raw:
        raise HTTPException(status_code=401, detail="Refresh token required")
    try:
        async with get_session() as session:
            try:
                tokens = await rotate_refresh_token(
                    session,
                    refresh_token=raw,
                    user_agent=request.headers.get("user-agent"),
                    ip_address=_client_ip(request),
                )
            except AuthenticationError:
                # Replay detection/expiry can revoke sessions before rejecting
                # the credential. Preserve those security writes on rejection.
                await session.commit()
                raise
            user = await user_snapshot(session, decode_access_token(tokens.access_token)["user_id"])
            if not user or user.get("account_status") != "active":
                raise HTTPException(status_code=401, detail="Account unavailable")
            await session.commit()
    except AuthenticationError as exc:
        rejected = JSONResponse(status_code=401, content={"detail": str(exc)})
        if payload.client_type != "mobile":
            _clear_session_cookies(rejected)
        return rejected
    if payload.client_type != "mobile":
        _set_session_cookies(
            response, access=tokens.access_token, refresh=tokens.refresh_token, session_id=tokens.session_id
        )
    return {**_token_response(tokens, payload.client_type), "user": user}


async def _request_verification_quietly(session: Any, user_id: int, base_url: str) -> None:
    """Send the verification email without ever failing the sign-in it belongs to."""
    nested = getattr(session, "begin_nested", None)
    try:
        if nested is not None:
            async with nested():
                await request_email_verification(session, user_id=user_id, base_url=base_url)
        else:
            await request_email_verification(session, user_id=user_id, base_url=base_url)
    except AuthenticationError:
        pass  # no email on the account, or already verified
    except Exception as exc:  # the account still completes; Settings can resend
        logger.warning("[telegram_complete] verification email not queued user_id=%s error=%s",
                       user_id, type(exc).__name__)


@router.post("/auth/telegram/complete")
async def telegram_activation_complete(
    payload: TelegramActivationCompleteRequest,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    if payload.platform_terms_accepted is not True:
        raise HTTPException(status_code=422, detail="Accept the Terms of Use before activating app access")
    if payload.privacy_acknowledged is not True:
        raise HTTPException(status_code=422, detail="Acknowledge the Privacy Notice before activating app access")
    if payload.age_eligibility_confirmed is not True:
        raise HTTPException(status_code=422, detail="Confirm that you are at least 18 and legally able to use the service")
    try:
        async with get_session() as session:
            user_id = await complete_telegram_activation(
                session,
                token_or_code=payload.token_or_code,
                email=payload.email,
                password=payload.password,
                ip_address=_client_ip(request),
            )
            await session.execute(
                text(
                    "UPDATE users SET marketing_consent=:marketing, privacy_consent_at=NOW(), "
                    "terms_version=:terms_version, terms_accepted_at=NOW(), updated_at=NOW() WHERE id=:uid"
                ),
                {
                    "uid": int(user_id),
                    "marketing": bool(payload.marketing_consent),
                    "terms_version": CURRENT_PLATFORM_TERMS_VERSION,
                },
            )
            from services.platform.identity import record_security_event
            await record_security_event(
                session,
                user_id=int(user_id),
                event_type="account.age_eligibility_confirmed",
                metadata={"version": CURRENT_PLATFORM_TERMS_VERSION, "client_type": payload.client_type},
            )
            # Every sign-up path asks for email verification (owner request, 9 Nov 2026);
            # until 9 Nov only the web form did.
            await _request_verification_quietly(session, int(user_id), _app_base_url(request))
            await session.commit()
    except IdentityConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (AuthenticationError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return await _create_login_response(
        response,
        request,
        user_id=user_id,
        client_type=payload.client_type,
        device_id=payload.device_id,
    )


@router.post("/auth/telegram/login")
async def telegram_login(payload: TelegramLoginRequest, request: Request, response: Response) -> dict[str, Any]:
    bot_token = str(os.getenv("TELEGRAM_BOT_TOKEN") or "")
    if not bot_token:
        raise HTTPException(status_code=503, detail="Telegram login unavailable")
    try:
        verified = validate_telegram_login_payload(payload.payload, bot_token)
        telegram_id = int(verified["id"])
        display_name = " ".join(filter(None, [verified.get("first_name"), verified.get("last_name")])).strip()
        async with get_session() as session:
            user_id = await ensure_telegram_user(
                session,
                telegram_user_id=telegram_id,
                username=verified.get("username"),
                display_name=display_name or None,
            )
            await session.commit()
    except (AuthenticationError, KeyError, ValueError) as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    return await _create_login_response(
        response,
        request,
        user_id=user_id,
        client_type=payload.client_type,
        device_id=payload.device_id,
    )


@router.post("/auth/telegram/mini-app")
async def telegram_mini_app_login(
    payload: TelegramMiniAppLoginRequest,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    bot_token = str(os.getenv("TELEGRAM_BOT_TOKEN") or "")
    if not bot_token:
        raise HTTPException(status_code=503, detail="Telegram Mini App unavailable")
    try:
        verified = validate_telegram_mini_app_init_data(payload.init_data, bot_token)
        tg_user = dict(verified.get("user") or {})
        telegram_id = int(tg_user["id"])
        display_name = " ".join(filter(None, [tg_user.get("first_name"), tg_user.get("last_name")])).strip()
        async with get_session() as session:
            user_id = await ensure_telegram_user(
                session,
                telegram_user_id=telegram_id,
                username=tg_user.get("username"),
                display_name=display_name or None,
            )
            await session.commit()
    except (AuthenticationError, KeyError, ValueError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    return await _create_login_response(
        response,
        request,
        user_id=user_id,
        client_type=payload.client_type,
        device_id=payload.device_id,
    )


@router.post("/auth/logout")
async def logout(request: Request, response: Response, user: dict[str, Any] = Depends(current_user)) -> dict[str, bool]:
    sid = str(user.get("session_id") or request.cookies.get(SESSION_COOKIE) or "")
    if sid:
        async with get_session() as session:
            await revoke_session(session, session_id=sid, user_id=int(user["id"]))
            await session.commit()
    _clear_session_cookies(response)
    return {"logged_out": True}


@router.post("/auth/logout-all")
async def logout_all(response: Response, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    async with get_session() as session:
        count = await revoke_all_sessions(session, user_id=int(user["id"]))
        await session.commit()
    _clear_session_cookies(response)
    return {"logged_out": True, "sessions_revoked": count}


@router.post("/auth/logout-mobile")
async def logout_mobile(payload: MobileLogoutRequest) -> dict[str, bool]:
    # Explicit proof in the body supports expired/rotated access credentials.
    # This route never consumes cookies, chooses a user, or returns new tokens.
    if not is_db_configured():
        raise HTTPException(status_code=503, detail="Database unavailable")
    async with get_session() as session:
        await revoke_refresh_session_family(session, refresh_token=payload.refresh_token)
        await session.commit()
    return {"logged_out": True}


@router.get("/me")
async def me(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    payload = dict(user)
    authority = _platform_operator_authority(user)
    if authority:
        payload["authority"] = authority
    tier = str(payload.get("tier") or "free").strip().lower()
    policy = get_entitlements(tier)
    if authority in {"OWNER", "ADMIN"}:
        default_workspace = "ops"
    elif tier in {"institutional", "professional"} and policy.has("performance_analytics"):
        default_workspace = "performance"
    elif tier in {"vip", "premium"}:
        default_workspace = "signals"
    elif policy.has("paper_trading") and str(payload.get("account_status") or "").strip().lower() == "paper":
        default_workspace = "paper"
    else:
        default_workspace = "overview"
    payload["default_workspace"] = default_workspace
    return {"user": payload}


@router.get("/entitlements")
async def entitlements(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    policy = get_entitlements(str(user.get("tier") or "free"))
    return {
        "tier": policy.tier.value,
        "features": sorted(policy.features),
        "limits": {
            "daily_signals": policy.daily_signal_limit,
            "history_days": policy.history_days,
            "max_tp_levels": policy.max_tp_levels,
            "delivery_delay_minutes": policy.delivery_delay_minutes,
            "minimum_signal_score": float(policy.minimum_signal_score),
        },
        "allowed_asset_classes": list(policy.allowed_asset_classes),
        "allowed_profiles": ["all", *list(policy.allowed_profiles)],
        "policy_version": policy_snapshot()["version"],
    }


@router.get("/dashboard")
async def dashboard(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    uid = int(user["id"])
    async with get_session() as session:
        summary = (
            (
                await session.execute(
                    text(
                        "SELECT "
                        "(SELECT COUNT(*) FROM signal_deliveries WHERE user_id=:uid AND sent_ok=TRUE) AS delivered_signals, "
                        "(SELECT COUNT(*) FROM paper_positions WHERE user_id=:uid AND status='open') AS open_positions, "
                        "(SELECT COALESCE(SUM(unrealized_pnl),0) FROM paper_positions WHERE user_id=:uid AND status='open') AS unrealized_pnl, "
                        "(SELECT COALESCE(cash_balance,0) FROM paper_accounts WHERE user_id=:uid LIMIT 1) AS paper_cash, "
                        "(SELECT COUNT(*) FROM watchlists WHERE user_id=:uid) AS watchlists"
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .first()
        )
        subscription = (
            (
                await session.execute(
                    text(
                        "SELECT tier,status,started_at,expires_at FROM subscriptions "
                        "WHERE user_id=:uid AND status='active' AND (expires_at IS NULL OR expires_at>NOW()) "
                        "ORDER BY started_at DESC LIMIT 1"
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .first()
        )
        await session.rollback()
    return {"user": user, "summary": dict(summary or {}), "subscription": dict(subscription or {})}


@router.get("/signals")
async def signal_feed(
    limit: int = Query(30, ge=1, le=100),
    offset: int = Query(0, ge=0),
    asset: str | None = Query(default=None, max_length=32),
    asset_class: str | None = Query(default=None, max_length=32),
    timeframe: str | None = Query(default=None, max_length=16),
    strategy: str | None = Query(default=None, max_length=64),
    status: str | None = Query(default=None, max_length=32),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    class_aliases = {
        "forex": "fx",
        "equity": "stock",
        "equities": "stock",
        "indices": "index",
        "commodities": "commodity",
    }
    normalized_class = None
    if asset_class:
        requested_class = asset_class.strip().lower()
        normalized_class = class_aliases.get(requested_class, requested_class)
    params: dict[str, Any] = {
        "uid": int(user["id"]),
        "limit": int(limit),
        "offset": int(offset),
        "asset": asset.upper() if asset else None,
        "asset_class": normalized_class,
        "timeframe": timeframe.strip().lower() if timeframe else None,
        "strategy": f"%{strategy.strip().lower()}%" if strategy else None,
        "status": status.lower() if status else None,
    }
    statement = text(
        "WITH receipt_rows AS ("
        " SELECT d.signal_id::text AS signal_id,d.delivered_at,"
        " d.delivery_latency_seconds,d.signal_age_at_delivery_seconds,"
        " 'telegram'::text AS delivery_channel"
        " FROM signal_deliveries d WHERE d.user_id=:uid AND d.sent_ok=TRUE"
        " UNION ALL"
        " SELECT ne.channel_data->>'signal_id' AS signal_id,ne.created_at AS delivered_at,"
        " NULL::integer AS delivery_latency_seconds,NULL::integer AS signal_age_at_delivery_seconds,"
        " 'web'::text AS delivery_channel"
        " FROM notification_events ne"
        " WHERE ne.user_id=:uid AND ne.event_type='signal'"
        " AND COALESCE(ne.channel_data->>'signal_id','')<>''"
        "), receipts AS ("
        " SELECT receipt_rows.*,"
        " ROW_NUMBER() OVER(PARTITION BY signal_id ORDER BY delivered_at DESC,delivery_channel) AS rn"
        " FROM receipt_rows"
        ")"
        " SELECT s.signal_id,s.display_id,s.asset,s.asset_class,s.timeframe,s.direction,s.entry,s.stop_loss,s.take_profit,"
        " s.rr_estimate,s.score,s.strategy_name,s.strategy_group,s.regime,s.created_at,s.ml_probability_calibrated,"
        " s.ml_recovery_mode,s.ml_recovery_reason,s.ml_recovery_champion_raw_probability,"
        " s.ml_recovery_certified_threshold,s.ml_recovery_challenger_probability,"
        " s.ml_recovery_challenger_threshold,s.ml_recovery_challenger_version,"
        " d.delivered_at,d.delivery_latency_seconds,d.signal_age_at_delivery_seconds,d.delivery_channel,"
        " o.status AS outcome_status,o.canonical_outcome,o.r_multiple,o.pnl_pct,"
        " l.state AS lifecycle_state,l.highest_tp_hit"
        " FROM receipts d JOIN signals s ON s.signal_id=d.signal_id"
        " LEFT JOIN outcomes o ON o.signal_id=s.signal_id"
        " LEFT JOIN signal_lifecycles l ON l.signal_id=s.signal_id"
        " WHERE d.rn=1"
        " AND (CAST(:asset AS TEXT) IS NULL OR s.asset=:asset)"
        " AND (CAST(:asset_class AS TEXT) IS NULL OR lower(COALESCE(s.asset_class,''))=:asset_class)"
        " AND (CAST(:timeframe AS TEXT) IS NULL OR lower(COALESCE(s.timeframe,''))=:timeframe)"
        " AND (CAST(:strategy AS TEXT) IS NULL OR lower(COALESCE(s.strategy_name,'')) LIKE :strategy)"
        " AND (CAST(:status AS TEXT) IS NULL OR COALESCE(o.status,s.status)=:status)"
        " ORDER BY d.delivered_at DESC LIMIT :limit OFFSET :offset"
    )
    async with get_session() as session:
        rows = (await session.execute(statement, params)).mappings().all()
        await session.rollback()
    return {
        "signals": [_present_signal_for_tier(row, str(user.get("tier") or "free")) for row in rows],
        "limit": limit,
        "offset": offset,
    }


@router.get("/signals/{signal_id}")
async def signal_detail(
    signal_id: str,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    ref = str(signal_id or "").strip()
    if not ref or len(ref) > 64:
        raise HTTPException(status_code=422, detail="Invalid signal reference")
    async with get_session(label="platform.signal_detail", timeout_seconds=10.0) as session:
        row = (
            (
                await session.execute(
                    text(
                        "WITH receipt_rows AS ("
                        " SELECT d.signal_id::text AS signal_id,d.delivered_at,d.delivered_at_utc,"
                        " d.delivery_confirmed_at,d.delivery_state,d.delivery_latency_seconds,"
                        " d.signal_age_at_delivery_seconds,d.telegram_message_id,"
                        " 'telegram'::text AS delivery_channel"
                        " FROM signal_deliveries d"
                        " WHERE d.user_id=:uid AND d.sent_ok=TRUE AND d.signal_id=:sid"
                        " UNION ALL"
                        " SELECT ne.channel_data->>'signal_id' AS signal_id,ne.created_at AS delivered_at,"
                        " ne.created_at AS delivered_at_utc,ne.created_at AS delivery_confirmed_at,"
                        " 'web_confirmed'::text AS delivery_state,NULL::integer AS delivery_latency_seconds,"
                        " NULL::integer AS signal_age_at_delivery_seconds,NULL::bigint AS telegram_message_id,"
                        " 'web'::text AS delivery_channel"
                        " FROM notification_events ne"
                        " WHERE ne.user_id=:uid AND ne.event_type='signal'"
                        " AND ne.channel_data->>'signal_id'=:sid"
                        "), receipt AS ("
                        " SELECT * FROM receipt_rows ORDER BY delivered_at DESC,delivery_channel LIMIT 1"
                        ")"
                        " SELECT "
                        "s.signal_id,s.display_id,s.asset,s.asset_class,s.timeframe,s.direction,s.entry,s.stop_loss,s.take_profit,"
                        "s.rr_estimate,s.score,s.strategy_name,s.strategy_group,s.regime,s.status,s.created_at,s.expires_at,"
                        "s.ml_probability,s.ml_probability_calibrated,"
                        "s.ml_recovery_mode,s.ml_recovery_reason,s.ml_recovery_champion_raw_probability,"
                        "s.ml_recovery_certified_threshold,s.ml_recovery_challenger_probability,"
                        "s.ml_recovery_challenger_threshold,s.ml_recovery_challenger_version,"
                        "d.delivered_at,d.delivered_at_utc,d.delivery_confirmed_at,d.delivery_state,d.delivery_latency_seconds,"
                        "d.signal_age_at_delivery_seconds,d.telegram_message_id,d.delivery_channel,"
                        "o.status AS outcome_status,o.canonical_outcome,o.r_multiple,o.pnl_pct,o.opened_at AS outcome_opened_at,"
                        "o.closed_at AS outcome_closed_at,o.duration_seconds,o.provenance AS outcome_provenance,"
                        "l.state AS lifecycle_state,l.entry_touched_at,l.tp1_hit_at,l.tp2_hit_at,l.tp3_hit_at,l.sl_hit_at,"
                        "l.breakeven_at,l.expired_at,l.closed_at AS lifecycle_closed_at,l.last_price,l.last_checked_at,"
                        "l.mfe_pct,l.mae_pct,l.mfe_r,l.mae_r,l.highest_tp_hit,l.terminal_event_type,l.terminal_price "
                        "FROM receipt d JOIN signals s ON s.signal_id=d.signal_id "
                        "LEFT JOIN outcomes o ON o.signal_id=s.signal_id "
                        "LEFT JOIN signal_lifecycles l ON l.signal_id=s.signal_id "
                        "WHERE s.signal_id=:sid LIMIT 1"
                    ),
                    {"uid": int(user["id"]), "sid": ref},
                )
            )
            .mappings()
            .first()
        )
        if not row:
            raise HTTPException(status_code=404, detail="Signal not found in your delivery history")
        events = (
            (
                await session.execute(
                    text(
                        "SELECT event_type,event_time,price,r_multiple,meta "
                        "FROM signal_tracking_events WHERE signal_id=:sid ORDER BY event_time,id LIMIT 100"
                    ),
                    {"sid": ref},
                )
            )
            .mappings()
            .all()
        )
        chart = await _signal_chart_candles(session, row)
        setup_record = await _setup_record(session, row)
        rank = None
        try:
            # Why this rank (10 Nov 2026): the score components stored with the issued decision.
            from engine.rank_factors import rank_factors

            async with session.begin_nested():
                components = (
                    await session.execute(
                        text(
                            "SELECT meta->'score_components' FROM decision_log "
                            "WHERE signal_id=:sid AND decision='issued' ORDER BY id DESC LIMIT 1"
                        ),
                        {"sid": ref},
                    )
                ).scalar()
            rank = rank_factors({"score_components": components}) if components else None
        except Exception:
            rank = None
        await session.rollback()
    channel = str(row.get("delivery_channel") or "telegram")
    telegram_proven = bool(
        channel == "telegram" and row.get("delivery_confirmed_at") and row.get("telegram_message_id")
    )
    web_proven = bool(channel == "web" and row.get("delivery_confirmed_at"))
    presented = _present_signal_for_tier(row, str(user.get("tier") or "free"))
    order_plan = None
    if not presented.get("exact_levels_locked"):
        try:
            # Order type and pip/risk breakdown, as on the Telegram card (10 Nov 2026).
            from engine.order_plan import build_order_plan

            order_plan = build_order_plan(presented)
        except Exception:
            order_plan = None
    return {
        "signal": presented,
        "order_plan": order_plan,
        "rank_factors": rank,
        "events": _present_signal_events_for_tier(
            [dict(event) for event in events],
            str(user.get("tier") or "free"),
        ),
        "proof": {
            "access_proven": bool(telegram_proven or web_proven),
            "delivery_channel": channel,
            "delivery_proven": telegram_proven,
            "web_delivery_proven": web_proven,
            "delivery_state": row.get("delivery_state"),
            "delivery_confirmed_at": row.get("delivery_confirmed_at"),
            "signal_age_at_delivery_seconds": row.get("signal_age_at_delivery_seconds"),
        },
        "chart": chart,
        "setup_record": setup_record,
    }


async def _setup_record(session: Any, row: Mapping[str, Any]) -> dict[str, Any] | None:
    """The setup's measured 60-day TP1 record and this plan's break-even, as the bot shows it.

    From the current evidence snapshot only; None when there is no current
    evidence for this setup (nothing is estimated or filled in).
    """
    from services import segment_evidence

    try:
        snapshot = await segment_evidence.load_snapshot_cached(session)
    except Exception:
        return None
    if not segment_evidence.snapshot_is_current(snapshot):
        return None
    record = segment_evidence.record_for(dict(row), dict((snapshot or {}).get("segments") or {}))
    if not record:
        return None
    return {**record, "computed_at": (snapshot or {}).get("computed_at"),
            "lookback_days": (snapshot or {}).get("lookback_days")}


_CHART_TF_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "30m": 1_800_000, "1h": 3_600_000,
                "4h": 14_400_000, "1d": 86_400_000}


async def _signal_chart_candles(session: Any, row: Mapping[str, Any]) -> dict[str, Any]:
    """Stored candles around one delivered signal for the website chart (read only, best effort).

    Up to 120 bars before the signal and the bars after it until closure or now,
    at most 300, from ``market_candles``. Levels come from the signal itself.
    """
    timeframe = str(row.get("timeframe") or "").lower()
    timeframe = {"24h": "1d", "1day": "1d", "60m": "1h"}.get(timeframe, timeframe)
    bar_ms = _CHART_TF_MS.get(timeframe)
    created = row.get("created_at")
    if not bar_ms or created is None:
        return {"candles": [], "timeframe": timeframe, "reason": "timeframe_unsupported"}
    try:
        created_ms = int(created.replace(tzinfo=timezone.utc).timestamp() * 1000) if created.tzinfo is None else int(
            created.timestamp() * 1000)
        closed = row.get("lifecycle_closed_at") or row.get("outcome_closed_at")
        end_ms = (int(closed.replace(tzinfo=timezone.utc).timestamp() * 1000) if closed else
                  int(datetime.now(timezone.utc).timestamp() * 1000)) + 10 * bar_ms
        start_ms = created_ms - 120 * bar_ms
        end_ms = min(end_ms, start_ms + 300 * bar_ms)
        candles = (
            await session.execute(
                text(
                    "SELECT open_time_ms,open,high,low,close FROM market_candles "
                    "WHERE symbol=:s AND timeframe=:tf AND open_time_ms BETWEEN :a AND :b "
                    "ORDER BY open_time_ms LIMIT 300"
                ),
                {"s": str(row.get("asset") or "").upper(), "tf": timeframe, "a": start_ms, "b": end_ms},
            )
        ).all()
    except Exception as exc:
        logger.info("[platform_signal_chart] unavailable type=%s", type(exc).__name__)
        return {"candles": [], "timeframe": timeframe, "reason": "candles_unavailable"}
    return {
        "timeframe": timeframe,
        "signal_time_ms": created_ms,
        "candles": [
            {"t": int(c[0]), "o": float(c[1]), "h": float(c[2]), "l": float(c[3]), "c": float(c[4])}
            for c in candles
            if c[1] is not None and c[4] is not None
        ],
        "source": "signalrank_market_candles",
    }


@router.get("/signals/{signal_id}/candles")
async def signal_live_candles(
    signal_id: str,
    after_ms: int = Query(0, ge=0),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Candles newer than ``after_ms`` for a delivered signal's chart, plus its live state.

    Owner request, 8 Nov 2026: show the candles of a signal flowing in real time.
    Read only; the same delivery proof as the detail view authorizes it. The bar
    still forming is included (its close moves as new prices arrive).
    """
    ref = str(signal_id or "").strip()
    if not ref or len(ref) > 64:
        raise HTTPException(status_code=422, detail="Invalid signal reference")
    async with get_session(label="platform.signal_live_candles", timeout_seconds=8.0) as session:
        row = (
            await session.execute(
                text(
                    "SELECT s.signal_id,s.asset,s.timeframe,s.direction,s.entry,s.stop_loss,s.take_profit,s.created_at,"
                    "o.status AS outcome_status,o.canonical_outcome,o.r_multiple,o.pnl_pct,"
                    "l.state AS lifecycle_state,l.highest_tp_hit,l.last_price,l.last_checked_at,"
                    "l.closed_at AS lifecycle_closed_at "
                    "FROM signals s LEFT JOIN outcomes o ON o.signal_id=s.signal_id "
                    "LEFT JOIN signal_lifecycles l ON l.signal_id=s.signal_id "
                    "WHERE s.signal_id=:sid AND (EXISTS(SELECT 1 FROM signal_deliveries d WHERE d.signal_id=s.signal_id "
                    "AND d.user_id=:uid AND d.sent_ok=TRUE) OR EXISTS(SELECT 1 FROM notification_events ne "
                    "WHERE ne.user_id=:uid AND ne.event_type='signal' AND ne.channel_data->>'signal_id'=s.signal_id)) "
                    "LIMIT 1"
                ),
                {"uid": int(user["id"]), "sid": ref},
            )
        ).mappings().first()
        if not row:
            raise HTTPException(status_code=404, detail="Signal not found in your delivery history")
        timeframe = str(row.get("timeframe") or "").lower()
        timeframe = {"24h": "1d", "1day": "1d", "60m": "1h"}.get(timeframe, timeframe)
        bar_ms = _CHART_TF_MS.get(timeframe)
        candles: list[Any] = []
        if bar_ms:
            # Re-send the last known bar too: it may still be forming.
            floor_ms = max(0, int(after_ms) - bar_ms) if after_ms else int(
                datetime.now(timezone.utc).timestamp() * 1000) - 300 * bar_ms
            candles = list((
                await session.execute(
                    text(
                        "SELECT open_time_ms,open,high,low,close FROM market_candles "
                        "WHERE symbol=:s AND timeframe=:tf AND open_time_ms>=:a "
                        "ORDER BY open_time_ms DESC LIMIT 300"
                    ),
                    {"s": str(row.get("asset") or "").upper(), "tf": timeframe, "a": floor_ms},
                )
            ).all())
            candles.reverse()
        await session.rollback()
    from services.trade_status import describe_trade

    status = describe_trade(
        lifecycle_state=row.get("lifecycle_state"), outcome_status=row.get("outcome_status"),
        canonical_outcome=row.get("canonical_outcome"), r_multiple=row.get("r_multiple"), pnl_pct=row.get("pnl_pct"),
        highest_tp_hit=row.get("highest_tp_hit"), entry=row.get("entry"), stop_loss=row.get("stop_loss"),
        take_profit=row.get("take_profit"), direction=row.get("direction"),
    ).as_dict()
    checked = row.get("last_checked_at")
    return {
        "timeframe": timeframe,
        "candles": [
            {"t": int(c[0]), "o": float(c[1]), "h": float(c[2]), "l": float(c[3]), "c": float(c[4])}
            for c in candles if c[1] is not None and c[4] is not None
        ],
        "last_price": float(row["last_price"]) if row.get("last_price") is not None else None,
        "last_checked_at": checked.isoformat() if checked is not None else None,
        "trade_status": status,
        "closed": bool(status.get("closed")),
        "server_time": datetime.now(timezone.utc).isoformat(),
        "source": "signalrank_market_candles",
    }


_REPLAY_DEFAULT_HORIZON = {"1m": 120, "5m": 78, "15m": 64, "30m": 48, "1h": 48, "4h": 42, "1d": 20}
_REPLAY_POOL_BARS = 20_000


@router.get("/signals/{signal_id}/replay")
async def signal_replay(
    signal_id: str,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Replay a delivered signal's plan against its market's own past bars ("time machine").

    Informational only: how often, in 10,000 seeded replays built from stored bars
    that closed before the signal, the target came first, the stop came first or
    neither by the signal's expiry; plus the real record of the same distances.
    It never changes the signal, its gates or any order.
    """
    from engine.trade_replay import ReplayRefused, replay_trade

    ref = str(signal_id or "").strip()
    if not ref or len(ref) > 64:
        raise HTTPException(status_code=422, detail="Invalid signal reference")
    async with get_session(label="platform.signal_replay", timeout_seconds=15.0) as session:
        row = (
            await session.execute(
                text(
                    "SELECT s.signal_id,s.asset,s.timeframe,s.direction,s.entry,s.stop_loss,s.take_profit,"
                    "s.created_at,s.expires_at FROM signals s "
                    "WHERE s.signal_id=:sid AND (EXISTS(SELECT 1 FROM signal_deliveries d WHERE d.signal_id=s.signal_id "
                    "AND d.user_id=:uid AND d.sent_ok=TRUE) OR EXISTS(SELECT 1 FROM notification_events ne "
                    "WHERE ne.user_id=:uid AND ne.event_type='signal' AND ne.channel_data->>'signal_id'=s.signal_id)) "
                    "LIMIT 1"
                ),
                {"uid": int(user["id"]), "sid": ref},
            )
        ).mappings().first()
        if not row:
            raise HTTPException(status_code=404, detail="Signal not found in your delivery history")
        timeframe = str(row.get("timeframe") or "").lower()
        timeframe = {"24h": "1d", "1day": "1d", "60m": "1h"}.get(timeframe, timeframe)
        bar_ms = _CHART_TF_MS.get(timeframe)
        created = row.get("created_at")
        if not bar_ms or created is None:
            return {"available": False, "reason": "timeframe_unsupported"}
        created = created if created.tzinfo else created.replace(tzinfo=timezone.utc)
        start_ms = int(created.timestamp() * 1000)
        candles = list((
            await session.execute(
                text(
                    "SELECT open_time_ms,open,high,low,close FROM market_candles "
                    "WHERE symbol=:s AND timeframe=:tf AND open_time_ms<:b "
                    "ORDER BY open_time_ms DESC LIMIT :n"
                ),
                {"s": str(row.get("asset") or "").upper(), "tf": timeframe, "b": start_ms, "n": _REPLAY_POOL_BARS},
            )
        ).all())
        await session.rollback()
    candles.reverse()
    expires = row.get("expires_at")
    horizon = _REPLAY_DEFAULT_HORIZON.get(timeframe, 48)
    if expires is not None:
        expires = expires if expires.tzinfo else expires.replace(tzinfo=timezone.utc)
        horizon = max(1, int((expires - created).total_seconds() * 1000 // bar_ms))
    targets = _signal_targets_for_presentation(row.get("take_profit"))
    target = targets[0] if targets else None
    try:
        result = await asyncio.to_thread(
            replay_trade, candles, bar_ms=bar_ms, direction=str(row.get("direction") or ""),
            entry=float(row["entry"]), stop=float(row["stop_loss"]), target=float(target),
            start_ms=start_ms, horizon_bars=horizon,
        )
    except ReplayRefused as exc:
        return {"available": False, "reason": str(exc)}
    except (TypeError, ValueError, KeyError):
        return {"available": False, "reason": "the signal has no usable entry, stop and first target"}
    return {"available": True, "signal_id": ref, "asset": row.get("asset"), "timeframe": timeframe, **result}


class PositionSizeRequest(BaseModel):
    account_size: float = Field(gt=0, le=1e12)
    entry: float | None = Field(default=None, gt=0)
    stop: float | None = Field(default=None, gt=0)
    risk_pct: float | None = Field(default=None, gt=0, le=5)
    atr: float | None = Field(default=None, gt=0)
    atr_multiplier: float = Field(default=2.0, gt=0, le=10)
    direction: str | None = Field(default=None, pattern=r"^(?i:long|short|buy|sell)$")
    win_rate: float | None = Field(default=None, gt=0, lt=1)
    avg_win: float | None = Field(default=None, gt=0)
    avg_loss: float | None = Field(default=None, gt=0)
    fractional: bool = False
    precision: int = Field(default=4, ge=0, le=8)
    value_per_point: float = Field(default=1.0, gt=0)
    max_position_pct: float | None = Field(default=None, gt=0, le=100)
    max_class_pct: float | None = Field(default=None, gt=0, le=100)
    current_class_exposure_pct: float = Field(default=0.0, ge=0, le=1000)
    open_risk_pct: float = Field(default=0.0, ge=0, le=1000)


@router.post("/tools/position-size")
async def position_size_tool(
    payload: PositionSizeRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Risk-based size for one trade (fixed fractional, ATR or half Kelly). Arithmetic only: no order."""
    from engine.position_sizer import SizingError, size_position

    try:
        return size_position(**payload.model_dump())
    except SizingError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/news/{symbol}")
async def company_news_route(
    symbol: str,
    hours: int = Query(72, ge=1, le=720),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """SEC 8-K filings and tagged headlines for one US stock. Headlines are leads, not facts."""
    from services.filings_monitor import company_news

    if not re.fullmatch(r"[A-Za-z][A-Za-z.\-]{0,9}", symbol or ""):
        raise HTTPException(status_code=422, detail="Invalid ticker")
    return await company_news(symbol, hours=hours)


@router.post("/signals/{signal_id}/execute")
async def execute_signal_from_platform(
    signal_id: str,
    payload: SignalExecutionRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Manually confirm one already-received signal through the canonical MT5 gate."""
    _assert_feature(user, "broker_connection")
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Explicit trade confirmation is required")

    ref = str(signal_id or "").strip()
    if not ref or len(ref) > 64:
        raise HTTPException(status_code=422, detail="Invalid signal reference")

    uid = int(user["id"])
    async with get_session(label="platform.signal_execute.load", timeout_seconds=10.0) as session:
        receipt = (
            await session.execute(
                text(
                    """
                    SELECT 1 FROM (
                        SELECT sd.signal_id::text AS signal_id
                        FROM signal_deliveries sd
                        WHERE sd.user_id=:uid
                          AND sd.signal_id=:sid
                          AND sd.sent_ok IS TRUE
                        UNION ALL
                        SELECT ne.channel_data->>'signal_id' AS signal_id
                        FROM notification_events ne
                        WHERE ne.user_id=:uid
                          AND ne.event_type='signal'
                          AND ne.channel_data->>'signal_id'=:sid
                          AND ne.channel_data->>'channel'='web'
                    ) authorized_receipt
                    LIMIT 1
                    """
                ),
                {"uid": uid, "sid": ref},
            )
        ).scalar_one_or_none()
        if receipt is None:
            raise HTTPException(
                status_code=404,
                detail="Signal not found in your authorized delivery history",
            )

        row = (
            (
                await session.execute(
                    text("SELECT * FROM signals WHERE signal_id=:sid LIMIT 1"),
                    {"sid": ref},
                )
            )
            .mappings()
            .first()
        )
        await session.rollback()

    if not row:
        raise HTTPException(status_code=404, detail="Signal no longer exists")

    signal = dict(row)
    signal["signal_id"] = ref
    signal["evidence_signal_id"] = ref
    signal["execution_source"] = "web_manual_confirmed"

    if payload.provider == "binance":
        from services.bybit_signal_router import route_platform_signal_to_binance

        result = await route_platform_signal_to_binance(
            signal,
            uid,
            execution_mode="manual_confirmed",
            connection_id=payload.connection_id,
        )
    elif payload.provider == "bybit":
        from services.bybit_signal_router import route_platform_signal_to_bybit

        result = await route_platform_signal_to_bybit(
            signal,
            uid,
            execution_mode="manual_confirmed",
            connection_id=payload.connection_id,
        )
    else:
        from services.mt5_signal_router import route_platform_signal_to_metatrader

        result = await route_platform_signal_to_metatrader(
            signal,
            uid,
            platform=payload.provider,
            execution_mode="manual_confirmed",
            connection_id=payload.connection_id,
        )
    if not result.success:
        error = str(result.error or "execution_blocked")
        blocked_markers = (
            "blocked",
            "disabled",
            "required",
            "not_ready",
            "not_allowlisted",
            "unavailable",
            "mismatch",
            "limit",
            "duplicate",
            "market",
            "quote",
            "risk",
            "consent",
            "evidence",
            "kill_switch",
        )
        status_code = 409 if any(marker in error.lower() for marker in blocked_markers) else 502
        raise HTTPException(
            status_code=status_code,
            detail={
                "code": error,
                "message": result.message,
                "signal_id": ref,
                "provider": payload.provider,
            },
        )

    return {
        "submitted": True,
        "signal_id": ref,
        "provider": payload.provider,
        "order_id": result.order_id,
        "message": result.message,
        "executed_at": result.executed_at,
        "warning": "Broker acknowledgement is not a profit guarantee. Risk controls remain active.",
    }


@router.post("/signals/{signal_id}/feedback", status_code=201)
async def submit_signal_feedback(
    signal_id: str,
    payload: SignalFeedbackRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Persist delivery-scoped signal feedback in the canonical account ledger.

    Telegram /feedback records through the same service, so both channels
    accept only signals the person received and write the same event.
    """
    _assert_command(user, "feedback")
    from services.platform.signal_feedback import FeedbackRejected, record_signal_feedback

    async with get_session(label="platform.signal_feedback", timeout_seconds=8.0) as session:
        try:
            result = await record_signal_feedback(
                session,
                user_id=int(user["id"]),
                signal_ref=signal_id,
                rating=payload.rating,
                issue=payload.issue,
                comment=payload.comment,
                source="web",
            )
        except FeedbackRejected as exc:
            await session.rollback()
            raise HTTPException(status_code=exc.status, detail=str(exc))
        await session.commit()
    return result


@router.get("/live-price")
async def live_price(
    asset: str = Query(min_length=2, max_length=32),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    del user
    symbol = str(asset or "").upper().strip()
    try:
        from data.get_live_price import get_live_price_result
        from data.provider_types import LivePriceFailure, LivePriceQuote

        result = await get_live_price_result(symbol, timeout=6.0)
    except Exception as exc:
        logger.warning("[platform_live_price] asset=%s error=%s", symbol, type(exc).__name__)
        raise HTTPException(status_code=503, detail="Live quote is temporarily unavailable") from exc

    if isinstance(result, LivePriceFailure):
        raise HTTPException(
            status_code=503,
            detail={
                "code": "LIVE_QUOTE_UNAVAILABLE",
                "asset": symbol,
                "provider": result.provider,
                "reason": result.reason,
            },
        )
    if not isinstance(result, LivePriceQuote):
        raise HTTPException(status_code=503, detail="Live quote is temporarily unavailable")
    return {
        "asset": result.symbol,
        "asset_class": result.asset_class,
        "price": result.price,
        "bid": result.bid,
        "ask": result.ask,
        "provider": result.provider,
        "provider_symbol": result.provider_symbol,
        "provider_health": result.provider_health,
        "breaker_state": result.breaker_state,
        "confidence": result.confidence,
        "quote_kind": result.quote_kind,
        "source_timestamp": result.source_timestamp,
        "received_at": result.received_at,
        "latency_ms": result.latency_ms,
        "market_status": result.market_status,
        "session": result.session,
        "request_id": result.request_id,
        "is_stale": result.is_stale,
        "stale_reason": result.stale_reason,
    }


@router.get("/recap")
async def weekly_recap(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    uid = int(user["id"])
    proof_states = "('sent','delivered','confirmed','reconciled')"
    async with get_session(label="platform.weekly_recap", timeout_seconds=10.0) as session:
        total = int(
            (
                await session.execute(
                    text(
                        "SELECT COUNT(DISTINCT d.signal_id) FROM signal_deliveries d "
                        "WHERE d.user_id=:uid AND d.sent_ok=TRUE "
                        "AND lower(COALESCE(d.delivery_state,'')) IN ('sent','delivered','confirmed','reconciled') "
                        "AND COALESCE(d.delivery_confirmed_at,d.delivered_at_utc,d.delivered_at) >= NOW() - INTERVAL '7 days'"
                    ),
                    {"uid": uid},
                )
            ).scalar()
            or 0
        )
        assets = (
            (
                await session.execute(
                    text(
                        "SELECT s.asset,COUNT(DISTINCT d.signal_id) AS n FROM signal_deliveries d "
                        "JOIN signals s ON s.signal_id=d.signal_id "
                        "WHERE d.user_id=:uid AND d.sent_ok=TRUE "
                        "AND lower(COALESCE(d.delivery_state,'')) IN ('sent','delivered','confirmed','reconciled') "
                        "AND COALESCE(d.delivery_confirmed_at,d.delivered_at_utc,d.delivered_at) >= NOW() - INTERVAL '7 days' "
                        "GROUP BY s.asset ORDER BY n DESC,s.asset LIMIT 5"
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .all()
        )
        strategies = (
            (
                await session.execute(
                    text(
                        "SELECT COALESCE(s.strategy_name,'Unknown') AS strategy,COUNT(DISTINCT d.signal_id) AS n "
                        "FROM signal_deliveries d JOIN signals s ON s.signal_id=d.signal_id "
                        "WHERE d.user_id=:uid AND d.sent_ok=TRUE "
                        "AND lower(COALESCE(d.delivery_state,'')) IN ('sent','delivered','confirmed','reconciled') "
                        "AND COALESCE(d.delivery_confirmed_at,d.delivered_at_utc,d.delivered_at) >= NOW() - INTERVAL '7 days' "
                        "GROUP BY COALESCE(s.strategy_name,'Unknown') ORDER BY n DESC,strategy LIMIT 5"
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .all()
        )
        outcomes = (
            (
                await session.execute(
                    text(
                        "SELECT "
                        "COUNT(DISTINCT d.signal_id) FILTER (WHERE lower(COALESCE(o.status,'')) IN ('tp','tp1','tp2','tp3','partial_tp','partial_win','partial_win_be','win')) AS wins,"
                        "COUNT(DISTINCT d.signal_id) FILTER (WHERE lower(COALESCE(o.status,'')) IN ('sl','loss','stop_loss')) AS losses,"
                        "COALESCE(AVG(o.r_multiple) FILTER (WHERE o.r_multiple IS NOT NULL),0) AS average_r "
                        "FROM signal_deliveries d LEFT JOIN outcomes o ON o.signal_id=d.signal_id "
                        "WHERE d.user_id=:uid AND d.sent_ok=TRUE "
                        "AND lower(COALESCE(d.delivery_state,'')) IN ('sent','delivered','confirmed','reconciled') "
                        "AND COALESCE(d.delivery_confirmed_at,d.delivered_at_utc,d.delivered_at) >= NOW() - INTERVAL '7 days'"
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .first()
        )
        await session.rollback()
    summary = dict(outcomes or {})
    resolved = int(summary.get("wins") or 0) + int(summary.get("losses") or 0)
    return {
        "period_days": 7,
        "total_delivered": total,
        "top_assets": [dict(row) for row in assets],
        "top_strategies": [dict(row) for row in strategies],
        "resolved_wins": int(summary.get("wins") or 0),
        "resolved_losses": int(summary.get("losses") or 0),
        "resolved_win_rate": (int(summary.get("wins") or 0) / resolved if resolved else None),
        "average_r": float(summary.get("average_r") or 0.0),
        "disclaimer": "Historical, delivery-proven outcomes only; not a forecast of future performance.",
    }


@router.post("/ai/analyze")
async def ai_analyze(
    payload: AIAnalyzeRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_command(user, "analyze")
    asset = payload.asset.upper().strip()
    timeframe = payload.timeframe.lower().strip()
    try:
        from dataclasses import asdict
        from engine.market_state import get_market_state_async
        from engine.strategies.signal_generator import SignalGenerator
        from services.asset_registry import classify_asset
        from services.openai_ai import explain_signal, openai_available

        market_state = await get_market_state_async(asset, [timeframe], include_ml=True)
        tf_data = (market_state.get("timeframes") or {}).get(timeframe) or {}
        candles = tf_data.get("candles") or []
        indicators = tf_data.get("indicators") or {}
        if len(candles) < 50:
            return {
                "asset": asset,
                "asset_class": classify_asset(asset),
                "timeframe": timeframe,
                "setup": None,
                "reason": "insufficient_market_data",
                "candles": len(candles),
            }

        candidates = SignalGenerator().generate_signals(
            asset,
            timeframe,
            {
                "candles": candles,
                "indicators": indicators,
                "ml_probability": tf_data.get("ml_score"),
            },
        )
        if not candidates:
            return {
                "asset": asset,
                "asset_class": classify_asset(asset),
                "timeframe": timeframe,
                "setup": None,
                "reason": "no_high_confidence_setup",
                "candles": len(candles),
            }
        best = max(candidates, key=lambda item: float(item.score or 0.0))
        setup = asdict(best)
        from services.setup_analysis import claude_read, replay_odds

        replay = await replay_odds(candles, timeframe, setup)
        claude = await claude_read(asset=asset, timeframe=timeframe, setup=setup, indicators=indicators,
                                   replay=replay, user_id=int(user["id"]))
        explanation = None
        if claude is None and openai_available():
            try:
                from services.ai_cost_ledger import ai_usage_attribution

                with ai_usage_attribution(user_id=int(user["id"]), workload="explanation"):
                    explanation = await explain_signal(setup)
            except Exception as exc:
                logger.info("[platform_ai_analyze] explanation unavailable type=%s", type(exc).__name__)
        return {
            "asset": asset,
            "asset_class": classify_asset(asset),
            "timeframe": timeframe,
            "setup": setup,
            "openai": explanation,
            "replay": replay,
            "claude": claude,
            "candles": len(candles),
            "analysis_only": True,
            "disclaimer": "Analysis is educational and does not bypass SignalRankAI delivery, risk, freshness, or execution gates.",
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("[platform_ai_analyze] asset=%s timeframe=%s failed", asset, timeframe)
        raise HTTPException(status_code=503, detail="Market analysis is temporarily unavailable") from exc


@router.get("/paper")
async def paper_summary(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _assert_feature(user, "paper_trading")
    uid = int(user["id"])
    from core.paper_trading_service import paper_trading_service

    # Ensure first-time web users see a real canonical paper account rather
    # than a transient empty shell before /paper/detail initializes it.
    snapshot = await paper_trading_service.snapshot(
        uid,
        user_identity="platform",
    )
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Paper account is unavailable")
    async with get_session() as session:
        account = (
            (await session.execute(text("SELECT * FROM paper_accounts WHERE user_id=:uid LIMIT 1"), {"uid": uid}))
            .mappings()
            .first()
        )
        positions = (
            (
                await session.execute(
                    text(
                        "SELECT p.position_id,p.signal_id,p.asset,p.asset_class,p.timeframe,p.direction,p.status,p.fill_entry,"
                        "p.current_price,p.stop_loss,p.take_profits,p.target_price,p.quantity,p.notional,p.unrealized_pnl,"
                        "p.realized_pnl,p.r_multiple,p.opened_at,p.closed_at,p.exit_reason,p.entry_fee,p.exit_fee,"
                        # Exit price of a closed position is recorded on its close ledger entry.
                        "(SELECT CAST(e.meta::jsonb->>'exit_price' AS DOUBLE PRECISION) FROM paper_ledger_entries e "
                        " WHERE e.position_id=p.position_id AND e.entry_type='POSITION_CLOSED' "
                        " ORDER BY e.id DESC LIMIT 1) AS exit_price "
                        "FROM paper_positions p WHERE p.user_id=:uid ORDER BY p.opened_at DESC LIMIT 100"
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .all()
        )
        await session.rollback()
    return {
        "account": dict(account or {}),
        "positions": [dict(row) for row in positions],
        "snapshot": _paper_snapshot_dict(snapshot),
    }


def _paper_snapshot_dict(snapshot: Any) -> dict[str, Any]:
    if snapshot is None:
        return {}
    return {
        "telegram_user_id": (int(snapshot.telegram_user_id) if snapshot.telegram_user_id is not None else None),
        "user_id": int(snapshot.user_id),
        "identity": str(snapshot.identity),
        "starting_balance": float(snapshot.starting_balance),
        "cash_balance": float(snapshot.cash_balance),
        "equity": float(snapshot.equity),
        "reserved_cash": float(snapshot.reserved_cash),
        "unrealized_pnl": float(snapshot.unrealized_pnl),
        "realized_pnl": float(snapshot.realized_pnl),
        "open_positions": int(snapshot.open_positions),
        "closed_positions": int(snapshot.closed_positions),
        "auto_trade_enabled": bool(snapshot.auto_trade_enabled),
        "risk_pct": float(snapshot.risk_pct),
        "max_open_positions": int(snapshot.max_open_positions),
        "min_signal_score": float(snapshot.min_signal_score),
        "spread_bps": float(snapshot.spread_bps),
        "slippage_bps": float(snapshot.slippage_bps),
        "fee_bps": float(snapshot.fee_bps),
        "target_mode": str(snapshot.target_mode),
        "allowed_directions": str(snapshot.allowed_directions),
        "allowed_asset_classes": list(snapshot.allowed_asset_classes or []),
    }


@router.get("/paper/detail")
async def paper_detail(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _assert_feature(user, "paper_trading")
    uid = int(user["id"])
    from core.paper_trading_service import paper_trading_service

    snapshot = await paper_trading_service.snapshot(
        uid,
        user_identity="platform",
    )
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Paper account is unavailable")
    performance = (
        await paper_trading_service.performance(
            uid,
            user_identity="platform",
        )
        or {}
    )
    closed = await paper_trading_service.list_positions(
        uid,
        status="closed",
        limit=50,
        user_identity="platform",
    )
    skipped = await paper_trading_service.list_attempts(
        uid,
        decision="SKIPPED",
        limit=20,
        user_identity="platform",
    )
    activity = await paper_trading_service.list_attempts(
        uid,
        limit=30,
        user_identity="platform",
    )
    return {
        "snapshot": _paper_snapshot_dict(snapshot),
        "performance": performance,
        "closed_positions": closed,
        "skipped_positions": skipped,
        "activity": activity,
        "disclaimer": ("Paper trading uses virtual funds only. It does not submit live broker orders."),
    }


@router.put("/paper/settings")
async def paper_settings(
    payload: PaperSettingsUpdateRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_feature(user, "paper_trading")
    uid = int(user["id"])
    from core.paper_trading_service import paper_trading_service

    values = payload.model_dump(exclude_unset=True)
    if "target_mode" in values and values["target_mode"] is not None:
        values["target_mode"] = str(values["target_mode"]).upper()
    if "allowed_asset_classes" in values and values["allowed_asset_classes"] is not None:
        aliases = {
            "forex": "fx",
            "equity": "stock",
            "equities": "stock",
            "stocks": "stock",
            "indices": "index",
            "commodities": "commodity",
        }
        allowed = {"crypto", "fx", "stock", "index", "commodity"}
        normalized = []
        for raw in values["allowed_asset_classes"]:
            item = aliases.get(
                str(raw or "").strip().lower(),
                str(raw or "").strip().lower(),
            )
            if item not in allowed:
                raise HTTPException(
                    status_code=422,
                    detail=f"Unsupported asset class: {raw}",
                )
            if item not in normalized:
                normalized.append(item)
        values["allowed_asset_classes"] = normalized
    try:
        snapshot = await paper_trading_service.update_settings(
            uid,
            user_identity="platform",
            **values,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Paper account is unavailable")
    return {"snapshot": _paper_snapshot_dict(snapshot)}


@router.post("/paper/close-all")
async def paper_close_all(
    payload: PaperCloseAllRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_feature(user, "paper_trading")
    if not payload.confirm:
        raise HTTPException(status_code=422, detail="Explicit confirmation is required")
    uid = int(user["id"])
    from core.paper_trading_service import paper_trading_service

    result = await paper_trading_service.close_all_positions(
        uid,
        user_identity="platform",
        allow_last_mark_fallback=bool(payload.allow_last_mark_fallback),
        reason=("WEB_MANUAL_CLOSE_ALL_FORCE" if payload.allow_last_mark_fallback else "WEB_MANUAL_CLOSE_ALL"),
    )
    snapshot = await paper_trading_service.snapshot(
        uid,
        user_identity="platform",
    )
    return {"result": result, "snapshot": _paper_snapshot_dict(snapshot)}


@router.post("/paper/reset")
async def paper_reset(
    payload: PaperResetRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_feature(user, "paper_trading")
    if not payload.confirm:
        raise HTTPException(status_code=422, detail="Explicit confirmation is required")
    uid = int(user["id"])
    from core.paper_trading_service import paper_trading_service

    try:
        snapshot = await paper_trading_service.reset_account(
            uid,
            payload.starting_balance,
            user_identity="platform",
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Paper account is unavailable")
    return {"snapshot": _paper_snapshot_dict(snapshot)}


@router.post("/paper/retry")
async def paper_retry(
    payload: PaperRetryRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_feature(user, "paper_trading")
    uid = int(user["id"])
    from core.paper_trading_service import paper_trading_service

    accepted, reason = await paper_trading_service.request_retry(
        uid,
        payload.signal_reference,
        user_identity="platform",
    )
    if not accepted:
        raise HTTPException(status_code=409, detail=reason)
    return {"accepted": True, "reason": reason}


@router.get("/instruments/search")
async def instrument_search(
    q: str = Query(default="", max_length=80),
    asset_class: str | None = Query(default=None, max_length=32),
    instrument_type: str | None = Query(default=None, max_length=32),
    venue: str | None = Query(default=None, max_length=64),
    limit: int = Query(30, ge=1, le=100),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    del user
    params: dict[str, Any] = {
        "q": f"%{q.strip()}%" if q.strip() else None,
        "asset_class": asset_class.lower() if asset_class else None,
        "instrument_type": instrument_type.lower() if instrument_type else None,
        "venue": venue.lower() if venue else None,
        "limit": int(limit),
    }
    statement = text(
        "SELECT i.instrument_id,i.canonical_symbol,i.display_symbol,i.asset_class,i.instrument_type,i.market_type,"
        "i.base_currency,i.quote_currency,i.settlement_currency,i.underlying,i.tick_size,i.quantity_step,"
        "i.minimum_notional,i.tradable,i.discovery_status,"
        "COUNT(pi.id) AS provider_count,ARRAY_REMOVE(ARRAY_AGG(DISTINCT pi.provider),NULL) AS providers,"
        "ARRAY_REMOVE(ARRAY_AGG(DISTINCT pi.venue),NULL) AS venues "
        "FROM instruments i LEFT JOIN provider_instruments pi ON pi.canonical_instrument_id=i.instrument_id "
        "WHERE i.active=TRUE "
        "AND (CAST(:q AS TEXT) IS NULL OR i.canonical_symbol ILIKE :q OR i.display_symbol ILIKE :q "
        "OR pi.provider_symbol ILIKE :q OR i.underlying ILIKE :q) "
        "AND (CAST(:asset_class AS TEXT) IS NULL OR i.asset_class=:asset_class) "
        "AND (CAST(:instrument_type AS TEXT) IS NULL OR i.instrument_type=:instrument_type) "
        "AND (CAST(:venue AS TEXT) IS NULL OR pi.venue=:venue) "
        "GROUP BY i.instrument_id ORDER BY i.tradable DESC,provider_count DESC,i.canonical_symbol LIMIT :limit"
    )
    async with get_session() as session:
        rows = (await session.execute(statement, params)).mappings().all()
        await session.rollback()
    return {"instruments": [dict(row) for row in rows]}


@router.get("/watchlists")
async def list_watchlists(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    # Shared with the Telegram /watchlist command (services/platform/watchlists.py).
    from services.platform import watchlists

    async with get_session() as session:
        rows = await watchlists.list_watchlists(session, int(user["id"]))
        await session.rollback()
    return {"watchlists": rows}


@router.post("/watchlists", status_code=201)
async def create_watchlist(
    payload: WatchlistCreateRequest, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    from services.platform import watchlists

    async with get_session() as session:
        try:
            created = await watchlists.create_watchlist(session, int(user["id"]), payload.name)
            await session.commit()
        except watchlists.WatchlistError as exc:
            await session.rollback()
            if str(exc) == "invalid_name":
                raise HTTPException(status_code=422, detail="Watchlist name is required") from exc
            raise HTTPException(status_code=409, detail="Watchlist already exists") from exc
    return created


@router.post("/watchlists/{watchlist_id}/items", status_code=201)
async def add_watchlist_item(
    watchlist_id: str,
    payload: WatchlistItemRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    from services.platform import watchlists

    async with get_session() as session:
        try:
            await watchlists.add_item(session, int(user["id"]), watchlist_id, payload.instrument_id)
        except watchlists.WatchlistError as exc:
            await session.rollback()
            detail = "Watchlist not found" if str(exc) == "watchlist_not_found" else "Instrument not found"
            raise HTTPException(status_code=404, detail=detail) from exc
        await session.commit()
    return {"added": True}


@router.get("/referrals")
async def referrals(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """Return one canonical referral code plus web and Telegram share links."""
    from db.pg_features import get_or_create_referral_code_for_user

    async with get_session() as session:
        code = await get_or_create_referral_code_for_user(
            session,
            referrer_user_id=int(user["id"]),
        )
        total_attributions = int(
            (
                await session.execute(
                    text("SELECT COUNT(*) FROM referrals WHERE referrer_user_id=:uid"),
                    {"uid": int(user["id"])},
                )
            ).scalar()
            or 0
        )
        total = int(
            (
                await session.execute(
                    text("SELECT COUNT(*) FROM referrals WHERE referrer_user_id=:uid AND is_successful IS TRUE"),
                    {"uid": int(user["id"])},
                )
            ).scalar()
            or 0
        )
        rewards = int(
            (
                await session.execute(
                    text(
                        "SELECT COALESCE(SUM(reward_value),0) FROM referral_rewards "
                        "WHERE referrer_user_id=:uid AND reward_type IN ('premium_days','conversion_days')"
                    ),
                    {"uid": int(user["id"])},
                )
            ).scalar()
            or 0
        )
        paid = int(
            (
                await session.execute(
                    text("SELECT COUNT(*) FROM referral_rewards WHERE referrer_user_id=:uid "
                         "AND reward_type='first_purchase_conversion'"),
                    {"uid": int(user["id"])},
                )
            ).scalar()
            or 0
        )
        await session.commit()

    base = _app_base_url_from_env()
    web_url = f"{base}/app?ref={quote(code)}" if base else f"/app?ref={quote(code)}"
    username = str(os.getenv("BOT_USERNAME") or os.getenv("TELEGRAM_BOT_USERNAME") or "").strip().lstrip("@")
    telegram_url = f"https://t.me/{username}?start=ref_{quote(code)}" if username else None
    requirement = max(1, int(os.getenv("REFERRALS_PER_REWARD", "3") or 3))
    toward_next = int(total % requirement)
    return {
        "code": code,
        "web_url": web_url,
        "telegram_url": telegram_url,
        "total_referrals": total,
        "total_attributions": total_attributions,
        "premium_days_earned": rewards,
        "toward_next": toward_next,
        "needed_for_next": requirement if toward_next == 0 else requirement - toward_next,
        "reward_days": max(1, int(os.getenv("REFERRAL_BONUS_DAYS", "7") or 7)),
        # Paid referrals (11 Nov 2026): both sides are rewarded on a first payment.
        "paid_referrals": paid,
        "conversion_bonus_days": max(0, int(os.getenv("REFERRAL_CONVERSION_BONUS_DAYS", "14") or 14)),
        "welcome_bonus_days": max(0, int(os.getenv("REFERRAL_WELCOME_BONUS_DAYS", "5") or 5)),
        "monthly_cap_days": max(1, int(os.getenv("REFERRAL_MONTHLY_CAP_DAYS", "28") or 28)),
    }


@router.get("/referrals/leaderboard")
async def referral_leaderboard(
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_command(user, "referral_leaderboard")
    async with get_session(label="platform.referral_leaderboard", timeout_seconds=8.0) as session:
        rows = (
            (
                await session.execute(
                    text(
                        """
                    SELECT r.referrer_user_id,
                           COUNT(*) AS valid_referrals,
                           u.username,
                           u.public_user_id
                    FROM referrals r
                    JOIN users u ON u.id=r.referrer_user_id
                    WHERE r.is_successful IS TRUE
                    GROUP BY r.referrer_user_id,u.username,u.public_user_id
                    ORDER BY COUNT(*) DESC,r.referrer_user_id
                    LIMIT 10
                    """
                    )
                )
            )
            .mappings()
            .all()
        )
        own = int(
            (
                await session.execute(
                    text("SELECT COUNT(*) FROM referrals WHERE referrer_user_id=:uid AND is_successful IS TRUE"),
                    {"uid": int(user["id"])},
                )
            ).scalar()
            or 0
        )
        await session.rollback()

    leaders = []
    for rank, row in enumerate(rows, 1):
        username = str(row.get("username") or "").strip()
        public_id = str(row.get("public_user_id") or row.get("referrer_user_id") or "")
        label = f"@{username}" if username else f"User •••{public_id[-6:]}"
        leaders.append(
            {
                "rank": rank,
                "label": label,
                "valid_referrals": int(row.get("valid_referrals") or 0),
                "is_current_user": int(row["referrer_user_id"]) == int(user["id"]),
            }
        )
    return {"leaders": leaders, "your_valid_referrals": own}


_BOT_USERNAME_CACHE: dict[str, str] = {}


async def _telegram_bot_username() -> str:
    """The bot's @username: BOT_USERNAME/TELEGRAM_BOT_USERNAME, else Telegram's getMe (cached).

    Without it the app could not offer the one-tap "Open in Telegram" link and
    users had to copy the linking code by hand (owner request, 8 Nov 2026).
    """
    configured = str(os.getenv("BOT_USERNAME") or os.getenv("TELEGRAM_BOT_USERNAME") or "").strip().lstrip("@")
    if configured:
        return configured
    if "username" in _BOT_USERNAME_CACHE:
        return _BOT_USERNAME_CACHE["username"]
    token = str(os.getenv("TELEGRAM_BOT_TOKEN") or "").strip()
    if not token:
        return ""
    try:
        import httpx

        async with httpx.AsyncClient(timeout=5.0) as http:
            response = await http.get(f"https://api.telegram.org/bot{token}/getMe")
        username = str(((response.json() or {}).get("result") or {}).get("username") or "") if response.status_code == 200 else ""
    except Exception as exc:
        logger.info("[telegram_link] bot username lookup unavailable: %s", type(exc).__name__)
        username = ""
    if re.fullmatch(r"[A-Za-z0-9_]{5,64}", username or ""):
        _BOT_USERNAME_CACHE["username"] = username
        return username
    return ""


@router.post("/account/telegram-link")
async def create_telegram_link(
    payload: TelegramLinkCreateRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Create a one-time Telegram deep-link for an authenticated app user."""
    if user.get("telegram_user_id") is not None or user.get("telegram_link_status") == "linked":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "telegram_already_linked",
                "message": "Telegram is already linked to this SignalRank account.",
            },
        )
    if str(user.get("telegram_link_status") or "").strip().lower() == "merge_review":
        raise HTTPException(
            status_code=409,
            detail={
                "code": "telegram_verified_merge_pending",
                "message": "Telegram ownership is already verified. Account history reconciliation is pending; do not reconnect.",
            },
        )
    async with get_session() as session:
        try:
            request = await create_telegram_link_request(session, user_id=int(user["id"]))
        except IdentityConflict as exc:
            await session.rollback()
            code = str(exc)
            raise HTTPException(status_code=409, detail={
                "code": code,
                "message": "Telegram is already verified for this account. Refresh its connection status.",
            }) from exc
        await session.commit()
    username = await _telegram_bot_username()
    deep_link = f"https://t.me/{username}?start=link_{request.code}" if username else None
    return {
        "code": request.code,
        "expires_at": request.expires_at.isoformat(),
        "telegram_deep_link": deep_link,
        "instructions": "Open the SignalRankAI bot and send /link followed by this one-time code.",
    }


@router.post("/push-devices")
async def register_push_device(
    payload: PushDeviceRequest, user: dict[str, Any] = Depends(current_user)
) -> dict[str, Any]:
    token_hash = __import__("hashlib").sha256(payload.push_token.encode("utf-8")).hexdigest()
    if not is_encryption_available():
        raise HTTPException(status_code=503, detail="Push registration requires ENCRYPTION_KEY")
    encrypted_token = encrypt_secret(payload.push_token)
    if not encrypted_token:
        raise HTTPException(status_code=503, detail="Push token encryption unavailable")
    async with get_session() as session:
        await session.execute(
            text("""
            INSERT INTO push_devices(
              push_device_id,user_id,device_id,provider,push_token_hash,encrypted_push_token,
              platform,app_version,active,last_registered_at
            ) VALUES (
              :id,:uid,:device_id,:provider,:token_hash,:token,:platform,:app_version,TRUE,NOW()
            )
            ON CONFLICT (push_token_hash) DO UPDATE SET
              user_id=EXCLUDED.user_id,device_id=EXCLUDED.device_id,
              encrypted_push_token=EXCLUDED.encrypted_push_token,
              platform=EXCLUDED.platform,app_version=EXCLUDED.app_version,
              active=TRUE,last_registered_at=NOW(),revoked_at=NULL
        """),
            {
                "id": str(uuid4()),
                "uid": int(user["id"]),
                "device_id": payload.device_id,
                "provider": payload.provider,
                "token_hash": token_hash,
                "token": encrypted_token,
                "platform": payload.platform,
                "app_version": payload.app_version,
            },
        )
        # Registering a device is the user allowing notifications on it. The web app also set
        # push_enabled itself, the Android app did not, so its users received no pushes (15 Nov 2026).
        await session.execute(
            text("INSERT INTO notification_preferences(user_id, push_enabled, email_enabled) VALUES (:uid, TRUE, TRUE) "
                 "ON CONFLICT (user_id) DO UPDATE SET push_enabled=TRUE, updated_at=NOW()"),
            {"uid": int(user["id"])},
        )
        await session.commit()
    return {"registered": True, "provider": payload.provider, "platform": payload.platform}


@router.get("/push/vapid-public-key")
async def web_push_public_key(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """The server's Web Push (VAPID) public key, for the browser's push subscription."""
    if not is_encryption_available():
        raise HTTPException(status_code=503, detail="Web push requires ENCRYPTION_KEY")
    from services.web_push import vapid_public_key

    async with get_session(label="platform.web_push_key", timeout_seconds=8.0) as session:
        key = await vapid_public_key(session)
    return {"public_key": key}


@router.delete("/push-devices/{push_device_id}")
async def revoke_push_device(push_device_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    async with get_session() as session:
        result = await session.execute(
            text("""
            UPDATE push_devices SET active=FALSE,revoked_at=NOW()
            WHERE push_device_id=:id AND user_id=:uid
        """),
            {"id": push_device_id, "uid": int(user["id"])},
        )
        await session.commit()
    if not result.rowcount:
        raise HTTPException(status_code=404, detail="Push device not found")
    return {"revoked": True}


@router.get("/devices")
async def devices(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    async with get_session() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT session_id,device_id,created_at,last_used_at,expires_at,revoked_at,revoke_reason "
                        "FROM user_sessions WHERE user_id=:uid ORDER BY created_at DESC LIMIT 100"
                    ),
                    {"uid": int(user["id"])},
                )
            )
            .mappings()
            .all()
        )
        await session.rollback()
    return {"sessions": [dict(row) for row in rows], "current_session_id": user.get("session_id")}


@router.get("/notifications/preferences")
async def get_notification_preferences(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    async with get_session() as session:
        row = (
            (
                await session.execute(
                    text("SELECT * FROM notification_preferences WHERE user_id=:uid"), {"uid": int(user["id"])}
                )
            )
            .mappings()
            .first()
        )
        await session.rollback()
    return {"preferences": dict(row or {})}


@router.put("/notifications/preferences")
async def update_notification_preferences(
    payload: NotificationPreferenceRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    fields = payload.model_dump(exclude_unset=True)
    if not fields:
        return await get_notification_preferences(user)

    allowed = {
        "telegram_enabled",
        "web_enabled",
        "email_enabled",
        "push_enabled",
        "webhook_enabled",
        "quiet_hours_start",
        "quiet_hours_end",
        "timezone",
    }
    if not set(fields).issubset(allowed):
        raise HTTPException(status_code=422, detail="Unsupported notification preference field")

    params: dict[str, Any] = {"uid": int(user["id"])}
    for field in allowed:
        params[f"has_{field}"] = field in fields
        params[field] = fields.get(field)

    async with get_session() as session:
        await session.execute(
            text("INSERT INTO notification_preferences(user_id, email_enabled) VALUES(:uid, TRUE) ON CONFLICT(user_id) DO NOTHING"),
            {"uid": int(user["id"])},
        )
        await session.execute(
            text(
                "UPDATE notification_preferences SET "
                "telegram_enabled=CASE WHEN :has_telegram_enabled THEN :telegram_enabled ELSE telegram_enabled END,"
                "web_enabled=CASE WHEN :has_web_enabled THEN :web_enabled ELSE web_enabled END,"
                "email_enabled=CASE WHEN :has_email_enabled THEN :email_enabled ELSE email_enabled END,"
                "push_enabled=CASE WHEN :has_push_enabled THEN :push_enabled ELSE push_enabled END,"
                "webhook_enabled=CASE WHEN :has_webhook_enabled THEN :webhook_enabled ELSE webhook_enabled END,"
                "quiet_hours_start=CASE WHEN :has_quiet_hours_start THEN :quiet_hours_start ELSE quiet_hours_start END,"
                "quiet_hours_end=CASE WHEN :has_quiet_hours_end THEN :quiet_hours_end ELSE quiet_hours_end END,"
                "timezone=CASE WHEN :has_timezone THEN COALESCE(:timezone,timezone) ELSE timezone END,"
                # 25 Nov 2026: remember an explicit email choice, so the default-on backfill never overrides it.
                "preferences=CASE WHEN :has_email_enabled THEN preferences || jsonb_build_object('email_choice', "
                "CASE WHEN :email_enabled THEN 'on' ELSE 'off' END) ELSE preferences END,"
                "updated_at=NOW() WHERE user_id=:uid"
            ),
            params,
        )
        await session.commit()
    return await get_notification_preferences(user)


@router.get("/journal")
async def journal_entries(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    # Shared with the Telegram /journal command (services/platform/journal.py).
    from services.platform import journal

    async with get_session() as session:
        rows = await journal.list_entries(session, int(user["id"]), limit=int(limit), offset=int(offset))
        await session.rollback()
    return {"entries": rows}


@router.post("/journal", status_code=201)
async def create_journal_entry(
    payload: JournalEntryRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    from services.platform import journal

    async with get_session() as session:
        entry_id = await journal.create_entry(
            session,
            int(user["id"]),
            notes=payload.notes,
            title=payload.title,
            signal_id=payload.signal_id,
            paper_position_id=payload.paper_position_id,
            emotion=payload.emotion,
            mistake_category=payload.mistake_category,
            plan_adherence=payload.plan_adherence,
            result_r=payload.result_r,
            tags=payload.tags,
            occurred_at=payload.occurred_at,
        )
        await session.commit()
    return {"journal_entry_id": entry_id, "created": True}


@router.delete("/journal/{journal_entry_id}")
async def delete_journal_entry(
    journal_entry_id: str,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    from services.platform import journal

    async with get_session() as session:
        deleted = await journal.delete_entry(session, int(user["id"]), journal_entry_id)
        await session.commit()
    if not deleted:
        raise HTTPException(status_code=404, detail="Journal entry not found")
    return {"deleted": True}


@router.get("/api-keys")
async def list_api_keys(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _assert_feature(user, "rest_api")
    async with get_session() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT key_id,name,key_prefix,scopes,active,expires_at,last_used_at,revoked_at,created_at "
                        "FROM api_keys WHERE user_id=:uid ORDER BY created_at DESC"
                    ),
                    {"uid": int(user["id"])},
                )
            )
            .mappings()
            .all()
        )
        await session.rollback()
    return {"api_keys": [dict(row) for row in rows]}


@router.post("/api-keys", status_code=201)
async def create_api_key(
    payload: ApiKeyCreateRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_feature(user, "rest_api")
    _require_recent_auth(user)
    scopes = _normalized_scopes(payload.scopes)
    key_id = str(uuid4())
    prefix = "srk_" + key_id.replace("-", "")[:12]
    raw_key = prefix + "_" + secrets.token_urlsafe(36)
    secret_hash = __import__("hashlib").sha256(raw_key.encode("utf-8")).hexdigest()
    expires_at = datetime.utcnow() + timedelta(days=int(payload.expires_in_days)) if payload.expires_in_days else None
    async with get_session() as session:
        await session.execute(
            text(
                "INSERT INTO api_keys(key_id,user_id,name,key_prefix,secret_hash,scopes,expires_at) "
                "VALUES(:key_id,:uid,:name,:prefix,:secret_hash,CAST(:scopes AS JSONB),:expires_at)"
            ),
            {
                "key_id": key_id,
                "uid": int(user["id"]),
                "name": payload.name.strip(),
                "prefix": prefix,
                "secret_hash": secret_hash,
                "scopes": json.dumps(scopes, separators=(",", ":")),
                "expires_at": expires_at,
            },
        )
        await session.commit()
    return {
        "key_id": key_id,
        "name": payload.name.strip(),
        "api_key": raw_key,
        "prefix": prefix,
        "scopes": scopes,
        "expires_at": expires_at.isoformat() if expires_at else None,
        "warning": "This key is shown once. Store it in a secret manager.",
    }


@router.delete("/api-keys/{key_id}")
async def revoke_api_key(key_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _assert_feature(user, "rest_api")
    async with get_session() as session:
        result = await session.execute(
            text(
                "UPDATE api_keys SET active=FALSE,revoked_at=NOW() "
                "WHERE key_id=:key_id AND user_id=:uid AND revoked_at IS NULL"
            ),
            {"key_id": key_id, "uid": int(user["id"])},
        )
        await session.commit()
    if not result.rowcount:
        raise HTTPException(status_code=404, detail="API key not found")
    return {"revoked": True}


@router.get("/professional/signals")
async def professional_signal_feed(
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    user: dict[str, Any] = Depends(professional_api_user),
) -> dict[str, Any]:
    _require_api_scope(user, "signals:read")
    sql = (
        "WITH receipt_rows AS ("
        " SELECT sd.signal_id::text AS signal_id,sd.delivered_at,"
        " 'telegram'::text AS delivery_channel"
        " FROM signal_deliveries sd"
        " WHERE sd.user_id=:uid AND sd.sent_ok IS TRUE"
        " UNION ALL"
        " SELECT ne.channel_data->>'signal_id' AS signal_id,ne.created_at AS delivered_at,"
        " 'web'::text AS delivery_channel"
        " FROM notification_events ne"
        " WHERE ne.user_id=:uid AND ne.event_type='signal'"
        " AND ne.channel_data->>'channel'='web'"
        " AND COALESCE(ne.channel_data->>'signal_id','')<>''"
        "), receipts AS ("
        " SELECT receipt_rows.*,"
        " ROW_NUMBER() OVER(PARTITION BY signal_id ORDER BY delivered_at DESC,delivery_channel) AS rn"
        " FROM receipt_rows"
        ")"
        " SELECT s.signal_id,s.display_id,s.asset,s.asset_class,s.direction,s.timeframe,"
        " s.entry,s.stop_loss,s.take_profit,s.rr_estimate,s.score,s.strategy_name,"
        " s.strategy_group,s.regime,s.status,s.created_at,s.expires_at,"
        " s.ml_probability,s.ml_probability_calibrated,"
        " s.ml_recovery_mode,s.ml_recovery_reason,s.ml_recovery_champion_raw_probability,"
        " s.ml_recovery_certified_threshold,s.ml_recovery_challenger_probability,"
        " s.ml_recovery_challenger_threshold,s.ml_recovery_challenger_version,"
        " d.delivered_at,d.delivery_channel,o.status AS outcome_status,o.canonical_outcome,o.r_multiple,o.pnl_pct,"
        " l.state AS lifecycle_state,l.highest_tp_hit"
        " FROM receipts d"
        " JOIN signals s ON s.signal_id=d.signal_id"
        " LEFT JOIN outcomes o ON o.signal_id=s.signal_id"
        " LEFT JOIN signal_lifecycles l ON l.signal_id=s.signal_id"
        " WHERE d.rn=1"
        " ORDER BY d.delivered_at DESC LIMIT :limit OFFSET :offset"
    )
    async with get_session(label="platform.professional_signals", timeout_seconds=10.0) as session:
        rows = (
            (
                await session.execute(
                    text(sql),
                    {"uid": int(user["id"]), "limit": int(limit), "offset": int(offset)},
                )
            )
            .mappings()
            .all()
        )
        await session.rollback()
    return {
        "signals": [_present_signal_for_tier(row, str(user.get("tier") or "professional")) for row in rows],
        "api_key_id": user.get("api_key_id"),
        "limit": int(limit),
        "offset": int(offset),
    }


@router.get("/execution-webhook")
async def execution_webhook_status(
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_command(user, "setwebhook")
    async with get_session(label="platform.execution_webhook", timeout_seconds=8.0) as session:
        row = (
            (
                await session.execute(
                    text(
                        "SELECT webhook_url,is_active,created_at,updated_at "
                        "FROM user_webhooks WHERE user_id=:uid LIMIT 1"
                    ),
                    {"uid": int(user["id"])},
                )
            )
            .mappings()
            .first()
        )
        await session.rollback()
    return {"webhook": dict(row) if row else None}


@router.put("/execution-webhook")
async def update_execution_webhook(
    payload: ExecutionWebhookUpdateRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_command(user, "setwebhook")
    try:
        destination = await validate_webhook_destination(payload.url.strip())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    async with get_session(label="platform.execution_webhook.save", timeout_seconds=8.0) as session:
        await session.execute(
            text(
                """
                INSERT INTO user_webhooks(user_id,webhook_url,is_active,created_at,updated_at)
                VALUES(:uid,:url,TRUE,NOW(),NOW())
                ON CONFLICT(user_id) DO UPDATE
                SET webhook_url=EXCLUDED.webhook_url,is_active=TRUE,updated_at=NOW()
                """
            ),
            {"uid": int(user["id"]), "url": destination},
        )
        await session.commit()
    return {"saved": True, "url": destination, "active": True}


@router.delete("/execution-webhook")
async def disable_execution_webhook(
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_command(user, "setwebhook")
    async with get_session(label="platform.execution_webhook.disable", timeout_seconds=8.0) as session:
        await session.execute(
            text("UPDATE user_webhooks SET is_active=FALSE,updated_at=NOW() WHERE user_id=:uid"),
            {"uid": int(user["id"])},
        )
        await session.commit()
    return {"disabled": True}


@router.get("/webhooks")
async def list_webhooks(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _assert_feature(user, "outbound_webhooks")
    async with get_session() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT webhook_endpoint_id,url,subscribed_events,active,created_at,updated_at "
                        "FROM webhook_endpoints WHERE user_id=:uid ORDER BY created_at DESC"
                    ),
                    {"uid": int(user["id"])},
                )
            )
            .mappings()
            .all()
        )
        await session.rollback()
    return {"webhooks": [dict(row) for row in rows]}


@router.post("/webhooks", status_code=201)
async def create_webhook(
    payload: WebhookCreateRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_feature(user, "outbound_webhooks")
    try:
        destination = await validate_webhook_destination(payload.url.strip())
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not is_encryption_available():
        raise HTTPException(status_code=503, detail="Webhook creation requires ENCRYPTION_KEY")
    events = sorted({str(value).strip().lower()[:96] for value in payload.events if str(value).strip()})
    if not events:
        raise HTTPException(status_code=422, detail="At least one webhook event is required")
    secret = "srwh_" + secrets.token_urlsafe(40)
    encrypted = encrypt_secret(secret)
    if not encrypted:
        raise HTTPException(status_code=503, detail="Webhook secret encryption unavailable")
    endpoint_id = str(uuid4())
    async with get_session() as session:
        await session.execute(
            text(
                "INSERT INTO webhook_endpoints(webhook_endpoint_id,user_id,url,secret_hash,encrypted_secret,subscribed_events) "
                "VALUES(:endpoint_id,:uid,:url,:secret_hash,:encrypted,CAST(:events AS JSONB))"
            ),
            {
                "endpoint_id": endpoint_id,
                "uid": int(user["id"]),
                "url": destination,
                "secret_hash": __import__("hashlib").sha256(secret.encode("utf-8")).hexdigest(),
                "encrypted": encrypted,
                "events": json.dumps(events, separators=(",", ":")),
            },
        )
        await session.commit()
    return {
        "webhook_endpoint_id": endpoint_id,
        "url": destination,
        "events": events,
        "signing_secret": secret,
        "warning": "This signing secret is shown once.",
    }


@router.delete("/webhooks/{webhook_endpoint_id}")
async def revoke_webhook(
    webhook_endpoint_id: str,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_feature(user, "outbound_webhooks")
    async with get_session() as session:
        result = await session.execute(
            text(
                "UPDATE webhook_endpoints SET active=FALSE,updated_at=NOW() "
                "WHERE webhook_endpoint_id=:endpoint_id AND user_id=:uid"
            ),
            {"endpoint_id": webhook_endpoint_id, "uid": int(user["id"])},
        )
        await session.commit()
    if not result.rowcount:
        raise HTTPException(status_code=404, detail="Webhook not found")
    return {"revoked": True}


@router.get("/organizations")
async def organizations(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _assert_feature(user, "team_workspace")
    async with get_session() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT o.organization_id,o.name,o.slug,o.tier,o.status,m.role,m.joined_at "
                        "FROM organizations o JOIN organization_members m ON m.organization_id=o.organization_id "
                        "WHERE m.user_id=:uid AND m.status='active' ORDER BY o.created_at DESC"
                    ),
                    {"uid": int(user["id"])},
                )
            )
            .mappings()
            .all()
        )
        await session.rollback()
    return {"organizations": [dict(row) for row in rows]}


@router.post("/organizations", status_code=201)
async def create_organization(
    payload: OrganizationCreateRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_feature(user, "team_workspace")
    slug = payload.slug or "-".join(
        filter(None, "".join(ch.lower() if ch.isalnum() else " " for ch in payload.name).split())
    )
    if len(slug) < 2:
        slug = "signalrank-team-" + secrets.token_hex(3)
    organization_id = str(uuid4())
    async with get_session() as session:
        try:
            await session.execute(
                text(
                    "INSERT INTO organizations(organization_id,name,slug,owner_user_id,tier) "
                    "VALUES(:organization_id,:name,:slug,:uid,:tier)"
                ),
                {
                    "organization_id": organization_id,
                    "name": payload.name.strip(),
                    "slug": slug[:100],
                    "uid": int(user["id"]),
                    "tier": str(user.get("tier") or "professional").lower(),
                },
            )
            await session.execute(
                text(
                    "INSERT INTO organization_members(organization_id,user_id,role,status) "
                    "VALUES(:organization_id,:uid,'owner','active')"
                ),
                {"organization_id": organization_id, "uid": int(user["id"])},
            )
            await session.commit()
        except Exception as exc:
            await session.rollback()
            raise HTTPException(status_code=409, detail="Organization slug already exists") from exc
    return {"organization_id": organization_id, "name": payload.name.strip(), "slug": slug[:100]}


@router.get("/support/tickets")
async def support_tickets(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    async with get_session() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT ticket_id,subject,category,priority,status,created_at,updated_at,closed_at "
                        "FROM support_tickets WHERE user_id=:uid ORDER BY created_at DESC LIMIT 100"
                    ),
                    {"uid": int(user["id"])},
                )
            )
            .mappings()
            .all()
        )
        await session.rollback()
    return {"tickets": [dict(row) for row in rows]}


class AccountDeletionRequest(BaseModel):
    confirm_phrase: str = Field(min_length=1, max_length=64)
    reason: str | None = Field(default=None, max_length=2000)


@router.get("/account/export")
async def export_account_data(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """Return a machine-readable copy of the caller's own account data.

    Each section reuses the same owner-scoped read used by its screen, so the
    export can never include another user's records. Plan-gated sections the
    caller cannot read are reported as unavailable rather than silently empty.
    """
    uid = int(user["id"])
    sections: dict[str, Any] = {}
    unavailable: dict[str, str] = {}

    async def take(name: str, reader: Any) -> None:
        try:
            sections[name] = await reader
        except HTTPException as exc:
            unavailable[name] = "not_included_in_plan" if exc.status_code == 403 else f"http_{exc.status_code}"

    await take("account", me(user=user))
    await take("entitlements", entitlements(user=user))
    await take("trading_profile", trading_profile(user=user))
    await take("notification_preferences", get_notification_preferences(user=user))
    await take("devices", devices(user=user))
    await take("watchlists", list_watchlists(user=user))
    await take("journal", journal_entries(limit=200, offset=0, user=user))
    await take("alerts", list_alerts(user=user))
    await take("notifications", notification_center(unread_only=False, limit=200, user=user))
    await take("support_tickets", support_tickets(user=user))
    await take("billing", billing(user=user))
    await take("api_keys", list_api_keys(user=user))
    await take("webhooks", list_webhooks(user=user))

    async with get_session() as session:
        messages = (
            (
                await session.execute(
                    text(
                        "SELECT m.ticket_id,m.author_role,m.message,m.created_at FROM support_messages m "
                        "JOIN support_tickets t ON t.ticket_id=m.ticket_id "
                        "WHERE t.user_id=:uid ORDER BY m.created_at LIMIT 2000"
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .all()
        )
        deliveries = (
            (
                await session.execute(
                    text(
                        "SELECT signal_id,tier_at_send,delivery_state,sent_ok,delivered_at,delivery_confirmed_at "
                        "FROM signal_deliveries WHERE user_id=:uid ORDER BY delivered_at DESC LIMIT 5000"
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .all()
        )
        await session.rollback()
    sections["support_messages"] = [dict(row) for row in messages]
    sections["signal_deliveries"] = [dict(row) for row in deliveries]

    return {
        "export_version": 1,
        "generated_at": datetime.utcnow().isoformat() + "Z",
        "user_id": uid,
        "sections": sections,
        "unavailable": unavailable,
        "excluded": [
            "password hashes, session tokens and MFA secrets",
            "full API keys and webhook signing secrets (shown once at creation)",
            "encrypted broker credentials",
        ],
    }


@router.post("/account/deletion-request", status_code=202)
async def request_account_deletion(
    payload: AccountDeletionRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Open an audited deletion review; nothing is deleted by this call."""
    _require_recent_auth(user)
    if payload.confirm_phrase.strip() != ACCOUNT_DELETION_PHRASE:
        raise HTTPException(status_code=422, detail=f'Type "{ACCOUNT_DELETION_PHRASE}" to confirm')
    uid = int(user["id"])
    retained = list(ACCOUNT_RETAINED_RECORDS)
    async with get_session() as session:
        existing = (
            (
                await session.execute(
                    text(
                        "SELECT ticket_id,status,created_at FROM support_tickets "
                        "WHERE user_id=:uid AND category=:category AND status<>'closed' "
                        "ORDER BY created_at DESC LIMIT 1"
                    ),
                    {"uid": uid, "category": ACCOUNT_DELETION_CATEGORY},
                )
            )
            .mappings()
            .first()
        )
        if existing:
            await session.rollback()
            return {
                "ticket_id": existing["ticket_id"],
                "status": existing["status"],
                "already_requested": True,
                "retained_records": retained,
            }
        ticket_id, message_id = str(uuid4()), str(uuid4())
        reason = (payload.reason or "").strip()
        await session.execute(
            text(
                "INSERT INTO support_tickets(ticket_id,user_id,subject,category,priority) "
                "VALUES(:ticket_id,:uid,'Account deletion request',:category,'priority')"
            ),
            {"ticket_id": ticket_id, "uid": uid, "category": ACCOUNT_DELETION_CATEGORY},
        )
        await session.execute(
            text(
                "INSERT INTO support_messages(message_id,ticket_id,author_user_id,author_role,message) "
                "VALUES(:message_id,:ticket_id,:uid,'user',:message)"
            ),
            {
                "message_id": message_id,
                "ticket_id": ticket_id,
                "uid": uid,
                "message": "The account owner confirmed a deletion request."
                + (f"\n\nReason given: {reason}" if reason else ""),
            },
        )
        await session.commit()
    return {"ticket_id": ticket_id, "status": "open", "already_requested": False, "retained_records": retained}


@router.post("/support/tickets", status_code=201)
async def create_support_ticket(
    payload: SupportTicketCreateRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    ticket_id = str(uuid4())
    message_id = str(uuid4())
    priority = (
        "priority"
        if get_entitlements(str(user.get("tier") or "free")).support_level in {"priority", "professional", "dedicated"}
        else "normal"
    )
    async with get_session() as session:
        await session.execute(
            text(
                "INSERT INTO support_tickets(ticket_id,user_id,subject,category,priority) "
                "VALUES(:ticket_id,:uid,:subject,:category,:priority)"
            ),
            {
                "ticket_id": ticket_id,
                "uid": int(user["id"]),
                "subject": payload.subject.strip(),
                "category": payload.category.strip().lower(),
                "priority": priority,
            },
        )
        await session.execute(
            text(
                "INSERT INTO support_messages(message_id,ticket_id,author_user_id,author_role,message) "
                "VALUES(:message_id,:ticket_id,:uid,'user',:message)"
            ),
            {
                "message_id": message_id,
                "ticket_id": ticket_id,
                "uid": int(user["id"]),
                "message": payload.message.strip(),
            },
        )
        await session.commit()
    return {"ticket_id": ticket_id, "status": "open", "priority": priority}


@router.post("/auth/mfa/complete")
async def mfa_login_complete(
    payload: MFACompleteRequest,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    try:
        async with get_session() as session:
            try:
                user_id = await complete_mfa_login(
                    session,
                    token=payload.token,
                    code=payload.code,
                    ip_address=_client_ip(request),
                )
            except AuthenticationError:
                # Failed codes increment the bounded challenge attempt counter.
                await session.commit()
                raise
            await session.commit()
    except AuthenticationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    return await _create_login_response(
        response,
        request,
        user_id=user_id,
        client_type=payload.client_type,
        device_id=payload.device_id,
        mfa_verified=True,
    )


@router.post("/auth/magic-link/request", status_code=202)
async def magic_link_request(payload: EmailRequest, request: Request) -> dict[str, Any]:
    # Always return the same response to avoid account enumeration.
    try:
        async with get_session() as session:
            await request_magic_login(session, email=payload.email, base_url=_app_base_url(request))
            await session.commit()
    except ValueError:
        pass
    return {"accepted": True, "message": "If the account exists, a sign-in link has been queued."}


@router.post("/auth/magic-link/complete")
async def magic_link_complete(
    payload: TokenRequest,
    request: Request,
    response: Response,
) -> dict[str, Any]:
    try:
        async with get_session() as session:
            user_id = await consume_magic_login(session, token=payload.token, ip_address=_client_ip(request))
            await session.commit()
    except AuthenticationError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    return await _create_login_response(
        response,
        request,
        user_id=user_id,
        client_type=payload.client_type,
        device_id=payload.device_id,
    )


@router.post("/auth/password-reset/request", status_code=202)
async def password_reset_request(payload: EmailRequest, request: Request) -> dict[str, Any]:
    try:
        async with get_session() as session:
            await request_password_reset(session, email=payload.email, base_url=_app_base_url(request))
            await session.commit()
    except ValueError:
        pass
    return {"accepted": True, "message": "If the account exists, reset instructions have been queued."}


@router.post("/auth/password-reset/complete")
async def password_reset_complete(payload: PasswordResetCompleteRequest, request: Request) -> dict[str, Any]:
    try:
        async with get_session() as session:
            await complete_password_reset(
                session,
                token=payload.token,
                new_password=payload.new_password,
                ip_address=_client_ip(request),
            )
            await session.commit()
    except (AuthenticationError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"reset": True, "message": "Password changed. Sign in again on every device."}


@router.post("/auth/email-verification/request", status_code=202)
async def email_verification_request(
    request: Request,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    try:
        async with get_session() as session:
            await request_email_verification(session, user_id=int(user["id"]), base_url=_app_base_url(request))
            await session.commit()
    except AuthenticationError as exc:
        if str(exc) == "email_already_verified":
            return {"accepted": True, "already_verified": True}
        if str(exc) == "verification_recently_sent":
            return {"accepted": True, "recently_sent": True}
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"accepted": True}


@router.post("/auth/email-verification/complete")
async def email_verification_complete(payload: TokenRequest, request: Request) -> dict[str, Any]:
    try:
        async with get_session() as session:
            user_id = await verify_email_challenge(session, token=payload.token, ip_address=_client_ip(request))
            await session.commit()
    except AuthenticationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"verified": True, "user_id": user_id}


@router.get("/security/mfa")
async def get_mfa_status(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    async with get_session() as session:
        status = await mfa_status(session, user_id=int(user["id"]))
        await session.rollback()
    return status


@router.post("/security/mfa/setup")
async def setup_mfa(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    try:
        async with get_session() as session:
            setup = await begin_totp_setup(
                session,
                user_id=int(user["id"]),
                account_label=str(user.get("primary_email") or user.get("public_user_id") or user["id"]),
            )
            await session.commit()
    except AuthenticationError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "secret": setup.secret,
        "provisioning_uri": setup.provisioning_uri,
        "expires_at": setup.expires_at.isoformat(),
    }


@router.post("/security/mfa/enable")
async def confirm_mfa(payload: MFACodeRequest, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    try:
        async with get_session() as session:
            recovery_codes = await enable_totp(session, user_id=int(user["id"]), code=payload.code)
            await session.commit()
    except AuthenticationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "enabled": True,
        "recovery_codes": recovery_codes,
        "warning": "Store these once-only codes offline. They will not be shown again.",
    }


@router.post("/security/mfa/disable")
async def remove_mfa(payload: MFACodeRequest, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    try:
        async with get_session() as session:
            await disable_totp(session, user_id=int(user["id"]), code=payload.code)
            await session.commit()
    except AuthenticationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"enabled": False}


@router.patch("/profile")
async def update_profile(payload: ProfileUpdateRequest, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    values = payload.model_dump(exclude_unset=True)
    if not values:
        return {"user": user}
    assignments: list[str] = []
    params: dict[str, Any] = {"uid": int(user["id"])}
    allowed = {
        "display_name",
        "timezone",
        "locale",
        "max_risk_percentage",
        "max_daily_drawdown_pct",
        "timezone_auto_update",
        "marketing_consent",
    }
    for key, value in values.items():
        if key not in allowed and key not in {"country", "preferred_currency"}:
            continue
        if key == "country" and value:
            value = str(value).upper()
        if key == "preferred_currency" and value:
            value = str(value).upper()
        assignments.append(f"{key}=:{key}")
        params[key] = value
    if not assignments:
        return {"user": user}
    if "timezone" in values:
        assignments.extend(
            [
                "timezone_updated_at=NOW()",
                "timezone_source='profile'",
            ]
        )
    elif "timezone_auto_update" in values:
        assignments.append("timezone_updated_at=COALESCE(timezone_updated_at,NOW())")
    async with get_session() as session:
        await session.execute(
            text("UPDATE users SET " + ",".join(assignments) + ",updated_at=NOW() WHERE id=:uid"),
            params,
        )
        updated = await user_snapshot(session, int(user["id"]))
        await session.commit()
    return {"user": updated}


@router.get("/trading-profile")
async def trading_profile(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    policy = get_entitlements(str(user.get("tier") or "free"))
    async with get_session() as session:
        prefs = await get_platform_user_trading_preferences(session, int(user["id"]))
        await session.rollback()
    projected = preferences_to_payload(prefs)
    allowed_classes = set(policy.allowed_asset_classes)
    projected_classes = [
        value for value in list(projected.get("asset_classes") or []) if str(value).strip().lower() in allowed_classes
    ]
    projected["asset_classes"] = projected_classes or list(policy.allowed_asset_classes)
    profile = str(projected.get("trade_profile") or "all").strip().lower()
    if profile != "all" and profile not in set(policy.allowed_profiles):
        projected["trade_profile"] = "all"
    try:
        projected["min_signal_score"] = max(
            float(projected.get("min_signal_score") or 0.0),
            float(policy.minimum_signal_score),
        )
    except (TypeError, ValueError):
        projected["min_signal_score"] = float(policy.minimum_signal_score)
    try:
        requested_daily = int(projected.get("max_signals_per_day") or policy.daily_signal_limit)
        projected["max_signals_per_day"] = max(1, min(requested_daily, int(policy.daily_signal_limit)))
    except (TypeError, ValueError):
        projected["max_signals_per_day"] = int(policy.daily_signal_limit)
    return {
        "preferences": projected,
        "options": {
            "trade_profiles": ["all", *list(policy.allowed_profiles)],
            "risk_profiles": ["ultra_conservative", "conservative", "balanced", "aggressive"],
            "asset_classes": list(policy.allowed_asset_classes),
            "timeframes": ["1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "1w"],
            "sessions": ["auto", "asia", "london", "new_york", "overlap", "weekend"],
        },
        "tier_policy": {
            "tier": policy.tier.value,
            "minimum_signal_score": float(policy.minimum_signal_score),
            "daily_signal_limit": int(policy.daily_signal_limit),
            "allowed_asset_classes": list(policy.allowed_asset_classes),
            "allowed_profiles": ["all", *list(policy.allowed_profiles)],
        },
    }


@router.put("/trading-profile")
async def update_trading_profile(
    payload: TradingProfileUpdateRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    values = payload.model_dump(exclude_unset=True)
    policy = get_entitlements(str(user.get("tier") or "free"))
    aliases = {
        "forex": "fx",
        "equity": "stock",
        "equities": "stock",
        "stocks": "stock",
        "indices": "index",
        "commodities": "commodity",
    }
    allowed_classes = {"crypto", "fx", "stock", "index", "commodity"}
    if "asset_classes" in values and values["asset_classes"] is not None:
        normalized_classes = []
        for value in values["asset_classes"]:
            item = aliases.get(str(value or "").strip().lower(), str(value or "").strip().lower())
            if item not in allowed_classes:
                raise HTTPException(status_code=422, detail=f"Unsupported asset class: {value}")
            if item not in normalized_classes:
                normalized_classes.append(item)
        if not normalized_classes:
            raise HTTPException(status_code=422, detail="Choose at least one asset class")
        disallowed = sorted(set(normalized_classes) - set(policy.allowed_asset_classes))
        if disallowed:
            raise HTTPException(
                status_code=403,
                detail=(
                    f"{policy.tier.value} does not include: {', '.join(disallowed)}. "
                    "Choose an entitled market or upgrade your plan."
                ),
            )
        values["asset_classes"] = normalized_classes

    allowed_profiles = {"all", "scalp", "day", "swing", "position", "flip"}
    if values.get("trade_profile") is not None:
        profile = str(values["trade_profile"]).strip().lower()
        if profile not in allowed_profiles:
            raise HTTPException(status_code=422, detail="Unsupported trading profile")
        if profile != "all" and profile not in set(policy.allowed_profiles):
            raise HTTPException(
                status_code=403,
                detail=(
                    f"{profile} profile is not included in {policy.tier.value}. "
                    "Choose an entitled profile or upgrade your plan."
                ),
            )
        values["trade_profile"] = profile

    allowed_risk_profiles = {"ultra_conservative", "conservative", "balanced", "aggressive"}
    if values.get("risk_profile") is not None:
        risk_profile = str(values["risk_profile"]).strip().lower().replace("-", "_")
        if risk_profile not in allowed_risk_profiles:
            raise HTTPException(status_code=422, detail="Unsupported risk profile")
        values["risk_profile"] = risk_profile

    if values.get("min_signal_score") is not None:
        try:
            values["min_signal_score"] = max(
                float(values["min_signal_score"]),
                float(policy.minimum_signal_score),
            )
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="Invalid minimum signal score")
    if values.get("max_signals_per_day") is not None:
        try:
            values["max_signals_per_day"] = max(
                1,
                min(int(values["max_signals_per_day"]), int(policy.daily_signal_limit)),
            )
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="Invalid daily signal limit")

    allowed_timeframes = {"1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "1w"}
    if "preferred_timeframes" in values and values["preferred_timeframes"] is not None:
        normalized_tfs = [
            str(value or "").strip().lower() for value in values["preferred_timeframes"] if str(value or "").strip()
        ]
        invalid = sorted(set(normalized_tfs) - allowed_timeframes)
        if invalid:
            raise HTTPException(status_code=422, detail=f"Unsupported timeframe(s): {', '.join(invalid)}")
        values["preferred_timeframes"] = list(dict.fromkeys(normalized_tfs))

    for key in ("preferred_assets", "blocked_assets"):
        if key in values and values[key] is not None:
            values[key] = list(
                dict.fromkeys(str(value or "").strip().upper() for value in values[key] if str(value or "").strip())
            )

    for key in ("preferred_strategies", "preferred_regimes", "sessions"):
        if key in values and values[key] is not None:
            values[key] = list(
                dict.fromkeys(str(value or "").strip().lower() for value in values[key] if str(value or "").strip())
            )

    async with get_session() as session:
        current = await get_platform_user_trading_preferences(session, int(user["id"]))
        merged = preferences_to_payload(current)
        merged.update(values)
        updated = preferences_from_payload(merged)
        await set_platform_user_trading_preferences(session, int(user["id"]), updated)
        await session.commit()
    return {
        "preferences": preferences_to_payload(updated),
        "options": {
            "trade_profiles": ["all", *list(policy.allowed_profiles)],
            "risk_profiles": ["ultra_conservative", "conservative", "balanced", "aggressive"],
            "asset_classes": list(policy.allowed_asset_classes),
            "timeframes": ["1m", "3m", "5m", "15m", "30m", "1h", "2h", "4h", "6h", "8h", "12h", "1d", "1w"],
            "sessions": ["auto", "asia", "london", "new_york", "overlap", "weekend"],
        },
        "tier_policy": {
            "tier": policy.tier.value,
            "minimum_signal_score": float(policy.minimum_signal_score),
            "daily_signal_limit": int(policy.daily_signal_limit),
            "allowed_asset_classes": list(policy.allowed_asset_classes),
            "allowed_profiles": ["all", *list(policy.allowed_profiles)],
        },
    }


@router.post("/simulation")
async def delivered_signal_simulation(
    payload: SimulationRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_command(user, "simulate")
    from core.paper_trading_service import paper_trading_service
    from engine.risk_analytics import monte_carlo_monthly_projection

    uid = int(user["id"])
    snapshot = await paper_trading_service.snapshot(
        uid,
        user_identity="platform",
    )
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Paper account is unavailable")
    evidence = await paper_trading_service.delivered_r_samples(
        uid,
        user_identity="platform",
    )
    r_values = [float(value) for value in (evidence.get("r_values") or [])]
    minimum = max(
        5,
        int(os.getenv("SIMULATION_MIN_CONFIRMED_OUTCOMES", "10") or 10),
    )
    if len(r_values) < minimum:
        return {
            "ready": False,
            "completed_outcomes": len(r_values),
            "minimum_required": minimum,
            "delivered_total": int(evidence.get("delivered_total") or 0),
            "pending_delivered": int(evidence.get("pending_delivered") or 0),
            "partial_milestones": int(evidence.get("partial_milestones") or 0),
            "paper_equity": float(snapshot.equity),
            "open_paper_positions": int(snapshot.open_positions),
            "methodology": (
                "No default win rate or invented reward assumption is used. "
                "Simulation unlocks only after enough delivered signals reach terminal outcomes."
            ),
        }

    capital = float(payload.starting_capital if payload.starting_capital is not None else snapshot.equity)
    risk_pct = float(payload.risk_pct if payload.risk_pct is not None else snapshot.risk_pct)
    wins = [value for value in r_values if value > 0]
    losses = [value for value in r_values if value <= 0]
    win_rate = len(wins) / len(r_values)
    avg_win_r = sum(wins) / max(1, len(wins))
    avg_loss_r = abs(sum(losses) / max(1, len(losses))) if losses else 1.0
    first = evidence.get("first")
    last = evidence.get("last")
    days = 30.0
    try:
        if first is not None and last is not None:
            days = max(1.0, (last - first).total_seconds() / 86400.0)
    except Exception:
        days = 30.0
    trades_per_month = max(
        1,
        min(300, int(round(len(r_values) / days * 30.0))),
    )
    runs = max(
        500,
        min(10000, int(os.getenv("SIMULATION_RUNS", "2000") or 2000)),
    )
    result = monte_carlo_monthly_projection(
        starting_capital=capital,
        risk_pct_per_trade=risk_pct,
        win_rate=win_rate,
        avg_win_r=avg_win_r,
        avg_loss_r=avg_loss_r,
        trades_per_month=trades_per_month,
        runs=runs,
    )
    return {
        "ready": True,
        "evidence": {
            "completed_outcomes": len(r_values),
            "observed_win_rate": win_rate,
            "observed_avg_win_r": avg_win_r,
            "observed_avg_loss_r": avg_loss_r,
            "observed_trades_per_month": trades_per_month,
        },
        "projection": result,
        "paper_equity": float(snapshot.equity),
        "open_paper_positions": int(snapshot.open_positions),
        "disclaimer": (
            "This is a statistical scenario based only on your delivered-signal history, "
            "not a profit forecast or guarantee."
        ),
    }


@router.get("/elite-signals")
async def elite_signal_feed(
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_command(user, "elite")
    cutoff = datetime.utcnow() - timedelta(days=7)
    sql = (
        "WITH receipt_rows AS ("
        " SELECT sd.signal_id::text AS signal_id,sd.delivered_at"
        " FROM signal_deliveries sd"
        " WHERE sd.user_id=:uid AND sd.sent_ok IS TRUE"
        " AND sd.telegram_chat_id IS NOT NULL AND sd.telegram_message_id IS NOT NULL"
        " AND sd.delivery_confirmed_at IS NOT NULL"
        " AND LOWER(COALESCE(sd.delivery_state,'')) IN ('sent','delivered','confirmed','reconciled')"
        " UNION ALL"
        " SELECT ne.channel_data->>'signal_id' AS signal_id,ne.created_at AS delivered_at"
        " FROM notification_events ne"
        " WHERE ne.user_id=:uid AND ne.event_type='signal'"
        " AND ne.channel_data->>'channel'='web'"
        "), receipts AS ("
        " SELECT receipt_rows.*,"
        " ROW_NUMBER() OVER(PARTITION BY signal_id ORDER BY delivered_at DESC) AS rn"
        " FROM receipt_rows"
        ")"
        " SELECT s.signal_id,s.display_id,s.asset,s.asset_class,s.timeframe,s.direction,"
        " s.entry,s.stop_loss,s.take_profit,s.rr_estimate,s.score,s.strategy_name,"
        " s.strategy_group,s.regime,s.created_at,s.ml_probability_calibrated,"
        " r.delivered_at,o.status AS outcome_status,o.canonical_outcome,o.r_multiple,o.pnl_pct,"
        " l.state AS lifecycle_state,l.highest_tp_hit"
        " FROM receipts r JOIN signals s ON s.signal_id=r.signal_id"
        " LEFT JOIN outcomes o ON o.signal_id=s.signal_id"
        " LEFT JOIN signal_lifecycles l ON l.signal_id=s.signal_id"
        " WHERE r.rn=1 AND s.created_at>=:cutoff AND s.score>=85"
        " ORDER BY s.score DESC,r.delivered_at DESC LIMIT 5"
    )
    async with get_session(label="platform.elite_signals", timeout_seconds=8.0) as session:
        rows = (
            (
                await session.execute(
                    text(sql),
                    {"uid": int(user["id"]), "cutoff": cutoff},
                )
            )
            .mappings()
            .all()
        )
        await session.rollback()
    return {
        "signals": [_present_signal_for_tier(row, str(user.get("tier") or "vip")) for row in rows],
        "priority_delivery_active": get_entitlements(str(user.get("tier") or "free")).has("priority_delivery"),
        "window_days": 7,
    }


@router.get("/quality")
async def quality_report(
    hours: int = Query(24, ge=1, le=168),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Expose the same decision-quality view as Telegram /quality."""
    _assert_command(user, "quality")
    from services.platform.decision_quality import decision_quality_report

    async with get_session(label="platform.quality", timeout_seconds=8.0) as session:
        report = await decision_quality_report(session, hours=int(hours))
        await session.rollback()
    return report


@router.get("/shadow-report")
async def shadow_report(
    days: int = Query(7, ge=1, le=90),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Counterfactual rejected-signal evidence; never mixed with live performance."""
    _assert_command(user, "shadow_report")
    cutoff = datetime.utcnow() - timedelta(days=int(days))
    async with get_session(label="platform.shadow_report", timeout_seconds=8.0) as session:
        summary = (
            (
                await session.execute(
                    text(
                        """
                    SELECT COUNT(*) AS samples,
                           COUNT(*) FILTER (WHERE outcome_tracked_at IS NOT NULL) AS tracked,
                           COUNT(*) FILTER (
                               WHERE LOWER(COALESCE(actual_outcome,'')) IN ('tp','tp1','tp2','tp3','win','partial_win')
                           ) AS wins,
                           COUNT(*) FILTER (
                               WHERE LOWER(COALESCE(actual_outcome,'')) IN ('sl','loss','stop','stop_loss')
                           ) AS losses,
                           COALESCE(AVG(ml_probability),0) AS average_probability
                    FROM ml_rejected_signals
                    WHERE created_at >= :cutoff
                    """
                    ),
                    {"cutoff": cutoff},
                )
            )
            .mappings()
            .first()
        )
        by_reason = (
            (
                await session.execute(
                    text(
                        """
                    SELECT rejection_reason, COUNT(*) AS rows,
                           COUNT(*) FILTER (WHERE outcome_tracked_at IS NOT NULL) AS tracked
                    FROM ml_rejected_signals
                    WHERE created_at >= :cutoff
                    GROUP BY rejection_reason
                    ORDER BY COUNT(*) DESC
                    LIMIT 12
                    """
                    ),
                    {"cutoff": cutoff},
                )
            )
            .mappings()
            .all()
        )
        await session.rollback()
    result = dict(summary or {})
    tracked = int(result.get("tracked") or 0)
    wins = int(result.get("wins") or 0)
    losses = int(result.get("losses") or 0)
    resolved = wins + losses
    result["counterfactual_win_rate"] = wins / resolved if resolved else None
    result["resolved"] = resolved
    result["methodology"] = (
        "Rejected/skipped candidates are tracked in shadow only. These observations are "
        "counterfactual learning evidence and are not delivered-trade performance."
    )
    result["claim_certified"] = False
    return {"window_days": int(days), "summary": result, "by_reason": [dict(row) for row in by_reason]}


@router.get("/strategy-leaderboard")
async def strategy_leaderboard(
    days: int = Query(30, ge=1, le=365),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Mirror the existing admin-only Telegram strategy-count diagnostic."""
    decision = evaluate_command_access("admin_top_strategies", str(user.get("tier") or "free"))
    if not decision.allowed:
        raise HTTPException(status_code=403, detail=decision.reason)
    cutoff = datetime.utcnow() - timedelta(days=int(days))
    async with get_session(label="platform.strategy_leaderboard", timeout_seconds=8.0) as session:
        rows = (
            (
                await session.execute(
                    text(
                        """
                    SELECT COALESCE(strategy_name,'unknown') AS strategy_name, COUNT(*) AS signals
                    FROM signals
                    WHERE created_at >= :cutoff
                    GROUP BY COALESCE(strategy_name,'unknown')
                    ORDER BY COUNT(*) DESC
                    LIMIT 20
                    """
                    ),
                    {"cutoff": cutoff},
                )
            )
            .mappings()
            .all()
        )
        await session.rollback()
    return {"window_days": int(days), "strategies": [dict(row) for row in rows]}


@router.get("/setup-records")
async def setup_records(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """Each setup's measured record and what it allows (owner request, 8 Nov 2026).

    A setup (strategy x timeframe x direction) may signal only while the lower
    bound of its TP1 rate beats the break-even of the plan it publishes,
    ``1 / (1 + f1 x RR_TP1)``. Solving for RR gives the smallest TP1 reward/risk
    the record supports; a setup with no record supports none. Read only; the
    same 60-day snapshot the engine uses.
    """
    from core.partial_exit_accounting import planned_exit_fractions
    from services import segment_evidence

    deck = {"zone flip retest", "trendline break retest", "channel break"}
    async with get_session(label="platform.setup_records", timeout_seconds=8.0) as session:
        snapshot = await segment_evidence.load_snapshot_cached(session) or {}
        await session.rollback()
    f1 = planned_exit_fractions()[0] or 0.5
    z = segment_evidence.confidence_z()
    rows = []
    for key, row in dict(snapshot.get("segments") or {}).items():
        strategy, _, rest = str(key).partition("|")
        timeframe, _, direction = rest.partition("|")
        trades, wins = int(row.get("n") or 0), int(row.get("wins") or 0)
        lower = segment_evidence.wilson_lower_bound(wins, trades, z)
        min_rr = ((1.0 / lower) - 1.0) / f1 if lower > 0 else None
        rows.append({
            "strategy": strategy, "timeframe": timeframe, "direction": direction, "trades": trades, "wins": wins,
            "tp1_rate": (wins / trades) if trades else None, "lower_bound": lower,
            "min_tp1_rr": None if min_rr is None else round(min_rr, 2), "deck_strategy": strategy in deck,
        })
    rows.sort(key=lambda r: (not r["deck_strategy"], -r["trades"]))
    return {
        "computed_at": snapshot.get("computed_at"), "lookback_days": snapshot.get("lookback_days"),
        "current": segment_evidence.snapshot_is_current(snapshot), "tp1_close_fraction": f1,
        "setups": rows[:120],
    }


@router.get("/broker/risk-presets")
async def broker_risk_presets(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """Expose safe account-policy starting points; external rules may only tighten them."""
    _assert_feature(user, "broker_connection")
    from core.account_risk_presets import RISK_PRESETS

    def serialise(value: Any) -> Any:
        if isinstance(value, Decimal):
            return str(value)
        if isinstance(value, dict):
            return {str(k): serialise(v) for k, v in value.items()}
        return value

    return {
        "recommended": "conservative",
        "first_live_canary": "live_canary",
        "presets": {name: serialise(dict(values)) for name, values in RISK_PRESETS.items()},
        "rule": "External broker/prop-firm limits may only make these limits stricter.",
    }


@router.get("/broker/platforms")
async def broker_platforms(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _assert_feature(user, "broker_connection")
    from services.broker_connections import platform_catalog

    return {
        "platforms": platform_catalog(str(user.get("tier") or "free")),
        "trust_model": {
            "connection_does_not_enable_execution": True,
            "demo_first_recommended": True,
            "live_requires_separate_activation": True,
            "secrets_returned_to_browser": False,
        },
    }


@router.get("/broker/connections")
async def broker_connections(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _assert_feature(user, "broker_connection")
    from services.broker_connections import list_connections

    return {"connections": await list_connections(int(user["id"]))}


@router.post("/broker/exchange")
async def link_broker_exchange(
    payload: ExchangeBrokerLinkRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Connect an exchange account through the canonical encrypted account model."""
    _assert_feature(user, "broker_connection")
    if not is_encryption_available():
        raise HTTPException(status_code=503, detail="Secure broker credential storage is unavailable")
    if not payload.read or not payload.trade or payload.withdraw or payload.internal_transfer:
        raise HTTPException(
            status_code=422,
            detail="Exchange API credentials must allow read+trade and must disable withdrawal/internal-transfer permissions",
        )

    from services.broker_connections import (
        assert_connection_capacity,
        register_platform_exchange_connection,
    )

    try:
        await assert_connection_capacity(int(user["id"]), str(user.get("tier") or "free"))
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    provider = payload.provider.strip().lower()
    permissions = {
        "read": True,
        "trade": True,
        "withdraw": False,
        "internal_transfer": False,
    }
    permissions_verified = False
    verification_note = "Provider-side permission verification is required before execution can be enabled."

    if provider == "bybit":
        from services.bybit_client import (
            BybitCredentials,
            BybitError,
            BybitPermissionError,
            BybitV5Client,
        )

        try:
            verifier = BybitV5Client(BybitCredentials(payload.api_key, payload.api_secret, bool(payload.sandbox)))
            verified = await verifier.verify_trade_only_key(
                require_ip_binding=str(os.getenv("BYBIT_REQUIRE_IP_BINDING") or "1").lower()
                in {"1", "true", "yes", "on"}
            )
            permissions.update(dict(verified or {}))
            permissions_verified = True
            verification_note = "Provider-side read/trade permissions verified; execution remains separately disabled."
        except (BybitPermissionError, BybitError) as exc:
            raise HTTPException(status_code=422, detail=f"Bybit credential verification failed: {exc}") from exc
    elif provider == "binance":
        from services.binance_futures_client import BinanceUsdmClient
        from services.bybit_client import BybitCredentials, BybitError

        try:
            verifier = BinanceUsdmClient(BybitCredentials(payload.api_key, payload.api_secret, bool(payload.sandbox)))
            verified = await verifier.verify_trade_only_key(
                require_ip_binding=str(os.getenv("BINANCE_REQUIRE_IP_BINDING") or "1").lower()
                in {"1", "true", "yes", "on"}
            )
            permissions.update(dict(verified or {}))
            permissions_verified = True
            verification_note = "Binance futures trade permission verified (no withdrawals or transfers); execution remains separately disabled."
        except BybitError as exc:
            raise HTTPException(status_code=422, detail=f"Binance credential verification failed: {exc}") from exc

    credential_payload = {
        "provider": provider,
        "api_key": payload.api_key,
        "api_secret": payload.api_secret,
        "passphrase": payload.passphrase,
        "sandbox": bool(payload.sandbox),
        "permissions": permissions,
        "account_label": payload.account_label,
    }
    try:
        connection = await register_platform_exchange_connection(
            int(user["id"]),
            provider=provider,
            api_key=payload.api_key,
            payload=credential_payload,
            permissions_verified=permissions_verified,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return {
        "connection": connection,
        "permissions_verified": permissions_verified,
        "execution_enabled": False,
        "verification_note": verification_note,
        "message": (
            "Account connected securely. Trading is not enabled by connecting credentials; "
            "configure account risk policy, verify the broker, and explicitly enable execution."
        ),
    }


@router.get("/broker/metatrader/servers")
async def search_broker_metatrader_servers(
    platform: str = Query(default="mt5", pattern=r"^(mt4|mt5)$"),
    q: str = Query(min_length=2, max_length=128),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Search MetaApi's known-server registry before credentials are submitted."""
    _assert_feature(user, "broker_connection")
    if not str(os.getenv("META_API_TOKEN") or os.getenv("METAAPI_TOKEN") or "").strip():
        raise HTTPException(status_code=503, detail="MetaTrader connection service is not configured")
    from services.mt5_client import search_known_metatrader_servers

    result = await search_known_metatrader_servers(platform, q)
    if not result.get("success"):
        code = str(result.get("code") or "server_search_failed")
        raise HTTPException(
            status_code=503
            if code
            in {
                "provider_unavailable",
                "provider_not_configured",
                "provider_authorization_failed",
                "provider_permissions_missing",
            }
            else 502,
            detail={
                "code": code,
                "message": str(result.get("error") or "MetaTrader server search failed"),
            },
        )
    return result


@router.post("/broker/metatrader")
async def link_broker_metatrader(
    payload: MetaTraderBrokerLinkRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_feature(user, "broker_connection")
    if not is_encryption_available():
        raise HTTPException(
            status_code=503,
            detail="Secure broker credential storage is unavailable",
        )
    if not str(os.getenv("META_API_TOKEN") or os.getenv("METAAPI_TOKEN") or "").strip():
        raise HTTPException(
            status_code=503,
            detail="MetaTrader connection service is not configured",
        )
    from services.broker_connections import assert_connection_capacity
    from services.mt5_client import link_platform_metatrader_account

    try:
        await assert_connection_capacity(
            int(user["id"]),
            str(user.get("tier") or "free"),
            platform=payload.platform,
            account_ref=payload.login,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    result = await link_platform_metatrader_account(
        int(user["id"]),
        platform=payload.platform,
        login=payload.login,
        password=payload.password,
        server=payload.server,
        broker_name=payload.broker_name,
        account_label=payload.account_label,
        environment=payload.environment,
        provisioning_transaction_id=payload.provisioning_transaction_id,
    )
    if not result.get("success"):
        detail = {
            "code": str(result.get("code") or "metatrader_provisioning_failed"),
            "message": str(result.get("error") or "MetaTrader account linking failed"),
            "provider_code": result.get("provider_code"),
            "provider_status": result.get("provider_status"),
            "suggested_servers": list(result.get("suggested_servers") or []),
            "recommended_resource_slots": result.get("recommended_resource_slots"),
            "retry_after": result.get("retry_after"),
            "can_use_secure_link": bool(result.get("can_use_secure_link")),
            "transaction_id": result.get("transaction_id"),
        }
        status_code = (
            503
            if detail["code"]
            in {"provider_unavailable", "provider_authorization_failed", "provider_permissions_missing"}
            else 429
            if detail["code"] == "provider_rate_limited"
            else 422
            if detail["code"]
            in {
                "server_not_found",
                "authentication_failed",
                "account_disabled",
                "no_symbols",
                "password_change_required",
                "broker_settings_detection_failed",
            }
            else 502
        )
        raise HTTPException(status_code=status_code, detail=detail)
    return result


@router.post("/broker/metatrader/secure-link")
async def create_broker_metatrader_secure_link(
    payload: MetaTraderSecureLinkRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_feature(user, "broker_connection")
    if not str(os.getenv("META_API_TOKEN") or os.getenv("METAAPI_TOKEN") or "").strip():
        raise HTTPException(
            status_code=503,
            detail="MetaTrader connection service is not configured",
        )
    from services.broker_connections import assert_connection_capacity
    from services.mt5_client import create_platform_metatrader_secure_link

    try:
        await assert_connection_capacity(
            int(user["id"]),
            str(user.get("tier") or "free"),
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc

    result = await create_platform_metatrader_secure_link(
        int(user["id"]),
        platform=payload.platform,
        server=payload.server,
        broker_name=payload.broker_name,
        account_label=payload.account_label,
        environment=payload.environment,
        ttl_days=payload.ttl_days,
    )
    if not result.get("success"):
        detail = {
            "code": str(result.get("code") or "metatrader_secure_link_failed"),
            "message": str(result.get("error") or "Secure MetaTrader linking failed"),
            "provider_code": result.get("provider_code"),
            "provider_status": result.get("provider_status"),
            "suggested_servers": list(result.get("suggested_servers") or []),
            "recommended_resource_slots": result.get("recommended_resource_slots"),
            "retry_after": result.get("retry_after"),
            "can_use_secure_link": bool(result.get("can_use_secure_link")),
            "transaction_id": result.get("transaction_id"),
        }
        status_code = (
            503
            if detail["code"]
            in {"provider_unavailable", "provider_authorization_failed", "provider_permissions_missing"}
            else 429
            if detail["code"] == "provider_rate_limited"
            else 422
            if detail["code"]
            in {
                "server_not_found",
                "authentication_failed",
                "account_disabled",
                "no_symbols",
                "password_change_required",
                "broker_settings_detection_failed",
            }
            else 502
        )
        raise HTTPException(status_code=status_code, detail=detail)
    return result


@router.post("/broker/connections/{connection_id}/demo-certification/prepare")
async def prepare_broker_demo_certification(
    connection_id: str,
    payload: DemoCertificationPrepareRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Prepare one provider-proven DEMO account without enabling execution."""
    _assert_feature(user, "broker_connection")
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Explicit confirmation is required")

    from services.demo_certification import prepare_demo_certification

    try:
        result = await prepare_demo_certification(
            int(user["id"]),
            connection_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return {
        **result,
        "explicit_enable_still_required": True,
        "live_activation_changed": False,
    }


@router.get("/broker/connections/{connection_id}/policy")
async def broker_account_policy(
    connection_id: str,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_feature(user, "broker_connection")
    from services.account_policies import get_account_policy, reconciliation_snapshot

    try:
        policy = await get_account_policy(int(user["id"]), connection_id)
        reconciliation = await reconciliation_snapshot(int(user["id"]), connection_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"policy": policy, "reconciliation": reconciliation}


@router.get("/broker/prop-presets")
async def broker_prop_presets(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """Published prop-firm rule presets (core/prop_rules.py) with their source and check date."""
    _assert_feature(user, "broker_connection")
    from core.prop_rules import list_presets

    return {"presets": list_presets(), "verify_against_firm_dashboard": True}


class PropPresetRequest(BaseModel):
    preset: str = Field(min_length=3, max_length=64)
    initial_balance: Decimal = Field(gt=0)
    phase: str | None = Field(default=None, max_length=32)
    funded: bool = False
    safety_buffer_pct: Decimal = Field(default=Decimal("0.005"), ge=0, le=Decimal("0.05"))
    max_risk_per_trade_pct: Decimal = Field(default=Decimal("0.005"), gt=0, le=Decimal("0.02"))
    max_open_positions: int = Field(default=3, ge=1, le=20)
    reset_timezone: str = "UTC"
    confirm: bool = False


@router.put("/broker/connections/{connection_id}/prop-preset")
async def apply_broker_prop_preset(
    connection_id: str,
    payload: PropPresetRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Configure a PROP account from a firm preset. Execution stays disabled until certification."""
    _assert_feature(user, "broker_connection")
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Explicit confirmation is required")
    from core.prop_rules import policy_fields_from_preset
    from services.account_policies import configure_account_policy

    try:
        fields = policy_fields_from_preset(
            payload.preset,
            initial_balance=payload.initial_balance,
            phase=payload.phase,
            funded=payload.funded,
            safety_buffer_pct=payload.safety_buffer_pct,
        )
        policy = await configure_account_policy(
            int(user["id"]),
            connection_id,
            execution_permission="SIGNALS_ONLY",
            reset_timezone=payload.reset_timezone,
            max_risk_per_trade_pct=payload.max_risk_per_trade_pct,
            max_open_positions=payload.max_open_positions,
            **fields,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, PermissionError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"policy": policy, "execution_remains_disabled": True, "prop_certification_required": True}


class PropObjectivesRequest(BaseModel):
    starting_balance: Decimal | None = Field(default=None, gt=0)
    profit_target_pct: Decimal | None = Field(default=None, gt=0, le=1)
    min_trading_days: int | None = Field(default=None, ge=0, le=365)


@router.get("/broker/connections/{connection_id}/prop-dashboard")
async def broker_prop_dashboard(
    connection_id: str,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Limit usage, trading days and target progress from the account's own policy and ledger."""
    _assert_feature(user, "broker_connection")
    from services.prop_dashboard import prop_dashboard

    try:
        return await prop_dashboard(int(user["id"]), connection_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.put("/broker/connections/{connection_id}/prop-objectives")
async def update_broker_prop_objectives(
    connection_id: str,
    payload: PropObjectivesRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Display-only objectives from the firm's rules; the risk policy and certification are untouched."""
    _assert_feature(user, "broker_connection")
    from services.prop_dashboard import set_prop_objectives

    try:
        objectives = await set_prop_objectives(int(user["id"]), connection_id, payload.model_dump(exclude_none=True))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"objectives": objectives, "policy_changed": False}


@router.get("/broker/connections/{connection_id}/ledger")
async def broker_account_ledger(
    connection_id: str,
    limit: int = Query(default=100, ge=1, le=500),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_feature(user, "broker_connection")
    from services.trading_account_ledger import list_account_ledger

    try:
        entries = await list_account_ledger(
            int(user["id"]),
            connection_id,
            limit=limit,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {
        "connection_id": str(connection_id),
        "entries": entries,
        "count": len(entries),
        "broker_values_authoritative": True,
        "note": (
            "Only values proven by the broker/provider are recorded. Missing "
            "deposit, withdrawal, fee, funding or swap data is never inferred."
        ),
    }


@router.put("/broker/connections/{connection_id}/policy")
async def update_broker_account_policy(
    connection_id: str,
    payload: TradingAccountPolicyUpdateRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_feature(user, "broker_connection")
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Explicit confirmation is required")

    if payload.account_mode == "PROP":
        if not payload.prop_firm or not payload.prop_rules_version:
            raise HTTPException(
                status_code=422,
                detail="PROP accounts require prop_firm and prop_rules_version",
            )
        if payload.external_max_daily_loss_pct is None or payload.external_max_total_drawdown_pct is None:
            raise HTTPException(
                status_code=422,
                detail="PROP accounts require the firm's daily-loss and drawdown limits",
            )

    from services.account_policies import configure_account_policy

    try:
        policy = await configure_account_policy(
            int(user["id"]),
            connection_id,
            account_mode=payload.account_mode,
            execution_permission=payload.execution_permission,
            reset_timezone=payload.reset_timezone,
            currency=payload.currency,
            max_risk_per_trade_pct=payload.max_risk_per_trade_pct,
            max_daily_loss_pct=payload.max_daily_loss_pct,
            max_weekly_loss_pct=payload.max_weekly_loss_pct,
            max_total_drawdown_pct=payload.max_total_drawdown_pct,
            max_open_positions=payload.max_open_positions,
            max_leverage=payload.max_leverage,
            max_spread_bps=payload.max_spread_bps,
            max_slippage_bps=payload.max_slippage_bps,
            min_confidence=payload.min_confidence,
            min_expected_rr=payload.min_expected_rr,
            safety_buffer_pct=payload.safety_buffer_pct,
            external_max_daily_loss_pct=payload.external_max_daily_loss_pct,
            external_max_weekly_loss_pct=payload.external_max_weekly_loss_pct,
            external_max_total_drawdown_pct=payload.external_max_total_drawdown_pct,
            allowed_instruments=payload.allowed_instruments,
            allowed_asset_classes=payload.allowed_asset_classes,
            allowed_strategies=payload.allowed_strategies,
            trading_windows=payload.trading_windows,
            news_trading_allowed=payload.news_trading_allowed,
            weekend_holding_allowed=payload.weekend_holding_allowed,
            prop_firm=payload.prop_firm,
            prop_phase=payload.prop_phase,
            prop_rules_version=payload.prop_rules_version,
            external_rules=payload.external_rules,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except (ValueError, PermissionError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return {
        "policy": policy,
        "execution_remains_disabled": True,
        "prop_certification_required": payload.account_mode == "PROP",
    }


@router.post("/admin/broker/connections/{connection_id}/prop-certification")
async def certify_broker_prop_policy(
    connection_id: str,
    payload: PropPolicyCertificationRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    authority = _platform_operator_authority(user)
    if authority not in {"OWNER", "ADMIN"}:
        raise HTTPException(status_code=403, detail="Owner/admin certification required")
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Explicit confirmation is required")

    async with get_session(
        label="platform.prop_policy_certification_target",
        timeout_seconds=6.0,
    ) as session:
        target_user_id = (
            await session.execute(
                text("SELECT user_id FROM broker_connections WHERE connection_id=:connection_id LIMIT 1"),
                {"connection_id": str(connection_id)},
            )
        ).scalar_one_or_none()
        await session.rollback()
    if target_user_id is None:
        raise HTTPException(status_code=404, detail="Broker connection not found")

    from services.account_policies import certify_prop_policy

    try:
        policy = await certify_prop_policy(
            int(target_user_id),
            connection_id,
            certification_ref=payload.certification_ref,
            expected_policy_version=payload.expected_policy_version,
            certified_by_user_id=int(user["id"]),
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    return {
        "policy": policy,
        "certified": True,
        "certified_by_authority": authority,
        "execution_enabled": False,
        "message": (
            "PROP policy version certified. Broker execution still requires "
            "separate account enablement and every runtime safety gate."
        ),
    }


@router.post("/broker/connections/{connection_id}/credentials/rotate")
async def rotate_broker_connection_credential_envelope(
    connection_id: str,
    payload: BrokerCredentialRotationRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_feature(user, "broker_connection")
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Explicit confirmation is required")

    from services.broker_credentials import (
        BrokerCredentialError,
        rotate_connection_credentials,
    )

    try:
        result = await rotate_connection_credentials(
            user_id=int(user["id"]),
            connection_id=connection_id,
            actor_user_id=int(user["id"]),
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except BrokerCredentialError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return {
        **result,
        "credentials_rotated": True,
        "execution_enabled": False,
        "message": (
            "Broker credentials were re-encrypted with the active key. "
            "Execution remains disabled until explicitly re-enabled."
        ),
    }


@router.post("/broker/connections/{connection_id}/safety-freeze")
async def broker_account_safety_freeze(
    connection_id: str,
    payload: AccountFreezeRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_feature(user, "broker_connection")
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Explicit confirmation is required")
    if payload.frozen and not str(payload.reason or "").strip():
        raise HTTPException(status_code=422, detail="A freeze reason is required")
    from services.account_policies import set_account_frozen

    try:
        policy = await set_account_frozen(
            int(user["id"]),
            connection_id,
            frozen=payload.frozen,
            reason=str(payload.reason or "user_unfreeze"),
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {
        "policy": policy,
        "execution_enabled": False,
        "message": (
            "Account frozen; new broker execution is disabled."
            if payload.frozen
            else "Safety freeze cleared. Execution remains disabled until explicitly re-enabled."
        ),
    }


@router.post("/broker/connections/{connection_id}/verify")
async def verify_broker_connection(
    connection_id: str,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Read-only verification for one connection owned by the current user."""
    _assert_feature(user, "broker_connection")
    from services.broker_verification import verify_broker_connection_read_only

    try:
        result = await verify_broker_connection_read_only(
            int(user["id"]),
            connection_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    if not result.get("success"):
        raise HTTPException(
            status_code=409,
            detail=str(result.get("error") or "Broker verification failed"),
        )
    return {
        **result,
        "read_only_verification": True,
        "execution_permission_changed": False,
        "order_placed": False,
    }


@router.post("/broker/connections/{connection_id}/execution")
async def toggle_broker_connection_execution(
    connection_id: str,
    payload: BrokerExecutionToggleRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_feature(user, "broker_connection")
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Explicit confirmation is required")
    if payload.enabled:
        # Connection-level permission is necessary but not sufficient. Auto/copy
        # still requires the VIP execution_preflight entitlement and all runtime
        # ExecutionGate checks.
        async with get_session(label="platform.broker.execution_terms", timeout_seconds=6.0) as session:
            accepted_terms = bool(
                (
                    await session.execute(
                        text("SELECT accepted_terms FROM users WHERE id=:uid"),
                        {"uid": int(user["id"])},
                    )
                ).scalar_one_or_none()
            )
            await session.rollback()
    else:
        accepted_terms = True

    from services.broker_connections import set_execution_enabled

    try:
        connection = await set_execution_enabled(
            int(user["id"]),
            connection_id,
            enabled=payload.enabled,
            accepted_terms=accepted_terms,
        )
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"connection": connection}


@router.post("/broker/connections/{connection_id}/default")
async def set_broker_default(
    connection_id: str,
    payload: BrokerDefaultRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_feature(user, "broker_connection")
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Explicit confirmation is required")
    from services.broker_connections import set_default_connection

    try:
        connection = await set_default_connection(int(user["id"]), connection_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"connection": connection}


@router.delete("/broker/connections/{connection_id}")
async def remove_broker_connection(
    connection_id: str,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_feature(user, "broker_connection")
    from services.broker_connections import delete_connection

    try:
        await delete_connection(int(user["id"]), connection_id)
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"removed": True}


@router.get("/broker")
async def broker_status(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _assert_feature(user, "broker_connection")
    uid = int(user["id"])
    from services.broker_connections import list_connections, platform_catalog
    from services.mt5_client import get_platform_mt5_link_status, probe_metaapi_authorization

    metaapi_health = await probe_metaapi_authorization()
    mt5 = await get_platform_mt5_link_status(uid)
    connections = await list_connections(uid)
    platforms = platform_catalog(str(user.get("tier") or "free"))
    async with get_session(label="platform.broker.status", timeout_seconds=8.0) as session:
        account = (
            (
                await session.execute(
                    text(
                        """
                    SELECT telegram_user_id,execution_mode,auto_signals_daily_limit,
                           fixed_lot_size,accepted_terms
                    FROM users WHERE id=:uid
                    """
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .first()
        )
        prefs = await get_platform_user_trading_preferences(session, uid)
        mt5_stats = (
            (
                await session.execute(
                    text(
                        """
                    SELECT COUNT(*) AS executions,
                           COUNT(*) FILTER (WHERE LOWER(status) IN ('tp','tp1','tp2','tp3')) AS wins,
                           COUNT(*) FILTER (WHERE LOWER(status)='sl') AS losses,
                           COALESCE(SUM(realized_pnl) FILTER (WHERE realized_pnl IS NOT NULL),0) AS realized_pnl
                    FROM mt5_executions WHERE user_id=:uid
                    """
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .first()
        )
        readiness_rows = (
            (
                await session.execute(
                    text(
                        """
                    SELECT c.connection_id,
                           p.policy_id,
                           p.policy_version,
                           p.account_mode,
                           p.execution_permission,
                           p.status AS policy_status,
                           p.certified_at,
                           p.prop_rules_version,
                           p.frozen_at AS policy_frozen_at,
                           r.status AS reconciliation_status,
                           r.discrepancy_code,
                           r.frozen_at AS reconciliation_frozen_at
                    FROM broker_connections c
                    LEFT JOIN trading_account_policies p
                      ON p.connection_id=c.connection_id AND p.user_id=c.user_id
                    LEFT JOIN broker_reconciliation_state r
                      ON r.connection_id=c.connection_id AND r.user_id=c.user_id
                    WHERE c.user_id=:uid
                    """
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .all()
        )
        provider_stats = (
            (
                await session.execute(
                    text(
                        """
                    SELECT provider,COUNT(*) AS executions,
                           COUNT(*) FILTER (WHERE LOWER(status) IN ('confirmed','open','closed','filled')) AS confirmed
                    FROM broker_executions
                    WHERE user_id=:uid
                    GROUP BY provider
                    ORDER BY COUNT(*) DESC
                    """
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .all()
        )
        mt5_account_stats = (
            (
                await session.execute(
                    text(
                        """
                    SELECT connection_id,
                           COUNT(*) AS executions,
                           COUNT(*) FILTER (WHERE realized_pnl > 0) AS wins,
                           COUNT(*) FILTER (WHERE realized_pnl < 0) AS losses,
                           COUNT(*) FILTER (WHERE realized_pnl = 0) AS breakeven,
                           COALESCE(SUM(realized_pnl) FILTER (WHERE realized_pnl IS NOT NULL),0) AS realized_pnl
                    FROM mt5_executions
                    WHERE user_id=:uid AND connection_id IS NOT NULL
                    GROUP BY connection_id
                    """
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .all()
        )
        provider_account_stats = (
            (
                await session.execute(
                    text(
                        """
                    SELECT connection_id,provider,
                           COUNT(*) AS executions,
                           COUNT(*) FILTER (WHERE LOWER(status)='closed') AS closed,
                           COUNT(*) FILTER (WHERE realized_pnl_pct > 0) AS wins,
                           COUNT(*) FILTER (WHERE realized_pnl_pct < 0) AS losses,
                           COUNT(*) FILTER (WHERE realized_pnl_pct = 0) AS breakeven
                    FROM broker_executions
                    WHERE user_id=:uid AND connection_id IS NOT NULL
                    GROUP BY connection_id,provider
                    """
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .all()
        )
        await session.rollback()
    account_payload = dict(account or {})
    connection_by_id = {str(item.get("connection_id")): item for item in connections if item.get("connection_id")}
    account_stats: list[dict[str, Any]] = []
    for row in mt5_account_stats:
        item = dict(row)
        connection = connection_by_id.get(str(item.get("connection_id"))) or {}
        account_stats.append(
            {
                **item,
                "provider": str(connection.get("platform") or "mt5"),
                "account_mode": str(connection.get("account_classification") or "UNKNOWN"),
                "environment": str(connection.get("environment") or "unknown"),
                "metric_scope": "single_account",
                "realized_pnl_pct": None,
            }
        )
    for row in provider_account_stats:
        item = dict(row)
        connection = connection_by_id.get(str(item.get("connection_id"))) or {}
        account_stats.append(
            {
                **item,
                "account_mode": str(connection.get("account_classification") or "UNKNOWN"),
                "environment": str(connection.get("environment") or "unknown"),
                "metric_scope": "single_account",
                "realized_pnl": None,
            }
        )

    readiness_by_id = {str(row.get("connection_id")): dict(row) for row in readiness_rows if row.get("connection_id")}
    platform_by_name = {str(row.get("platform") or "").strip().lower(): row for row in platforms}
    accepted_terms = bool(account_payload.get("accepted_terms"))
    preflight_entitled = evaluate_feature_access(
        str(user.get("tier") or "free"),
        "execution_preflight",
    ).allowed
    enriched_connections: list[dict[str, Any]] = []
    for raw_connection in connections:
        connection = dict(raw_connection)
        snapshot = readiness_by_id.get(str(connection.get("connection_id") or "")) or {}
        blockers: list[dict[str, str]] = []

        def block(code: str, message: str) -> None:
            blockers.append({"code": code, "message": message})

        platform_name = str(connection.get("platform") or "").strip().lower()
        adapter = str((platform_by_name.get(platform_name) or {}).get("execution_adapter") or "custom")
        if adapter != "ready":
            block(
                "provider_execution_adapter_not_certified",
                "This provider can be connected, but its order-placement adapter is not certified yet.",
            )
        if str(connection.get("status") or "").strip().lower() not in {"linked", "ready", "verified"}:
            block("broker_verification_required", "Verify the broker connection before execution.")
        permissions = dict(connection.get("permissions") or {})
        if permissions.get("trade") is not True:
            block("trade_permission_required", "The broker key/account must allow trading.")
        if permissions.get("withdraw", False) is not False or permissions.get("internal_transfer", False) is not False:
            block(
                "unsafe_broker_permissions",
                "Withdrawal and internal-transfer permissions must be disabled.",
            )
        if not snapshot.get("policy_id"):
            block("account_policy_required", "Configure this account's risk/execution policy.")
        else:
            if snapshot.get("policy_frozen_at") is not None:
                block("account_policy_frozen", "The account has an active safety freeze.")
            permission = str(snapshot.get("execution_permission") or "").strip().upper()
            if permission not in {"MANUAL", "ASSISTED_EXECUTION", "AUTO_EXECUTION"}:
                block(
                    "execution_permission_blocked",
                    "Choose a broker execution permission in the account policy.",
                )
            account_mode = str(snapshot.get("account_mode") or "").strip().upper()
            if account_mode == "PROP" and (
                snapshot.get("certified_at") is None or not str(snapshot.get("prop_rules_version") or "").strip()
            ):
                block(
                    "prop_policy_certification_required",
                    "This exact prop-firm ruleset must be owner/admin certified before execution.",
                )
        reconciliation_status = str(snapshot.get("reconciliation_status") or "UNKNOWN").strip().upper()
        if reconciliation_status != "HEALTHY" or snapshot.get("reconciliation_frozen_at") is not None:
            block(
                "reconciliation_required",
                "Broker reconciliation must be healthy before a trade can execute.",
            )
        if not accepted_terms:
            block("execution_terms_required", "Accept the broker execution-risk terms.")
        if not bool(connection.get("execution_enabled")):
            block(
                "explicit_execution_enable_required",
                "Execution is still disabled for this account; enable it explicitly after verification.",
            )

        connection["readiness"] = {
            "execution_ready": len(blockers) == 0,
            "auto_execution_tier_entitled": bool(preflight_entitled),
            "provider_execution_adapter": adapter,
            "policy_version": snapshot.get("policy_version"),
            "reconciliation_status": reconciliation_status,
            "blockers": blockers,
            "per_trade_gates": [
                "delivered_signal_evidence",
                "fresh_broker_quote",
                "market_open",
                "signal_and_account_risk",
                "position_and_daily_limits",
                "kill_switch",
                "idempotency_and_reconciliation",
            ],
        }
        enriched_connections.append(connection)

    demo_accounts: list[dict[str, Any]] = []
    for connection in enriched_connections:
        connection_id = str(connection.get("connection_id") or "")
        snapshot = readiness_by_id.get(connection_id) or {}
        account_mode = (
            str(snapshot.get("account_mode") or connection.get("account_classification") or "").strip().upper()
        )
        if account_mode != "DEMO":
            continue

        status = str(connection.get("status") or "").strip().lower()
        permission = str(snapshot.get("execution_permission") or "").strip().upper()
        reconciliation_status = str(snapshot.get("reconciliation_status") or "UNKNOWN").strip().upper()
        credential_format = str(connection.get("credential_format") or "").strip().lower()
        provider_adapter = (
            str((connection.get("readiness") or {}).get("provider_execution_adapter") or "custom").strip().lower()
        )

        checklist = {
            "connected_as_demo": True,
            "read_only_verified": (
                status in {"verified", "ready", "linked"} and connection.get("verified_at") is not None
            ),
            "canonical_credentials_ready": credential_format
            in {
                "envelope_v1",
                "provider_managed",
            },
            "demo_policy_configured": bool(snapshot.get("policy_id")),
            "explicit_execution_permission": permission
            in {
                "MANUAL",
                "ASSISTED_EXECUTION",
                "AUTO_EXECUTION",
            },
            "reconciliation_healthy": (
                reconciliation_status == "HEALTHY" and snapshot.get("reconciliation_frozen_at") is None
            ),
            "policy_unfrozen": snapshot.get("policy_frozen_at") is None,
            "execution_disabled_for_preflight": not bool(connection.get("execution_enabled")),
            "execution_terms_accepted": accepted_terms,
            "provider_execution_adapter_ready": provider_adapter == "ready",
        }

        preflight_blockers: list[dict[str, str]] = []

        def demo_block(code: str, message: str) -> None:
            preflight_blockers.append({"code": code, "message": message})

        if not checklist["read_only_verified"]:
            demo_block(
                "demo_account_not_read_only_verified",
                "Verify this demo account with the broker before certification.",
            )
        if not checklist["canonical_credentials_ready"]:
            demo_block(
                "demo_account_credentials_not_ready",
                "Store broker credentials through the canonical secure connection flow.",
            )
        if not checklist["demo_policy_configured"]:
            demo_block(
                "demo_policy_not_configured",
                "Configure this account's policy and keep account mode set to DEMO.",
            )
        if not checklist["explicit_execution_permission"]:
            demo_block(
                "demo_execution_permission_not_configured",
                "Choose MANUAL, ASSISTED_EXECUTION or AUTO_EXECUTION in the account policy.",
            )
        if not checklist["reconciliation_healthy"]:
            demo_block(
                "demo_reconciliation_not_healthy",
                "Broker reconciliation must be HEALTHY before the bounded demo test.",
            )
        if not checklist["policy_unfrozen"]:
            demo_block(
                "demo_policy_frozen",
                "Clear the account safety freeze before certification.",
            )
        if not checklist["execution_disabled_for_preflight"]:
            demo_block(
                "demo_execution_already_enabled_review_required",
                "Disable execution until the bounded demo-certification window is opened.",
            )

        lifecycle_blockers = list(preflight_blockers)
        if not checklist["execution_terms_accepted"]:
            lifecycle_blockers.append(
                {
                    "code": "execution_terms_required",
                    "message": "Accept the broker execution-risk terms before the bounded demo lifecycle.",
                }
            )
        if not checklist["provider_execution_adapter_ready"]:
            lifecycle_blockers.append(
                {
                    "code": "provider_execution_adapter_not_certified",
                    "message": "This provider's order adapter must be certified before the bounded demo lifecycle.",
                }
            )

        preflight_ready = not preflight_blockers
        lifecycle_ready = not lifecycle_blockers
        demo_accounts.append(
            {
                "connection_id": connection_id,
                "account_label": connection.get("account_label"),
                "provider": str(connection.get("platform") or connection.get("connector") or "broker"),
                "status": str(connection.get("status") or "unknown"),
                "policy_version": snapshot.get("policy_version"),
                "reconciliation_status": reconciliation_status,
                "checklist": checklist,
                "preflight_ready": preflight_ready,
                "bounded_lifecycle_ready": lifecycle_ready,
                "blockers": lifecycle_blockers,
                "next_action": (
                    "Ready for operator-controlled bounded demo certification. Keep execution disabled until the certification window starts."
                    if preflight_ready
                    else str(preflight_blockers[0]["message"])
                ),
            }
        )

    demo_summary_blockers = (
        []
        if demo_accounts
        else [
            {
                "code": "demo_account_not_connected",
                "message": "Connect an explicitly owned broker demo account to begin certification.",
            }
        ]
    )
    if demo_accounts and not any(row["preflight_ready"] for row in demo_accounts):
        demo_summary_blockers = [
            {
                "code": str(row["blockers"][0]["code"]),
                "message": str(row["blockers"][0]["message"]),
            }
            for row in demo_accounts
            if row["blockers"]
        ][:1]

    return {
        "mt5": mt5,
        "connections": enriched_connections,
        "platforms": platforms,
        "provider_health": {
            "metaapi": metaapi_health,
        },
        "demo_certification": {
            "status": (
                "PREFLIGHT_READY" if any(row["preflight_ready"] for row in demo_accounts) else "ACTION_REQUIRED"
            ),
            "connected_demo_accounts": len(demo_accounts),
            "preflight_ready_accounts": sum(1 for row in demo_accounts if row["preflight_ready"]),
            "bounded_lifecycle_ready_accounts": sum(1 for row in demo_accounts if row["bounded_lifecycle_ready"]),
            "accounts": demo_accounts,
            "blockers": demo_summary_blockers,
            "activation_performed": False,
            "orders_placed_by_readiness_check": 0,
            "bounded_demo_lifecycle_required": True,
            "certification_report_required_for_live_activation": True,
            "note": ("This readiness summary is read-only. It never enables execution or places an order."),
        },
        "execution": {
            "execution_mode": str(account_payload.get("execution_mode") or prefs.execution_mode or "manual"),
            "trading_mode": str(prefs.trading_mode or "paper"),
            "execution_provider": str(prefs.execution_provider or "auto"),
            "auto_signals_daily_limit": int(account_payload.get("auto_signals_daily_limit") or 0),
            "fixed_lot_size": float(account_payload.get("fixed_lot_size") or 0.01),
            "accepted_terms": bool(account_payload.get("accepted_terms")),
            "telegram_linked": user.get("telegram_link_status") == "linked" or account_payload.get("telegram_user_id") is not None,
        },
        "stats": {
            "accounts": account_stats,
            "composition_required": True,
            "aggregate_disclaimer": (
                "Provider/user aggregates can combine DEMO, LIVE_PERSONAL and PROP "
                "accounts. User-facing performance must use the single-account "
                "composition rows instead."
            ),
            "mixed_account_diagnostics": {
                "mt5": dict(mt5_stats or {}),
                "providers": [dict(row) for row in provider_stats],
            },
        },
        "safety": {
            "live_execution_requested": bool(str(prefs.trading_mode or "paper").lower() in {"live", "both"}),
            "execution_preflight_entitled": bool(preflight_entitled),
            "global_activation_still_required": True,
        },
    }


@router.post("/broker/mt5")
async def link_broker_mt5(
    payload: BrokerLinkRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Backward-compatible MT5 endpoint routed through the generic registry."""
    _assert_feature(user, "broker_connection")
    if not is_encryption_available():
        raise HTTPException(
            status_code=503,
            detail="Secure broker credential storage is unavailable",
        )
    if not str(os.getenv("META_API_TOKEN") or os.getenv("METAAPI_TOKEN") or "").strip():
        raise HTTPException(
            status_code=503,
            detail="MT5/MetaApi connection is not configured",
        )
    from services.broker_connections import assert_connection_capacity
    from services.mt5_client import link_platform_metatrader_account

    try:
        await assert_connection_capacity(
            int(user["id"]),
            str(user.get("tier") or "free"),
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    result = await link_platform_metatrader_account(
        int(user["id"]),
        platform="mt5",
        login=payload.mt5_login,
        password=payload.mt5_password,
        server=payload.mt5_server,
        account_label="MetaTrader 5",
    )
    if not result.get("success"):
        raise HTTPException(
            status_code=502,
            detail=str(result.get("error") or "MT5 account linking failed"),
        )
    return result


@router.post("/execution-terms/accept")
async def accept_execution_terms(
    payload: ExecutionTermsAcceptRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Record explicit execution-risk consent for the canonical account."""
    _assert_feature(user, "broker_connection")
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Explicit confirmation is required")
    version = str(os.getenv("EXECUTION_TERMS_VERSION") or "2026-09").strip()[:32]
    async with get_session(label="platform.execution_terms", timeout_seconds=8.0) as session:
        await session.execute(
            text(
                """
                UPDATE users
                SET accepted_terms=TRUE,
                    terms_version=:version,
                    terms_accepted_at=NOW(),
                    updated_at=NOW()
                WHERE id=:uid
                """
            ),
            {"uid": int(user["id"]), "version": version},
        )
        await session.commit()
    return {"accepted": True, "terms_version": version}


@router.put("/execution-settings")
async def update_execution_settings(
    payload: ExecutionSettingsUpdateRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_command(user, "execution")
    uid = int(user["id"])
    values = payload.model_dump(exclude_unset=True)
    mode = values.get("execution_mode")
    if mode is not None:
        mode = {"none": "signals_only", "copy": "copy_trade"}.get(str(mode), str(mode))
        values["execution_mode"] = mode
        if mode in {"auto", "copy_trade"}:
            _assert_feature(user, "execution_preflight")
    trading_mode = values.get("trading_mode")

    async with get_session(label="platform.execution_settings", timeout_seconds=10.0) as session:
        current = await get_platform_user_trading_preferences(session, uid)
        effective_provider = (
            str(values.get("execution_provider") or current.execution_provider or "auto").strip().lower()
        )
        effective_trading_mode = str(trading_mode or current.trading_mode or "paper").strip().lower()
        if effective_trading_mode in {"live", "both"} and effective_provider not in {"bybit", "binance"}:
            from services.mt5_client import get_platform_metatrader_connection

            platform_filter = effective_provider if effective_provider in {"mt4", "mt5"} else None
            broker = await get_platform_metatrader_connection(
                uid,
                platform=platform_filter,
            )
            if not broker or not broker.get("external_account_id"):
                raise HTTPException(
                    status_code=409,
                    detail="Link a MetaTrader account before enabling broker mode",
                )
            if str(broker.get("status") or "").lower() not in {"linked", "ready", "verified"}:
                raise HTTPException(
                    status_code=409,
                    detail="Verify the MetaTrader connection before enabling broker mode",
                )
        merged = preferences_to_payload(current)
        for key in ("execution_mode", "trading_mode", "execution_provider"):
            if key in values and values[key] is not None:
                merged[key] = values[key]
        updated = preferences_from_payload(merged)
        await set_platform_user_trading_preferences(session, uid, updated)

        assignments = ["execution_mode=:execution_mode"]
        params: dict[str, Any] = {"uid": uid, "execution_mode": updated.execution_mode}
        if values.get("auto_signals_daily_limit") is not None:
            assignments.append("auto_signals_daily_limit=:auto_signals_daily_limit")
            params["auto_signals_daily_limit"] = int(values["auto_signals_daily_limit"])
        if values.get("fixed_lot_size") is not None:
            assignments.append("fixed_lot_size=:fixed_lot_size")
            params["fixed_lot_size"] = round(float(values["fixed_lot_size"]), 3)
        await session.execute(
            text("UPDATE users SET " + ",".join(assignments) + ",updated_at=NOW() WHERE id=:uid"),
            params,
        )

        telegram_id = (
            await session.execute(
                text("SELECT telegram_user_id FROM users WHERE id=:uid"),
                {"uid": uid},
            )
        ).scalar_one_or_none()
        optin_keys = [
            f"autoexec_platform_optin:{uid}",
            f"copyexec_platform_optin:{uid}",
        ]
        if telegram_id is not None:
            optin_keys.extend(
                [
                    f"autoexec_user_optin:{int(telegram_id)}",
                    f"copyexec_user_optin:{int(telegram_id)}",
                ]
            )
        await session.execute(
            text("DELETE FROM runtime_state WHERE key = ANY(CAST(:keys AS TEXT[]))"),
            {"keys": optin_keys},
        )

        if updated.execution_mode in {"auto", "copy_trade"}:
            selected_keys = [
                (
                    f"copyexec_platform_optin:{uid}"
                    if updated.execution_mode == "copy_trade"
                    else f"autoexec_platform_optin:{uid}"
                )
            ]
            if telegram_id is not None:
                selected_keys.append(
                    (
                        f"copyexec_user_optin:{int(telegram_id)}"
                        if updated.execution_mode == "copy_trade"
                        else f"autoexec_user_optin:{int(telegram_id)}"
                    )
                )
            for key_name in selected_keys:
                await session.execute(
                    text(
                        """
                        INSERT INTO runtime_state(key,value,expires_at,updated_at)
                        VALUES(:key,CAST(:value AS JSONB),NULL,NOW())
                        ON CONFLICT(key) DO UPDATE
                        SET value=EXCLUDED.value,expires_at=NULL,updated_at=NOW()
                        """
                    ),
                    {
                        "key": key_name,
                        "value": json.dumps(
                            {
                                "enabled": True,
                                "provider": updated.execution_provider,
                                "source": "platform",
                            },
                            separators=(",", ":"),
                        ),
                    },
                )
        await session.commit()
    return await broker_status(user)


@router.delete("/devices/{session_id}")
async def revoke_device_session(session_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    if str(session_id) == str(user.get("session_id") or ""):
        raise HTTPException(status_code=409, detail="Use logout to revoke the current session")
    async with get_session() as session:
        revoked = await revoke_session(session, session_id=session_id, user_id=int(user["id"]), reason="device_revoked")
        await session.commit()
    if not revoked:
        raise HTTPException(status_code=404, detail="Session not found")
    return {"revoked": True}


@router.delete("/watchlists/{watchlist_id}")
async def delete_watchlist(watchlist_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    from services.platform import watchlists

    async with get_session() as session:
        deleted = await watchlists.delete_watchlist(session, int(user["id"]), watchlist_id)
        await session.commit()
    if not deleted:
        raise HTTPException(status_code=404, detail="Watchlist not found")
    return {"deleted": True}


@router.delete("/watchlists/{watchlist_id}/items/{instrument_id}")
async def remove_watchlist_item(
    watchlist_id: str,
    instrument_id: str,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    from services.platform import watchlists

    async with get_session() as session:
        removed = await watchlists.remove_item(session, int(user["id"]), watchlist_id, instrument_id)
        await session.commit()
    if not removed:
        raise HTTPException(status_code=404, detail="Watchlist item not found")
    return {"deleted": True}


@router.get("/portfolio")
async def portfolio(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _assert_feature(user, "portfolio_analytics")
    uid = int(user["id"])
    async with get_session() as session:
        account = (
            (
                await session.execute(
                    text("SELECT id,cash_balance,realized_pnl,currency FROM paper_accounts WHERE user_id=:uid"),
                    {"uid": uid},
                )
            )
            .mappings()
            .first()
        )
        exposures = (
            (
                await session.execute(
                    text(
                        "SELECT asset,asset_class,direction,COUNT(*) AS positions,COALESCE(SUM(notional),0) AS notional,"
                        "COALESCE(SUM(unrealized_pnl),0) AS unrealized_pnl FROM paper_positions "
                        "WHERE user_id=:uid AND status='open' GROUP BY asset,asset_class,direction ORDER BY ABS(SUM(notional)) DESC"
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .all()
        )
        equity_curve = (
            (
                await session.execute(
                    text(
                        "SELECT created_at,balance_after,entry_type,amount FROM paper_ledger_entries WHERE user_id=:uid ORDER BY created_at DESC LIMIT 250"
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .all()
        )
        await session.rollback()
    cash = float((account or {}).get("cash_balance") or 0)
    unrealized = sum(float(row.get("unrealized_pnl") or 0) for row in exposures)
    return {
        "account": dict(account or {}),
        "equity": cash + unrealized,
        "exposures": [dict(row) for row in exposures],
        "equity_curve": [dict(row) for row in reversed(equity_curve)],
    }


@router.get("/performance")
async def performance(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _assert_feature(user, "performance_analytics")
    from services.performance_ledger import ledger_summary

    async with get_session() as session:
        data, breakdown = await ledger_summary(session, int(user["id"]))
        await session.rollback()
    data["claim_certified"] = False
    data["disclaimer"] = "User-level proof-backed history; not a guaranteed future win rate."
    return {"summary": data, "breakdown": breakdown}


BILLING_PRODUCTS_CACHE = "billing_products"


@router.get("/billing/products")
async def billing_products(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    """Return current public checkout products from the server catalogue."""
    from payments.catalog import ProductCatalogueError, resolve_checkout_product

    from services import read_cache

    # The catalogue only changes when the bootstrap reseeds it, which invalidates this cache. Display
    # only: checkout re-reads the price live (28 Dec 2026).
    async def _load() -> list[dict[str, Any]]:
        products: list[dict[str, Any]] = []
        async with get_session(label="platform.billing.products", timeout_seconds=10.0) as session:
            rows = (
                await session.execute(
                    text("SELECT product_id FROM subscription_products WHERE active=TRUE ORDER BY product_id")
                )
            ).all()
            for row in rows:
                try:
                    product = await resolve_checkout_product(session, str(row[0]), currency="NGN")
                except ProductCatalogueError:
                    continue
                from payments.checkout import is_recurring_product
                recurring = is_recurring_product(product)
                products.append({
                    "product_id": product.product_id,
                    "tier": product.tier,
                    "display_name": product.display_name,
                    "duration_days": product.duration_days,
                    "currency": product.currency,
                    "price_ngn": product.price_ngn,
                    "recurring": recurring,
                    "renewal_disclosure": (
                        "Renews automatically until cancelled. Cancel auto-renew from Account."
                        if recurring else
                        "One-off paid period. No automatic renewal is configured for this product."
                    ),
                })
            await session.rollback()
        return products

    products = await read_cache.cached(BILLING_PRODUCTS_CACHE, 300.0, _load)
    return {"products": [dict(p) for p in products]}


@router.post("/billing/checkout", status_code=201)
async def create_billing_checkout(
    payload: CheckoutCreateRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Initialize a server-priced Paystack checkout for any canonical account."""
    uid = int(user["id"])
    async with get_session(label="platform.billing.checkout.catalog", timeout_seconds=10.0) as session:
        account = (
            (
                await session.execute(
                    text(
                        "SELECT id,primary_email,email_verified_at,telegram_user_id,account_status "
                        "FROM users WHERE id=:uid"
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .first()
        )
        if not account or str(account.get("account_status") or "active") != "active":
            raise HTTPException(status_code=403, detail="Account unavailable")
        if not account.get("primary_email") or account.get("email_verified_at") is None:
            raise HTTPException(status_code=409, detail="Verify an email address before checkout")
        try:
            from payments.catalog import ProductCatalogueError, resolve_checkout_product

            product = await resolve_checkout_product(session, payload.product_id, currency=payload.currency)
        except ProductCatalogueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        await session.rollback()

    try:
        from payments.checkout import CheckoutInitializationError, initialize_paystack_checkout, is_recurring_product
        if is_recurring_product(product) and payload.recurring_acknowledged is not True:
            raise HTTPException(
                status_code=422,
                detail="Confirm recurring billing before opening checkout for this plan",
            )
        checkout = await initialize_paystack_checkout(
            product=product,
            canonical_user_id=uid,
            telegram_user_id=(
                int(account["telegram_user_id"]) if account.get("telegram_user_id") is not None else None
            ),
            email=str(account["primary_email"]),
            recurring_acknowledged=bool(payload.recurring_acknowledged),
        )
    except CheckoutInitializationError as exc:
        logger.warning("[billing_checkout] user=%s product=%s blocked=%s", uid, payload.product_id, exc)
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    return checkout


@router.post("/billing/confirm")
async def confirm_billing_checkout(
    payload: BillingConfirmRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    """Verify a Paystack return against the provider and reconcile entitlements.

    The browser never supplies an amount, tier, duration or user identity.
    Those values are accepted only from the provider transaction metadata and
    must point back to the authenticated canonical SignalRank user.
    """
    secret = str(os.getenv("PAYSTACK_SECRET_KEY") or "").strip()
    if not secret:
        raise HTTPException(status_code=503, detail="Payment confirmation is not configured")
    reference = str(payload.reference or "").strip()
    base_url = str(os.getenv("PAYSTACK_BASE_URL") or "https://api.paystack.co").rstrip("/")
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.get(
                f"{base_url}/transaction/verify/{quote(reference, safe='')}",
                headers={"Authorization": f"Bearer {secret}", "Accept": "application/json"},
            )
    except httpx.HTTPError as exc:
        logger.warning("[billing_confirm] provider request failed type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Payment provider verification is temporarily unavailable") from exc
    if response.status_code != 200:
        logger.warning("[billing_confirm] provider rejected reference status=%s", response.status_code)
        raise HTTPException(status_code=409, detail="Payment has not been confirmed by Paystack yet")
    try:
        envelope = response.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="Payment provider returned an invalid response") from exc
    if not isinstance(envelope, dict):
        raise HTTPException(status_code=502, detail="Payment provider returned an invalid response")
    transaction = envelope.get("data")
    if not envelope.get("status") or not isinstance(transaction, dict):
        raise HTTPException(status_code=409, detail="Payment has not been confirmed by Paystack yet")
    if str(transaction.get("status") or "").lower() != "success":
        raise HTTPException(status_code=409, detail="Payment is not successful yet")

    metadata = transaction.get("metadata")
    if not isinstance(metadata, dict):
        raise HTTPException(status_code=409, detail="Payment metadata is incomplete")
    try:
        paid_user_id = int(metadata.get("user_id"))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=409, detail="Payment is not linked to a SignalRank account") from exc
    if paid_user_id != int(user["id"]):
        logger.warning("[billing_confirm] ownership mismatch user=%s", user["id"])
        raise HTTPException(status_code=403, detail="This payment belongs to a different SignalRank account")

    from payments.paystack import process_event

    result = await process_event({"event": "charge.success", "data": transaction})
    if not bool((result or {}).get("processed")):
        reason = str((result or {}).get("reason") or "Payment reconciliation is still pending")
        logger.warning("[billing_confirm] reconciliation pending user=%s reason=%s", user["id"], reason)
        raise HTTPException(status_code=409, detail=reason)

    async with get_session(label="platform.billing.confirm", timeout_seconds=10.0) as session:
        snapshot = await user_snapshot(session, int(user["id"]))
        await session.rollback()
    return {
        "processed": True,
        "idempotent": bool((result or {}).get("idempotent")),
        "tier": str((snapshot or {}).get("tier") or (result or {}).get("tier") or "").lower(),
        "reference": reference,
    }


@router.get("/billing")
async def billing(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    uid = int(user["id"])
    async with get_session() as session:
        subscriptions = (
            (
                await session.execute(
                    text(
                        "SELECT id,tier,status,started_at,expires_at,paystack_reference,bonus_days FROM subscriptions "
                        "WHERE user_id=:uid ORDER BY started_at DESC LIMIT 100"
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .all()
        )
        receipts = (
            (
                await session.execute(
                    text(
                        "SELECT receipt_number,provider,payment_reference,plan,amount,currency,status,payment_date,subscription_start,subscription_end "
                        "FROM payment_receipts WHERE user_id=:uid ORDER BY payment_date DESC LIMIT 100"
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .all()
        )
        renewal = (
            (
                await session.execute(
                    text(
                        "SELECT auto_renew,(paystack_subscription_code IS NOT NULL) AS provider_subscription_linked "
                        "FROM users WHERE id=:uid"
                    ),
                    {"uid": uid},
                )
            )
            .mappings()
            .first()
        )
        await session.rollback()
    return {
        "subscriptions": [dict(row) for row in subscriptions],
        "receipts": [dict(row) for row in receipts],
        "auto_renew": bool((renewal or {}).get("auto_renew")),
        "provider_subscription_linked": bool((renewal or {}).get("provider_subscription_linked")),
    }


@router.post("/billing/cancel-auto-renew")
async def cancel_billing_auto_renew(
    payload: SubscriptionCancelRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    if payload.confirm is not True:
        raise HTTPException(status_code=422, detail="Explicit cancellation confirmation is required")
    from services.subscription_cancellation import cancel_auto_renew_for_user

    result = await cancel_auto_renew_for_user(int(user["id"]))
    if not result.get("success"):
        reason = str(result.get("reason") or "cancellation_failed")
        status_code = 409 if reason == "no_active_paid_subscription" else 404 if reason == "account_not_found" else 503
        raise HTTPException(status_code=status_code, detail=reason)
    support_ticket_id = None
    if result.get("provider_follow_up_required"):
        try:
            ticket = await create_support_ticket(
                SupportTicketCreateRequest(
                    subject="Subscription cancellation provider follow-up",
                    category="billing",
                    message=(
                        "SignalRankAI received a cancellation request, but the "
                        "Paystack subscription-disable request could not be confirmed "
                        "after retries. Please verify the provider subscription is "
                        "stopped before the next billing date."
                    ),
                ),
                user,
            )
            support_ticket_id = ticket.get("ticket_id")
        except Exception:
            logger.exception(
                "[billing_cancel] automatic provider follow-up ticket failed user=%s",
                user.get("id"),
            )
    return {
        **result,
        "support_ticket_id": support_ticket_id,
        "policy": (
            "Cancellation is not yet confirmed by the provider. Renewal may still occur; contact billing support before the next charge."
            if result.get("provider_follow_up_required") else
            "Auto-renew is off. Current paid access remains until its expiry. This action does not issue a refund."
        ),
    }


@router.post("/billing/refund-request", status_code=201)
async def billing_refund_request(
    payload: RefundSupportRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    _assert_command(user, "refund_request")
    reference = payload.payment_reference.strip()
    uid = int(user["id"])
    async with get_session(label="platform.refund_request", timeout_seconds=10.0) as session:
        owned = (
            await session.execute(
                text(
                    """
                    SELECT 1 FROM (
                        SELECT payment_reference AS ref
                        FROM payment_receipts WHERE user_id=:uid
                        UNION ALL
                        SELECT paystack_reference AS ref
                        FROM payment_events WHERE user_id=:uid
                        UNION ALL
                        SELECT paystack_reference AS ref
                        FROM subscriptions WHERE user_id=:uid
                    ) payment_refs
                    WHERE ref=:reference
                    LIMIT 1
                    """
                ),
                {"uid": uid, "reference": reference},
            )
        ).scalar_one_or_none()
        await session.rollback()
    if owned is None:
        raise HTTPException(
            status_code=404,
            detail=(
                "Payment reference was not found on this account. Use Billing support if the payment is still pending."
            ),
        )
    ticket = await create_support_ticket(
        SupportTicketCreateRequest(
            subject=f"Refund review · {reference}"[:180],
            category="refund",
            message=(
                f"Payment reference: {reference}\n\n"
                f"Reason for review:\n{payload.reason.strip()}\n\n"
                "Requested from the authenticated web account. "
                "No automatic refund or payout was initiated."
            ),
        ),
        user,
    )
    return {
        **ticket,
        "payment_reference": reference,
        "automatic_refund": False,
        "message": "Refund review ticket created for manual payment verification.",
    }


@router.get("/notifications")
async def notification_center(
    unread_only: bool = False,
    limit: int = Query(50, ge=1, le=200),
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    condition = " AND read_at IS NULL" if unread_only else ""
    async with get_session() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT notification_id,event_type,title,body,severity,channel_data,read_at,created_at "
                        "FROM notification_events WHERE user_id=:uid"
                        + condition
                        + " ORDER BY created_at DESC LIMIT :limit"
                    ),
                    {"uid": int(user["id"]), "limit": int(limit)},
                )
            )
            .mappings()
            .all()
        )
        await session.rollback()
    return {"notifications": [dict(row) for row in rows]}


@router.post("/notifications/{notification_id}/read")
async def mark_notification_read(notification_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    async with get_session() as session:
        result = await session.execute(
            text(
                "UPDATE notification_events SET read_at=COALESCE(read_at,NOW()) WHERE notification_id=:id AND user_id=:uid"
            ),
            {"id": notification_id, "uid": int(user["id"])},
        )
        await session.commit()
    if not result.rowcount:
        raise HTTPException(status_code=404, detail="Notification not found")
    return {"read": True}


async def _organization_role(session: Any, organization_id: str, user_id: int) -> str | None:
    row = (
        await session.execute(
            text(
                "SELECT role FROM organization_members WHERE organization_id=:org AND user_id=:uid AND status='active'"
            ),
            {"org": organization_id, "uid": int(user_id)},
        )
    ).first()
    return str(row[0]) if row else None


@router.get("/organizations/{organization_id}/members")
async def organization_members(organization_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    async with get_session() as session:
        role = await _organization_role(session, organization_id, int(user["id"]))
        if not role:
            raise HTTPException(status_code=404, detail="Organization not found")
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT m.user_id,m.role,m.status,m.joined_at,u.public_user_id,u.display_name,u.primary_email "
                        "FROM organization_members m JOIN users u ON u.id=m.user_id WHERE m.organization_id=:org ORDER BY m.joined_at"
                    ),
                    {"org": organization_id},
                )
            )
            .mappings()
            .all()
        )
        await session.rollback()
    return {"role": role, "members": [dict(row) for row in rows]}


@router.post("/organizations/{organization_id}/invitations", status_code=201)
async def create_organization_invitation(
    organization_id: str,
    payload: OrganizationInviteRequest,
    request: Request,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    from services.platform.identity import canonical_email
    from services.platform.email_delivery import queue_account_email

    email = canonical_email(payload.email)
    token = "sri_" + secrets.token_urlsafe(40)
    token_hash = __import__("hashlib").sha256(token.encode()).hexdigest()
    invitation_id = str(uuid4())
    expires_at = datetime.utcnow() + timedelta(days=7)
    async with get_session() as session:
        role = await _organization_role(session, organization_id, int(user["id"]))
        if not role:
            # Non-members get the same answer as for a missing organisation (pentest 22 Dec 2026).
            raise HTTPException(status_code=404, detail="Organization not found")
        if role not in {"owner", "administrator"}:
            raise HTTPException(status_code=403, detail="Organization administrator required")
        await session.execute(
            text(
                "INSERT INTO organization_invitations(invitation_id,organization_id,email,role,token_hash,invited_by,expires_at) "
                "VALUES(:id,:org,:email,:role,:token_hash,:uid,:expires)"
            ),
            {
                "id": invitation_id,
                "org": organization_id,
                "email": email,
                "role": payload.role,
                "token_hash": token_hash,
                "uid": int(user["id"]),
                "expires": expires_at,
            },
        )
        link = f"{_app_base_url(request)}/app?organization_invite={token}"
        await queue_account_email(
            session,
            recipient=email,
            template="organization_invite",
            context={"link": link, "expires_minutes": 10080},
            idempotency_key=f"org-invite:{invitation_id}",
        )
        await session.execute(
            text(
                "INSERT INTO organization_audit_events(audit_id,organization_id,actor_user_id,event_type,metadata) "
                "VALUES(gen_random_uuid()::text,:org,:uid,'member.invited',CAST(:metadata AS JSONB))"
            ),
            {
                "org": organization_id,
                "uid": int(user["id"]),
                "metadata": json.dumps({"email": email, "role": payload.role}),
            },
        )
        await session.commit()
    return {"invitation_id": invitation_id, "expires_at": expires_at.isoformat()}


@router.post("/organizations/invitations/accept")
async def accept_organization_invitation(
    payload: OrganizationInvitationAcceptRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    token_hash = __import__("hashlib").sha256(payload.token.encode()).hexdigest()
    async with get_session() as session:
        row = (
            (
                await session.execute(
                    text(
                        "SELECT invitation_id,organization_id,email,role,status,expires_at FROM organization_invitations "
                        "WHERE token_hash=:token_hash FOR UPDATE"
                    ),
                    {"token_hash": token_hash},
                )
            )
            .mappings()
            .first()
        )
        if not row or row["status"] != "pending" or row["expires_at"] <= datetime.utcnow():
            raise HTTPException(status_code=422, detail="Invalid or expired invitation")
        if str(user.get("primary_email") or "").lower() != str(row["email"]).lower():
            raise HTTPException(status_code=403, detail="Invitation email does not match this account")
        await session.execute(
            text(
                "INSERT INTO organization_members(organization_id,user_id,role,status) VALUES(:org,:uid,:role,'active') "
                "ON CONFLICT(organization_id,user_id) DO UPDATE SET role=EXCLUDED.role,status='active'"
            ),
            {"org": row["organization_id"], "uid": int(user["id"]), "role": row["role"]},
        )
        await session.execute(
            text(
                "UPDATE organization_invitations SET status='accepted',accepted_by=:uid,accepted_at=NOW() WHERE invitation_id=:id"
            ),
            {"uid": int(user["id"]), "id": row["invitation_id"]},
        )
        await session.commit()
    return {"accepted": True, "organization_id": row["organization_id"]}


@router.get("/support/tickets/{ticket_id}")
async def support_ticket_detail(ticket_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    async with get_session() as session:
        ticket = (
            (
                await session.execute(
                    text(
                        "SELECT ticket_id,subject,category,priority,status,created_at,updated_at,closed_at FROM support_tickets "
                        "WHERE ticket_id=:ticket_id AND user_id=:uid"
                    ),
                    {"ticket_id": ticket_id, "uid": int(user["id"])},
                )
            )
            .mappings()
            .first()
        )
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found")
        messages = (
            (
                await session.execute(
                    text(
                        "SELECT message_id,author_user_id,author_role,message,created_at FROM support_messages "
                        "WHERE ticket_id=:ticket_id ORDER BY created_at"
                    ),
                    {"ticket_id": ticket_id},
                )
            )
            .mappings()
            .all()
        )
        await session.rollback()
    return {"ticket": dict(ticket), "messages": [dict(row) for row in messages]}


@router.post("/support/tickets/{ticket_id}/messages", status_code=201)
async def add_support_message(
    ticket_id: str,
    payload: SupportMessageCreateRequest,
    user: dict[str, Any] = Depends(current_user),
) -> dict[str, Any]:
    message_id = str(uuid4())
    async with get_session() as session:
        ticket = (
            await session.execute(
                text("SELECT status FROM support_tickets WHERE ticket_id=:ticket_id AND user_id=:uid FOR UPDATE"),
                {"ticket_id": ticket_id, "uid": int(user["id"])},
            )
        ).first()
        if not ticket:
            raise HTTPException(status_code=404, detail="Ticket not found")
        if str(ticket[0]) == "closed":
            raise HTTPException(status_code=409, detail="Ticket is closed")
        await session.execute(
            text(
                "INSERT INTO support_messages(message_id,ticket_id,author_user_id,author_role,message) "
                "VALUES(:message_id,:ticket_id,:uid,'user',:message)"
            ),
            {
                "message_id": message_id,
                "ticket_id": ticket_id,
                "uid": int(user["id"]),
                "message": payload.message.strip(),
            },
        )
        await session.execute(
            text("UPDATE support_tickets SET updated_at=NOW() WHERE ticket_id=:ticket_id"), {"ticket_id": ticket_id}
        )
        await session.commit()
    return {"message_id": message_id}


@router.get("/alerts")
async def list_alerts(user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _assert_feature(user, "custom_alerts")
    async with get_session() as session:
        rows = (
            (
                await session.execute(
                    text(
                        "SELECT alert_id,instrument_id,asset,alert_type,condition,channels,active,last_triggered_at,created_at "
                        "FROM user_alerts WHERE user_id=:uid ORDER BY created_at DESC"
                    ),
                    {"uid": int(user["id"])},
                )
            )
            .mappings()
            .all()
        )
        await session.rollback()
    return {"alerts": [dict(row) for row in rows]}


@router.post("/alerts", status_code=201)
async def create_alert(payload: AlertCreateRequest, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _assert_feature(user, "custom_alerts")
    channels = sorted(
        {
            str(channel).lower()
            for channel in payload.channels
            if str(channel).lower() in {"telegram", "web", "email", "push", "webhook"}
        }
    )
    if not channels:
        raise HTTPException(status_code=422, detail="At least one supported channel is required")
    alert_id = str(uuid4())
    async with get_session() as session:
        await session.execute(
            text(
                "INSERT INTO user_alerts(alert_id,user_id,instrument_id,asset,alert_type,condition,channels) "
                "VALUES(:id,:uid,:instrument,:asset,:type,CAST(:condition AS JSONB),CAST(:channels AS JSONB))"
            ),
            {
                "id": alert_id,
                "uid": int(user["id"]),
                "instrument": payload.instrument_id,
                "asset": (payload.asset or "").upper() or None,
                "type": payload.alert_type,
                "condition": json.dumps(payload.condition),
                "channels": json.dumps(channels),
            },
        )
        await session.commit()
    return {"alert_id": alert_id, "active": True}


@router.delete("/alerts/{alert_id}")
async def delete_alert(alert_id: str, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    _assert_feature(user, "custom_alerts")
    async with get_session() as session:
        result = await session.execute(
            text("UPDATE user_alerts SET active=FALSE,updated_at=NOW() WHERE alert_id=:id AND user_id=:uid"),
            {"id": alert_id, "uid": int(user["id"])},
        )
        await session.commit()
    if not result.rowcount:
        raise HTTPException(status_code=404, detail="Alert not found")
    return {"disabled": True}


@router.post("/analytics/events", status_code=202)
async def analytics_event(request: Request, user: dict[str, Any] = Depends(current_user)) -> dict[str, Any]:
    try:
        payload = await request.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        # QA 21 Dec 2026: an empty or non-object body raised a 500.
        raise HTTPException(status_code=422, detail="Event body must be a JSON object")
    event_name = str(payload.get("event_name") or "").strip().lower()
    if not event_name or len(event_name) > 96:
        raise HTTPException(status_code=422, detail="Invalid event name")
    properties = dict(payload.get("properties") or {})
    # Prevent clients from sending secrets or arbitrary massive payloads.
    for forbidden in ("password", "token", "secret", "api_key", "private_key"):
        properties.pop(forbidden, None)
    encoded = json.dumps(properties, separators=(",", ":"), default=str)
    if len(encoded) > 12000:
        raise HTTPException(status_code=413, detail="Analytics payload too large")
    async with get_session() as session:
        await session.execute(
            text(
                "INSERT INTO analytics_events(event_id,user_id,event_name,source,session_id,properties) "
                "VALUES(gen_random_uuid()::text,:uid,:event_name,'app',:session_id,CAST(:properties AS JSONB))"
            ),
            {
                "uid": int(user["id"]),
                "event_name": event_name,
                "session_id": user.get("session_id"),
                "properties": encoded,
            },
        )
        await session.commit()
    return {"accepted": True}


__all__ = ["ACCESS_COOKIE", "REFRESH_COOKIE", "SESSION_COOKIE", "current_user", "router"]
