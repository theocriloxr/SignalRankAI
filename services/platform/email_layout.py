"""One branded, email-client-safe layout for every email SignalRankAI sends.

Account emails (verify, sign-in, reset, invite, security, receipts), signal
emails and event emails all render through :func:`render_email`, so they share
the same header, typography, call-to-action button, fallback link, safety
notice and footer.

Email clients ignore most CSS: the layout is table-based with inline styles
only, a hidden preheader (the preview line next to the subject), a bulletproof
button with the raw link repeated below it, and colours that keep contrast
when a client forces dark mode.  Every value placed in the HTML is escaped
here; callers pass plain text, never markup (except ``html_blocks``, which must
already be safe HTML built by our own formatters).
"""

from __future__ import annotations

import html
import os
from dataclasses import dataclass, field
from typing import Iterable, Sequence

BRAND = "#0f766e"          # teal: buttons, accents
INK = "#111827"            # body text
MUTED = "#6b7280"          # secondary text
BORDER = "#e5e7eb"
PAGE = "#f3f4f6"
CARD = "#ffffff"
WARN_BG = "#fef3c7"
WARN_INK = "#92400e"


def app_name() -> str:
    return str(os.getenv("APP_NAME") or "SignalRankAI").strip() or "SignalRankAI"


def support_email() -> str:
    return str(os.getenv("EMAIL_REPLY_TO") or "hello@criloxsolutions.com").strip()


@dataclass(frozen=True)
class EmailContent:
    """Plain-text building blocks for one email."""

    subject: str
    heading: str
    intro: Sequence[str] = ()
    preheader: str = ""
    button_label: str = ""
    button_link: str = ""
    details: Sequence[tuple[str, str]] = ()        # label/value rows
    after: Sequence[str] = ()                       # paragraphs after the button
    notice: str = ""                                # amber safety/expiry note
    footer_reason: str = ""                         # why the user receives this
    manage_link: str = ""                           # where to turn optional emails off (QA 21 Dec 2026)
    html_blocks: Sequence[str] = field(default=())  # pre-escaped HTML (our formatters only)
    plain_blocks: Sequence[str] = field(default=())


def _e(value: object) -> str:
    return html.escape(str(value or ""), quote=True)


def _paragraphs(lines: Iterable[str]) -> str:
    return "".join(
        f'<p style="margin:0 0 14px;font-size:15px;line-height:1.6;color:{INK}">{_e(line)}</p>'
        for line in lines if str(line or "").strip()
    )


def _details_table(rows: Sequence[tuple[str, str]]) -> str:
    if not rows:
        return ""
    cells = "".join(
        f'<tr><td style="padding:8px 12px;font-size:13px;color:{MUTED};border-bottom:1px solid {BORDER};white-space:nowrap">{_e(k)}</td>'
        f'<td style="padding:8px 12px;font-size:14px;color:{INK};border-bottom:1px solid {BORDER};font-weight:600">{_e(v)}</td></tr>'
        for k, v in rows
    )
    return (f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
            f'style="border:1px solid {BORDER};border-radius:8px;border-collapse:separate;margin:4px 0 18px">{cells}</table>')


def _button(label: str, link: str) -> str:
    if not (label and link):
        return ""
    return (
        '<table role="presentation" cellpadding="0" cellspacing="0" style="margin:6px 0 18px"><tr>'
        f'<td style="border-radius:8px;background:{BRAND}">'
        f'<a href="{_e(link)}" style="display:inline-block;padding:12px 22px;font-size:15px;font-weight:600;'
        f'color:#ffffff;text-decoration:none;border-radius:8px">{_e(label)}</a></td></tr></table>'
        f'<p style="margin:0 0 18px;font-size:12px;line-height:1.5;color:{MUTED}">Button not working? Copy this link into your browser:<br>'
        f'<a href="{_e(link)}" style="color:{BRAND};word-break:break-all">{_e(link)}</a></p>'
    )


