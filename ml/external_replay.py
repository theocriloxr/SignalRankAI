"""Extra training rows from long public market history (owner request, 8 Nov 2026).

"Retrain on more data, even data you can source from the internet, in addition
to everything the bot has." The bot's own outcomes stay the anchor; this adds
labelled setups replayed on years of public candles:

* Instruments: the bot's own traded pairs plus the whole broker universe
  (``universe_pairs``), replayed round-robin across asset classes (23 Nov 2026).
* Source: the same public feeds strategy discovery already uses
  (Binance public market data for crypto, Yahoo chart history otherwise) via
  ``ml.strategy_discovery.load_history``. No keys, no broker calls.
* Setups: the deterministic entry families in ``strategies.discovered`` (trend
  pullback, Donchian/volume/squeeze breakouts, RSI/Bollinger/VWAP reversion,
  ATR momentum ...) on the instruments and timeframes the bot actually trades.
* Label: the trainer's own rule. Enter at the next bar's open, stop 1 ATR,
  TP1 at ``ML_EXTERNAL_REPLAY_TP1_R`` (default 1.5R); TP1 first is a win, stop
  first (or both in one bar) is a loss, the time stop is a loss with barrier
  ``time``. Costs are not needed for a TP1/stop label.
* Features: the versioned live contract (velocity, ATR, volume, ADX, higher
  timeframe trend from closed bars only), so nothing a live signal would not
  know is used.

Guards that keep the quality gate honest:

* Every replayed bar is at least a day older than the start of the bot's
  calibration/validation windows (the ``ML_MODEL_FIT_RATIO`` point of its own
  rows; until 10 Nov 2026 the oldest row), replay rows are fit-only and never
  exceed ``ML_EXTERNAL_REPLAY_MAX_RATIO`` (default and maximum 2.0) times the
  bot's rows. Calibration, validation, the promotion quality gate and the
  champion comparison are measured on the bot's own outcomes only.
* Macro trends (DXY, VIX, US10Y) are filled from the same keyless history with
  the live definition (``macro_trend_bars``), not left at zero.
* Low weight (``ML_EXTERNAL_REPLAY_WEIGHT``, default 0.25) on top of the
  trainer's recency decay. Fetched history is cached on disk for a day.
"""
from __future__ import annotations

import json
import logging
import os
import time
from io import StringIO
from pathlib import Path
from typing import Any, Iterable, Mapping

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)

SOURCE_TYPE = "external_replay"
_TF_SECONDS = {"5m": 300, "15m": 900, "1h": 3600, "4h": 14400, "1d": 86400}
_HOLD = {"5m": 24, "15m": 32, "1h": 24, "4h": 30, "1d": 20}
_HIGHER = {"5m": ("1h", "4h"), "15m": ("1h", "4h"), "1h": ("4h", "1d"), "4h": ("4h", "1d"), "1d": ("1d", "1d")}


def _env_float(name: str, default: float, lo: float, hi: float) -> float:
    try:
        value = float(os.getenv(name, str(default)) or default)
    except (TypeError, ValueError):
        value = default
    return max(lo, min(hi, value))


def enabled() -> bool:
    return str(os.getenv("ML_EXTERNAL_REPLAY_ENABLED", "true")).strip().lower() in {"1", "true", "yes", "on"}


def _normalize_tf(tf: Any) -> str:
    text = str(tf or "").strip().lower()
    return {"24h": "1d", "d": "1d", "60m": "1h", "240m": "4h"}.get(text, text)


# --------------------------------------------------------------------------- history (cached)

def _cache_dir() -> Path:
    return Path(os.getenv("ML_EXTERNAL_REPLAY_CACHE_DIR") or "/tmp/signalrank_external_history")


def _cached_history(symbol: str, klass: str, client: Any) -> dict[str, pd.DataFrame]:
    path = _cache_dir() / f"{symbol.replace('/', '_')}.json"
    ttl = _env_float("ML_EXTERNAL_REPLAY_CACHE_HOURS", 24.0, 1.0, 24.0 * 30) * 3600
    try:
        if path.exists() and time.time() - path.stat().st_mtime < ttl:
            raw = json.loads(path.read_text("utf-8"))
            frames = {}
            for tf, body in raw.items():
                frame = pd.read_json(StringIO(body), orient="split")
                frame.index = pd.to_datetime(frame.index, utc=True)
                frames[tf] = frame
            return frames
    except Exception:
        pass
    from ml.strategy_discovery import load_history

    frames, _source = load_history(symbol, klass, client)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({tf: f.to_json(orient="split", date_format="iso") for tf, f in frames.items()}),
                        "utf-8")
    except Exception:
        pass
    return frames


