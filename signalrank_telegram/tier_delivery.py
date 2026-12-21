"""Tier-based signal delivery and routing manager.

Implements the GOLDEN RULE:
- VIP gets LESS noise, not more signals
- Premium gets MORE opportunity
- Free gets PROOF (attract users)
- Admin receives all signals
"""

import logging
import os
from typing import Dict, List, Optional
from datetime import datetime, timedelta, timezone
from sqlalchemy import select, func
from signalrank_telegram.formatter import (
    format_signal, format_signal_update_tp_hit,
    format_signal_no_trade_alert
)
from core.tier_policy import evaluate_feature_access, get_entitlements, normalize_tier

logger = logging.getLogger(__name__)



def recovery_delivery_allowed(
    signal: Dict,
    user_tier: str | None,
    telegram_user_id: Optional[int] = None,
) -> bool:
    """Fail closed for uncertified ML-recovery delivery audiences.

    Recovery signals are paper/observation evidence, not certified normal
    signals. By default they may be shown only to configured owner/admin users.
    Operators may explicitly widen this to all tiers after forward evidence with
    ML_RECOVERY_DELIVERY_AUDIENCE=all.
    """
    if not bool((signal or {}).get("ml_recovery_mode")):
        return True
    if str((signal or {}).get("ml_recovery_reason") or "") in {"ml_advisory_mode", "segment_evidence_override"}:
        # Owner decision (2 Nov): with the ML model advisory these are the normal
        # signal flow, delivered to every tier marked PAPER ONLY. Same for setups
        # passed on their class's tracked evidence (owner, 21 Dec 2026).
        return True
    mode = str(os.getenv("ML_RECOVERY_DELIVERY_AUDIENCE") or "owner_admin").strip().lower()
    if mode in {"all", "public"}:
        return True
    tier = normalize_tier(user_tier).value
    if tier in {"OWNER", "ADMIN"}:
        return True
    if telegram_user_id is not None:
        try:
            from config import ADMIN_IDS, OWNER_IDS
            operators = {int(value) for value in (OWNER_IDS or set())} | {
                int(value) for value in (ADMIN_IDS or set())
            }
            if int(telegram_user_id) in operators:
                return True
        except Exception:
            pass
    return False


def operator_recovery_observation(
    signal: Dict,
    user_tier: str | None,
    telegram_user_id: Optional[int] = None,
) -> bool:
    """Return True only for an actual operator receiving a PAPER/QA recovery signal.

    This is intentionally narrower than recovery_delivery_allowed. If an
    operator later widens ML_RECOVERY_DELIVERY_AUDIENCE=all, normal users still
    keep their profile/preferences filters. Only OWNER/ADMIN authority or an
    explicitly configured operator Telegram ID gets the QA-observation bypass.
    """
    if not bool((signal or {}).get("ml_recovery_mode")):
        return False
    tier = normalize_tier(user_tier).value
    if tier in {"OWNER", "ADMIN"}:
        return True
    if telegram_user_id is not None:
        try:
            from config import ADMIN_IDS, OWNER_IDS
            operators = {int(value) for value in (OWNER_IDS or set())} | {
                int(value) for value in (ADMIN_IDS or set())
            }
            return int(telegram_user_id) in operators
        except Exception:
            return False
    return False

