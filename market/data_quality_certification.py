"""Asset-aware, fail-closed candle certification before signal generation."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from typing import Any, Iterable, Mapping

from core.asset_classes import AssetClass, canonical_asset_class
from core.market_catalog import get_market, open_seconds_between
from engine.adaptive.data_quality import assess_candle_quality, candle_timestamp, normalise_candles


@dataclass(frozen=True, slots=True)
class MarketDataCertification:
    usable: bool
    quarantined: bool
    asset_class: str
    timeframe: str
    score: float
    reasons: tuple[str, ...]
    session_gap_count: int
    timezone_error_count: int
    corporate_action_adjusted: bool | None
    contract_metadata_valid: bool | None
    feed_type: str | None

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


_SECONDS = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400}


def _home_zone(symbol: str | None) -> tzinfo:
    try:
        from zoneinfo import ZoneInfo

        from core.asset_registry import resolve_asset_spec

        return ZoneInfo(resolve_asset_spec(str(symbol)).timezone) if symbol else timezone.utc
    except Exception:
        return timezone.utc


def _is_expected_closure(
    previous_ms: int,
    current_ms: int,
    asset_class: AssetClass,
    *,
    symbol: str | None = None,
    interval_seconds: int = 3600,
) -> bool:
    if asset_class is AssetClass.CRYPTO:
        return False
    previous = datetime.fromtimestamp(previous_ms / 1000, tz=timezone.utc)
    current = datetime.fromtimestamp(current_ms / 1000, tz=timezone.utc)
    market = get_market(symbol)
    if market is not None and market.session:
        # Coffee, sugar, corn ... keep their own hours: only trading time without candles is a hole.
        # One bar of tolerance, because feeds stamp the opening bar on the hour or on the open.
        missing = open_seconds_between(market, previous + timedelta(seconds=interval_seconds), current)
        return missing <= interval_seconds
    if asset_class in {AssetClass.EQUITY, AssetClass.INDEX}:
        # The market's own day decides: Sydney opens at 23:00 UTC, so its nights lie inside one UTC
        # day and AUS200 was refused on every chart (30 Dec 2026).
        zone = _home_zone(symbol)
        if previous.astimezone(zone).date() != current.astimezone(zone).date():
            return True
    elapsed_hours = (current - previous).total_seconds() / 3600.0

    def _dates_between():
        cursor = previous.date()
        while cursor <= current.date():
            yield cursor
            cursor += timedelta(days=1)

    # FX and commodity feeds legitimately skip the Friday-close to Sunday-open
    # interval. Keep this bounded so a week-long outage is never normalized as
    # a routine closure merely because it crosses a Saturday.
    if elapsed_hours <= 80.0 and any(day.weekday() == 5 for day in _dates_between()):
        return True

    # Calendar holidays are expected closures, but only for bounded gaps. This
    # prevents a multi-day provider outage from being excused merely because a
    # holiday happened somewhere inside the interval.
    if elapsed_hours <= 96.0 and asset_class in {AssetClass.FOREX, AssetClass.COMMODITY}:
        try:
            from data.market_hours import CME_HOLIDAYS, FX_REDUCED_LIQUIDITY

            holiday_set = CME_HOLIDAYS if asset_class is AssetClass.COMMODITY else FX_REDUCED_LIQUIDITY
            if any(day in holiday_set for day in _dates_between()):
                return True
        except Exception:
            pass

    # Many FX and futures feeds omit a short rollover/maintenance window. A
    # bounded overnight gap is expected; an equivalent arbitrary intraday hole
    # is not. FX rollovers can occur before UTC midnight, so explicitly accept
    # a tightly bounded gap overlapping the common 21:00-22:00 UTC rollover.
    if asset_class is AssetClass.FOREX and elapsed_hours <= 3.0:
        cursor = previous.date()
        while cursor <= current.date():
            rollover_start = datetime.combine(cursor, datetime.min.time(), tzinfo=timezone.utc).replace(
                hour=20, minute=30
            )
            rollover_end = datetime.combine(cursor, datetime.min.time(), tzinfo=timezone.utc).replace(
                hour=22, minute=30
            )
            if previous <= rollover_end and current >= rollover_start:
                return True
            cursor += timedelta(days=1)

    # Regional cash-index feeds can contain scheduled lunch recesses. Only
    # known registry calendars receive this exemption; all other intraday gaps
    # remain fail-closed.
    if asset_class is AssetClass.INDEX and symbol and elapsed_hours <= 2.5:
        try:
            from core.asset_registry import resolve_asset_spec

            spec = resolve_asset_spec(symbol)
            local_previous = previous.astimezone(__import__("zoneinfo").ZoneInfo(spec.timezone))
            local_current = current.astimezone(__import__("zoneinfo").ZoneInfo(spec.timezone))
            lunch_windows = {
                "japan_equity": ((11, 20), (12, 40)),
                "hong_kong_equity": ((11, 50), (13, 10)),
                "singapore_equity": ((11, 50), (13, 10)),
            }
            window = lunch_windows.get(spec.session_calendar)
            if window and local_previous.date() == local_current.date():
                start_hm, end_hm = window
                lunch_start = local_previous.replace(hour=start_hm[0], minute=start_hm[1], second=0, microsecond=0)
                lunch_end = local_previous.replace(hour=end_hm[0], minute=end_hm[1], second=0, microsecond=0)
                if local_previous <= lunch_end and local_current >= lunch_start:
                    return True
        except Exception:
            pass

    # CME-style commodity feeds commonly omit the daily 21:00-22:00 UTC
    # maintenance window. Treat only a tightly bounded gap that overlaps that
    # window as expected; arbitrary same-day holes still fail closed.
    if asset_class is AssetClass.COMMODITY and elapsed_hours <= interval_seconds / 3600.0 + 1.0:
        cursor = previous.date()
        while cursor <= current.date():
            maintenance_start = datetime.combine(cursor, datetime.min.time(), tzinfo=timezone.utc).replace(hour=21)
            maintenance_end = maintenance_start + timedelta(hours=1)
            if previous <= maintenance_end and current >= maintenance_start:
                return True
            cursor += timedelta(days=1)
    return False


#: One short hole deep in the history does not make a chart unusable (30 Dec 2026): Yahoo's nine
#: missing hours on 24 Dec took gold, silver, oil and gas off the 1h chart for 9 days and off the 4h
#: chart for over a month, and one missing Coinbase candle did the same to every coin's 4h chart.
#: Holes stay fatal when they are recent or add up to more than this share of the candles.
MINOR_GAP_SHARE = 0.05
MINOR_GAP_CLEAN_BARS = 20

_CASH_SESSIONS = {
    "us_equity": ((9, 30), (16, 0)),
    "europe_equity": ((9, 0), (17, 30)),
    "uk_equity": ((8, 0), (16, 30)),
    "japan_equity": ((9, 0), (15, 30)),
    "australia_equity": ((10, 0), (16, 15)),
    "hong_kong_equity": ((9, 30), (16, 15)),
    "singapore_equity": ((9, 0), (17, 20)),
}


def _is_cash_index_feed(rows: list[dict[str, Any]], symbol: str | None, interval_seconds: int) -> bool:
    """Do the candles themselves show a cash index: only bars that touch the home session?

    Stored candles carry no provider, so every stored index chart used to be refused. CFDs and
    futures trade through the night and fail this; daily bars must be stamped at the local
    midnight or the session open, as cash feeds are.
    """
    if not symbol or len(rows) < 20:
        return False
    try:
        from zoneinfo import ZoneInfo

        from core.asset_registry import resolve_asset_spec

        spec = resolve_asset_spec(symbol)
        session = _CASH_SESSIONS.get(spec.session_calendar)
        if session is None:
            return False
        zone = ZoneInfo(spec.timezone)
    except Exception:
        return False
    opened, closed = (hour * 60 + minute for hour, minute in session)
    for row in rows:
        timestamp = candle_timestamp(row)
        if timestamp is None:
            return False
        local = datetime.fromtimestamp(timestamp / 1000, tz=timezone.utc).astimezone(zone)
        minute = local.hour * 60 + local.minute
        if local.weekday() >= 5:
            return False
        if interval_seconds >= 86400:
            if minute not in {0, opened}:
                return False
        elif minute > closed or minute + interval_seconds // 60 <= opened:
            return False
    return True


def _missing_bars(previous_ms: int, current_ms: int, expected_ms: int, symbol: str | None) -> int:
    """Bars missing between two candles; for markets with short exchange hours only trading time counts.

    Otherwise one lost morning before Christmas counted the whole holiday weekend as missing coffee bars.
    """
    market = get_market(symbol)
    if market is None or not market.session:
        return max(1, round((current_ms - previous_ms) / expected_ms) - 1)
    first_missing = datetime.fromtimestamp((previous_ms + expected_ms) / 1000, tz=timezone.utc)
    current = datetime.fromtimestamp(current_ms / 1000, tz=timezone.utc)
    return max(1, round(open_seconds_between(market, first_missing, current) * 1000 / expected_ms))


def certify_market_candles(
    candles: Iterable[Mapping[str, Any]],
    *,
    asset_class: object,
    timeframe: str,
    provider: str = "unknown",
    symbol: str | None = None,
    data_age_seconds: float | None = None,
    metadata: Mapping[str, Any] | None = None,
    minimum_candles: int = 30,
) -> MarketDataCertification:
    canonical = canonical_asset_class(asset_class)
    rows = normalise_candles(candles)
    base = assess_candle_quality(
        rows,
        timeframe=timeframe,
        provider=provider,
        data_age_seconds=data_age_seconds,
        minimum_candles=minimum_candles,
    )
    meta = dict(metadata or {})
    reasons = [reason for reason in base.reasons if not reason.startswith("gaps:")]
    expected_ms = _SECONDS.get(str(timeframe).lower(), 3600) * 1000
    session_gap_count = 0
    last_gap_index = -1
    timezone_errors = 0
    previous: int | None = None
    for index, row in enumerate(rows):
        timestamp = candle_timestamp(row)
        if timestamp is None:
            timezone_errors += 1
            continue
        if timestamp > int(datetime.now(timezone.utc).timestamp() * 1000) + expected_ms:
            timezone_errors += 1
        if (
            previous
            and timestamp - previous > expected_ms * 1.8
            and not _is_expected_closure(
                previous, timestamp, canonical, symbol=symbol, interval_seconds=expected_ms // 1000
            )
        ):
            session_gap_count += _missing_bars(previous, timestamp, expected_ms, symbol)
            last_gap_index = index
        previous = timestamp
    if session_gap_count:
        minor = (
            session_gap_count <= len(rows) * MINOR_GAP_SHARE and len(rows) - last_gap_index >= MINOR_GAP_CLEAN_BARS
        )
        reasons.append(f"{'minor' if minor else 'unexpected'}_session_gaps:{session_gap_count}")
    if timezone_errors:
        reasons.append(f"timezone_errors:{timezone_errors}")

    corporate_adjusted: bool | None = None
    contract_valid: bool | None = None
    feed_type = str(meta.get("feed_type") or "").strip().lower() or None
    if canonical is AssetClass.EQUITY:
        corporate_adjusted = bool(meta.get("split_adjusted") and meta.get("dividend_adjusted"))
        if meta.get("corporate_actions_required") and not corporate_adjusted:
            reasons.append("unadjusted_corporate_actions")
    elif canonical is AssetClass.COMMODITY and str(meta.get("instrument_type") or "").lower() in {
        "future",
        "futures",
        "continuous_future",
    }:
        contract_valid = bool(meta.get("contract_expiry") and meta.get("roll_method"))
        if not contract_valid:
            reasons.append("missing_contract_roll_metadata")
    elif canonical is AssetClass.INDEX:
        if feed_type is None:
            provider_name = str(provider or "").strip().lower()
            if any(token in provider_name for token in ("yahoo", "yfinance")):
                feed_type = "cash_index"
            elif any(token in provider_name for token in ("metaapi", "oanda", "broker")):
                feed_type = "cfd"
            elif _is_cash_index_feed(rows, symbol, expected_ms // 1000):
                feed_type = "cash_index"
        if feed_type not in {"cash_index", "cfd", "future", "continuous_future"}:
            reasons.append("ambiguous_index_feed_type")
    elif canonical is AssetClass.CRYPTO and meta.get("exchange_outage"):
        reasons.append("exchange_outage")
    elif (
        canonical is AssetClass.FOREX
        and meta.get("quote_conversion_required")
        and not meta.get("quote_conversion_rate")
    ):
        reasons.append("missing_quote_currency_conversion")

    fatal_prefixes = (
        "insufficient_candles",
        "stale_candles",
        "impossible_ohlc",
        "missing_prices",
        "duplicates",
        "unexpected_session_gaps",
        "timezone_errors",
        "unadjusted_corporate_actions",
        "missing_contract_roll_metadata",
        "ambiguous_index_feed_type",
        "exchange_outage",
        "missing_quote_currency_conversion",
    )
    fatal = any(reason.startswith(fatal_prefixes) for reason in reasons)
    score = max(0.0, base.score - min(0.5, 0.03 * session_gap_count + 0.1 * timezone_errors))
    return MarketDataCertification(
        usable=bool(base.usable and not fatal),
        quarantined=fatal,
        asset_class=canonical.value,
        timeframe=str(timeframe).lower(),
        score=round(score, 4),
        reasons=tuple(reasons),
        session_gap_count=session_gap_count,
        timezone_error_count=timezone_errors,
        corporate_action_adjusted=corporate_adjusted,
        contract_metadata_valid=contract_valid,
        feed_type=feed_type,
    )
