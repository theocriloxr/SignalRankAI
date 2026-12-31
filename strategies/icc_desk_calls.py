"""The owner's ICC desk daily calls: which side each market may be traded today.

The desk (``nano-gas-desk``) publishes ``docs/calls.csv`` every 30 minutes:
``code,bias,score,updated_utc`` with ``bias`` = ``long`` (buy setups only),
``short`` (sell setups only) or ``none`` (stand down). The MT5 add-on reads the
same file. Here it decides whether an ICC setup may be offered as a candidate:
only in the called direction; everything else is recorded in shadow so the
filtered and unfiltered records can be compared, as the desk's paper robots do.

The file is fetched in a background thread at most every ``ICC_DESK_CALLS_TTL``
seconds (default 1800); the engine never waits on the network. Calls older than
``ICC_DESK_CALLS_MAX_AGE_HOURS`` (default 30, as the MT5 add-on) are ignored.
"""
from __future__ import annotations

import csv
import io
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_URL = "https://raw.githubusercontent.com/ukpodavid6-hue/nano-gas-desk/main/docs/calls.csv"

# SignalRankAI symbol -> desk code (forex pairs use the same name on the desk).
_CODE_BY_SYMBOL = {
    "XAUUSD": "GC", "GOLD": "GC", "XAGUSD": "SI", "SILVER": "SI",
    "USOIL": "CL", "WTI": "CL", "UKOIL": "BZ", "BRENT": "BZ", "NATGAS": "NG", "XNGUSD": "NG",
    "NAS100": "NQ", "US100": "NQ", "USTEC": "NQ", "US500": "ES", "SPX500": "ES", "US30": "YM", "US2000": "RTY",
    "BTCUSD": "BTC", "BTCUSDT": "BTC", "XCUUSD": "HG", "COPPER": "HG", "XPTUSD": "PL", "XPDUSD": "PA",
}

_lock = threading.Lock()
_state: dict[str, Any] = {"calls": {}, "fetched_at": 0.0, "refreshing": False, "error": None}


def enabled() -> bool:
    return str(os.getenv("ICC_DESK_CALLS_ENABLED", "1")).strip().lower() in {"1", "true", "yes", "on"}


def _url() -> str:
    return str(os.getenv("ICC_DESK_CALLS_URL") or DEFAULT_URL).strip()


def _float_env(name: str, default: float) -> float:
    try:
        return float(os.getenv(name) or default)
    except ValueError:
        return default


def desk_code(symbol: str) -> str:
    sym = str(symbol or "").upper().replace("/", "").replace("-", "")
    return _CODE_BY_SYMBOL.get(sym, sym)


def parse_calls(text: str) -> dict[str, dict[str, Any]]:
    """``code -> {bias, score, updated_utc}`` from the desk's CSV; malformed rows are skipped."""
    rows = [line for line in (text or "").splitlines() if line.strip() and not line.lstrip().startswith("#")]
    out: dict[str, dict[str, Any]] = {}
    for row in csv.DictReader(io.StringIO("\n".join(rows))):
        code = str(row.get("code") or "").strip().upper()
        bias = str(row.get("bias") or "").strip().lower()
        if not code or bias not in {"long", "short", "none"}:
            continue
        try:
            updated = datetime.fromisoformat(str(row.get("updated_utc") or "").strip().replace("Z", "+00:00"))
            if updated.tzinfo is None:
                updated = updated.replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        try:
            score = float(row.get("score") or 0)
        except ValueError:
            score = 0.0
        out[code] = {"bias": bias, "score": score, "updated_utc": updated}
    return out


def _fetch() -> None:
    try:
        import urllib.request

        url = _url()
        if not url.lower().startswith("https://"):
            raise ValueError("ICC_DESK_CALLS_URL must be https")
        req = urllib.request.Request(url, headers={"User-Agent": "SignalRankAI-icc-desk/1.0"})
        # nosemgrep: python.lang.security.audit.dynamic-urllib-use-detected.dynamic-urllib-use-detected -- https is enforced just above and the URL is operator config
        with urllib.request.urlopen(req, timeout=10) as resp:  # nosec B310 - https enforced above
            text = resp.read(256 * 1024).decode("utf-8", "replace")
        calls = parse_calls(text)
        with _lock:
            if calls:
                _state["calls"] = calls
            _state["error"] = None if calls else "empty_calls_file"
    except Exception as exc:  # network trouble keeps the last good calls until they go stale
        with _lock:
            _state["error"] = type(exc).__name__
        logger.info("[icc_desk_calls] fetch failed: %s", type(exc).__name__)
    finally:
        with _lock:
            _state["fetched_at"] = time.monotonic()
            _state["refreshing"] = False


def _maybe_refresh() -> None:
    ttl = _float_env("ICC_DESK_CALLS_TTL", 1800.0)
    with _lock:
        due = (not _state["fetched_at"]) or time.monotonic() - _state["fetched_at"] >= ttl
        if not due or _state["refreshing"]:
            return
        _state["refreshing"] = True
    threading.Thread(target=_fetch, name="icc-desk-calls", daemon=True).start()


def desk_call(symbol: str, now: datetime | None = None) -> dict[str, Any]:
    """The desk's call for ``symbol``: ``{"bias": long|short|none|missing|stale|disabled, ...}``."""
    if not enabled():
        return {"bias": "disabled", "code": desk_code(symbol)}
    _maybe_refresh()
    code = desk_code(symbol)
    with _lock:
        call = dict(_state["calls"].get(code) or {})
    if not call:
        return {"bias": "missing", "code": code}
    now = now or datetime.now(timezone.utc)
    age_h = (now - call["updated_utc"]).total_seconds() / 3600.0
    if age_h > _float_env("ICC_DESK_CALLS_MAX_AGE_HOURS", 30.0):
        return {"bias": "stale", "code": code, "age_hours": round(age_h, 1)}
    return {"bias": call["bias"], "score": call["score"], "code": code, "age_hours": round(age_h, 1)}


def weekend_block(now: datetime | None = None) -> bool:
    """The desk's weekend rule: no new trades from Friday 19:00 UTC until Sunday 23:00 UTC."""
    now = now or datetime.now(timezone.utc)
    wd, hour = now.weekday(), now.hour
    return (wd == 4 and hour >= 19) or wd == 5 or (wd == 6 and hour < 23)


def status() -> dict[str, Any]:
    with _lock:
        return {"enabled": enabled(), "url": _url(), "markets": len(_state["calls"]), "error": _state["error"],
                "fetched_age_seconds": (round(time.monotonic() - _state["fetched_at"], 1)
                                        if _state["fetched_at"] else None)}


def _set_calls_for_tests(calls: dict[str, dict[str, Any]]) -> None:
    with _lock:
        _state.update(calls=calls, fetched_at=time.monotonic(), refreshing=False, error=None)


__all__ = ["DEFAULT_URL", "desk_call", "desk_code", "parse_calls", "weekend_block", "status", "enabled"]
