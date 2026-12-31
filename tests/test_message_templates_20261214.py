"""Email and Telegram message templates (14 Dec 2026)."""

from __future__ import annotations

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_every_account_email_uses_the_branded_layout_and_escapes_values():
    from services.platform.email_delivery import render_account_email

    for template in ("verify_email", "magic_login", "password_reset", "organization_invite",
                     "security_alert", "payment_receipt", "unknown_template"):
        subject, plain, html = render_account_email(template, {
            "link": "https://app.example/x?token=t&a=<b>", "expires_minutes": 30,
            "message": "<script>alert(1)</script>", "receipt_number": "SR-9", "amount": 100})
        assert subject and plain.endswith("\n")
        assert "<script>" not in html, template
        assert "never ask for your password" in html and "never ask for your password" in plain
        assert html.startswith("<!doctype html>")


def test_link_emails_have_button_and_fallback_link_and_expiry():
    from services.platform.email_delivery import render_account_email

    _, plain, html = render_account_email("magic_login", {"link": "https://app.example/login?t=1", "expires_minutes": 15})
    assert html.count("https://app.example/login?t=1") >= 2  # button and copyable fallback
    assert "expires in 15 minutes" in plain
    _, plain, _ = render_account_email("organization_invite", {"link": "https://x", "expires_minutes": 10080})
    assert "7 days" in plain


def test_box_drawn_receipt_message_is_not_crammed_into_the_email():
    from services.platform.email_delivery import render_account_email

    _, plain, html = render_account_email("payment_receipt", {
        "receipt_number": "INV-1", "plan": "premium_monthly", "amount": 24000, "currency": "NGN",
        "message": "╔══╗\n║ SIGNALRANKAI RECEIPT ║\n╚══╝"})
    assert "╔" not in plain and "╔" not in html
    assert "NGN 24,000.00" in plain and "Premium Monthly" in plain


def test_signal_card_puts_levels_before_analysis_and_cornix_numbers_are_clean():
    from signalrank_telegram.formatter import format_signal

    signal = {"signal_id": "s-1", "asset": "BTCUSDT", "direction": "long", "timeframe": "1h", "entry": 76543.21,
              "stop_loss": 75000.5, "take_profit": [78000, 80000.75, 82000], "score": 90, "strategy_name": "ADX Trend"}
    card = format_signal(dict(signal), user_tier="vip", display_tier="vip")
    assert card.splitlines()[0] == "<b>BUY 🟢 · BTCUSDT (Bitcoin) · 1h</b>"
    assert card.index("Stop Loss") < card.index("AI Analysis") < card.index("Plan &amp; details")
    assert "1) 76543.21\n" in card and "76543.2100000" not in card


def test_pulse_opens_with_plain_summary():
    from engine.admin_pulse import _pulse_headline

    text = _pulse_headline({"scanned": 10, "unaccounted": 0, "delivered": 0, "sources": {"db_signals": 0},
                            "top_rejection_reasons": [{"reason": "ml_filter", "count": 7}],
                            "shadow": {"false_negative": 1, "correct_block": 4}}, 1)
    assert text.startswith("✅ Healthy: 10 setups checked this hour")
    assert "ML filter 7" in text and "1 reached TP1, 4 hit the stop first" in text
    assert "⚠️ 2 of 10" in _pulse_headline({"scanned": 10, "unaccounted": 2}, 1)


def test_ready_message_is_once_per_release_not_per_restart():
    source = (ROOT / "railway_main.py").read_text(encoding="utf-8")
    block = source[source.index("async def _notify_admin_bot_ready"):source.index("async def _maybe_startup_delay")]
    assert 'dedupe_key = f"startup:bot_ready:{environment}:{release or \'unknown\'}"' in block
    assert "30 * 86400" in block


def test_deployment_probe_is_silent():
    source = (ROOT / "scripts" / "deployment_diagnostics.py").read_text(encoding="utf-8")
    assert "disable_notification=True" in source


def test_outcome_times_are_human_readable():
    import signalrank_telegram.bot as bot

    assert bot._human_utc("2026-12-07T15:38:36.197699") == "07 Dec 15:38 UTC"
    assert bot._human_utc("unknown") == "unknown"


def test_premium_card_does_not_reveal_tp3():
    from signalrank_telegram.formatter import format_signal

    signal = {"signal_id": "s-1", "asset": "BTCUSDT", "direction": "long", "timeframe": "1h", "entry": 76543.21,
              "stop_loss": 75000.5, "take_profit": [78000, 80000.75, 82000], "score": 90, "strategy_name": "ADX Trend"}
    card = format_signal(dict(signal), user_tier="premium", display_tier="premium")
    assert "82,000" not in card and "82000" not in card
    assert "TP3 1:" not in card and "TP3 +" not in card and "✅ TP3" not in card and "5,456.8" not in card and "+7.13%" not in card
    assert "third target shown on VIP cards" in card
    vip = format_signal(dict(signal), user_tier="vip", display_tier="vip")
    assert "82,000.00" in vip and "TP3 1:3.5" in vip