class TierDeliveryManager:
    """
    Manages signal delivery based on user tier.

    GOLDEN RULE:
        - VIP gets LESS noise, not more signals (highest quality, most detail)
        - Premium gets MORE opportunity (medium+ quality, more signals)
        - Free gets PROOF (only best signals, attract users)
        - Admin receives all signals

    All delivery and formatting must use should_send_signal and format_for_delivery for:
        - Per-tier quality gates
        - Daily limits (DB-backed)
        - Persistent, idempotent delivery tracking (DB/Redis)
        - Retry-safe: duplicate sends are deduped at DB and memory level
        - Tier-appropriate message formatting (see formatter.py)
    """
    def __init__(self):
        """Initialize delivery manager."""
        self.delivery_log = []
    def should_send_signal(self, user_tier: str, score: float, user_id: Optional[str | int] = None, session=None) -> bool:
        """Check score eligibility for this tier.

        Daily limits are enforced by dispatch callers against Postgres delivery
        history so runtime memory usage stays low on constrained hosts.
        """
        import logging
        from core.signal_quality_gate import meets_tier_score

        policy = get_entitlements(user_tier)
        min_score = policy.minimum_signal_score
        if not meets_tier_score(score, min_score):
            if user_id is not None:
                logging.debug(f"[delivery] User {user_id} ({policy.tier.value}) score {score} < {min_score}, not eligible.")
            return False
        
        return True

    def asset_class_allowed(self, user_tier: str, signal: Dict) -> bool:
        """Whether the tier's plan covers this signal's asset class (QA 21 Dec 2026).

        The website already refused, e.g., stock signals for FREE (crypto and FX only), but
        Telegram dispatch checked only the score, so paid classes reached free users there.
        An unknown class is allowed, as on the website.
        """
        try:
            from services.platform.signal_delivery import _normalized_asset_class

            klass = _normalized_asset_class(dict(signal or {}))
        except Exception:
            return True
        if not klass:
            return True
        return klass in set(get_entitlements(user_tier).allowed_asset_classes)

    async def should_send_signal_async(self, user_tier: str, score: float, user_id: Optional[str | int] = None, session=None) -> bool:
        """Async variant of should_send_signal for async contexts."""
        import logging
        from core.signal_quality_gate import meets_tier_score

        policy = get_entitlements(user_tier)
        min_score = policy.minimum_signal_score
        if not meets_tier_score(score, min_score):
            if user_id is not None:
                logging.debug(f"[delivery] User {user_id} ({policy.tier.value}) score {score} < {min_score}, not eligible.")
            return False
        
        return True
    
    def format_for_delivery(self, signal: Dict, user_tier: str) -> Optional[str]:
        """Format signal for specific tier.
        
        Args:
            signal: Signal dict
            user_tier: User's subscription tier
        
        Returns:
            Formatted message string or None if filtered
        """
        # Check paper-recovery audience before normal quality/tier formatting.
        if not recovery_delivery_allowed(signal, user_tier):
            return None
        score = float(signal.get('score', 0) or 0)
        if not self.should_send_signal(user_tier, score):
            return None
        
        # Format for tier
        return format_signal(signal, user_tier=user_tier)
    
    def get_users_for_signal(self, signal: Dict, signal_id: str, session=None) -> Dict[str, List[int]]:
        """
        Determine which users should receive this signal.
        
        Uses SignalDistributor to:
        - Prevent duplicate delivery (never same user+signal twice)
        - Respect daily limits per tier
        - Rate-limit per cycle (don't exhaust daily limit in one cycle)
        - Random sampling with even distribution
        
        Args:
            signal: Signal dict with 'score' field
            signal_id: Signal ID
            session: DB session for queries
        
        Returns:
            Dict mapping tier -> list of user_ids to send to
            Example: {'free': [u1, u2], 'premium': [u3, u4], 'vip': [u5], 'admin': [u6]}
        """
        if session is None:
            raise RuntimeError(
                "get_users_for_signal requires a synchronous SQLAlchemy session. "
                "Use get_users_for_signal_managed() when no session is available."
            )
        
        from signalrank_telegram.signal_distribution import SignalDistributor
        
        distributor = SignalDistributor(session)
        recipients = distributor.sample_users_for_signal(signal, signal_id)
        if bool(signal.get("ml_recovery_mode")):
            recipients = {
                tier: (users if recovery_delivery_allowed(signal, tier) else [])
                for tier, users in recipients.items()
            }
        return recipients

    async def get_users_for_signal_managed(self, signal: Dict, signal_id: str) -> Dict[str, List[int]]:
        """Open and close a short-lived sync session for recipient sampling.

        The distributor uses synchronous ORM queries. Keeping this helper
        explicit prevents accidental async-session misuse in Telegram workers.
        """
        from db.session import get_sync_session

        session = get_sync_session()
        try:
            return self.get_users_for_signal(signal, signal_id, session=session)
        finally:
            try:
                session.close()
            except Exception:
                logger.debug("[delivery] failed to close managed sync session", exc_info=True)
    
    def create_update_alert(self, signal: Dict, tp_number: int, user_tier: str) -> Optional[str]:
        """Create TP HIT update alert.
        
        Args:
            signal: Signal dict
            tp_number: Which TP was hit (1, 2, or 3)
            user_tier: User's tier
        
        Returns:
            Formatted update message or None
        """
        if not evaluate_feature_access(user_tier, "lifecycle_updates").allowed:
            return None
        
        return format_signal_update_tp_hit(signal, tp_number)
    
    def create_no_trade_alert(self, user_tier: str) -> Optional[str]:
        """Create NO-TRADE alert (VIP only).
        
        Args:
            user_tier: User's tier
        
        Returns:
            Formatted no-trade alert or None
        """
        if not evaluate_feature_access(user_tier, "advanced_provenance").allowed:
            return None
        
        return format_signal_no_trade_alert()
    
    def get_tier_features(self, tier: str) -> Dict:
        """Project legacy feature labels from the canonical tier policy.
        
        Args:
            tier: User tier (free, premium, vip, admin)
        
        Returns:
            Dict of features for this tier
        """
        policy = get_entitlements(tier)
        return {
            "signals_per_day": str(policy.daily_signal_limit),
            "min_score": int(policy.minimum_signal_score),
            "multiple_tps": policy.max_tp_levels > 1,
            "confidence_percent": policy.has("exact_levels"),
            "validity_window": policy.has("exact_levels"),
            "updates": policy.has("lifecycle_updates"),
            "session_tag": policy.has("detailed_provenance"),
            "market_regime": policy.has("detailed_provenance"),
            "confluence_breakdown": policy.has("advanced_provenance"),
            "invalidation_levels": policy.has("advanced_provenance"),
            "no_trade_alerts": policy.has("advanced_provenance"),
            "performance_stats": policy.has("performance_analytics"),
            "priority_delivery": policy.has("priority_delivery"),
            "admin_info": policy.has("internal_operations"),
        }


    def get_max_tp_level_for_tier(self, tier: str) -> int:
        """Get maximum TP level user should see per tier.
        
        Args:
            tier: User tier (free, premium, vip, admin, owner)
        
        Returns:
            Max TP level (1 for FREE, 2 for PREMIUM, 3 for VIP/ADMIN/OWNER)
        """
        return get_entitlements(tier).max_tp_levels
    
    def should_show_upgrade_prompt(self, user_tier: str, signal: Dict, signal_count_today: int) -> bool:
        """Determine if FREE user should see upgrade prompt.
        
        Strategic: show on high-quality signals and every 3rd signal.
        
        Args:
            user_tier: User's tier
            signal: Signal dict
            signal_count_today: How many signals sent to user today
        
        Returns:
            True if should show prompt
        """
        from core.tier_constants import UPGRADE_PROMPT_FREQUENCY_INT
        
        if normalize_tier(user_tier).value != "FREE":
            return False
        
        score = float(signal.get('score', 0) or 0)
        
        # Show on every 3rd signal OR on high-quality signals (score >= 90)
        show_by_count = (signal_count_today + 1) % UPGRADE_PROMPT_FREQUENCY_INT == 0
        show_by_quality = score >= 90
        
        return show_by_count or show_by_quality
    
    def can_record_sl_outcome(
        self,
        signal_id: str,
        has_tp_been_hit: bool
    ) -> bool:
        """Check if SL outcome can be recorded for a signal.
        
        Once TP is hit, SL cannot be recorded (user closed position at TP).
        
        Args:
            signal_id: Signal ID
            has_tp_been_hit: Whether any TP (TP1/TP2/TP3) has been hit
        
        Returns:
            True if SL outcome can be recorded
        """
        return not has_tp_been_hit
    
    def format_outcome_for_tier(
        self,
        signal_id: str,
        outcome_type: str,  # 'tp1', 'tp2', 'tp3', 'sl'
        tp_count: Optional[int] = None,  # How many TPs hit so far (1, 2, 3)
        user_tier: str = 'free'
    ) -> Optional[str]:
        """Format outcome notification per tier.
        
        Args:
            signal_id: Signal ID
            outcome_type: Type of outcome (tp1, tp2, tp3, sl)
            tp_count: Number of TPs hit (for showing progress like '2/3 TP')
            user_tier: User's tier
        
        Returns:
            Formatted message or None if tier shouldn't see this outcome
        """
        max_tp = self.get_max_tp_level_for_tier(user_tier)
        
        # Format based on tier
        tier_lower = normalize_tier(user_tier).value.lower()
        
        if outcome_type.startswith('tp'):
            tp_num = int(outcome_type[2])  # tp1 -> 1, tp2 -> 2, tp3 -> 3
            if tp_num > max_tp:
                return None
            progress = f"{tp_count}" if tp_count else "?"
            msg = f"✅ Signal {signal_id[:8]}: TP{tp_num} hit ({progress}/{max_tp})"
            if tier_lower == 'free':
                msg += "\n💡 Premium adds the complete two-target workflow"
            
            return msg
        
        elif outcome_type == 'sl':
            if tier_lower == 'free':
                msg = f"❌ Signal {signal_id[:8]}: SL hit\n💡 Upgrade to Premium for better signals"
            else:
                msg = f"❌ Signal {signal_id[:8]}: Stop Loss hit"
            return msg
        
        return None
    
    def log_delivery(self, signal_id: str, user_id: str, tier: str, delivered: bool, reason: str = ''):
        """Log signal delivery for tracking.
        
        Args:
            signal_id: Signal ID
            user_id: User ID
            tier: User tier
            delivered: Whether signal was delivered
            reason: Reason if not delivered
        """
        self.delivery_log.append({
            'timestamp': datetime.now(timezone.utc),
            'signal_id': signal_id,
            'user_id': user_id,
            'tier': tier,
            'delivered': delivered,
            'reason': reason,
        })
    
    def get_delivery_stats(self, days: int = 7) -> Dict:
        """Get delivery statistics.
        
        Args:
            days: Number of days to analyze
        
        Returns:
            Dict with delivery stats
        """
        cutoff = datetime.now(timezone.utc) - timedelta(days=days)
        recent_logs = [log for log in self.delivery_log if log['timestamp'] >= cutoff]
        
        stats = {
            'total_attempts': len(recent_logs),
            'total_delivered': sum(1 for log in recent_logs if log['delivered']),
            'by_tier': {},
            'filter_reasons': {},
        }
        
        for log in recent_logs:
            tier = log['tier']
            if tier not in stats['by_tier']:
                stats['by_tier'][tier] = {'delivered': 0, 'filtered': 0}
            
            if log['delivered']:
                stats['by_tier'][tier]['delivered'] += 1
            else:
                stats['by_tier'][tier]['filtered'] += 1
                reason = log['reason']
                stats['filter_reasons'][reason] = stats['filter_reasons'].get(reason, 0) + 1
        
        return stats

