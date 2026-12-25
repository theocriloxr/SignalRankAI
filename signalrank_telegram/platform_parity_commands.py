"""Read-only Telegram views of October web workspace features (CX-CHAN-01).

/privacy reports the person's deletion review and points to the web Privacy
center; /account_merges lets owners and admins review pending Telegram/web
merges. Every mutation stays on the web/API path that enforces explicit
confirmation and a recent sign-in, which a Telegram message cannot prove.
"""
from __future__ import annotations

import os
from typing import Any

from sqlalchemy import text
from telegram import Update
from telegram.ext import ContextTypes

from db.session import get_session
from signalrank_telegram.command_resilience import safe_command_error


def _web_url(path: str) -> str:
    base = str(
        os.getenv("APP_BASE_URL")
        or os.getenv("WEB_APP_URL")
        or "https://signalrank.criloxsolutions.com"
    ).rstrip("/")
    return f"{base}{path}"


def format_privacy_status(request: dict[str, Any] | None, retained: tuple[str, ...]) -> str:
    lines = ["🔒 Privacy and your data"]
    if request is None:
        lines.append("No account deletion review has been requested.")
    else:
        status = str(request.get("status") or "open")
        opened = str(request.get("created_at") or "")[:16]
        lines.append(f"Deletion review {str(request.get('ticket_id') or '')[:8]}: {status} (opened {opened} UTC).")
        if status != "closed":
            lines.append("Nothing is deleted until support completes the review.")
    lines.append("Kept even after deletion: " + "; ".join(retained) + ".")
    lines.append(
        "\nDownload your data export or request deletion in the web Privacy center: "
        f"{_web_url('/app/settings')}"
    )
    lines.append(
        "Exports are never sent through Telegram, and a deletion request needs a recent "
        "sign-in plus a typed confirmation there."
    )
    return "\n".join(lines)


