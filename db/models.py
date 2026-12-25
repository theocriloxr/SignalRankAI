from __future__ import annotations

from datetime import datetime
from typing import Optional, Dict, Any, List
from uuid import uuid4
import logging

from utils.timeutils import now_utc_naive

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    JSON,
    UniqueConstraint,
    Index,
    event,
)

# Lazy-load PostgreSQL UUID dialect to avoid Railway startup crashes
try:
    from sqlalchemy.dialects.postgresql import UUID as PGUUID
except ImportError:
    PGUUID = None
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

logger = logging.getLogger(__name__)


class Base(DeclarativeBase):
    pass


def utcnow() -> datetime:
    return now_utc_naive()


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    telegram_user_id: Mapped[Optional[int]] = mapped_column(BigInteger, unique=True, index=True, nullable=True)
    username: Mapped[Optional[str]] = mapped_column(String(64))
    tier: Mapped[str] = mapped_column(String(16), index=True, default="free")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)

    referred_by: Mapped[Optional[int]] = mapped_column(BigInteger, index=True)
    fixed_lot_size: Mapped[float] = mapped_column(Float, default=0.01, nullable=False)
    daily_executions_today: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    daily_executions_reset_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    max_risk_percentage: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    paystack_subscription_code: Mapped[Optional[str]] = mapped_column(String(128), index=True)
    paystack_customer_code: Mapped[Optional[str]] = mapped_column(String(128))
    auto_renew: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    referral_count: Mapped[Optional[int]] = mapped_column(Integer, default=0)
    premium_until: Mapped[Optional[datetime]] = mapped_column(DateTime)
    accepted_terms: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_blocked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    is_suspended: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    # Durable Telegram reachability state added by migration 0035. A fresh
    # inbound update reactivates the user through services.platform.identity.
    telegram_reachable: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    telegram_unreachable_reason: Mapped[Optional[str]] = mapped_column(String(128))
    telegram_unreachable_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    notification_suppressed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    execution_mode: Mapped[str] = mapped_column(String(16), default="manual", nullable=False)
    auto_signals_daily_limit: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    max_daily_drawdown_pct: Mapped[float] = mapped_column(Float, default=8.0, nullable=False)
    timezone: Mapped[Optional[str]] = mapped_column(String(64))
    timezone_source: Mapped[Optional[str]] = mapped_column(String(24))
    timezone_updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    timezone_auto_update: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    last_location_lat: Mapped[Optional[float]] = mapped_column(Float)
    last_location_lon: Mapped[Optional[float]] = mapped_column(Float)
    last_location_accuracy_m: Mapped[Optional[float]] = mapped_column(Float)
    last_location_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    locale: Mapped[Optional[str]] = mapped_column(String(16))
    time_format: Mapped[str] = mapped_column(String(8), default="12h", nullable=False)
    dca_profile: Mapped[Optional[str]] = mapped_column(String(32))
    # Unified platform identity fields (migration 0036). Existing users.id stays
    # canonical so Telegram, web and mobile retain the same trading history.
    public_user_id: Mapped[Optional[str]] = mapped_column(String(36), unique=True, index=True)
    primary_email: Mapped[Optional[str]] = mapped_column(String(320), index=True)
    primary_phone: Mapped[Optional[str]] = mapped_column(String(32))
    display_name: Mapped[Optional[str]] = mapped_column(String(160))
    country: Mapped[Optional[str]] = mapped_column(String(2))
    preferred_currency: Mapped[str] = mapped_column(String(8), default="USD", nullable=False)
    account_status: Mapped[str] = mapped_column(String(24), default="active", nullable=False, index=True)
    onboarding_status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False)
    last_active_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    email_verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    risk_profile: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    marketing_consent: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    privacy_consent_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    terms_version: Mapped[Optional[str]] = mapped_column(String(32))
    terms_accepted_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class Subscription(Base):
    __tablename__ = "subscriptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    tier: Mapped[str] = mapped_column(String(16), index=True, nullable=False)
    status: Mapped[str] = mapped_column(String(16), index=True, nullable=False, default="active")
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    paystack_reference: Mapped[Optional[str]] = mapped_column(String(128), unique=True)
    meta: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    bonus_days: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    user: Mapped[User] = relationship(back_populates="subscriptions")


User.subscriptions = relationship("Subscription", back_populates="user")


class Signal(Base):
    __tablename__ = "signals"

    signal_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    display_id: Mapped[str] = mapped_column(String(20), unique=True, index=True, nullable=False)
    asset: Mapped[str] = mapped_column(String(32), index=True)
    timeframe: Mapped[str] = mapped_column(String(8), index=True)
    direction: Mapped[str] = mapped_column(String(16))
    entry: Mapped[float] = mapped_column(Float)
    stop_loss: Mapped[float] = mapped_column(Float)
    take_profit: Mapped[str] = mapped_column(Text)
    rr_estimate: Mapped[Optional[float]] = mapped_column(Float)
    score: Mapped[float] = mapped_column(Float)
    regime: Mapped[Optional[str]] = mapped_column(String(32))
    status: Mapped[str] = mapped_column(String(16), index=True, default="issued")
    strategy_name: Mapped[str] = mapped_column(String(64))
    strategy_group: Mapped[str] = mapped_column(String(32))
    strength: Mapped[float] = mapped_column(Float)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    fingerprint: Mapped[Optional[str]] = mapped_column(String(128), index=True)
    thesis_fingerprint: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    asset_discovery_provider: Mapped[Optional[str]] = mapped_column(String(128), index=True)
    ml_probability: Mapped[Optional[float]] = mapped_column(Float)
    ml_probability_raw: Mapped[Optional[float]] = mapped_column(Float)
    ml_probability_calibrated: Mapped[Optional[float]] = mapped_column(Float)
    ml_calibration_version: Mapped[Optional[str]] = mapped_column(String(64))
    ml_calibration_validated: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    ml_calibration_validation_rows: Mapped[Optional[int]] = mapped_column(Integer)
    ml_calibration_brier: Mapped[Optional[float]] = mapped_column(Float)
    ml_calibration_ece: Mapped[Optional[float]] = mapped_column(Float)
    ml_recovery_mode: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    ml_recovery_reason: Mapped[Optional[str]] = mapped_column(String(64))
    ml_recovery_champion_raw_probability: Mapped[Optional[float]] = mapped_column(Float)
    ml_recovery_certified_threshold: Mapped[Optional[float]] = mapped_column(Float)
    ml_recovery_challenger_probability: Mapped[Optional[float]] = mapped_column(Float)
    ml_recovery_challenger_threshold: Mapped[Optional[float]] = mapped_column(Float)
    ml_recovery_challenger_version: Mapped[Optional[str]] = mapped_column(String(64))
    quality_gate_version: Mapped[Optional[str]] = mapped_column(String(64))
    quality_gate_passed: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    trade_profile: Mapped[Optional[str]] = mapped_column(String(16), index=True)
    asset_class: Mapped[Optional[str]] = mapped_column(String(16), index=True)
    target_model: Mapped[Optional[str]] = mapped_column(String(32))
    expected_duration: Mapped[Optional[str]] = mapped_column(String(64))
    expires_at: Mapped[Optional[datetime]]
    expired: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    archived: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_near_order_block: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # MFE = Maximum Favorable Excursion (how far into profit before closing)
    mfe_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # MAE = Maximum Adverse Excursion (how far into loss before closing)
    mae_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    performance_version: Mapped[int] = mapped_column(Integer, default=2, nullable=False)

    outcomes = relationship("Outcome", back_populates="signal", cascade="all, delete-orphan")