# Daily quota enforcement for every tier.
async def check_and_enforce_daily_limit(session, user_id: int, user_tier: str) -> bool:
    """
    Check if user has reached their daily signal limit.
    Returns True if allowed to receive signal.
    Returns False if the canonical tier quota is reached.
    """
    policy = get_entitlements(user_tier)
    
    now = datetime.now(timezone.utc)
    start_of_day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    
    try:
        # Count signals delivered to this user today
        from db.models import SignalDelivery
        query = select(func.count()).select_from(SignalDelivery).where(
            SignalDelivery.user_id == user_id,
            SignalDelivery.delivered_at >= start_of_day,
            SignalDelivery.sent_ok == True
        )
        result = await session.execute(query)
        signals_sent_today = result.scalar() or 0
    except Exception as e:
        logger.warning(f"[delivery] Failed to count signals for user {user_id}: {e}")
        signals_sent_today = 0
    
    daily_limit = policy.daily_signal_limit
    
    if signals_sent_today >= daily_limit:
        logger.info(f"[delivery] User {user_id} hit daily limit ({signals_sent_today}/{daily_limit})")
        return False
    
    return True


def get_paywall_upsell_message() -> str:
    """Get the paywall upsell message for FREE users who hit their daily limit."""
    return (
        "🛑 <b>Daily Limit Reached</b>\n\n"
        f"You've received your {get_entitlements('free').daily_signal_limit} free educational previews today.\n\n"
        "<b>Why upgrade to Premium?</b>\n"
        "✅ Higher, explicit daily quota\n"
        "✅ Complete entry, stop-loss, and TP1/TP2 context\n"
        "✅ Paper-trading, lifecycle updates, and deeper analytics\n"
        "✅ The same freshness and risk gates on every tier\n\n"
        "<i>Compare plans with /upgrade. No guaranteed returns.</i>"
    )


# Global instance
_delivery_manager = TierDeliveryManager()

def get_delivery_manager() -> TierDeliveryManager:
    """Get global delivery manager instance."""
    return _delivery_manager