async def privacy_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Read-only deletion-review status; export and deletion stay on the web."""
    if update.effective_user is None or update.message is None:
        return
    from services.platform.identity import ensure_telegram_user
    from services.platform.privacy import ACCOUNT_RETAINED_RECORDS, latest_deletion_request

    try:
        async with get_session(priority="interactive", label="telegram.privacy") as session:
            uid = await ensure_telegram_user(
                session,
                telegram_user_id=int(update.effective_user.id),
                username=getattr(update.effective_user, "username", None),
            )
            request = await latest_deletion_request(session, user_id=uid)
            await session.commit()
    except Exception as exc:
        await update.message.reply_text(safe_command_error("Could not load your privacy status.", exc))
        return
    await update.message.reply_text(format_privacy_status(request, ACCOUNT_RETAINED_RECORDS))


async def _telegram_operator_authority(session: Any, telegram_user_id: int) -> str | None:
    """Same OWNER/ADMIN rule as the web operator API, using the canonical tier."""
    from services.platform.operator_authority import operator_authority

    tier = (
        await session.execute(
            text("SELECT tier FROM users WHERE telegram_user_id=:tid LIMIT 1"),
            {"tid": int(telegram_user_id)},
        )
    ).scalar_one_or_none()
    return operator_authority(telegram_user_id=telegram_user_id, tier=tier)


def format_merge_list(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "🔗 Account merges\n\nNo merges are waiting for review."
    lines = [f"🔗 Account merges waiting for review: {len(rows)}"]
    for row in rows[:20]:
        lines.append(
            f"• {row.get('merge_id')} — keep #{row.get('canonical_user_id')}, "
            f"archive #{row.get('merged_user_id')} (since {str(row.get('created_at') or '')[:16]})"
        )
    if len(rows) > 20:
        lines.append(f"…and {len(rows) - 20} more.")
    lines.append("\nPreview one with /account_merges <merge_id>.")
    return "\n".join(lines)


def format_merge_plan(plan: dict[str, Any]) -> str:
    movable = {key: value for key, value in dict(plan.get("movable") or {}).items() if int(value or 0)}
    kept = dict(plan.get("kept_on_archived_account") or {})
    never = {key: value for key, value in dict(plan.get("never_moved") or {}).items() if int(value or 0)}
    failed = dict(plan.get("failed") or {})
    lines = [
        f"🔗 Merge {plan.get('merge_id')} (preview, nothing changed)",
        f"Keep account #{plan.get('canonical_user_id')}; archive #{plan.get('merged_user_id')}.",
        f"Rows that would move: {sum(int(value or 0) for value in movable.values())} across {len(movable)} references.",
    ]
    for key in sorted(movable, key=lambda name: -int(movable[name] or 0))[:8]:
        lines.append(f"- {key}: {movable[key]}")
    if kept:
        lines.append(f"Stay on the archived account (unique collision): {sum(int(v or 0) for v in kept.values())}")
    if never:
        lines.append("Never moved (credentials, sessions, audit): " + ", ".join(sorted(never)))
    if failed:
        lines.append("Could not be planned: " + ", ".join(sorted(failed)))
    if dict(plan.get("account_changes") or {}):
        lines.append("Account fields that would change: " + ", ".join(sorted(plan["account_changes"])))
    lines.append(
        "\nComplete the merge only from the web/API owner control or "
        "`python -m tools.complete_account_merge` (owner, recent sign-in, repeat the merge id)."
    )
    return "\n".join(lines)


async def account_merges_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Owners and admins: list pending merges or preview one. Never applies a merge."""
    if update.effective_user is None or update.message is None:
        return
    merge_id = str((context.args or [""])[0]).strip()
    from services.platform.account_merge import MergeRefused, plan_account_merge

    try:
        async with get_session(priority="interactive", label="telegram.account_merges", timeout_seconds=15.0) as session:
            authority = await _telegram_operator_authority(session, int(update.effective_user.id))
            if authority not in {"OWNER", "ADMIN"}:
                await session.rollback()
                await update.message.reply_text("⛔ Operator access required.")
                return
            if not merge_id:
                rows = (await session.execute(text(
                    "SELECT merge_id, canonical_user_id, merged_user_id, created_at FROM account_merge_records "
                    "WHERE status = 'pending_review' ORDER BY created_at ASC LIMIT 200"
                ))).mappings().all()
                reply = format_merge_list([dict(row) for row in rows])
            else:
                try:
                    reply = format_merge_plan(await plan_account_merge(session, merge_id))
                except MergeRefused as exc:
                    reply = f"🔗 Merge {merge_id[:64]} cannot be merged: {exc}"
            await session.rollback()
    except Exception as exc:
        await update.message.reply_text(safe_command_error("Could not load account merges.", exc))
        return
    await update.message.reply_text(reply)


__all__ = [
    "account_merges_command", "format_merge_list", "format_merge_plan",
    "format_privacy_status", "privacy_command",
]


async def check_trade_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/check_trade EURUSD buy 1.0850 sl 1.0820 tp 1.0900 1.0950 tf 1h — analyse, save and track a user's own trade."""
    if update.effective_user is None or update.message is None:
        return
    from services.platform.identity import ensure_telegram_user
    from services.trade_ideas import IdeaError, parse_command_text, submit, telegram_text
    from signalrank_telegram.access import resolve_user_tier

    args = list(getattr(context, "args", None) or [])
    if not args:
        await update.message.reply_text(
            "🔍 Analyse a trade you plan to take.\n\n"
            "/check_trade EURUSD buy 1.0850 sl 1.0820 tp 1.0900 1.0950 tf 1h\n\n"
            "Instrument, buy/sell, entry, stop loss (sl), up to three take profits (tp) and an optional timeframe "
            "(5m, 15m, 30m, 1h, 4h, 1d; default 1h). You get the chance of TP1 before the stop from recent price "
            "history, the break-even rate your plan needs, warnings, and the order type and pip/risk breakdown. "
            "The idea is then tracked and you are told how it ended. Also on the website: Analyse a trade.")
        return
    await update.message.reply_text("🔍 Analysing…")
    try:
        raw = parse_command_text(args)
        tier = str(resolve_user_tier(int(update.effective_user.id)) or "free").lower()
        async with get_session(priority="interactive", label="telegram.analyze", timeout_seconds=40.0) as session:
            uid = await ensure_telegram_user(session, telegram_user_id=int(update.effective_user.id),
                                             username=getattr(update.effective_user, "username", None))
            result = await submit(session, user_id=uid, tier=tier, raw=raw, source="telegram")
            await session.commit()
    except IdeaError as exc:
        reason = exc.args[0] if exc.args else "That trade could not be analysed."
        await update.message.reply_text("⚠️ " + str(reason))
        return
    except Exception as exc:
        await update.message.reply_text(safe_command_error("The analysis is unavailable right now.", exc))
        return
    await update.message.reply_text(telegram_text(result)[:3900])


