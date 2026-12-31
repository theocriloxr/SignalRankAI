"""Does the bot have an edge? (30 Dec 2026)

The live setup filter looks back 60 days. This puts the same setups next to years of price
history after trading costs, so a good month is not mistaken for a working strategy. The history
is a fixed study (``services/strategy_history.json``); it reports and never decides a signal.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterable, Mapping

STUDY = Path(__file__).with_name("strategy_history.json")
PROVEN_T = 3.0  # 46 cells are compared, so one good-looking cell needs more than the usual 2


@lru_cache(maxsize=1)
def study() -> dict[str, Any]:
    return dict(json.loads(STUDY.read_text(encoding="utf-8")))


def verdict(row: Mapping[str, Any]) -> str:
    net, t = float(row["net_r"]), float(row["t"])
    if net > 0 and t >= PROVEN_T:
        return "profitable"
    if net < 0 and t <= -2.0:
        return "loses"
    return "unproven"


def long_run(signal: Mapping[str, Any]) -> dict[str, Any] | None:
    """The study's row for this signal's strategy, market type and timeframe; None when it was not tested."""
    from services.asset_registry import classify_asset

    asset_class = str(classify_asset(str(signal.get("asset") or signal.get("symbol") or "")) or "").lower()
    asset_class = {"fx": "forex", "commodities": "commodity", "metal": "commodity"}.get(asset_class, asset_class)
    name = str(signal.get("strategy_name") or signal.get("strategy") or "").strip().lower()
    timeframe = str(signal.get("timeframe") or "").strip().lower()
    for row in study()["rows"]:
        if (row["strategy"].lower(), row["asset_class"], row["timeframe"]) == (name, asset_class, timeframe):
            return dict(row)
    return None


def format_report(segments: Mapping[str, Any] | None = None, directions: Iterable[str] = ()) -> str:
    data = study()
    rows = sorted(data["rows"], key=lambda r: -float(r["net_r"]))
    counts = {name: sum(verdict(r) == name for r in rows) for name in ("profitable", "unproven", "loses")}
    lines = ["🔬 Does the bot have an edge?", "",
             f"Years of price history, after costs: {counts['profitable']} of {len(rows)} setups proven profitable, "
             f"{counts['unproven']} unproven, {counts['loses']} losing."]
    replay = data["filter_replay"]
    lines += ["", f"The 60-day setup filter, replayed {replay['start']}-{replay['end']}: the setups it chose made "
                  f"{replay['net_r_chosen']:+.3f}R per trade; taking everything made {replay['net_r_all']:+.3f}R."]
    icon = {"profitable": "✅", "unproven": "▫️", "loses": "❌"}
    lines += ["", "Profit per trade (R = the amount risked):"]
    lines += [f"{icon[verdict(r)]} {r['strategy']}, {r['asset_class']} {r['timeframe']}: {r['net_r']:+.2f}R "
              f"({r['trades']:,} trades)" for r in rows]
    names = {str(r["strategy"]).lower() for r in rows}
    recent = []
    for key, value in (segments or {}).items():
        name, _, rest = str(key).partition("|")
        n, wins = int(value.get("n") or 0), int(value.get("wins") or 0)
        if name in names and rest.split("|")[0] in {"1h", "4h"} and n >= 100:
            recent.append((wins / n, key, n))
    if recent:
        lines += ["", "Same setups, last 60 days (share that reached the first target):"]
        lines += [f"• {key.replace('|', ' ')}: {rate:.0%} of {n:,}" for rate, key, n in sorted(recent, reverse=True)[:10]]
    sides = [str(d or "").lower() for d in directions]
    longs = sum(s in {"long", "buy"} for s in sides)
    if len(sides) >= 5:
        lines += ["", f"Signals sent in 45 days: {longs} long, {len(sides) - longs} short."]
        if max(longs, len(sides) - longs) >= 0.9 * len(sides):
            lines.append("⚠️ Nearly all on one side: the filter is following the recent market move, "
                         "so expect losses when it turns.")
    return "\n".join(lines)


async def load_report() -> str:
    """``format_report`` with the live 60-day record and recent signals; the study alone if the database is busy."""
    from datetime import timedelta

    from sqlalchemy import text

    from db.priority import DBPriority
    from db.session import get_session
    from services.segment_evidence import load_snapshot_cached
    from utils.timeutils import now_utc_naive

    segments: dict[str, Any] = {}
    directions: list[str] = []
    try:
        async with get_session(priority=DBPriority.BACKGROUND, label="edge_report", timeout_seconds=8.0) as session:
            segments = dict((await load_snapshot_cached(session) or {}).get("segments") or {})
            directions = [str(r[0]) for r in (await session.execute(
                text("SELECT direction FROM signals WHERE created_at >= :since LIMIT 1000"),
                {"since": now_utc_naive() - timedelta(days=45)})).all()]
            await session.rollback()
    except Exception:
        return format_report(segments, directions) + "\n\n(The live record could not be read just now.)"
    return format_report(segments, directions)
