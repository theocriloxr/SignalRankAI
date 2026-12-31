"""Private preview of the daily pick for the main owner only (owner request, 29 Dec 2026).

The daily pick is unproven, so nobody else receives it and it is never stored as a signal:
one Telegram message when the day's pick is made, one with its result, and one short note in
the evening when nothing qualified. Only the single main owner ID is used. Other operator
accounts are never messaged. Switch off with ``DAILY_PICK_OWNER_PREVIEW=0``.
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable

logger = logging.getLogger(__name__)

NO_PICK_HOUR_UTC = 20
FRESH_MINUTES = 15
_attempted: set[tuple[str, str]] = set()  # a lost Redis write must not repeat a message


def enabled() -> bool:
    return str(os.getenv("DAILY_PICK_OWNER_PREVIEW", "1")).strip().lower() in {"1", "true", "yes", "on"}


def recipient() -> int | None:
    """The main owner. Several operators without a main one means nobody, not everybody."""
    import config

    main = int(config.OWNER_TELEGRAM_ID or 0)
    if main > 0:
        return main
    others = {int(v) for v in (config.OWNER_TELEGRAM_IDS or set()) | (config.OWNER_IDS or set()) if int(v) > 0}
    return others.pop() if len(others) == 1 else None


def readiness() -> str:
    if not enabled():
        return "off"
    if recipient() is None:
        return "no_main_owner"
    return "ready" if str(os.getenv("TELEGRAM_BOT_TOKEN") or "").strip() else "no_bot_token"


def _price(value: Any) -> str:
    number = float(value)
    size = abs(number)
    digits = 2 if size >= 1000 else 3 if size >= 100 else 5 if size >= 0.1 else 8
    return f"{number:,.{digits}f}"


def pick_text(pick: dict[str, Any], now: datetime) -> str:
    picked = datetime.fromtimestamp(int(pick["picked_at_ms"]) / 1000, tz=timezone.utc)
    late = (now - picked).total_seconds() > FRESH_MINUTES * 60
    lines = ["🧪 DAILY PICK: UNPROVEN TEST", "Only you get this. It is not a signal. Do not use real money.", ""]
    if late:
        lines += [f"Picked earlier, at {picked:%H:%M} UTC. The entry has probably passed.", ""]
    lines += [
        f"{pick['asset']} {pick['timeframe']} {str(pick['direction']).upper()}",
        f"Entry: {_price(pick['entry'])}",
        f"Stop: {_price(pick['stop_loss'])}",
        f"Target: {_price(pick['target'])} ({float(pick['target_r']):.2f}x the risk)",
        "",
        f"On this market's past prices, this plan hit its target first {float(pick['win']):.0%} of the time.",
        "Treat that with care: on 1,787 older setups this rule won 41% and only about broke even before costs.",
    ]
    if not late:
        lines.append(f"Picked at {picked:%H:%M} UTC.")
    return "\n".join(lines + ["I'll send the result when it finishes."])


def result_text(pick: dict[str, Any]) -> str:
    outcome = pick["outcome"]
    said = {"tp1": f"hit its target (+{float(pick['target_r']):.2f}R)", "sl": "hit its stop (-1R)"}.get(
        outcome, "ran out of time without reaching its target or stop")
    return (f"🧪 DAILY PICK RESULT (test)\n{pick['asset']} {pick['timeframe']} {str(pick['direction']).upper()} "
            f"from {pick['day']} {said}.\nBefore costs. No real trade was placed.")


async def notify(history: list[dict[str, Any]], save: Callable[[], None], *, now: datetime | None = None,
                 post: Callable[[int | str, str], Awaitable[bool]] | None = None) -> int:
    """Send what is due. Each message is claimed before sending, so a crash cannot repeat it."""
    owner = recipient()
    if not enabled() or owner is None:
        return 0
    if post is None:
        from services.weekly_scorecard import _telegram_post as post
    now = now or datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    due: list[tuple[dict[str, Any], str, str]] = []
    for pick in history:
        if pick.get("day") == today and not pick.get("outcome") and not pick.get("owner_notice"):
            due.append((pick, "owner_notice", pick_text(pick, now)))
        elif pick.get("outcome") and pick.get("owner_notice") == "sent" and not pick.get("owner_result"):
            due.append((pick, "owner_result", result_text(pick)))
    sent = 0
    for pick, field, message in due:
        key = (str(pick.get("day")), field)
        if key in _attempted:
            continue
        _attempted.add(key)
        pick[field] = "sending"
        save()
        try:
            ok = await post(owner, message)
        except Exception as exc:  # it may have arrived: do not risk a second copy
            logger.warning("[daily_pick_preview] %s uncertain: %s", field, type(exc).__name__)
            continue
        if ok:
            pick[field] = "sent"
            sent += 1
        else:  # Telegram refused it, so the next pass may try again
            pick.pop(field)
            _attempted.discard(key)
        save()
        logger.info("[daily_pick_preview] %s day=%s sent=%s", field, pick.get("day"), bool(ok))
    return sent


async def notify_no_pick(history: list[dict[str, Any]], claim: Callable[[str], bool], *, now: datetime | None = None,
                         post: Callable[[int | str, str], Awaitable[bool]] | None = None) -> bool:
    """One evening line when nothing qualified, so silence is never a mystery."""
    now = now or datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")
    owner = recipient()
    if (not enabled() or owner is None or now.hour < NO_PICK_HOUR_UTC or (today, "none") in _attempted
            or any(p.get("day") == today for p in history) or not claim(today)):
        return False
    _attempted.add((today, "none"))
    if post is None:
        from services.weekly_scorecard import _telegram_post as post
    try:
        ok = await post(owner, "🧪 DAILY PICK (test)\nNo setup has met the rule so far today, so there is no pick yet.")
    except Exception as exc:
        logger.warning("[daily_pick_preview] no-pick note uncertain: %s", type(exc).__name__)
        return False
    logger.info("[daily_pick_preview] no_pick day=%s sent=%s", today, bool(ok))
    return bool(ok)