async def my_ideas_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Your analysed trade ideas and how they ended."""
    if update.effective_user is None or update.message is None:
        return
    from services.platform.identity import ensure_telegram_user
    from services.trade_ideas import history

    try:
        async with get_session(priority="interactive", label="telegram.my_ideas") as session:
            uid = await ensure_telegram_user(session, telegram_user_id=int(update.effective_user.id),
                                             username=getattr(update.effective_user, "username", None))
            data = await history(session, uid, limit=15)
            await session.commit()
    except Exception as exc:
        await update.message.reply_text(safe_command_error("Your ideas are unavailable right now.", exc))
        return
    if not data["ideas"]:
        await update.message.reply_text("No analysed ideas yet. Try /check_trade EURUSD buy 1.0850 sl 1.0820 tp 1.0900")
        return
    lines = ["📒 Your trade ideas"]
    if data["resolved"]:
        lines.append(f"Resolved: {data['resolved']} • TP1 or better: {data['tp1_or_better']} "
                     f"({(data['hit_rate'] or 0) * 100:.0f}%)")
    for i in data["ideas"]:
        side = "BUY" if i["direction"] == "long" else "SELL"
        state = i["outcome"] or ("tracking" if i["status"] == "tracking" else i["status"])
        prob = "" if i["probability"] is None else f" • est. {float(i['probability']) * 100:.0f}%"
        r = "" if i["outcome_r"] is None else f" {float(i['outcome_r']):+.2f}R"
        lines.append(f"• {i['asset']} {side} {i['timeframe']} @ {i['entry']:g}{prob} → {state}{r}")
    lines.append(f"\n{_web_url('/app/analyze')}")
    await update.message.reply_text("\n".join(lines)[:3900])


def _size_args(args: list[str]) -> dict[str, Any]:
    """/size 10000 1.0850 1.0820 [1] [pv 10] [atr 0.0012 x2] -> size_position keywords."""
    words = [a.strip().lower().rstrip("%") for a in args if a.strip()]
    named: dict[str, str] = {}
    plain: list[str] = []
    i = 0
    while i < len(words):
        word = words[i]
        if word in {"pv", "risk", "atr", "x", "sl", "entry", "balance", "cap"} and i + 1 < len(words):
            named[word] = words[i + 1]
            i += 2
            continue
        if word.startswith("x") and word[1:].replace(".", "", 1).isdigit():
            named["x"] = word[1:]
        else:
            plain.append(word)
        i += 1
    keys = ["balance", "entry", "sl", "risk"] if "atr" not in named else ["balance", "entry", "risk"]
    for key, value in zip([k for k in keys if k not in named], plain):
        named[key] = value
    out: dict[str, Any] = {"account_size": named.get("balance"), "entry": named.get("entry"),
                           "value_per_point": named.get("pv", 1.0)}
    if "atr" in named:
        out["atr"] = named["atr"]
        out["atr_multiplier"] = named.get("x", 2.0)
    else:
        out["stop"] = named.get("sl")
    if "risk" in named:
        out["risk_pct"] = named["risk"]
    if "cap" in named:
        out["max_position_pct"] = named["cap"]
    return out


async def size_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/size <balance> <entry> <stop> [risk %] — how big a position is for the risk you choose."""
    if update.effective_user is None or update.message is None:
        return
    from engine.position_sizer import SizingError, size_position

    args = list(getattr(context, "args", None) or [])
    if len(args) < 3:
        await update.message.reply_text(
            "📐 Position size for the risk you choose.\n\n"
            "/size 10000 1.0850 1.0820 1\n"
            "balance, entry, stop loss, risk % per trade (default: your /risk setting)\n\n"
            "Options: pv 10 (money per 1.0 price move per unit, e.g. a lot or contract multiplier), "
            "cap 10 (largest position as % of balance), atr 0.0012 x2 (stop at 2 ATR instead of a price).\n"
            "Whole units, always rounded down. Arithmetic only: nothing is ordered.")
        return
    try:
        params = _size_args(args)
        if params.get("risk_pct") is None:
            params["risk_pct"] = await _saved_risk_pct(int(update.effective_user.id))
        result = size_position(**params)
    except SizingError as exc:
        await update.message.reply_text("⚠️ " + str(exc))
        return
    except Exception as exc:
        await update.message.reply_text(safe_command_error("Sizing is unavailable right now.", exc))
        return
    await update.message.reply_text(size_text(result))