@event.listens_for(Signal, "before_insert")
def _assign_signal_identity(_mapper, _connection, target: Signal) -> None:
    """Generate the UUID and immutable public reference together exactly once."""
    from core.signal_identity import make_display_signal_id

    if not getattr(target, "signal_id", None):
        target.signal_id = str(uuid4())
    if not getattr(target, "display_id", None):
        target.display_id = make_display_signal_id(target.signal_id)


@event.listens_for(Signal.display_id, "set", retval=True, active_history=True)
def _keep_signal_display_id_immutable(_target, value, oldvalue, _initiator):
    from sqlalchemy.orm.attributes import NO_VALUE

    if oldvalue not in (None, NO_VALUE) and str(oldvalue) and str(value) != str(oldvalue):
        raise ValueError("signal display_id is immutable")
    return value


logger.info("✅ Signal model defined successfully")


class Outcome(Base):
    __tablename__ = "outcomes"
    __table_args__ = (UniqueConstraint("signal_id", name="uq_outcomes_signal_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    signal_id: Mapped[str] = mapped_column(String(36), ForeignKey("signals.signal_id"), index=True)
    status: Mapped[str] = mapped_column(String(32))
    r_multiple: Mapped[Optional[float]] = mapped_column(Float)
    percent: Mapped[Optional[float]] = mapped_column(Float)
    opened_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    duration_seconds: Mapped[Optional[int]] = mapped_column(Integer)
    meta: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    pnl_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    canonical_outcome: Mapped[Optional[str]] = mapped_column(String(16))
    vip_fill_outcome: Mapped[Optional[str]] = mapped_column(String(16))
    sentiment_outcome: Mapped[Optional[str]] = mapped_column(String(16))
    terminal_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    provenance: Mapped[str] = mapped_column(String(32), default="canonical_live", nullable=False)
    calculation_policy_version: Mapped[str] = mapped_column(String(64), default="legacy", nullable=False)
    performance_inclusion_status: Mapped[str] = mapped_column(String(24), default="eligible", nullable=False)
    performance_exclusion_reason: Mapped[Optional[str]] = mapped_column(String(128))
    corrected_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    corrected_by: Mapped[Optional[str]] = mapped_column(String(128))
    correction_reason: Mapped[Optional[str]] = mapped_column(Text)

    signal: Mapped[Signal] = relationship(back_populates="outcomes")


SignalOutcome = Outcome


class StrategyStat(Base):
    __tablename__ = "strategy_stats"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    strategy_name: Mapped[str] = mapped_column(String(64), index=True)
    strategy_group: Mapped[str] = mapped_column(String(32), index=True)
    trades: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    win_rate: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    avg_r: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    ewma_weight: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AdminEvent(Base):
    __tablename__ = "admin_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_type: Mapped[str] = mapped_column(String(64), index=True)
    actor_telegram_user_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    details: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AlertPreference(Base):
    __tablename__ = "alert_prefs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True, nullable=False)
    tp_sl_enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    quiet_start_hour: Mapped[Optional[int]] = mapped_column(Integer)
    quiet_end_hour: Mapped[Optional[int]] = mapped_column(Integer)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ReferralCode(Base):
    __tablename__ = "referral_codes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    code: Mapped[str] = mapped_column(String(32), unique=True, nullable=False)
    referrer_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ReferralAttribution(Base):
    __tablename__ = "referrals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    referred_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True, nullable=False)
    referrer_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    is_successful: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    reward_applied: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    successful_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    referrer_notified_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class ReferralReward(Base):
    __tablename__ = "referral_rewards"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    referrer_user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    referred_user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id"))
    reward_type: Mapped[str] = mapped_column(String(64), index=True)
    reward_value: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    reference: Mapped[Optional[str]] = mapped_column(String(128), unique=True, index=True)
    meta: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class FreeSignalQueue(Base):
    __tablename__ = "free_signal_queue"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    date: Mapped[datetime] = mapped_column(DateTime, index=True)
    signal_id: Mapped[str] = mapped_column(String(36), ForeignKey("signals.signal_id"), index=True)
    asset: Mapped[str] = mapped_column(String(32))
    timeframe: Mapped[str] = mapped_column(String(8))
    direction: Mapped[str] = mapped_column(String(8))
    score: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    queued_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    deliver_after: Mapped[datetime] = mapped_column(DateTime, index=True)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)


class SignalDelivery(Base):
    __tablename__ = "signal_deliveries"
    __table_args__ = (UniqueConstraint("user_id", "signal_id", name="uq_signal_delivery_user_signal"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    signal_id: Mapped[str] = mapped_column(String(36), ForeignKey("signals.signal_id"), index=True, nullable=False)
    tier_at_send: Mapped[str] = mapped_column(String(16), default="free", nullable=False)
    delivered_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    sent_ok: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    delivery_state: Mapped[str] = mapped_column(String(16), default="reserved", nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    dispatch_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    telegram_send_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    delivery_confirmed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    telegram_chat_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    telegram_message_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    telegram_api_result: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    generated_at_utc: Mapped[Optional[datetime]] = mapped_column(DateTime)
    delivered_at_utc: Mapped[Optional[datetime]] = mapped_column(DateTime)
    display_timezone: Mapped[Optional[str]] = mapped_column(String(64))
    display_generated_at: Mapped[Optional[str]] = mapped_column(String(64))
    display_delivered_at: Mapped[Optional[str]] = mapped_column(String(64))
    delivery_latency_seconds: Mapped[Optional[int]] = mapped_column(Integer)
    signal_age_at_delivery_seconds: Mapped[Optional[int]] = mapped_column(Integer)
    last_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    last_error: Mapped[Optional[str]] = mapped_column(Text)


class SignalCorrection(Base):
    __tablename__ = "signal_corrections"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    original_signal_id: Mapped[str] = mapped_column(String(36), ForeignKey("signals.signal_id"), index=True)
    corrected_signal_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("signals.signal_id"), index=True)
    error_type: Mapped[str] = mapped_column(String(64), index=True)
    error_description: Mapped[str] = mapped_column(Text)
    users_notified: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    correction_sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    meta: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)


class SignalEngagement(Base):
    __tablename__ = "signal_engagements"
    __table_args__ = (UniqueConstraint("user_id", "signal_id", name="uq_signal_engagement_user_signal"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    signal_id: Mapped[str] = mapped_column(String(36), ForeignKey("signals.signal_id"), index=True, nullable=False)
    reaction: Mapped[str] = mapped_column(String(16), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ActiveSignalMessage(Base):
    __tablename__ = "active_signal_messages"
    __table_args__ = (UniqueConstraint("user_id", "signal_id", name="uq_active_signal_msg_user_signal"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    signal_id: Mapped[str] = mapped_column(String(36), ForeignKey("signals.signal_id"), index=True, nullable=False)
    chat_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class SignalLifecycle(Base):
    __tablename__ = "signal_lifecycles"

    signal_id: Mapped[str] = mapped_column(String(36), ForeignKey("signals.signal_id"), primary_key=True)
    state: Mapped[str] = mapped_column(String(32), default="WATCHING_FOR_ENTRY", index=True)
    generated_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    watch_started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    entry_touched_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    tp1_hit_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    tp2_hit_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    tp3_hit_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    sl_hit_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    breakeven_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    expired_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    last_price: Mapped[Optional[float]] = mapped_column(Float)
    last_checked_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    max_price_seen: Mapped[Optional[float]] = mapped_column(Float)
    min_price_seen: Mapped[Optional[float]] = mapped_column(Float)
    mfe_pct: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    mae_pct: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    mfe_r: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    mae_r: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    entry_latency_seconds: Mapped[Optional[int]] = mapped_column(Integer)
    time_to_tp1_seconds: Mapped[Optional[int]] = mapped_column(Integer)
    time_to_tp2_seconds: Mapped[Optional[int]] = mapped_column(Integer)
    time_to_tp3_seconds: Mapped[Optional[int]] = mapped_column(Integer)
    time_to_sl_seconds: Mapped[Optional[int]] = mapped_column(Integer)
    tp1_before_sl: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    tp2_before_sl: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    tp3_before_sl: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    reversed_after_tp1: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    highest_tp_hit: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    terminal_event_type: Mapped[Optional[str]] = mapped_column(String(32))
    terminal_event_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    terminal_price: Mapped[Optional[float]] = mapped_column(Float)
    terminal_evidence: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class UserSignalMonitoring(Base):
    """Per-recipient monitoring preference; never mutates global signal truth."""

    __tablename__ = "user_signal_monitoring"
    __table_args__ = (UniqueConstraint("user_id", "signal_id", name="uq_user_signal_monitoring_user_signal"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    signal_id: Mapped[str] = mapped_column(String(36), ForeignKey("signals.signal_id"), index=True, nullable=False)
    delivery_id: Mapped[int] = mapped_column(ForeignKey("signal_deliveries.id"), nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="auto_continue", index=True, nullable=False)
    highest_notified_tp: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    stopped_at_stage: Mapped[Optional[int]] = mapped_column(Integer)
    realized_r: Mapped[Optional[float]] = mapped_column(Float)
    realized_outcome: Mapped[Optional[str]] = mapped_column(String(24))
    stopped_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    continued_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    access_revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class UserSignalMonitoringAction(Base):
    """Idempotency ledger for Continue/Stop callback updates."""

    __tablename__ = "user_signal_monitoring_actions"
    __table_args__ = (UniqueConstraint("idempotency_key", name="uq_user_signal_monitoring_action_key"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    monitoring_id: Mapped[int] = mapped_column(ForeignKey("user_signal_monitoring.id"), index=True, nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    signal_id: Mapped[str] = mapped_column(String(36), ForeignKey("signals.signal_id"), index=True, nullable=False)
    action: Mapped[str] = mapped_column(String(16), nullable=False)
    stage: Mapped[int] = mapped_column(Integer, nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    result: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class SignalTrackingEvent(Base):
    __tablename__ = "signal_tracking_events"
    __table_args__ = (UniqueConstraint("signal_id", "event_type", name="uq_signal_tracking_event_stage"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    signal_id: Mapped[str] = mapped_column(String(36), ForeignKey("signals.signal_id"), index=True)
    event_type: Mapped[str] = mapped_column(String(32), index=True)
    event_time: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    price: Mapped[Optional[float]] = mapped_column(Float)
    r_multiple: Mapped[Optional[float]] = mapped_column(Float)
    meta: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    notified_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class SignalEventNotification(Base):
    __tablename__ = "signal_event_notifications"
    __table_args__ = (
        UniqueConstraint(
            "signal_id",
            "event_type",
            "user_id",
            name="uq_signal_event_notification_recipient",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("signal_tracking_events.id"), index=True)
    signal_id: Mapped[str] = mapped_column(String(36), ForeignKey("signals.signal_id"), index=True)
    event_type: Mapped[str] = mapped_column(String(32), index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, index=True)
    delivery_id: Mapped[Optional[int]] = mapped_column(ForeignKey("signal_deliveries.id"))
    chat_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    source_message_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    sent_message_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    delivery_state: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    sent_ok: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    error: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class EconomicEvent(Base):
    __tablename__ = "economic_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_date: Mapped[datetime] = mapped_column(DateTime, index=True)
    currency: Mapped[str] = mapped_column(String(8), index=True)
    title: Mapped[str] = mapped_column(String(256))
    impact: Mapped[str] = mapped_column(String(8), default="low")
    source: Mapped[Optional[str]] = mapped_column(String(64))
    fetched_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    # 0064 (10 Dec 2026): released figures and history, kept for point-in-time research.
    forecast: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    previous: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    actual: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)


class MT5Execution(Base):
    __tablename__ = "mt5_executions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    signal_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("signals.signal_id"))
    connection_id: Mapped[Optional[str]] = mapped_column(ForeignKey("broker_connections.connection_id"), index=True)
    metaapi_account_id: Mapped[str] = mapped_column(String(128))
    order_id: Mapped[Optional[str]] = mapped_column(String(128))
    symbol: Mapped[str] = mapped_column(String(32))
    direction: Mapped[str] = mapped_column(String(8))
    lot_size: Mapped[float] = mapped_column(Float)
    entry_price: Mapped[float] = mapped_column(Float)
    stop_loss: Mapped[float] = mapped_column(Float)
    take_profit: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="pending")
    tier_at_execution: Mapped[str] = mapped_column(String(16), default="premium")
    realized_pnl: Mapped[Optional[float]] = mapped_column(Float)
    realized_pnl_pct: Mapped[Optional[float]] = mapped_column(Float)
    executed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    meta: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)


class BrokerExecution(Base):
    """Provider-neutral, idempotent execution ledger."""

    __tablename__ = "broker_executions"
    __table_args__ = (UniqueConstraint("provider", "idempotency_key", name="uq_broker_execution_provider_key"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    signal_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("signals.signal_id"), index=True)
    provider: Mapped[str] = mapped_column(String(16), index=True, nullable=False)
    # Canonical multi-account ownership. Historical rows may be NULL until
    # reconciled/backfilled, but every new provider-neutral execution should
    # persist the broker connection ID.
    connection_id: Mapped[Optional[str]] = mapped_column(ForeignKey("broker_connections.connection_id"), index=True)
    account_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    provider_order_id: Mapped[Optional[str]] = mapped_column(String(128), index=True)
    provider_client_order_id: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    quantity: Mapped[float] = mapped_column(Float, nullable=False)
    entry_price: Mapped[float] = mapped_column(Float, nullable=False)
    stop_loss: Mapped[float] = mapped_column(Float, nullable=False)
    take_profit: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="reserved", index=True, nullable=False)
    error_code: Mapped[Optional[str]] = mapped_column(String(128))
    realized_pnl_pct: Mapped[Optional[float]] = mapped_column(Float)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, index=True)
    tier_at_execution: Mapped[str] = mapped_column(String(16), default="vip", nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    confirmed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    meta: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)


class PayoutAccountRecord(Base):
    __tablename__ = "payout_accounts"
    __table_args__ = (UniqueConstraint("user_id", "currency", name="uq_payout_account_user_currency"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), default="NGN", nullable=False)
    bank_code: Mapped[str] = mapped_column(String(16), nullable=False)
    bank_name: Mapped[str] = mapped_column(String(128), nullable=False)
    account_number_encrypted: Mapped[str] = mapped_column(String(512), nullable=False)
    account_last4: Mapped[str] = mapped_column(String(4), nullable=False)
    account_name: Mapped[str] = mapped_column(String(160), nullable=False)
    recipient_code_encrypted: Mapped[Optional[str]] = mapped_column(String(512))
    verified: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class PayoutRequestRecord(Base):
    __tablename__ = "payout_requests"
    __table_args__ = (UniqueConstraint("reference", name="uq_payout_request_reference"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    reference: Mapped[str] = mapped_column(String(128), nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    payout_account_id: Mapped[int] = mapped_column(ForeignKey("payout_accounts.id"), nullable=False)
    amount_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), default="NGN", nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="requested", index=True, nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(String(256))
    requested_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    approved_by_telegram_id: Mapped[Optional[int]] = mapped_column(BigInteger)
    approved_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    provider_transfer_code: Mapped[Optional[str]] = mapped_column(String(128), index=True)
    submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    failure_code: Mapped[Optional[str]] = mapped_column(String(128))
    meta: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)


class VIPWaitlist(Base):
    __tablename__ = "vip_waitlist"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True, index=True, nullable=False)
    joined_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    notified_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    invited_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    invite_expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class TradingAccountPolicyRecord(Base):
    """Versioned, per-connected-account hard execution policy."""

    __tablename__ = "trading_account_policies"

    policy_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    connection_id: Mapped[str] = mapped_column(
        ForeignKey("broker_connections.connection_id", ondelete="CASCADE"),
        unique=True,
        index=True,
        nullable=False,
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    policy_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    account_mode: Mapped[str] = mapped_column(String(24), default="DEMO", index=True, nullable=False)
    execution_permission: Mapped[str] = mapped_column(String(32), default="SIGNALS_ONLY", nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="configured", index=True, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), default="USD", nullable=False)
    reset_timezone: Mapped[str] = mapped_column(String(64), default="UTC", nullable=False)
    max_risk_per_trade_pct: Mapped[Any] = mapped_column(Numeric(12, 8), default=0.005, nullable=False)
    max_daily_loss_pct: Mapped[Any] = mapped_column(Numeric(12, 8), default=0.02, nullable=False)
    max_weekly_loss_pct: Mapped[Any] = mapped_column(Numeric(12, 8), default=0.04, nullable=False)
    max_total_drawdown_pct: Mapped[Any] = mapped_column(Numeric(12, 8), default=0.06, nullable=False)
    max_open_positions: Mapped[int] = mapped_column(Integer, default=3, nullable=False)
    max_leverage: Mapped[Any] = mapped_column(Numeric(18, 8), default=1, nullable=False)
    max_spread_bps: Mapped[Any] = mapped_column(Numeric(18, 8), default=50, nullable=False)
    max_slippage_bps: Mapped[Any] = mapped_column(Numeric(18, 8), default=25, nullable=False)
    min_confidence: Mapped[Any] = mapped_column(Numeric(12, 8), default=0, nullable=False)
    min_expected_rr: Mapped[Any] = mapped_column(Numeric(18, 8), default=0, nullable=False)
    safety_buffer_pct: Mapped[Any] = mapped_column(Numeric(12, 8), default=0, nullable=False)
    external_max_daily_loss_pct: Mapped[Optional[Any]] = mapped_column(Numeric(12, 8))
    external_max_weekly_loss_pct: Mapped[Optional[Any]] = mapped_column(Numeric(12, 8))
    external_max_total_drawdown_pct: Mapped[Optional[Any]] = mapped_column(Numeric(12, 8))
    allowed_instruments: Mapped[List[Any]] = mapped_column(JSON, default=list, nullable=False)
    allowed_asset_classes: Mapped[List[Any]] = mapped_column(JSON, default=list, nullable=False)
    allowed_strategies: Mapped[List[Any]] = mapped_column(JSON, default=list, nullable=False)
    trading_windows: Mapped[List[Any]] = mapped_column(JSON, default=list, nullable=False)
    news_trading_allowed: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    weekend_holding_allowed: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    prop_firm: Mapped[Optional[str]] = mapped_column(String(128))
    prop_phase: Mapped[Optional[str]] = mapped_column(String(64))
    prop_rules_version: Mapped[Optional[str]] = mapped_column(String(128))
    external_rules: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    certified_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    certification_ref: Mapped[Optional[str]] = mapped_column(String(160))
    certified_by_user_id: Mapped[Optional[int]] = mapped_column(ForeignKey("users.id", ondelete="SET NULL"))
    certified_by_authority: Mapped[Optional[str]] = mapped_column(String(16))
    frozen_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    frozen_reason: Mapped[Optional[str]] = mapped_column(String(256))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class BrokerReconciliationState(Base):
    """Last broker-vs-SignalRank reconciliation state for one account."""

    __tablename__ = "broker_reconciliation_state"

    connection_id: Mapped[str] = mapped_column(
        ForeignKey("broker_connections.connection_id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    status: Mapped[str] = mapped_column(String(24), default="UNKNOWN", index=True, nullable=False)
    discrepancy_code: Mapped[Optional[str]] = mapped_column(String(128))
    details: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    last_reconciled_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    frozen_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class TradingAccountLedgerEntry(Base):
    """Append-only broker-authoritative financial/trade account ledger."""

    __tablename__ = "trading_account_ledger_entries"
    __table_args__ = (
        UniqueConstraint(
            "connection_id",
            "provider",
            "source_event_id",
            name="uq_trading_account_ledger_provider_event",
        ),
    )

    entry_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    connection_id: Mapped[str] = mapped_column(
        ForeignKey("broker_connections.connection_id", ondelete="RESTRICT"),
        index=True,
        nullable=False,
    )
    provider: Mapped[str] = mapped_column(String(32), nullable=False)
    entry_type: Mapped[str] = mapped_column(String(40), index=True, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), default="USD", nullable=False)
    source_event_id: Mapped[str] = mapped_column(String(160), nullable=False)
    correlation_id: Mapped[Optional[str]] = mapped_column(String(128))
    order_ref: Mapped[Optional[str]] = mapped_column(String(160))
    fill_ref: Mapped[Optional[str]] = mapped_column(String(160))
    position_ref: Mapped[Optional[str]] = mapped_column(String(160))
    amount: Mapped[Optional[Any]] = mapped_column(Numeric(28, 10))
    balance: Mapped[Optional[Any]] = mapped_column(Numeric(28, 10))
    equity: Mapped[Optional[Any]] = mapped_column(Numeric(28, 10))
    margin: Mapped[Optional[Any]] = mapped_column(Numeric(28, 10))
    free_margin: Mapped[Optional[Any]] = mapped_column(Numeric(28, 10))
    realized_pnl: Mapped[Optional[Any]] = mapped_column(Numeric(28, 10))
    unrealized_pnl: Mapped[Optional[Any]] = mapped_column(Numeric(28, 10))
    commission: Mapped[Optional[Any]] = mapped_column(Numeric(28, 10))
    funding: Mapped[Optional[Any]] = mapped_column(Numeric(28, 10))
    swap: Mapped[Optional[Any]] = mapped_column(Numeric(28, 10))
    fees: Mapped[Optional[Any]] = mapped_column(Numeric(28, 10))
    correction_of_entry_id: Mapped[Optional[str]] = mapped_column(
        ForeignKey("trading_account_ledger_entries.entry_id", ondelete="RESTRICT")
    )
    provider_timestamp: Mapped[Optional[datetime]] = mapped_column(DateTime)
    metadata_json: Mapped[Dict[str, Any]] = mapped_column("metadata", JSON, default=dict, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class BrokerExecutionDecision(Base):
    """Append-only explanation/provenance snapshot for one account decision."""

    __tablename__ = "broker_execution_decisions"

    decision_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    connection_id: Mapped[str] = mapped_column(
        ForeignKey("broker_connections.connection_id"), index=True, nullable=False
    )
    signal_id: Mapped[str] = mapped_column(String(36), index=True, nullable=False)
    execution_mode: Mapped[str] = mapped_column(String(24), nullable=False)
    account_mode: Mapped[str] = mapped_column(String(24), nullable=False)
    policy_version: Mapped[int] = mapped_column(Integer, nullable=False)
    decision_status: Mapped[str] = mapped_column(String(24), nullable=False)
    reason_codes: Mapped[List[Any]] = mapped_column(JSON, default=list, nullable=False)
    release_sha: Mapped[Optional[str]] = mapped_column(String(64))
    execution_engine_version: Mapped[Optional[str]] = mapped_column(String(64))
    model_versions: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    strategy_versions: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    market_snapshot: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    risk_snapshot: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    request_snapshot: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    trace_id: Mapped[Optional[str]] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class BrokerConnection(Base):
    """Provider-neutral connected trading account registry.

    Secret material is either encrypted in secret_encrypted or delegated
    to a provider-managed OAuth/configuration flow. Linking never implies
    that automated execution is enabled.
    """

    __tablename__ = "broker_connections"

    connection_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    platform: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    connector: Mapped[str] = mapped_column(String(32), nullable=False)
    broker_name: Mapped[Optional[str]] = mapped_column(String(128))
    account_label: Mapped[Optional[str]] = mapped_column(String(128))
    account_ref: Mapped[Optional[str]] = mapped_column(String(128))
    external_account_id: Mapped[Optional[str]] = mapped_column(String(128))
    environment: Mapped[str] = mapped_column(String(16), default="unknown", nullable=False)
    auth_mode: Mapped[str] = mapped_column(String(32), default="existing", nullable=False)
    secret_encrypted: Mapped[Optional[str]] = mapped_column(Text)
    credential_format: Mapped[str] = mapped_column(String(32), default="none", nullable=False)
    credential_version: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    credential_key_id: Mapped[Optional[str]] = mapped_column(String(64))
    credential_revision: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    credential_rotated_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    server: Mapped[Optional[str]] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(32), default="pending", index=True, nullable=False)
    permissions: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    capabilities: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    execution_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    verified_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    last_health_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    last_error_code: Mapped[Optional[str]] = mapped_column(String(128))
    last_error_message: Mapped[Optional[str]] = mapped_column(String(512))
    meta: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class MT5Credentials(Base):
    __tablename__ = "mt5_credentials"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True, nullable=False)
    mt5_login: Mapped[str] = mapped_column(String(64))
    password_encrypted: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    server: Mapped[str] = mapped_column(String(128))
    metaapi_account_id: Mapped[Optional[str]] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ApiToken(Base):
    __tablename__ = "api_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    token_hash: Mapped[str] = mapped_column(String(128), unique=True)
    token_prefix: Mapped[str] = mapped_column(String(16))
    scope: Mapped[str] = mapped_column(String(32), default="signals:read")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class UserWebhook(Base):
    __tablename__ = "user_webhooks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True, nullable=False)
    webhook_url: Mapped[str] = mapped_column(Text)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    secret_token: Mapped[Optional[str]] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ProcessedWebhookEvent(Base):
    __tablename__ = "processed_webhook_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[str] = mapped_column(String(128), unique=True)
    provider: Mapped[str] = mapped_column(String(32), default="paystack")
    event_type: Mapped[str] = mapped_column(String(64))
    reference: Mapped[Optional[str]] = mapped_column(String(128))
    payload_hash: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True, nullable=False)
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[Optional[str]] = mapped_column(String(512))
    processed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    meta: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)


class PaymentEvent(Base):
    __tablename__ = "payment_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    kind: Mapped[str] = mapped_column(String(32), default="subscription")
    tier: Mapped[Optional[str]] = mapped_column(String(32))
    duration_days: Mapped[Optional[int]] = mapped_column(Integer)
    plan_code: Mapped[Optional[str]] = mapped_column(String(128))
    amount_ngn: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    currency: Mapped[Optional[str]] = mapped_column(String(8))
    paystack_reference: Mapped[str] = mapped_column(String(128), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    meta: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)


class PaymentReceipt(Base):
    """Confirmed-payment receipt; one successful receipt per provider reference."""

    __tablename__ = "payment_receipts"
    __table_args__ = (UniqueConstraint("provider", "payment_reference", name="uq_payment_receipt_provider_reference"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    receipt_number: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    provider: Mapped[str] = mapped_column(String(32), default="paystack")
    payment_reference: Mapped[str] = mapped_column(String(128), nullable=False)
    plan: Mapped[str] = mapped_column(String(64), nullable=False)
    amount: Mapped[float] = mapped_column(Float, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), default="NGN")
    status: Mapped[str] = mapped_column(String(16), default="paid")
    payment_date: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    subscription_start: Mapped[Optional[datetime]] = mapped_column(DateTime)
    subscription_end: Mapped[Optional[datetime]] = mapped_column(DateTime)
    text_body: Mapped[str] = mapped_column(Text, default="")
    html_body: Mapped[Optional[str]] = mapped_column(Text)
    meta: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)


class BotEvent(Base):
    __tablename__ = "bot_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    meta: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)


class RuntimeState(Base):
    __tablename__ = "runtime_state"

    key: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class PaperAccount(Base):
    __tablename__ = "paper_accounts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), unique=True, index=True, nullable=False)
    starting_balance: Mapped[float] = mapped_column(Float, default=10000.0, nullable=False)
    cash_balance: Mapped[float] = mapped_column(Float, default=10000.0, nullable=False)
    realized_pnl: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    currency: Mapped[str] = mapped_column(String(8), default="USD", nullable=False)
    auto_trade_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    risk_pct: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    max_open_positions: Mapped[int] = mapped_column(Integer, default=5, nullable=False)
    min_signal_score: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    spread_bps: Mapped[float] = mapped_column(Float, default=2.0, nullable=False)
    slippage_bps: Mapped[float] = mapped_column(Float, default=2.0, nullable=False)
    fee_bps: Mapped[float] = mapped_column(Float, default=5.0, nullable=False)
    target_mode: Mapped[str] = mapped_column(String(8), default="TP1", nullable=False)
    allowed_directions: Mapped[str] = mapped_column(String(16), default="both", nullable=False)
    allowed_asset_classes: Mapped[List[Any]] = mapped_column(JSON, default=list)
    status: Mapped[str] = mapped_column(String(16), default="active", index=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class PaperPosition(Base):
    __tablename__ = "paper_positions"
    __table_args__ = (UniqueConstraint("user_id", "signal_id", name="uq_paper_position_user_signal"),)

    position_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    account_id: Mapped[int] = mapped_column(ForeignKey("paper_accounts.id"), index=True, nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    signal_id: Mapped[str] = mapped_column(String(36), ForeignKey("signals.signal_id"), index=True, nullable=False)
    delivery_id: Mapped[Optional[int]] = mapped_column(ForeignKey("signal_deliveries.id"), index=True)
    asset: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    asset_class: Mapped[Optional[str]] = mapped_column(String(16), index=True)
    timeframe: Mapped[Optional[str]] = mapped_column(String(8), index=True)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="open", index=True, nullable=False)
    signal_entry: Mapped[float] = mapped_column(Float, nullable=False)
    fill_entry: Mapped[float] = mapped_column(Float, nullable=False)
    current_price: Mapped[float] = mapped_column(Float, nullable=False)
    stop_loss: Mapped[float] = mapped_column(Float, nullable=False)
    take_profits: Mapped[List[Any]] = mapped_column(JSON, default=list)
    target_price: Mapped[Optional[float]] = mapped_column(Float)
    quantity: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    notional: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    reserved_cash: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    entry_fee: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    exit_fee: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    unrealized_pnl: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    realized_pnl: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    r_multiple: Mapped[Optional[float]] = mapped_column(Float)
    opened_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)
    closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, index=True)
    exit_reason: Mapped[Optional[str]] = mapped_column(String(64))
    source: Mapped[str] = mapped_column(String(32), default="delivered_signal", nullable=False)
    meta: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class PaperLedgerEntry(Base):
    __tablename__ = "paper_ledger_entries"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("paper_accounts.id"), index=True, nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    position_id: Mapped[Optional[str]] = mapped_column(String(36), index=True)
    entry_type: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    amount: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    balance_after: Mapped[float] = mapped_column(Float, nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    meta: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True, nullable=False)


class PaperTradeAttempt(Base):
    """Audited paper-candidate decisions; positions contain only real trades."""

    __tablename__ = "paper_trade_attempts"
    __table_args__ = (UniqueConstraint("idempotency_key", name="uq_paper_trade_attempt_key"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    attempt_id: Mapped[str] = mapped_column(String(36), unique=True, default=lambda: str(uuid4()), nullable=False)
    account_id: Mapped[int] = mapped_column(ForeignKey("paper_accounts.id"), index=True, nullable=False)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    signal_id: Mapped[str] = mapped_column(String(36), ForeignKey("signals.signal_id"), index=True, nullable=False)
    delivery_id: Mapped[Optional[int]] = mapped_column(ForeignKey("signal_deliveries.id"), index=True)
    receipt_channel: Mapped[str] = mapped_column(String(16), default="telegram", nullable=False)
    receipt_reference: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    decision: Mapped[str] = mapped_column(String(24), index=True, nullable=False)
    reason: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    retryable: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    attempt_number: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    market_price: Mapped[Optional[float]] = mapped_column(Float)
    available_cash: Mapped[Optional[float]] = mapped_column(Float)
    risk_amount: Mapped[Optional[float]] = mapped_column(Float)
    calculated_quantity: Mapped[Optional[float]] = mapped_column(Float)
    calculated_notional: Mapped[Optional[float]] = mapped_column(Float)
    calculated_fee: Mapped[Optional[float]] = mapped_column(Float)
    required_cash: Mapped[Optional[float]] = mapped_column(Float)
    sizing_policy_version: Mapped[str] = mapped_column(String(64), default="paper-fee-reserve-v2", nullable=False)
    first_attempt_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    last_attempt_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    next_retry_at: Mapped[Optional[datetime]] = mapped_column(DateTime, index=True)
    retry_deadline: Mapped[Optional[datetime]] = mapped_column(DateTime, index=True)
    finalized_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    meta: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class PerformanceLedgerEntry(Base):
    """One canonical proof-backed performance row per user and signal."""

    __tablename__ = "performance_ledger_entries"
    __table_args__ = (
        UniqueConstraint("user_id", "signal_id", "domain", "environment", name="uq_performance_ledger_scope"),
    )

    ledger_id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid4()))
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True, nullable=False)
    signal_id: Mapped[str] = mapped_column(String(36), ForeignKey("signals.signal_id"), index=True, nullable=False)
    delivery_id: Mapped[int] = mapped_column(ForeignKey("signal_deliveries.id"), index=True, nullable=False)
    domain: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    environment: Mapped[str] = mapped_column(String(24), index=True, nullable=False)
    delivery_confirmed_at: Mapped[datetime] = mapped_column(DateTime, index=True, nullable=False)
    asset: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    thesis_fingerprint: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    timeframe: Mapped[str] = mapped_column(String(8), nullable=False)
    direction: Mapped[str] = mapped_column(String(8), nullable=False)
    primary_bucket: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    entry_status: Mapped[str] = mapped_column(String(24), nullable=False)
    highest_tp: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    global_outcome: Mapped[Optional[str]] = mapped_column(String(32))
    user_monitoring_outcome: Mapped[Optional[str]] = mapped_column(String(32))
    final_realized_r: Mapped[Optional[float]] = mapped_column(Float)
    outcome_completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime, index=True)
    outcome_source: Mapped[str] = mapped_column(String(32), nullable=False)
    calculation_policy_version: Mapped[str] = mapped_column(String(64), nullable=False)
    signal_plan_version: Mapped[str] = mapped_column(String(64), nullable=False)
    included: Mapped[bool] = mapped_column(Boolean, default=True, index=True, nullable=False)
    exclusion_reason: Mapped[Optional[str]] = mapped_column(String(128))
    snapshot_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    row_version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    finalized_at: Mapped[Optional[datetime]] = mapped_column(DateTime, index=True)
    corrected_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    corrected_by: Mapped[Optional[str]] = mapped_column(String(128))
    correction_reason: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class PerformanceCorrectionAudit(Base):
    __tablename__ = "performance_correction_audit"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    ledger_id: Mapped[str] = mapped_column(
        ForeignKey("performance_ledger_entries.ledger_id"), index=True, nullable=False
    )
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    before_values: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False)
    after_values: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False)
    tool_version: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class MarketTick(Base):
    __tablename__ = "market_ticks"

    symbol: Mapped[str] = mapped_column(String(32), primary_key=True)
    price: Mapped[float] = mapped_column(Float)
    event_time_ms: Mapped[Optional[int]] = mapped_column(BigInteger)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class MarketCandle(Base):
    __tablename__ = "market_candles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), index=True)
    timeframe: Mapped[str] = mapped_column(String(8), index=True)
    open_time_ms: Mapped[int] = mapped_column(BigInteger, index=True)
    close_time_ms: Mapped[Optional[int]] = mapped_column(BigInteger)
    open: Mapped[float] = mapped_column(Float)
    high: Mapped[float] = mapped_column(Float)
    low: Mapped[float] = mapped_column(Float)
    close: Mapped[float] = mapped_column(Float)
    volume: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    is_final: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ProxyNode(Base):
    __tablename__ = "proxy_nodes"

    id: Mapped[PGUUID] = mapped_column(PGUUID(as_uuid=True), primary_key=True, default=uuid4)
    proxy_url: Mapped[str] = mapped_column(String(512), unique=True, index=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    fail_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_checked: Mapped[Optional[datetime]] = mapped_column(DateTime, default=utcnow)
    latency_ms: Mapped[Optional[float]] = mapped_column(Float)


class AssetLiveMetric(Base):
    __tablename__ = "asset_live_metrics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    asset: Mapped[str] = mapped_column(String(32), index=True)
    expectancy: Mapped[float] = mapped_column(Float)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class StrategyLiveMetric(Base):
    __tablename__ = "strategy_live_metrics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    strategy_name: Mapped[str] = mapped_column(String(64), index=True)
    expectancy: Mapped[float] = mapped_column(Float)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class ManagedAsset(Base):
    __tablename__ = "managed_assets"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    symbol: Mapped[str] = mapped_column(String(32), unique=True)
    asset_type: Mapped[str] = mapped_column(String(16), default="crypto")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    added_by: Mapped[Optional[int]] = mapped_column(BigInteger)
    note: Mapped[Optional[str]] = mapped_column(String(256))
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    last_analyzed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)


class MLShadowPrediction(Base):
    __tablename__ = "ml_shadow_predictions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    signal_id: Mapped[Optional[str]] = mapped_column(String(36), index=True)
    model_name: Mapped[str] = mapped_column(String(128), index=True)
    model_version: Mapped[Optional[str]] = mapped_column(String(64))
    probability: Mapped[float] = mapped_column(Float)
    is_shadow: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    feature_schema_ok: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    meta: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class MLModelArtifact(Base):
    __tablename__ = "ml_model_artifacts"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    model_name: Mapped[str] = mapped_column(String(64), default="primary", index=True, nullable=False)
    model_version: Mapped[str] = mapped_column(String(64), nullable=False)
    feature_schema_version: Mapped[str] = mapped_column(String(64), default="1", nullable=False)
    artifact_hash_sha256: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    payload: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    metrics: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    source_counts: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, index=True, nullable=False)
    trained_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, nullable=False)


class MLRejectedSignal(Base):
    __tablename__ = "ml_rejected_signals"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    signal_id: Mapped[Optional[str]] = mapped_column(String(36), index=True)
    asset: Mapped[str] = mapped_column(String(32), index=True)
    timeframe: Mapped[str] = mapped_column(String(8), index=True)
    direction: Mapped[str] = mapped_column(String(8))
    entry: Mapped[float] = mapped_column(Float)
    stop_loss: Mapped[float] = mapped_column(Float)
    take_profit: Mapped[str] = mapped_column(Text)
    ml_probability: Mapped[float] = mapped_column(Float)
    rejection_reason: Mapped[str] = mapped_column(String(128))
    features: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    actual_outcome: Mapped[Optional[str]] = mapped_column(String(32), index=True)
    outcome_tracked_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class MLPastTrainingData(Base):
    __tablename__ = "ml_past_training_data"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    signal_id: Mapped[str] = mapped_column(String(36), unique=True, index=True)
    asset: Mapped[str] = mapped_column(String(32), index=True)
    timeframe: Mapped[str] = mapped_column(String(8), index=True)
    direction: Mapped[str] = mapped_column(String(8))
    entry: Mapped[float] = mapped_column(Float)
    stop_loss: Mapped[float] = mapped_column(Float)
    take_profit: Mapped[str] = mapped_column(Text)
    rr_estimate: Mapped[Optional[float]] = mapped_column(Float)
    score: Mapped[Optional[float]] = mapped_column(Float)
    strength: Mapped[Optional[float]] = mapped_column(Float)
    regime: Mapped[Optional[str]] = mapped_column(String(32))
    strategy_name: Mapped[Optional[str]] = mapped_column(String(64))
    ml_probability: Mapped[Optional[float]] = mapped_column(Float)
    outcome_status: Mapped[str] = mapped_column(String(16))
    outcome_r_multiple: Mapped[Optional[float]] = mapped_column(Float)
    outcome_percent: Mapped[Optional[float]] = mapped_column(Float)
    outcome_meta: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    provenance_domain: Mapped[str] = mapped_column(String(32), default="legacy_unverified", index=True, nullable=False)
    delivery_proof_backed: Mapped[bool] = mapped_column(Boolean, default=False, index=True, nullable=False)
    persistence_status: Mapped[str] = mapped_column(String(24), default="persisted", nullable=False)
    exclusion_reason: Mapped[Optional[str]] = mapped_column(String(128))
    signal_created_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    outcome_closed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    archived_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AdaptiveStrategySpec(Base):
    __tablename__ = "adaptive_strategy_specs"
    __table_args__ = (UniqueConstraint("strategy_id", "version", name="uq_adaptive_strategy_spec"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    strategy_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    version: Mapped[str] = mapped_column(String(64), nullable=False)
    parent_version: Mapped[Optional[str]] = mapped_column(String(64))
    family: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    creation_source: Mapped[str] = mapped_column(String(32), default="deterministic")
    state: Mapped[str] = mapped_column(String(32), index=True, default="DRAFT")
    spec: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    dataset_version: Mapped[Optional[str]] = mapped_column(String(128))
    feature_version: Mapped[Optional[str]] = mapped_column(String(128))
    approved_by: Mapped[Optional[int]] = mapped_column(BigInteger)
    approved_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    suspension_reason: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AdaptiveAssetProfile(Base):
    __tablename__ = "adaptive_asset_profiles"
    __table_args__ = (UniqueConstraint("asset", "version", name="uq_adaptive_asset_profile_version"),)

    profile_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    asset: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    asset_class: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(32), index=True, default="DRAFT")
    source_scope: Mapped[str] = mapped_column(String(32), default="asset")
    is_current: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    preferred_families: Mapped[List[Any]] = mapped_column(JSON, default=list)
    penalised_families: Mapped[List[Any]] = mapped_column(JSON, default=list)
    disabled_families: Mapped[List[Any]] = mapped_column(JSON, default=list)
    preferred_timeframes: Mapped[List[Any]] = mapped_column(JSON, default=list)
    preferred_sessions: Mapped[List[Any]] = mapped_column(JSON, default=list)
    avoided_sessions: Mapped[List[Any]] = mapped_column(JSON, default=list)
    regime_weights: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    family_weights: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    minimum_confidence: Mapped[float] = mapped_column(Float, default=0.70)
    minimum_reward_risk: Mapped[float] = mapped_column(Float, default=1.5)
    maximum_score_multiplier: Mapped[float] = mapped_column(Float, default=1.15)
    minimum_score_multiplier: Mapped[float] = mapped_column(Float, default=0.85)
    data_sufficiency_score: Mapped[float] = mapped_column(Float, default=0.0)
    sample_size: Mapped[int] = mapped_column(Integer, default=0)
    parent_profile_id: Mapped[Optional[str]] = mapped_column(String(128))
    rollback_profile_id: Mapped[Optional[str]] = mapped_column(String(128))
    metadata_json: Mapped[Dict[str, Any]] = mapped_column("metadata", JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AdaptiveSignalEvidence(Base):
    __tablename__ = "adaptive_signal_evidence"
    __table_args__ = (UniqueConstraint("signal_id", "duplicate_fingerprint", name="uq_adaptive_signal_evidence"),
                     Index("ix_adaptive_evidence_profile_signal", "profile_id", "signal_id"))

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    signal_id: Mapped[str] = mapped_column(String(36), ForeignKey("signals.signal_id"), index=True, nullable=False)
    asset: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), index=True, nullable=False)
    strategy_id: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    strategy_version: Mapped[str] = mapped_column(String(64), nullable=False)
    family: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    direction: Mapped[str] = mapped_column(String(16), nullable=False)
    setup_type: Mapped[str] = mapped_column(String(128), nullable=False)
    confidence: Mapped[float] = mapped_column(Float, nullable=False)
    raw_score: Mapped[float] = mapped_column(Float, nullable=False)
    evidence_quality: Mapped[str] = mapped_column(String(24), default="genuine")
    profile_id: Mapped[Optional[str]] = mapped_column(String(128), index=True)
    profile_version: Mapped[Optional[int]] = mapped_column(Integer)
    regime: Mapped[Optional[str]] = mapped_column(String(32), index=True)
    data_quality: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    evidence: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    conflicts: Mapped[List[Any]] = mapped_column(JSON, default=list)
    duplicate_fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AdaptiveSignalSequence(Base):
    __tablename__ = "adaptive_signal_sequences"
    __table_args__ = (
        UniqueConstraint(
            "signal_id", "timeframe", "evidence_stage", "sequence_hash", name="uq_adaptive_signal_sequence"
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    signal_id: Mapped[str] = mapped_column(String(36), ForeignKey("signals.signal_id"), index=True, nullable=False)
    asset: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    timeframe: Mapped[str] = mapped_column(String(8), index=True, nullable=False)
    sequence_hash: Mapped[str] = mapped_column(String(64), index=True, nullable=False)
    candle_count: Mapped[int] = mapped_column(Integer, nullable=False)
    start_time_ms: Mapped[Optional[int]] = mapped_column(BigInteger)
    end_time_ms: Mapped[Optional[int]] = mapped_column(BigInteger)
    provider: Mapped[Optional[str]] = mapped_column(String(64))
    evidence_stage: Mapped[str] = mapped_column(String(24), default="pre_signal")
    summary: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AdaptiveDatasetVersion(Base):
    __tablename__ = "adaptive_dataset_versions"

    dataset_version: Mapped[str] = mapped_column(String(128), primary_key=True)
    content_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    row_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    first_decision_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    last_decision_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    evidence_categories: Mapped[List[Any]] = mapped_column(JSON, default=list)
    assets: Mapped[List[Any]] = mapped_column(JSON, default=list)
    sequence_coverage: Mapped[float] = mapped_column(Float, default=0.0)
    manifest: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AdaptiveFeatureVersion(Base):
    __tablename__ = "adaptive_feature_versions"

    feature_version: Mapped[str] = mapped_column(String(128), primary_key=True)
    content_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    component_versions: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    feature_schema: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class AdaptiveWalkForwardRun(Base):
    __tablename__ = "adaptive_walk_forward_runs"

    run_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    profile_id: Mapped[Optional[str]] = mapped_column(String(128), index=True)
    dataset_version: Mapped[str] = mapped_column(String(128), index=True, nullable=False)
    feature_version: Mapped[str] = mapped_column(String(128), nullable=False)
    status: Mapped[str] = mapped_column(String(32), index=True, nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    config: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    metrics: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    folds: Mapped[List[Any]] = mapped_column(JSON, default=list)
    error: Mapped[Optional[str]] = mapped_column(Text)


class Trade(Base):
    __tablename__ = "trades"

    trade_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    signal_id: Mapped[Optional[str]] = mapped_column(String(36), ForeignKey("signals.signal_id"))
    symbol: Mapped[str] = mapped_column(String(32))
    direction: Mapped[str] = mapped_column(String(8))
    entry_price: Mapped[float] = mapped_column(Float)
    entry_time: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    position_size: Mapped[float] = mapped_column(Float)
    stop_loss: Mapped[float] = mapped_column(Float)
    take_profit: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(16), default="open")
    exit_price: Mapped[Optional[float]] = mapped_column(Float)
    exit_time: Mapped[Optional[datetime]] = mapped_column(DateTime)
    exit_reason: Mapped[Optional[str]] = mapped_column(String(64))
    pnl: Mapped[Optional[float]] = mapped_column(Float)
    pnl_pct: Mapped[Optional[float]] = mapped_column(Float)
    max_drawdown: Mapped[Optional[float]] = mapped_column(Float)
    max_profit: Mapped[Optional[float]] = mapped_column(Float)
    # MFE = Maximum Favorable Excursion (how far into profit before closing)
    mfe_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # MAE = Maximum Adverse Excursion (how far into loss before closing)
    mae_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    partial_exits: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    max_risk_pct: Mapped[float] = mapped_column(Float, default=5.0, nullable=False)
    atr: Mapped[Optional[float]] = mapped_column(Float)
    trade_metadata: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class OutcomeNotification(Base):
    __tablename__ = "outcome_notifications"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    outcome_id: Mapped[int] = mapped_column(ForeignKey("outcomes.id"), index=True, nullable=False)
    signal_id: Mapped[str] = mapped_column(String(36), ForeignKey("signals.signal_id"), index=True, nullable=False)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, index=True, nullable=False)
    tier_at_send: Mapped[str] = mapped_column(String(16), default="free")
    outcome_status: Mapped[str] = mapped_column(String(16), index=True)
    stage_rank: Mapped[int] = mapped_column(Integer, default=0, nullable=False, index=True)
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    delivery_state: Mapped[str] = mapped_column(String(16), default="pending")
    attempt_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_attempt_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    delivered_at: Mapped[Optional[datetime]] = mapped_column(DateTime)
    last_error: Mapped[Optional[str]] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class DecisionLog(Base):
    __tablename__ = "decision_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    signal_id: Mapped[Optional[str]] = mapped_column(String(36), index=True)
    asset: Mapped[Optional[str]] = mapped_column(String(32), index=True)
    timeframe: Mapped[Optional[str]] = mapped_column(String(8), index=True)
    decision: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(Text)
    meta: Mapped[Dict[str, Any]] = mapped_column(JSON, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
