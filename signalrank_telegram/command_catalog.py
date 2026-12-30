"""Canonical launch command catalogue.

Only commands that provide a meaningful user action are exposed in Telegram's
command menu and /help. Compatibility handlers may remain registered but are
intentionally hidden until they have a launch-grade product surface.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from core.tier_policy import tier_rank


@dataclass(frozen=True)
class CommandSpec:
    name: str
    description: str
    tier: str = "FREE"
    section: str = "Core"
    botfather: bool = True


COMMANDS: tuple[CommandSpec, ...] = (
    # Free / public
    CommandSpec("start", "Start the bot and accept the risk terms", "FREE", "Getting started"),
    CommandSpec("help", "Show commands available for your account", "FREE", "Getting started"),
    CommandSpec("about", "Platform features and your verified signal totals", "FREE", "Getting started"),
    CommandSpec("status", "Subscription, tier, and account status", "FREE", "Account"),
    CommandSpec("account", "Open your account controls", "FREE", "Account"),
    CommandSpec("app", "Open or activate your unified web and mobile account", "FREE", "Account"),
    CommandSpec("login_code", "Generate a one-time app activation code", "FREE", "Account"),
    CommandSpec("link", "Link an app-created account to Telegram", "FREE", "Account"),
    CommandSpec("devices", "Review signed-in application sessions", "FREE", "Account"),
    CommandSpec("security", "Review account security guidance", "FREE", "Account"),
    CommandSpec("privacy", "Deletion review status; export and delete on the web", "FREE", "Account"),
    CommandSpec("pricing", "View current plans and prices", "FREE", "Account"),
    CommandSpec("upgrade", "Subscribe or change plan", "FREE", "Account"),
    CommandSpec("tiers", "Compare Free, Premium, and VIP access", "FREE", "Account"),
    CommandSpec("signals", "Show signals confirmed for your tier", "FREE", "Signals"),
    CommandSpec("signal", "Open one signal by its reference", "FREE", "Signals"),
    CommandSpec("outcome", "Check a delivered signal outcome", "FREE", "Signals"),
    CommandSpec("trend", "Crypto Trend: the paper model portfolio and its live record", "FREE", "Signals"),
    CommandSpec("proof", "View verified completed outcomes", "FREE", "Signals"),
    CommandSpec("liveprice", "Fetch the current price of an asset", "FREE", "Market"),
    CommandSpec("market", "View the current multi-asset market overview", "FREE", "Market"),
    CommandSpec("profile", "Choose scalp, day, swing, or position style", "FREE", "Preferences"),
    CommandSpec("paper_balance", "View or initialize your virtual balance", "FREE", "Paper trading"),
    CommandSpec("paper_positions", "View open automatic paper positions", "FREE", "Paper trading"),
    CommandSpec("paper_history", "View completed and skipped paper trades", "FREE", "Paper trading"),
    CommandSpec("paper_performance", "View paper-only performance statistics", "FREE", "Paper trading"),
    CommandSpec("paper_settings", "Control automatic paper entries and risk", "FREE", "Paper trading"),
    CommandSpec("paper_close_all", "Close all virtual positions with confirmation", "FREE", "Paper trading"),
    CommandSpec("paper_reset", "Reset paper history with explicit confirmation", "FREE", "Paper trading"),
    CommandSpec("watchlist", "Your watchlists, shared with the web app", "FREE", "Workspace"),
    CommandSpec("journal", "Your private trade journal, shared with the web app", "FREE", "Workspace"),
    CommandSpec("invite", "Get your referral link", "FREE", "Referrals"),
    CommandSpec("referral_leaderboard", "View the referral leaderboard", "FREE", "Referrals"),
    CommandSpec("referral_rewards", "View your referral rewards", "FREE", "Referrals"),
    CommandSpec("support", "Contact support and report a problem", "FREE", "Support"),
    CommandSpec("faq", "Read common product questions", "FREE", "Support"),
    CommandSpec("track_record", "Every delivered signal's result, misses included", "FREE", "Analytics"),
    CommandSpec("check_trade", "Check a trade you plan to take: chance, risks, order type", "FREE", "Analytics"),
    CommandSpec("my_ideas", "Your analysed trade ideas and how they ended", "FREE", "Analytics"),
    CommandSpec("size", "Position size for the risk you choose", "FREE", "Analytics"),
    CommandSpec("news", "SEC filings and tagged headlines for a US stock", "FREE", "Analytics"),
    CommandSpec("lessons", "What the bot has learned from every resolved trade", "FREE", "Analytics"),
    CommandSpec("why", "Why a signal worked or failed, and what to change next time", "FREE", "Analytics"),
    CommandSpec("disclaimer", "Read the financial-risk disclaimer", "FREE", "Support"),
    CommandSpec("myid", "Show your Telegram ID and tier", "FREE", "Support"),
    CommandSpec("language", "Change notification language", "FREE", "Preferences"),
    CommandSpec("timezone", "Set the timezone used for signal times", "FREE", "Preferences"),
    CommandSpec("settings", "Review account and timezone preferences", "FREE", "Preferences"),
    # Premium
    CommandSpec("performance", "Delivered-signal performance with provenance", "PREMIUM", "Analytics"),
    CommandSpec("stats", "Win rate, R multiples, and sample size", "PREMIUM", "Analytics"),
    CommandSpec("history", "View your delivered signal history", "PREMIUM", "Analytics"),
    CommandSpec("dashboard", "Open your analytics dashboard", "PREMIUM", "Analytics"),
    CommandSpec("portfolio", "View active signals and exposure", "PREMIUM", "Analytics"),
    CommandSpec("mission", "Open Signal Mission Control", "PREMIUM", "Analytics"),
    CommandSpec("quality", "Why signals were issued or rejected, by strategy and asset", "PREMIUM", "Analytics"),
    CommandSpec("risk", "View or update risk guidance", "PREMIUM", "Preferences"),
    CommandSpec("alerts", "Configure TP, SL, and quiet-hour alerts", "PREMIUM", "Preferences"),
    CommandSpec("filter", "Set score, R/R, asset, and regime filters", "PREMIUM", "Preferences"),
    CommandSpec("notify", "Choose notification assets and timeframes", "PREMIUM", "Preferences"),
    CommandSpec("analyze", "Request an on-demand asset analysis", "PREMIUM", "Market"),
    CommandSpec("feedback", "Rate a signal or report an incorrect outcome", "PREMIUM", "Support"),
    CommandSpec("execution", "Choose manual or eligible automatic execution", "PREMIUM", "Broker"),
    CommandSpec("connect_broker", "Start secure MT5/MetaApi connection setup", "PREMIUM", "Broker"),
    CommandSpec("mt5_link", "Link or replace your MT5/MetaApi account", "PREMIUM", "Broker"),
    CommandSpec("mt5_status", "Check broker readiness and execution preflight", "PREMIUM", "Broker"),
    CommandSpec("verifybroker", "Read-only verification of your linked broker account", "PREMIUM", "Broker"),
    CommandSpec("setlot", "Set the fixed lot used by eligible execution", "PREMIUM", "Broker"),
    CommandSpec("mystats", "View broker execution statistics", "PREMIUM", "Broker"),
    CommandSpec("referral", "View your referral code and statistics", "PREMIUM", "Referrals"),
    CommandSpec("cancel", "Turn off subscription auto-renewal", "PREMIUM", "Account"),
    CommandSpec("apikey", "View your API keys and webhooks (manage on the web)", "PREMIUM", "Account"),
    # VIP
    CommandSpec("simulate", "Simulate using your confirmed delivered outcomes", "VIP", "VIP analytics"),
    CommandSpec("setrisk", "Set the execution preflight risk percentage", "VIP", "VIP controls"),
    CommandSpec("elite", "View VIP high-conviction signals", "VIP", "VIP signals"),
    CommandSpec("early", "View eligible early-access alerts", "VIP", "VIP signals"),
    CommandSpec("report", "Generate the detailed performance report", "VIP", "VIP analytics"),
    # Admin
    CommandSpec("admin", "Open the audited admin dashboard", "ADMIN", "Admin"),
    CommandSpec("admin_broadcast", "Send an audited platform announcement", "ADMIN", "Admin"),
    CommandSpec("force_market_scan", "Request one controlled market scan", "ADMIN", "Admin"),
    CommandSpec("force_signal", "Generate a controlled diagnostic signal", "ADMIN", "Admin"),
    CommandSpec("ai", "Run the configured AI review diagnostics", "ADMIN", "Admin"),
    CommandSpec("ai_review", "Inspect the current AI review pipeline", "ADMIN", "Admin"),
    CommandSpec("ai_improve", "Generate one governed improvement proposal", "ADMIN", "Admin"),
    CommandSpec("qa_report", "Run the deployment QA report", "ADMIN", "Admin"),
    CommandSpec("selfcheck", "Run internal command and callback checks", "ADMIN", "Admin"),
    CommandSpec("ops_health", "View operational health and queues", "ADMIN", "Admin"),
    CommandSpec("system", "View system runtime health", "ADMIN", "Admin"),
    CommandSpec("db_health", "View database health and admission pressure", "ADMIN", "Admin"),
    CommandSpec("engine_debug", "Inspect the signal engine pipeline", "ADMIN", "Admin"),
    CommandSpec("assets", "Inspect enabled assets and capabilities", "ADMIN", "Admin"),
    CommandSpec("release_guard", "Check launch safety gates", "ADMIN", "Admin"),
    CommandSpec("account_merges", "Review pending Telegram/web account merges", "ADMIN", "Admin"),
    CommandSpec("adaptive_status", "Inspect adaptive profiles and lifecycle", "ADMIN", "Adaptive"),
    CommandSpec("research", "Inspect immutable trials and validation evidence", "ADMIN", "Adaptive"),
    CommandSpec("adaptive_pause", "Pause adaptive learning and weighting", "ADMIN", "Adaptive"),
    CommandSpec("adaptive_resume", "Resume adaptive learning", "ADMIN", "Adaptive"),
    CommandSpec("adaptive_promote", "Promote an evidence-qualified profile", "ADMIN", "Adaptive"),
    CommandSpec("adaptive_suspend", "Suspend an adaptive profile", "ADMIN", "Adaptive"),
    CommandSpec("adaptive_rollback", "Restore an asset rollback profile", "ADMIN", "Adaptive"),
    # Owner
    CommandSpec("dev_pause", "Pause the signal engine", "OWNER", "Owner"),
    CommandSpec("dev_resume", "Resume the signal engine", "OWNER", "Owner"),
    CommandSpec("owner_users", "View registered users and tier counts", "OWNER", "Owner"),
    CommandSpec("owner_revenue", "View verified subscription revenue", "OWNER", "Owner"),
    CommandSpec("version", "Show the deployed build fingerprint", "OWNER", "Owner"),
    CommandSpec("provider_status", "View provider circuits and freshness", "OWNER", "Owner"),
    CommandSpec("ai_status", "View AI routing, models, budget, and circuit state", "OWNER", "Owner"),
    CommandSpec("ai_test", "Verify the AI backend connection", "OWNER", "Owner"),
    CommandSpec("broadcast", "Send an owner announcement", "OWNER", "Owner"),
    CommandSpec("performance_rebuild", "Run bounded performance projection rebuild", "OWNER", "Owner"),
    CommandSpec("stale_tick_relabel", "Review and apply the stale-tick shadow label correction", "OWNER", "Owner"),
    CommandSpec("delivery_latency", "Where signal delivery time goes, by class and timeframe", "OWNER", "Owner"),
    CommandSpec("funnel", "Why signals are or are not sent, per market, and how refused setups turned out", "OWNER", "Owner"),
    CommandSpec("verify_email_campaign", "Ask unverified users to verify their email (send to confirm)", "OWNER", "Owner"),
    CommandSpec("edge", "How each setup did over years of history, next to its last 60 days", "OWNER", "Owner"),
    CommandSpec("ml_status", "ML model age, last training run and why it was not replaced", "OWNER", "Owner"),
    CommandSpec("ml_retrain", "Start an ML training run now (same gates)", "OWNER", "Owner"),
    CommandSpec("performance_audit", "Audit performance projection integrity", "OWNER", "Owner"),
    CommandSpec("outcome_rebuild", "Run bounded outcome and outbox rebuild", "OWNER", "Owner"),
    CommandSpec("outcome_audit", "Audit outcome projection and notification state", "OWNER", "Owner"),
    CommandSpec("dedup_audit", "Audit deduplication and lock policy outputs", "OWNER", "Owner"),
    CommandSpec("notification_audit", "Audit notification delivery queues", "OWNER", "Owner"),
    CommandSpec("paper_audit", "Audit paper trading lifecycle aggregates", "OWNER", "Owner"),
    CommandSpec("queue_status", "Show owner job and queue checkpoint status", "OWNER", "Owner"),
    CommandSpec("queue_replay", "Replay bounded reconciliation queues", "OWNER", "Owner"),
    CommandSpec("dead_letter_status", "Inspect dead-letter queue depth", "OWNER", "Owner"),
    CommandSpec("dead_letter_replay", "Replay dead-letter items into retry queue", "OWNER", "Owner"),
    CommandSpec("ledger_audit", "Run canonical ledger consistency audit", "OWNER", "Owner"),
    CommandSpec("payment_reconcile", "Audit payment/webhook receipt reconciliation", "OWNER", "Owner"),
    CommandSpec("release_status", "Show release fingerprint and runtime version", "OWNER", "Owner"),
    CommandSpec("kill_switch", "Inspect or toggle the global kill switch", "OWNER", "Owner"),
    CommandSpec("system_health", "Summarize DB/Redis/runtime safety health", "ADMIN", "Admin"),
    CommandSpec("why_no_signal", "Explain the most recent signal rejections", "ADMIN", "Admin diagnostics"),
    CommandSpec("delivery_eligibility", "Inspect a user's delivery eligibility", "ADMIN", "Admin diagnostics"),
    CommandSpec("ohlc_health", "Inspect OHLC provider coverage", "ADMIN", "Admin diagnostics"),
    CommandSpec("asset_capability", "Inspect one asset's runtime capability", "ADMIN", "Admin diagnostics"),
    CommandSpec("asset_class_test", "Run asset-class routing checks", "ADMIN", "Admin diagnostics"),
    CommandSpec("all_asset_test_status", "View the all-asset certification status", "ADMIN", "Admin diagnostics"),
    CommandSpec("owner_test_delivery", "Send one audited owner test delivery", "OWNER", "Owner diagnostics"),
)


def normalized_tier(tier: str | None) -> str:
    value = str(tier or "FREE").strip().upper()
    return value if value in {"FREE", "PREMIUM", "VIP", "PROFESSIONAL", "INSTITUTIONAL", "ADMIN", "OWNER"} else "FREE"


# Telegram Bot API supports at most 100 commands in a menu scope.
MENU_LIMIT = 100
# Customer onboarding, buying, referral and setup commands an operator rarely needs in the
# menu. Without this, an owner's menu (123 commands) was cut in catalogue order and lost the
# owner's own controls (kill_switch, system_health, queue_status, ...). /help still lists all.
OPERATOR_MENU_OMIT = frozenset({
    "mt5_status",  # /edge took its place (30 Dec 2026); it still works when typed
    "start", "about", "app", "login_code", "link", "security", "privacy", "pricing", "upgrade", "tiers",
    "invite", "referral_leaderboard", "referral_rewards", "referral", "faq", "disclaimer", "language",
    "cancel", "paper_reset", "paper_close_all", "profile", "connect_broker", "mt5_link", "setlot", "early",
    "report", "track_record", "elite", "my_ideas", "setrisk", "simulate", "apikey", "mystats",  # 9-10 Nov 2026: room for new owner commands; /help still lists them
    "verifybroker",  # 14 Dec 2026: room for /funnel in the owner menu; customers still see it
    "proof",  # 30 Dec 2026: room for /trend
    "size", "news",  # 25 Dec 2026: customer tools; owners still have them via /help
})


def visible_commands(tier: str | None, *, botfather_only: bool = False) -> list[CommandSpec]:
    """Commands this tier may see; the Telegram menu (``botfather_only``) is capped at MENU_LIMIT."""
    current = normalized_tier(tier)
    current_rank = tier_rank(current)
    operator_rank = tier_rank("ADMIN")
    specs = [
        spec for spec in COMMANDS
        if tier_rank(spec.tier) <= current_rank and (spec.botfather or not botfather_only)
    ]
    if not botfather_only or len(specs) <= MENU_LIMIT:
        return specs
    if current_rank >= operator_rank:
        specs = [spec for spec in specs if spec.name not in OPERATOR_MENU_OMIT]
    if len(specs) > MENU_LIMIT:
        # Still too many: operator commands first, then customer commands in catalogue order.
        operator = [spec.name for spec in specs if tier_rank(spec.tier) >= operator_rank][:MENU_LIMIT]
        customer = [spec.name for spec in specs if tier_rank(spec.tier) < operator_rank]
        keep = set(operator) | set(customer[:max(0, MENU_LIMIT - len(operator))])
        specs = [spec for spec in specs if spec.name in keep]
    return specs


def botfather_commands(tier: str | None) -> list[tuple[str, str]]:
    return [(spec.name, spec.description[:256]) for spec in visible_commands(tier, botfather_only=True)]


def grouped_help(tier: str | None) -> list[tuple[str, list[CommandSpec]]]:
    groups: list[tuple[str, list[CommandSpec]]] = []
    for spec in visible_commands(tier):
        for title, entries in groups:
            if title == spec.section:
                entries.append(spec)
                break
        else:
            groups.append((spec.section, [spec]))
    return groups


def command_description(name: str) -> str:
    normalized = str(name or "").strip().lstrip("/").lower()
    for spec in COMMANDS:
        if spec.name == normalized:
            return spec.description
    return ""


__all__ = [
    "COMMANDS", "CommandSpec", "MENU_LIMIT", "OPERATOR_MENU_OMIT", "botfather_commands", "command_description",
    "grouped_help", "normalized_tier", "visible_commands",
]
