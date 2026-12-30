"""Crypto Trend: a live model portfolio on paper (30 Dec 2026).

Rule, fixed before testing and never tuned: buy at the next daily open after a close above the
highest high of the 20 days before it; stop 2 ATR(20) below; otherwise sell at the next open after
a close below the lowest low of the 10 days before it. Long only, 37 large USDT pairs, every
signal taken, 0.25 % of the account risked on each.

The winners pay for many small losses, so it needs an exit that follows price. The signal format
has fixed targets, so this keeps its own book. Nothing here sends an order or a normal signal.
Test results: docs/research/CRYPTO_TREND_20261230.md. The record starts the day it first runs and
only counts breakouts after that.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

logger = logging.getLogger(__name__)

KEY = "trend_book:v1"
# The 12 coins of the first test and the 31 large January 2021 coins of the second, without the
# four that stopped trading (EOS, XMR, MKR, WAVES) and the two that collapsed (LUNA, FTT).
COINS = ("BTC", "ETH", "LTC", "XRP", "BNB", "ADA", "DOGE", "SOL", "LINK", "BCH", "XLM", "TRX",
         "DOT", "XTZ", "DASH", "ZEC", "NEO", "ETC", "ATOM", "VET", "IOTA", "THETA", "UNI", "AAVE", "SUSHI", "YFI",
         "SNX", "COMP", "FIL", "ALGO", "ONT", "QTUM", "BAT", "ZIL", "KSM", "CRV", "AVAX")
ENTRY_DAYS, EXIT_DAYS, ATR_DAYS, STOP_ATR = 20, 10, 20, 2.0
COST = 0.0015  # round trip, share of price
RISK = 0.0025
DAY = 86400
HISTORY = {"trades": 1270, "coins": 43, "net_r": 0.576, "win": 0.29, "new_trades": 870, "new_net_r": 0.380,
           "worst_year": "2022 (-0.50R per trade)", "worst_fall": 0.27}

Bar = Sequence[float]  # day number, open, high, low, close


def enabled() -> bool:
    return str(os.getenv("TREND_BOOK_ENABLED", "1")).strip().lower() in {"1", "true", "yes", "on"}


def _atr(bars: Sequence[Bar], i: int) -> float:
    ranges = [max(bars[k][2] - bars[k][3], abs(bars[k][2] - bars[k - 1][4]), abs(bars[k][3] - bars[k - 1][4]))
              for k in range(i - ATR_DAYS + 1, i + 1)]
    return sum(ranges) / ATR_DAYS


def advance(coin: dict[str, Any], bars: Sequence[Bar], now_day: float | None = None) -> list[dict[str, Any]]:
    """Play every closed day after ``coin['day']`` through the rule. Returns the events, oldest first."""
    events: list[dict[str, Any]] = []
    for i, (day, opened, high, low, close) in enumerate(bars):
        if day <= coin["day"] or i < ENTRY_DAYS + 1:
            continue
        trade = coin.get("open")
        if trade is None and coin.get("enter"):
            planned = coin.pop("enter")
            risk = STOP_ATR * planned["atr"]
            trade = coin["open"] = {"day": int(day), "entry": opened, "risk": risk, "stop": opened - risk}
            if now_day is not None and now_day - day > 1.5:
                trade["late"] = True  # logged after the fact (server was down)
        out = None
        if trade:
            if coin.pop("leave", None) or (day > trade["day"] and opened <= trade["stop"]):
                out = opened
            elif low <= trade["stop"]:
                out = trade["stop"]
            if out is not None:
                r = (out - trade["entry"]) / trade["risk"] - COST * trade["entry"] / trade["risk"]
                done = {**trade, "exit": out, "exit_day": int(day), "r": round(r, 4)}
                coin["open"] = trade = None
                events.append({"type": "closed", **done})
        if trade:
            trade["last"] = close
            if close < min(b[3] for b in bars[i - EXIT_DAYS:i]):
                coin["leave"] = True
                events.append({"type": "leaving", "day": int(day), "price": close})
        elif close > max(b[2] for b in bars[i - ENTRY_DAYS:i]):
            atr = _atr(bars, i)
            if atr > 0:
                coin["enter"] = {"day": int(day), "price": close, "atr": atr}
                events.append({"type": "entering", "day": int(day), "price": close, "stop": close - STOP_ATR * atr})
        coin["day"] = int(day)
    return events


def fetch_bars(name: str, client: Any) -> list[Bar]:
    """About 80 closed daily bars (OKX, then Binance), or an empty list."""
    from ml.strategy_discovery import fetch_binance, fetch_okx

    today = int(time.time() // DAY)
    for source in (fetch_okx, fetch_binance):
        try:
            frame = source(f"{name}USDT", "1d", (today - 80) * DAY * 1000, client)
        except Exception as exc:
            logger.debug("[trend_book] %s %s failed: %s", source.__name__, name, type(exc).__name__)
            continue
        bars = [(int(ts.timestamp() // DAY), float(o), float(h), float(low), float(c)) for ts, o, h, low, c in
                zip(frame.index, frame["open"], frame["high"], frame["low"], frame["close"])]
        bars = [b for b in bars if b[0] < today]
        if len(bars) > 40 and bars[-1][0] == today - 1 and all(b[0] - a[0] == 1 for a, b in zip(bars, bars[1:])):
            return bars
    return []


def update(state: dict[str, Any], history: Mapping[str, Sequence[Bar]], now: float | None = None) -> list[dict[str, Any]]:
    """Advance the book with each coin's closed bars. A coin's record starts with its first bars."""
    now = time.time() if now is None else now
    state.setdefault("started", int(now // DAY))
    coins, closed = state.setdefault("coins", {}), state.setdefault("closed", [])
    events = []
    for name, bars in history.items():
        if not bars:
            continue
        if name not in coins:
            coins[name] = {"day": int(bars[-1][0])}
            continue
        for event in advance(coins[name], bars, now / DAY):
            event["coin"] = name
            events.append(event)
            if event["type"] == "closed":
                closed.append({k: v for k, v in event.items() if k not in {"type", "last"}})
    return events


async def _load(session: Any) -> dict[str, Any]:
    from sqlalchemy import text

    value = (await session.execute(text("SELECT value FROM runtime_state WHERE key = :key"), {"key": KEY})).scalar()
    if isinstance(value, str):
        value = json.loads(value)
    return dict(value) if isinstance(value, dict) else {}


def _session(priority: str = "analytics") -> Any:
    from db.session import get_session

    return get_session(priority=priority, label="trend_book", timeout_seconds=20)


async def run_once(client: Any = None, post: Any = None) -> list[dict[str, Any]]:
    """Bring every coin up to yesterday's close. Safe to repeat: a finished day is never replayed."""
    import httpx
    from sqlalchemy import text

    yesterday = int(time.time() // DAY) - 1
    async with _session() as session:
        state = await _load(session)
        await session.rollback()
    due = [c for c in COINS if int((state.get("coins") or {}).get(c, {}).get("day", -1)) < yesterday]
    if not due:
        return []

    def _download() -> dict[str, list[Bar]]:
        with client or httpx.Client(timeout=20.0) as http:
            return {name: fetch_bars(name, http) for name in due}

    history = await asyncio.to_thread(_download)
    events = update(state, history)
    async with _session() as session:
        await session.execute(
            text("INSERT INTO runtime_state(key, value, expires_at, updated_at) VALUES (:key, CAST(:value AS JSONB), "
                 "NULL, NOW()) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()"),
            {"key": KEY, "value": json.dumps(state)})
        await session.commit()
    missing = sorted(name for name, bars in history.items() if not bars)
    logger.info("[trend_book] day=%s updated=%s events=%s open=%s closed=%s no_data=%s", yesterday,
                len(due) - len(missing), len(events), sum(bool(c.get("open")) for c in state["coins"].values()),
                len(state["closed"]), ",".join(missing) or "none")
    await _tell_owner(events, post)
    return events


async def _tell_owner(events: list[dict[str, Any]], post: Any = None) -> None:
    from services.daily_pick_preview import recipient

    owner = recipient()
    if not events or owner is None:
        return
    if post is None:
        from services.weekly_scorecard import _telegram_post as post
    try:
        await post(owner, "\n".join(["📈 CRYPTO TREND (paper model)", *map(event_text, events[:40]), "", "/trend shows the book."]))
    except Exception as exc:
        logger.warning("[trend_book] owner message failed: %s", type(exc).__name__)


def _price(value: float) -> str:
    size = abs(value)
    return f"{value:,.{2 if size >= 100 else 4 if size >= 1 else 6}f}"


def event_text(event: Mapping[str, Any]) -> str:
    if event["type"] == "entering":
        return f"🟢 {event['coin']}: new 20-day high. Buys near {_price(event['price'])}, stop {_price(event['stop'])}"
    if event["type"] == "leaving":
        return f"🟡 {event['coin']}: closed under its 10-day low. Sells near {_price(event['price'])}"
    return f"{'✅' if event['r'] > 0 else '🔴'} {event['coin']}: closed at {_price(event['exit'])}, {event['r']:+.2f}R"


def book_text(state: Mapping[str, Any]) -> str:
    h = HISTORY
    lines = ["📈 Crypto Trend: paper model portfolio", "",
             "Buys new 20-day highs and holds until the trend breaks. Long only, daily candles."]
    coins = state.get("coins") or {}
    if not coins:
        lines += ["", "The live record starts at the next daily close (00:00 UTC)."]
    else:
        started = datetime.fromtimestamp(int(state["started"]) * DAY, tz=timezone.utc)
        closed = list(state.get("closed") or [])
        lines += ["", f"Live record since {started:%d %b %Y}, after costs:"]
        if closed:
            total = sum(float(t["r"]) for t in closed)
            wins = sum(float(t["r"]) > 0 for t in closed)
            lines.append(f"{len(closed)} trade{'s' if len(closed) != 1 else ''} closed, {wins} won, {total:+.1f}R in all ({total / len(closed):+.2f}R each)")
        else:
            lines.append("No trade has closed yet.")
        fresh = [(n, c["enter"]) for n, c in coins.items() if c.get("enter")]
        if fresh:
            lines += ["", "Buying at today's open (00:00 UTC):"]
            lines += [f"🟢 {n} near {_price(e['price'])}, stop {_price(e['price'] - STOP_ATR * e['atr'])}" for n, e in fresh]
        held = [(n, c["open"], c.get("leave")) for n, c in coins.items() if c.get("open")]
        if held:
            lines += ["", f"Holding {len(held)}:"]
            for name, t, leaving in sorted(held, key=lambda x: -(x[1].get("last", x[1]["entry"]) - x[1]["entry"]) / x[1]["risk"]):
                now_r = (t.get("last", t["entry"]) - t["entry"]) / t["risk"]
                lines.append(f"• {name} from {_price(t['entry'])}, stop {_price(t['stop'])}, now {now_r:+.1f}R"
                             + (" (selling)" if leaving else ""))
        if not fresh and not held:
            lines += ["", "Nothing open: no coin has made a new 20-day high since the record began."]
    lines += ["", f"Past test 2021-2026, {h['coins']} coins: {h['net_r']:+.2f}R per trade over {h['trades']:,} trades. "
                  f"Only {h['win']:.0%} won; a few big winners made the profit.",
              f"On the 31 coins it had never seen: {h['new_net_r']:+.2f}R. Losing year: {h['worst_year']}. "
              f"Worst fall about {h['worst_fall']:.0%} at 0.25% risk per trade.",
              "", "R = the amount risked. This is not proven yet and can lose money. No real orders are placed. "
                  "Not financial advice."]
    return "\n".join(lines)


async def load_text() -> str:
    try:
        async with _session("interactive") as session:
            state = await _load(session)
            await session.rollback()
    except Exception:
        return "The Crypto Trend record can't be read right now. Please try again in a minute."
    return book_text(state)


async def trend_book_loop(stop: asyncio.Event) -> None:
    """Shortly after each daily close; a coin without data is tried again every half hour."""
    logger.info("[trend_book] enabled coins=%s", len(COINS))
    while not stop.is_set():
        if time.time() % DAY >= 180:  # give the exchanges three minutes to publish the closed day
            try:
                await run_once()
            except Exception as exc:
                logger.warning("[trend_book] pass failed: %s", type(exc).__name__)
        wait = 1800.0 if time.time() % DAY < DAY - 1800 else DAY - time.time() % DAY + 185
        try:
            await asyncio.wait_for(stop.wait(), timeout=wait)
        except asyncio.TimeoutError:
            pass