# --------------------------------------------------------------------------- labelling

def label_entries(ind: pd.DataFrame, bars: np.ndarray, direction: str, stop_atr: float, tp1_r: float,
                  hold: int) -> list[tuple[int, float, float, float, str, int]]:
    """(signal bar, entry, stop, tp1, barrier, resolving bar) per entry; barrier is upper|lower|time.

    The resolving bar is where the label became known (10 Dec 2026): training purges use it so a
    replay row never trains a model whose calibration, validation or walk-forward test window
    starts before that row's outcome was decided (label-overlap leakage).
    """
    o, h, lo, atr = (ind[k].to_numpy(float) for k in ("open", "high", "low", "atr"))
    n, long, out = len(ind), direction == "long", []
    for i in bars:
        j = i + 1
        if j >= n or not np.isfinite(atr[i]) or atr[i] <= 0:
            continue
        entry = o[j]
        risk = stop_atr * atr[i]
        stop = entry - risk if long else entry + risk
        tp1 = entry + tp1_r * risk if long else entry - tp1_r * risk
        barrier, resolved = "time", min(n, j + hold) - 1
        for k in range(j, min(n, j + hold)):
            hit_stop = lo[k] <= stop if long else h[k] >= stop
            hit_tp = h[k] >= tp1 if long else lo[k] <= tp1
            if hit_stop:  # both in one bar counts as a loss (conservative)
                barrier, resolved = "lower", k
                break
            if hit_tp:
                barrier, resolved = "upper", k
                break
        else:
            if j + hold > n:
                continue  # not yet resolved at the end of the data
        out.append((int(i), float(entry), float(stop), float(tp1), barrier, int(resolved)))
    return out


def _closed_higher_trend(index: pd.DatetimeIndex, higher: pd.DataFrame | None, tf: str) -> np.ndarray:
    """SMA20 vs SMA50 of the higher timeframe, using only bars closed before each signal bar."""
    if higher is None or higher.empty or len(higher) < 60:
        return np.zeros(len(index))
    higher = higher.copy()
    higher.index = pd.to_datetime(higher.index, utc=True)
    close = higher["close"].astype(float)
    trend = np.sign(close.rolling(20).mean() - close.rolling(50).mean()).fillna(0.0)
    closes_at = higher.index + pd.Timedelta(seconds=_TF_SECONDS.get(tf, 3600))
    series = pd.Series(trend.to_numpy(), index=closes_at)
    return series.reindex(index, method="ffill").fillna(0.0).to_numpy()