async def _saved_risk_pct(telegram_user_id: int) -> float:
    try:
        async with get_session(priority="interactive", label="telegram.size") as session:
            value = (await session.execute(
                text("SELECT max_risk_percentage FROM users WHERE telegram_user_id=:t LIMIT 1"),
                {"t": telegram_user_id})).scalar()
            await session.rollback()
    except Exception:
        value = None
    try:
        number = float(value) if value is not None else 1.0
    except (TypeError, ValueError):
        number = 1.0
    return number if 0 < number <= 5 else 1.0


def size_text(result: dict[str, Any]) -> str:
    method = {"fixed_fractional": "fixed fractional", "atr": "ATR stop", "half_kelly": "half Kelly"}.get(
        result["method"], result["method"])
    lines = [f"📐 Position size ({method}, {result['direction']})",
             f"Risk {result['risk_pct']:.2f}% of {result['account_size']:,.2f} = {result['risk_budget']:,.2f}"]
    if result.get("units") is not None:
        lines.append(f"Size: {result['units']:,g} units • position value {result['position_value']:,.2f}")
        if result.get("stop") is not None:
            lines.append(f"Stop {result['stop']:,.6g} • loss if hit {result['final_risk']:,.2f} "
                         f"({result['final_risk_pct']:.2f}%)")
        if result.get("binding_constraint"):
            lines.append(f"Limited by {result['binding_constraint'].replace('_', ' ')}.")
    for warning in result.get("warnings") or []:
        lines.append(f"⚠️ {warning}")
    lines.append("Arithmetic only, not advice; spreads, fees and slippage can make a real loss bigger.")
    return "\n".join(lines)


async def news_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/news TSLA — SEC 8-K filings and tagged headlines for a US stock (last 72 hours)."""
    if update.effective_user is None or update.message is None:
        return
    from services.filings_monitor import company_news

    args = [a for a in (getattr(context, "args", None) or []) if str(a).strip()]
    if not args:
        await update.message.reply_text(
            "📰 News for a US stock: SEC 8-K filings and Yahoo Finance headlines, tagged "
            "(earnings, analyst, legal, deal, halt...).\n\n/news TSLA\n\n"
            "Headlines are leads, not facts: open the link before acting. Filings beat headlines.")
        return
    try:
        data = await company_news(str(args[0]), hours=72)
    except Exception as exc:
        await update.message.reply_text(safe_command_error("News is unavailable right now.", exc))
        return
    await update.message.reply_text(news_text(data)[:3900], disable_web_page_preview=True)


def news_text(data: dict[str, Any]) -> str:
    lines = [f"📰 {data.get('ticker')}: last {data.get('hours', 72)} hours"]
    risk = data.get("event_risk") or {}
    if risk.get("line"):
        lines.append(("🚨 " if risk.get("level") == "high" else "⚠️ ") + risk["line"])
    items = data.get("items") or []
    if not items:
        lines.append("Nothing new in the filings or headlines.")
    for item in items[:12]:
        mark = "❗" if item.get("important") else ("📄" if item.get("kind") == "filing" else "•")
        tags = f" [{', '.join(item['tags'])}]" if item.get("tags") else ""
        when = str(item.get("time") or "")[:16].replace("T", " ")
        lines.append(f"{mark} {when} UTC {item['title']}{tags}")
        if item.get("link"):
            lines.append(f"   {item['link']}")
    for note in data.get("notes") or []:
        lines.append(f"ℹ️ {note}")
    lines.append("Headlines are leads, not facts. Nothing here is a prediction or advice.")
    return "\n".join(lines)