def render_email(content: EmailContent) -> tuple[str, str, str]:
    """Return ``(subject, plain_text, html)`` for ``content``."""
    name = app_name()
    notice_html = (
        f'<div style="background:{WARN_BG};color:{WARN_INK};border-radius:8px;padding:10px 14px;'
        f'font-size:13px;line-height:1.5;margin:0 0 18px">{_e(content.notice)}</div>'
        if content.notice else ""
    )
    reason = content.footer_reason or f"You receive this email because of activity on your {name} account."
    body_html = (
        f'<h1 style="margin:0 0 16px;font-size:22px;line-height:1.3;color:{INK}">{_e(content.heading)}</h1>'
        + _paragraphs(content.intro)
        + "".join(content.html_blocks)
        + _details_table(content.details)
        + _button(content.button_label, content.button_link)
        + _paragraphs(content.after)
        + notice_html
    )
    html_doc = (
        "<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        "<meta name=\"color-scheme\" content=\"light dark\"><meta name=\"supported-color-schemes\" content=\"light dark\">"
        f"<title>{_e(content.subject)}</title></head>"
        f'<body style="margin:0;padding:0;background:{PAGE}">'
        f'<div style="display:none;max-height:0;overflow:hidden;opacity:0">{_e(content.preheader or content.heading)}</div>'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="background:{PAGE}"><tr><td align="center" style="padding:24px 12px">'
        f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" style="max-width:600px;font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif">'
        f'<tr><td style="padding:0 4px 14px;font-size:17px;font-weight:700;color:{BRAND}">&#9650; {_e(name)}</td></tr>'
        f'<tr><td style="background:{CARD};border:1px solid {BORDER};border-radius:12px;padding:28px 26px">{body_html}</td></tr>'
        f'<tr><td style="padding:16px 6px 0;font-size:12px;line-height:1.6;color:{MUTED}">'
        f"{_e(reason)}<br>"
        + (f'<a href="{_e(content.manage_link)}" style="color:{MUTED}">Change or turn off these emails</a><br>'
           if content.manage_link else "")
        + f"We will never ask for your password, recovery codes, API keys or broker credentials.<br>"
        f'Questions? Reply to this email or write to <a href="mailto:{_e(support_email())}" style="color:{MUTED}">{_e(support_email())}</a>.<br>'
        f"Trading carries risk. {_e(name)} signals are information, not financial advice."
        "</td></tr></table></td></tr></table></body></html>"
    )
    plain_parts: list[str] = [content.heading, ""]
    plain_parts += [line for line in content.intro if str(line or "").strip()]
    plain_parts += [block for block in content.plain_blocks if str(block or "").strip()]
    if content.details:
        plain_parts.append("")
        plain_parts += [f"{k}: {v}" for k, v in content.details]
    if content.button_label and content.button_link:
        plain_parts += ["", f"{content.button_label}:", content.button_link]
    if content.after:
        plain_parts.append("")
        plain_parts += [line for line in content.after if str(line or "").strip()]
    if content.notice:
        plain_parts += ["", content.notice]
    plain_parts += [
        "",
        "--",
        reason,
        *([f"Change or turn off these emails: {content.manage_link}"] if content.manage_link else []),
        "We will never ask for your password, recovery codes, API keys or broker credentials.",
        f"Questions? Reply to this email or write to {support_email()}.",
        f"Trading carries risk. {name} signals are information, not financial advice.",
    ]
    plain = "\n".join(plain_parts).replace("\n\n\n", "\n\n").strip() + "\n"
    return content.subject[:240], plain, html_doc


def minutes_phrase(minutes: int) -> str:
    """'15 minutes', '1 hour', '7 days' for expiry notes."""
    minutes = max(1, int(minutes))
    if minutes % 1440 == 0:
        days = minutes // 1440
        return f"{days} day{'s' if days != 1 else ''}"
    if minutes % 60 == 0:
        hours = minutes // 60
        return f"{hours} hour{'s' if hours != 1 else ''}"
    return f"{minutes} minute{'s' if minutes != 1 else ''}"


__all__ = ["EmailContent", "render_email", "minutes_phrase", "app_name"]