def replay_frame(asset: str, klass: str, tf: str, df: pd.DataFrame, frames: Mapping[str, pd.DataFrame], *,
                 before: pd.Timestamp | None, max_rows: int) -> list[dict[str, Any]]:
    """Labelled training rows for one asset/timeframe, newest first, all strictly before ``before``."""
    from ml.features import live_asset_class_enc  # same encoding as live scoring (10 Nov 2026)
    from strategies.discovered import FAMILY_GRID, VOLUME_FAMILIES, entry_mask, has_volume, indicator_frame

    if df is None or len(df) < 400:
        return []
    df = df.copy()
    df.index = pd.to_datetime(df.index, utc=True)
    ind = indicator_frame(df).iloc[120:]
    if before is not None:
        cutoff = pd.Timestamp(before)
        cutoff = cutoff.tz_localize("UTC") if cutoff.tzinfo is None else cutoff.tz_convert("UTC")
        ind = ind[ind.index < cutoff]
    if len(ind) < 300:
        return []
    hold = _HOLD.get(tf, 24)
    tp1_r = _env_float("ML_EXTERNAL_REPLAY_TP1_R", 1.5, 0.5, 5.0)
    close = ind["close"]
    tr = pd.concat([ind["high"] - ind["low"], (ind["high"] - close.shift(1)).abs(),
                    (ind["low"] - close.shift(1)).abs()], axis=1).max(axis=1)
    atr14, atr50 = tr.rolling(14).mean(), tr.rolling(50).mean()
    vol = ind["volume"].astype(float)
    rel_vol = (vol / vol.shift(1).rolling(20).mean()).replace([np.inf, -np.inf], 0.0).fillna(0.0)
    vel = {n: close.pct_change(n).fillna(0.0) for n in (3, 5, 10)}
    h1, h2 = _HIGHER.get(tf, ("4h", "1d"))
    mtf4 = _closed_higher_trend(ind.index, frames.get(h1), h1)
    mtf1d = _closed_higher_trend(ind.index, frames.get(h2), h2)
    volume_ok = has_volume(ind)
    class_enc = float(live_asset_class_enc(asset))

    taken: dict[tuple[int, str], str] = {}
    for family, grid in FAMILY_GRID.items():
        if family in VOLUME_FAMILIES and not volume_ok:
            continue
        params = grid[len(grid) // 2]  # one representative setting per family
        for direction in ("long", "short"):
            mask = entry_mask(ind, family, params, direction).fillna(False).to_numpy(bool)
            for i in np.flatnonzero(mask):
                taken.setdefault((int(i), direction), family)
    rows: list[dict[str, Any]] = []
    by_direction: dict[str, list[int]] = {"long": [], "short": []}
    for (i, direction) in taken:
        by_direction[direction].append(i)
    weight = _env_float("ML_EXTERNAL_REPLAY_WEIGHT", 0.25, 0.0, 1.0)
    for direction, bars in by_direction.items():
        for i, entry, stop, tp1, barrier, resolved in label_entries(ind, np.array(sorted(bars), dtype=int), direction,
                                                          1.0, tp1_r, hold):
            adx = float(ind["adx"].iloc[i]) if np.isfinite(ind["adx"].iloc[i]) else 0.0
            a14, a50, c = float(atr14.iloc[i] or 0.0), float(atr50.iloc[i] or 0.0), float(close.iloc[i])
            ts = ind.index[i]
            known = ind.index[resolved] + pd.Timedelta(seconds=_TF_SECONDS.get(tf, 3600))  # bar close
            rows.append({
                "signal_id": f"replay:{asset}:{tf}:{direction}:{int(ts.timestamp())}",
                "asset": asset, "timeframe": tf, "direction": direction,
                "strategy_name": f"replay_{taken[(i, direction)]}",
                "regime": "trending" if adx >= 25 else "ranging",
                "entry": entry, "stop_loss": stop, "take_profit": tp1, "rr_ratio": tp1_r,
                "score": 0.0, "strength": 0.5,
                "price_velocity_3": float(vel[3].iloc[i]), "price_velocity_5": float(vel[5].iloc[i]),
                "price_velocity_10": float(vel[10].iloc[i]),
                "price_acceleration_3_10": float(vel[3].iloc[i] - vel[10].iloc[i]),
                "atr_rel": (a14 / c) if c > 0 and np.isfinite(a14) else 0.0,
                "atr_regime": (a14 / a50) if a50 and np.isfinite(a50) and np.isfinite(a14) else 0.0,
                "relative_volume": float(rel_vol.iloc[i]) if volume_ok else 0.0,
                "mtf_4h_trend": float(mtf4[i]), "mtf_1d_trend": float(mtf1d[i]),
                "funding_rate": 0.0, "open_interest_change": 0.0, "asset_class_enc": class_enc, "adx": adx,
                "dxy_trend": 0.0, "vix_trend": 0.0, "us10y_trend": 0.0, "yield_spread": 0.0,
                "minutes_since_high_impact_news": 0.0, "minutes_until_high_impact_news": 0.0,
                "news_event_impact_score": 0.0, "spx_trend": 0.0, "btc_corr": 0.0,
                "partial_tp_progress": 0.0, "false_breakout": 0, "barrier_type": barrier,
                "sample_weight": weight, "source_type": SOURCE_TYPE, "source_weight": weight,
                "created_at": (ts.tz_convert(None) if ts.tzinfo else ts).to_pydatetime(),
                "label_end_at": (known.tz_convert(None) if known.tzinfo else known).to_pydatetime(),
                "target": 1 if barrier == "upper" else 0,
            })
    picked = _balanced_newest(rows, max_rows)
    _set_btc_correlation(picked, frames.get("1d"))
    return picked


def _set_btc_correlation(rows: list[dict[str, Any]], daily: pd.DataFrame | None) -> None:
    """30-day correlation with Bitcoin known at each row's time, as live scoring computes it."""
    if not rows or daily is None or daily.empty:
        return
    import bisect

    from ml.alt_data import btc_correlation_points

    stamps = pd.to_datetime(daily.index, utc=True)
    closes = {int(ts.timestamp() // 86400): float(c) for ts, c in zip(stamps, daily["close"]) if float(c) > 0}
    points = btc_correlation_points(closes)
    times = [p[0] for p in points]
    for row in rows:
        at = bisect.bisect_right(times, pd.Timestamp(row["created_at"], tz="UTC").timestamp()) - 1
        row["btc_corr"] = points[at][1] if at >= 0 else 0.0


def _balanced_newest(rows: list[dict[str, Any]], max_rows: int) -> list[dict[str, Any]]:
    """Newest rows, taken round-robin across setup families so one family cannot dominate."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for row in sorted(rows, key=lambda r: r["created_at"], reverse=True):
        groups.setdefault(row["strategy_name"], []).append(row)
    picked: list[dict[str, Any]] = []
    depth = 0
    while len(picked) < max_rows and any(len(g) > depth for g in groups.values()):
        for group in groups.values():
            if depth < len(group) and len(picked) < max_rows:
                picked.append(group[depth])
        depth += 1
    return picked


# --------------------------------------------------------------------------- macro context

# Live scoring fills these from the engine's daily DXY / VIX / US10Y candles
# (engine/core._fetch_macro_snapshot); replay rows had them hard-coded to zero, so
# the model learned "macro is always flat" from replay (10 Nov 2026). Same keyless
# public source as the rest of replay (Yahoo chart history), closed daily bars only.
MACRO_SERIES = {"dxy_trend": "DX-Y.NYB", "vix_trend": "^VIX", "us10y_trend": "^TNX"}


def macro_trend_bars() -> int:
    try:
        return max(5, int(os.getenv("ML_MACRO_TREND_BARS", "200") or 200))
    except ValueError:
        return 200


def macro_history(client: Any) -> dict[str, pd.Series]:
    from ml.strategy_discovery import fetch_yahoo

    out: dict[str, pd.Series] = {}
    for feature, symbol in MACRO_SERIES.items():
        path = _cache_dir() / f"macro_{symbol.replace('^', '').replace('.', '_')}.json"
        try:
            ttl = _env_float("ML_EXTERNAL_REPLAY_CACHE_HOURS", 24.0, 1.0, 24.0 * 30) * 3600
            if path.exists() and time.time() - path.stat().st_mtime < ttl:
                frame = pd.read_json(StringIO(path.read_text("utf-8")), orient="split")
            else:
                frame = fetch_yahoo(symbol, "1d", client)
                if not frame.empty:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_text(frame.to_json(orient="split", date_format="iso"), "utf-8")
            frame.index = pd.to_datetime(frame.index, utc=True)
            closes = pd.to_numeric(frame["close"], errors="coerce").dropna()
            if len(closes) > 10:
                out[feature] = closes.sort_index()
        except Exception as exc:
            logger.info("[ml_external_replay] macro %s unavailable error=%s", symbol, type(exc).__name__)
    return out


def macro_trend_at(closes: pd.Series, when: Any, bars: int) -> float:
    """(last / first - 1) over the ``bars`` daily closes of days before ``when``."""
    if closes is None or closes.empty:
        return 0.0
    when = pd.Timestamp(when)
    when = when.tz_localize("UTC") if when.tzinfo is None else when.tz_convert("UTC")
    end = int(closes.index.searchsorted(when.normalize(), side="left"))
    if end < 2:
        return 0.0
    window = closes.iloc[max(0, end - bars):end]
    first, last = float(window.iloc[0]), float(window.iloc[-1])
    return (last / first - 1.0) if first else 0.0


def fill_macro(rows: list[dict[str, Any]], history: Mapping[str, pd.Series]) -> int:
    bars = macro_trend_bars()
    filled = 0
    for row in rows:
        when = row.get("created_at")
        if when is None or not history:
            continue
        for feature, closes in history.items():
            row[feature] = float(macro_trend_at(closes, when, bars))
        filled += 1
    return filled


# --------------------------------------------------------------------------- training integration

def _asset_class(asset: str) -> str:
    from ml.strategy_discovery import asset_class

    return asset_class(asset)


def universe_pairs() -> list[tuple[str, str]]:
    """The owner's broker instruments (FX, metals, oil, indices, stocks, crypto), even ones the bot
    has not traded yet, on ``ML_EXTERNAL_REPLAY_UNIVERSE_TIMEFRAMES`` (default 15m,1h,4h)."""
    if str(os.getenv("ML_EXTERNAL_REPLAY_UNIVERSE", "1")).strip().lower() not in {"1", "true", "yes", "on"}:
        return []
    try:
        from core.broker_universe import broker_assets

        assets = list(broker_assets())
    except Exception:
        return []
    tfs = [t.strip() for t in str(os.getenv("ML_EXTERNAL_REPLAY_UNIVERSE_TIMEFRAMES", "15m,1h,4h")).split(",")
           if _normalize_tf(t.strip()) in _TF_SECONDS]
    return [(a, tf) for a in assets for tf in tfs]


def build_rows(pairs: Iterable[tuple[str, str]], *, before: pd.Timestamp | None, budget_rows: int,
               client: Any = None, deadline: float | None = None) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Replay rows for (asset, timeframe) pairs, most-traded assets first, within ``budget_rows`` and a time budget."""
    import httpx

    # Most-traded assets first, all timeframes of an asset together (one history download).
    # Until 15 Nov 2026 pairs ran alphabetically under a 240 s budget: 493 of 502 were
    # skipped, so only AAVE and ADA were ever replayed (135 rows, 15 per pair).
    from collections import Counter

    clean = [(str(a).upper(), _normalize_tf(t)) for a, t in pairs if a and _normalize_tf(t) in _TF_SECONDS]
    asset_freq = Counter(a for a, _ in clean)
    pair_freq = Counter(clean)
    ordered = sorted(pair_freq, key=lambda p: (-asset_freq[p[0]], p[0], -pair_freq[p]))
    # 23 Nov 2026: round-robin across asset classes (an asset's timeframes stay together).
    # Most-traded-first let crypto, ~95 % of the bot's own rows, use the whole row and time
    # budget, so forex, metals, indices and stocks were almost never replayed.
    by_class: dict[str, list[str]] = {}
    for asset, _tf in ordered:
        names = by_class.setdefault(_asset_class(asset), [])
        if asset not in names:
            names.append(asset)
    assets_rr: list[str] = []
    queues = [list(v) for _k, v in sorted(by_class.items())]
    while any(queues):
        for q in queues:
            if q:
                assets_rr.append(q.pop(0))
    rank = {a: i for i, a in enumerate(assets_rr)}
    pairs = sorted(ordered, key=lambda p: (rank[p[0]], -pair_freq[p]))
    report: dict[str, Any] = {"pairs": len(pairs), "assets": {}, "skipped": []}
    if not pairs or budget_rows <= 0:
        return [], report
    floor = int(_env_float("ML_EXTERNAL_REPLAY_MIN_PER_PAIR", 150.0, 1.0, 5000.0))
    per_pair = max(floor, budget_rows // len(pairs))
    owns = client is None
    client = client or httpx.Client(timeout=20.0, headers={"User-Agent": "signalrank-research/1.0"})
    rows: list[dict[str, Any]] = []
    history: dict[str, dict[str, pd.DataFrame]] = {}
    if owns:
        from ml import alt_data

        alt_data._attempt("btc_close", alt_data._load_btc)
    try:
        for asset, tf in pairs:
            if deadline is not None and time.monotonic() > deadline:
                report["skipped"].append(f"{asset}:{tf}:time_budget")
                continue
            if len(rows) >= budget_rows:
                report["skipped"].append(f"{asset}:{tf}:row_budget")
                continue
            try:
                if asset not in history:
                    history.clear()  # one asset's history in memory at a time
                    history[asset] = _cached_history(asset, _asset_class(asset), client)
                frames = history[asset]
                found = replay_frame(asset, _asset_class(asset), tf, frames.get(tf), frames,
                                     before=before, max_rows=per_pair)
            except Exception as exc:
                report["skipped"].append(f"{asset}:{tf}:{type(exc).__name__}")
                continue
            rows.extend(found)
            report["assets"][f"{asset}:{tf}"] = len(found)
        try:
            report["macro_rows"] = fill_macro(rows, macro_history(client))
        except Exception as exc:
            report["macro_error"] = type(exc).__name__
    finally:
        if owns:
            client.close()
    return rows[:budget_rows], report


def augment(df: pd.DataFrame, *, client: Any = None) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Append replay rows to the bot's dataset under the guards in the module docstring."""
    evidence: dict[str, Any] = {"enabled": enabled(), "applied": False, "source_type": SOURCE_TYPE}
    if not enabled():
        return df, evidence
    if df is None or df.empty or not {"asset", "timeframe", "created_at"} <= set(df.columns):
        evidence["reason"] = "no_internal_rows"
        return df, evidence
    internal = df[df.get("source_type", pd.Series("", index=df.index)).astype(str) != SOURCE_TYPE]
    ratio = _env_float("ML_EXTERNAL_REPLAY_MAX_RATIO", 2.0, 0.0, 2.0)
    budget = int(len(internal) * ratio)
    if budget <= 0:
        evidence["reason"] = "ratio_zero"
        return df, evidence
    stamps = pd.to_datetime(internal["created_at"], errors="coerce").dropna()
    if stamps.empty:
        evidence["reason"] = "internal_timestamps_unavailable"
        return df, evidence
    # Replay must stay out of the calibration and validation windows, which start at the
    # model-fit ratio of the bot's own rows (chronological split in ml.train_model). Until
    # 10 Nov 2026 it had to predate the *oldest* row; with months-old archive rows and
    # ~60 days of Yahoo intraday history that left ~100 rows. One day of gap is kept.
    fit_ratio = min(0.85, max(0.55, float(os.getenv("ML_MODEL_FIT_RATIO", "0.70") or 0.70)))
    boundary = stamps.sort_values().iloc[int((len(stamps) - 1) * fit_ratio)] - pd.Timedelta(days=1)
    boundary = min(boundary, stamps.max() - pd.Timedelta(days=1))
    before = pd.Timestamp(boundary).tz_localize("UTC") if pd.Timestamp(boundary).tzinfo is None else pd.Timestamp(boundary)
    deadline = time.monotonic() + _env_float("ML_EXTERNAL_REPLAY_TIMEOUT_SECONDS", 900.0, 10.0, 3600.0)
    pairs = list(internal[["asset", "timeframe"]].dropna().itertuples(index=False, name=None))
    pairs += universe_pairs()
    rows, report = build_rows(pairs, before=before, budget_rows=budget, client=client, deadline=deadline)
    evidence.update(report)
    if not rows:
        evidence["reason"] = "no_replay_rows"
        return df, evidence
    extra = pd.DataFrame(rows)
    # Same exclusions as the bot's own rows (pegged tokens, focused universe).
    try:
        from ml.train_model import _exclude_pegged_assets, _restrict_to_focused_universe

        extra, _ = _exclude_pegged_assets(extra)
        extra, _ = _restrict_to_focused_universe(extra)
    except Exception:
        pass
    combined = pd.concat([df, extra], ignore_index=True, sort=False)
    combined.attrs.update(dict(getattr(df, "attrs", {}) or {}))
    counts = dict(combined.attrs.get("source_counts") or {})
    counts[SOURCE_TYPE] = int(len(extra))
    combined.attrs["source_counts"] = counts
    evidence.update({
        "applied": True, "rows": int(len(extra)), "internal_rows": int(len(internal)),
        "before": before.isoformat(), "win_rate": round(float(extra["target"].mean()), 4) if len(extra) else None,
    })
    combined.attrs["external_replay"] = evidence
    return combined, evidence
