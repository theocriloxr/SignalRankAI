"""Transactional account-email outbox with optional SMTP delivery.

Account flows write to PostgreSQL first.  A worker may call
``deliver_email_outbox_batch``; missing SMTP credentials leave messages queued
instead of losing them or blocking registration/login requests.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import smtplib
import ssl
from dataclasses import dataclass
from email.message import EmailMessage
from typing import Any, Mapping
from uuid import uuid4

from sqlalchemy import text

from db.session import get_session, is_db_configured

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class QueuedEmail:
    email_id: str
    recipient: str
    template: str


def _sender() -> str:
    return str(os.getenv("EMAIL_FROM") or "SignalRankAI <hello@criloxsolutions.com>").strip()


def _reply_to() -> str:
    return str(os.getenv("EMAIL_REPLY_TO") or "hello@criloxsolutions.com").strip()


def _smtp_configured() -> bool:
    return bool(str(os.getenv("SMTP_HOST") or "").strip())


def render_account_email(template: str, context: Mapping[str, Any]) -> tuple[str, str, str]:
    """Return subject, plain body and branded HTML for an account email.

    All templates share ``services.platform.email_layout``: one heading, a short
    explanation, a single button with the raw link repeated, an expiry/safety
    note and the standard footer.  ``context["message"]`` (security alerts,
    receipts) is treated as plain text and escaped.
    """
    from services.platform.email_layout import EmailContent, app_name, minutes_phrase, render_email

    name = app_name()
    link = str(context.get("link") or "")
    expires = minutes_phrase(int(context.get("expires_minutes") or 15))
    message = str(context.get("message") or "").strip()
    builders = {
        "verify_email": lambda: EmailContent(
            subject=f"Confirm your email for {name}",
            preheader=f"One click to confirm your email. The link works for {expires}.",
            heading="Confirm your email address",
            intro=(f"Welcome to {name}. Confirm this is your email address so we can send you "
                   "sign-in links, receipts and the alerts you choose.",),
            button_label="Confirm email",
            button_link=link,
            notice=f"This link works once and expires in {expires}. If you did not create an account, ignore this email.",
            footer_reason=f"You receive this email because someone signed up to {name} with this address.",
        ),
        "magic_login": lambda: EmailContent(
            subject=f"Your {name} sign-in link",
            preheader=f"Sign in with one click. The link expires in {expires}.",
            heading="Sign in to your account",
            intro=("Use the button below to sign in. No password needed.",),
            button_label="Sign in",
            button_link=link,
            notice=(f"This link works once and expires in {expires}. If you did not ask to sign in, "
                    "ignore this email and consider changing your password."),
        ),
        "password_reset": lambda: EmailContent(
            subject=f"Reset your {name} password",
            preheader=f"Choose a new password. The link expires in {expires}.",
            heading="Reset your password",
            intro=("We received a request to reset the password on your account. "
                   "Choose a new one with the button below.",),
            button_label="Choose a new password",
            button_link=link,
            notice=(f"This link works once and expires in {expires}. If you did not request a reset, "
                    "do not open the link: your current password stays as it is."),
        ),
        "organization_invite": lambda: EmailContent(
            subject=f"You are invited to a {name} workspace",
            preheader="Accept the invitation to join your team's workspace.",
            heading="You have been invited to a workspace",
            intro=(f"A team on {name} invited you to join their workspace and share its signals, "
                   "watchlists and reports.",),
            button_label="Accept invitation",
            button_link=link,
            notice=f"The invitation expires in {expires}. If you were not expecting it, you can ignore this email.",
            footer_reason="You receive this email because a workspace admin invited this address.",
        ),
        "security_alert": lambda: EmailContent(
            subject=f"Security alert for your {name} account",
            preheader="A security-sensitive change was made to your account.",
            heading="Security alert",
            intro=(message or "A security-sensitive change was made to your account.",),
            after=("If this was you, no action is needed. If it was not, reset your password now "
                   "and review your active sessions in account settings.",),
            button_label="Review account security" if link else "",
            button_link=link,
            footer_reason=f"You receive this email to keep your {name} account safe. Security alerts cannot be turned off.",
        ),
        "payment_receipt": lambda: _receipt_content(name, context, message),
    }
    builder = builders.get(str(template))
    if builder is None:
        content = EmailContent(
            subject=f"{name} notification",
            heading=f"{name} notification",
            intro=(message,) if message else (),
            button_label="Open SignalRankAI" if link else "",
            button_link=link,
        )
    else:
        content = builder()
    return render_email(content)


def _receipt_content(name: str, context: Mapping[str, Any], message: str):
    from services.platform.email_layout import EmailContent

    receipt = str(context.get("receipt_number") or "").strip()
    plan = str(context.get("plan") or "subscription").replace("_", " ").title()
    currency = str(context.get("currency") or "NGN").upper()
    try:
        amount = f"{currency} {float(context.get('amount') or 0):,.2f}"
    except (TypeError, ValueError):
        amount = f"{currency} {context.get('amount')}"
    details = [("Plan", plan), ("Amount paid", amount)]
    if receipt:
        details.insert(0, ("Receipt", receipt))
    if context.get("payment_reference"):
        details.append(("Payment reference", str(context.get("payment_reference"))))
    if context.get("subscription_end"):
        details.append(("Active until", str(context.get("subscription_end"))[:10]))
    # Older callers pass a box-drawn plain-text receipt; the details table already
    # carries those facts, so only a one-line message is shown as the intro.
    if "\n" in message:
        message = ""
    return EmailContent(
        subject=f"Your {name} receipt {receipt}".strip(),
        preheader=f"Payment received: {amount} for {plan}.",
        heading="Payment received, thank you",
        intro=(message or f"Your payment for {plan} went through and your plan is active.",),
        details=details,
        after=("Keep this email for your records. You can see every invoice under Billing in your account.",),
        button_label="View billing" if context.get("link") else "",
        button_link=str(context.get("link") or ""),
        footer_reason=f"You receive this receipt because a payment was made on your {name} account.",
    )


async def queue_account_email(
    session: Any,
    *,
    recipient: str,
    template: str,
    context: Mapping[str, Any],
    user_id: int | None = None,
    idempotency_key: str | None = None,
) -> QueuedEmail:
    subject, plain_body, html_body = render_account_email(template, context)
    email_id = str(uuid4())
    await session.execute(
        text(
            "INSERT INTO email_outbox(email_id,user_id,recipient,template,subject,plain_body,html_body,context,idempotency_key,status,next_attempt_at) "
            "VALUES(:email_id,:uid,:recipient,:template,:subject,:plain,:html,CAST(:context AS JSONB),:idempotency,'pending',NOW()) "
            "ON CONFLICT(idempotency_key) WHERE idempotency_key IS NOT NULL DO NOTHING"
        ),
        {
            "email_id": email_id,
            "uid": user_id,
            "recipient": str(recipient).strip().lower(),
            "template": str(template)[:64],
            "subject": subject[:240],
            "plain": plain_body,
            "html": html_body,
            "context": json.dumps(dict(context), separators=(",", ":"), default=str),
            "idempotency": idempotency_key,
        },
    )
    return QueuedEmail(email_id=email_id, recipient=str(recipient).strip().lower(), template=str(template))


def _send_smtp(row: Mapping[str, Any]) -> None:
    host = str(os.getenv("SMTP_HOST") or "").strip()
    port = int(os.getenv("SMTP_PORT", "587"))
    username = str(os.getenv("SMTP_USERNAME") or "").strip()
    password = str(os.getenv("SMTP_PASSWORD") or "")
    use_ssl = str(os.getenv("SMTP_USE_SSL", "0")).lower() in {"1", "true", "yes", "on"}
    use_starttls = str(os.getenv("SMTP_USE_STARTTLS", "1")).lower() in {"1", "true", "yes", "on"}
    timeout = max(3, int(os.getenv("SMTP_TIMEOUT_SECONDS", "15")))

    message = EmailMessage()
    message["From"] = _sender()
    reply_to = _reply_to()
    if reply_to:
        message["Reply-To"] = reply_to
    message["To"] = str(row["recipient"])
    message["Subject"] = str(row["subject"])
    message.set_content(str(row["plain_body"]))
    if row.get("html_body"):
        message.add_alternative(str(row["html_body"]), subtype="html")

    context = ssl.create_default_context()
    if use_ssl:
        client_context = smtplib.SMTP_SSL(host, port, timeout=timeout, context=context)
    else:
        client_context = smtplib.SMTP(host, port, timeout=timeout)
    with client_context as client:
        if not use_ssl and use_starttls:
            client.starttls(context=context)
        if username:
            client.login(username, password)
        client.send_message(message)


# Rows left in 'sending' past the lease are retried while their link is still
# valid (created_at + context.expires_minutes, default 15, with 2 minutes to
# spare) and failed otherwise.
_RECLAIM_STALE_SENDING_SQL = (
    "UPDATE email_outbox SET "
    "status=CASE WHEN created_at + ((CASE WHEN context->>'expires_minutes' ~ '^[0-9]{1,5}$' "
    "THEN (context->>'expires_minutes')::int ELSE 15 END) * INTERVAL '1 minute') "
    "> NOW() + INTERVAL '2 minutes' THEN 'retry' ELSE 'failed' END,"
    "last_error='sending_lease_expired',next_attempt_at=NOW(),updated_at=NOW() "
    "WHERE status='sending' AND updated_at < NOW() - (:lease * INTERVAL '1 second')"
)


async def deliver_email_outbox_batch(limit: int = 25) -> dict[str, int]:
    """Claim and deliver pending messages. Safe to call repeatedly from one worker."""
    if not is_db_configured():
        return {"claimed": 0, "sent": 0, "failed": 0, "deferred": 0}
    if not _smtp_configured():
        return {"claimed": 0, "sent": 0, "failed": 0, "deferred": 1}

    lease_seconds = _sending_lease_seconds()
    async with get_session() as session:
        # A claimed row stays 'sending' if the worker stops or the status update
        # after SMTP fails (production 2 Nov: a magic_login and a verify_email
        # sat in 'sending' for 16 h).  After the lease, retry it while its link
        # is still valid; otherwise fail it so the user can request a new one.
        await session.execute(text(_RECLAIM_STALE_SENDING_SQL), {"lease": lease_seconds})
        rows = (
            (
                await session.execute(
                    text(
                        "WITH claimed AS (SELECT email_id FROM email_outbox WHERE status IN ('pending','retry') "
                        "AND next_attempt_at<=NOW() ORDER BY created_at LIMIT :limit FOR UPDATE SKIP LOCKED) "
                        "UPDATE email_outbox e SET status='sending',attempt_count=attempt_count+1,updated_at=NOW() "
                        "FROM claimed WHERE e.email_id=claimed.email_id "
                        "RETURNING e.email_id,e.recipient,e.subject,e.plain_body,e.html_body,e.attempt_count"
                    ),
                    {"limit": max(1, min(int(limit), 100))},
                )
            )
            .mappings()
            .all()
        )
        await session.commit()

    sent = failed = 0
    for row in rows:
        try:
            await asyncio.to_thread(_send_smtp, row)
            status, last_error, delay = "sent", None, 0
            sent += 1
        except Exception as exc:  # noqa: BLE001
            attempts = int(row.get("attempt_count") or 1)
            terminal = attempts >= max(1, int(os.getenv("EMAIL_MAX_ATTEMPTS", "6")))
            status = "failed" if terminal else "retry"
            last_error = type(exc).__name__
            delay = min(3600, 30 * (2 ** min(attempts, 6)))
            failed += 1
            logger.warning("[email_outbox] delivery failed id=%s type=%s", row["email_id"], type(exc).__name__)
        try:
            await _record_delivery(row["email_id"], status, last_error, delay)
        except Exception as exc:  # noqa: BLE001
            # Keep delivering the rest of the batch; the sending lease recovers this row.
            logger.warning("[email_outbox] status update failed id=%s status=%s type=%s",
                           row["email_id"], status, type(exc).__name__)
    return {"claimed": len(rows), "sent": sent, "failed": failed, "deferred": 0}


def _sending_lease_seconds() -> int:
    try:
        value = int(os.getenv("EMAIL_SENDING_LEASE_SECONDS", "300"))
    except ValueError:
        value = 300
    return max(60, min(value, 86400))


async def _record_delivery(email_id: Any, status: str, last_error: str | None, delay: int) -> None:
    async with get_session() as session:
        await session.execute(
            text(
                # One parameter used as both the varchar column and a text comparison made
                # PostgreSQL reject every update ("inconsistent types deduced for parameter
                # $1"), so sent rows stayed 'sending', the lease put them back to 'retry' and
                # each verification email went out again every ~5 minutes while its link was
                # valid (production 10 Nov 2026). Separate, typed parameters.
                "UPDATE email_outbox SET status=CAST(:status AS VARCHAR),last_error=CAST(:error AS TEXT),"
                "sent_at=CASE WHEN :is_sent THEN NOW() ELSE sent_at END,"
                "next_attempt_at=CASE WHEN CAST(:delay AS INTEGER)>0 THEN NOW()+(CAST(:delay AS INTEGER) * INTERVAL '1 second') "
                "ELSE next_attempt_at END,updated_at=NOW() "
                "WHERE email_id=:email_id"
            ),
            {"status": status, "error": last_error, "delay": int(delay), "email_id": email_id,
             "is_sent": status == "sent"},
        )
        await session.commit()


__all__ = ["QueuedEmail", "deliver_email_outbox_batch", "queue_account_email", "render_account_email"]
