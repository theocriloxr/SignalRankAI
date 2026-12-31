from __future__ import annotations

import os
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Iterable

from core.market_catalog import get_market


INDEX_SYMBOLS = {
    "US30",
    "DJI",
    "DOW",
    "US500",
    "SPX",
    "SPX500",
    "US100",
    "NAS100",
    "NDX",
    "RUSSELL2000",
    "RUT",
    "GER40",
    "DAX",
    "UK100",
    "FTSE",
    "FRA40",
    "CAC40",
    "JPN225",
    "NIKKEI",
    "HK50",
    "AUS200",
    "VIX",
}

COMMODITY_SYMBOLS = {
    "GOLD",
    "SILVER",
    "XAUUSD",
    "XAGUSD",
    "XPTUSD",
    "XPDUSD",
    "WTI",
    "USOIL",
    "BRENT",
    "UKOIL",
    "NATGAS",
    "CORN",
    "WHEAT",
    "SOYBEAN",
    "COFFEE",
    "COCOA",
    "SUGAR",
    "COTTON",
}

FX_CODES = {"USD", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF", "NZD", "SEK", "NOK", "MXN", "ZAR", "TRY"}

DEFAULT_ASSET_SESSIONS: dict[str, tuple[str, ...]] = {
    "crypto": ("24/7", "London", "New York"),
    "fx": ("Tokyo", "London", "New York", "Overlap"),
    "forex": ("Tokyo", "London", "New York", "Overlap"),
    "commodity": ("London", "New York"),
    "index": ("London", "New York"),
    "indices": ("London", "New York"),
    "stock": ("New York",),
    "equity": ("New York",),
}


@dataclass(frozen=True, slots=True)
class AssetProfile:
    symbol: str
    canonical_symbol: str
    asset_class: str
    subclass: str
    aliases: tuple[str, ...] = ()
    sessions: tuple[str, ...] = ()
    preferred_timeframes: tuple[str, ...] = ()
    recommended_profiles: tuple[str, ...] = ()
    provider_symbols: dict[str, str | None] = field(default_factory=dict)
    broker_symbols: dict[str, str | None] = field(default_factory=dict)
    enabled: bool = True
    health_score: float = 75.0
    discovered_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))


def normalize_symbol(symbol: Any) -> str:
    """Normalize through the one canonical registry used by runtime routing."""
    from core.asset_registry import canonicalize_asset

    return canonicalize_asset(str(symbol or ""))


def classify_asset(symbol: Any) -> str:
    """Return the canonical registry class; unknown symbols stay fail-closed."""
    from core.asset_registry import resolve_asset_spec

    asset_class = str(resolve_asset_spec(str(symbol or "")).asset_class or "unknown")
    return "fx" if asset_class == "forex" else asset_class


def _subclass(symbol: str, asset_class: str) -> str:
    if asset_class == "crypto":
        base = symbol.replace("USDT", "").replace("USDC", "")
        return "large_cap" if base in {"BTC", "ETH", "SOL", "BNB", "XRP", "ADA", "DOGE"} else "altcoin"
    if asset_class == "fx":
        return (
            "major"
            if symbol in {"EURUSD", "GBPUSD", "USDJPY", "USDCHF", "USDCAD", "AUDUSD", "NZDUSD"}
            else "minor_or_exotic"
        )
    market = get_market(symbol)
    if asset_class == "commodity":
        if market is not None and market.subtype in {"metal", "energy"}:
            return market.subtype
        if symbol in {"XAUUSD", "XAGUSD", "XPTUSD", "XPDUSD"}:
            return "metal"
        if symbol in {"WTI", "USOIL", "BRENT", "UKOIL", "NATGAS"}:
            return "energy"
        return "agriculture"
    if asset_class == "index":
        if symbol in {"US30", "DJI", "SPX500", "SPX", "NAS100", "NDX", "RUSSELL2000", "RUT"}:
            return "us_index"
        if symbol in {"GER40", "UK100", "FRA40", "EU50"} or (market is not None and market.calendar == "europe_equity"):
            return "europe_index"
        return "global_index"
    return "etf" if market is not None and market.subtype == "etf" else "equity"


def _recommended_profiles(asset_class: str, symbol: str) -> tuple[str, ...]:
    if asset_class in {"crypto", "fx"}:
        return ("scalp", "day", "swing")
    if asset_class in {"commodity", "index"}:
        return ("day", "swing", "position")
    return ("day", "swing", "position")


def _preferred_timeframes(asset_class: str) -> tuple[str, ...]:
    if asset_class == "crypto":
        return ("1m", "5m", "15m", "1h", "4h")
    if asset_class == "fx":
        return ("5m", "15m", "1h", "4h")
    if asset_class in {"commodity", "index"}:
        return ("5m", "15m", "1h", "4h", "1d")
    return ("15m", "1h", "4h", "1d")


def build_asset_profile(symbol: Any, provider_symbols: dict[str, str | None] | None = None) -> AssetProfile:
    canonical = normalize_symbol(symbol)
    asset_class = classify_asset(canonical)
    aliases = tuple(sorted({str(symbol or "").upper().strip(), canonical} - {""}))
    try:
        from services.asset_mapper import get_all_providers_for_asset

        mapped = get_all_providers_for_asset(canonical)
    except Exception:
        mapped = {}
    if provider_symbols:
        mapped.update(provider_symbols)
    return AssetProfile(
        symbol=canonical,
        canonical_symbol=canonical,
        asset_class=asset_class,
        subclass=_subclass(canonical, asset_class),
        aliases=aliases,
        sessions=DEFAULT_ASSET_SESSIONS.get(asset_class, ("New York",)),
        preferred_timeframes=_preferred_timeframes(asset_class),
        recommended_profiles=_recommended_profiles(asset_class, canonical),
        provider_symbols=mapped,
        broker_symbols={
            "mt5": mapped.get("mt5") or canonical,
            "binance": mapped.get("binance"),
            "bybit": canonical if asset_class == "crypto" else None,
        },
        enabled=canonical not in _disabled_assets(),
    )


def _disabled_assets() -> set[str]:
    raw = os.getenv("DISABLED_ASSETS", "")
    return {normalize_symbol(x) for x in raw.split(",") if x.strip()}


def discover_asset_universe(limit_per_class: int = 25) -> list[AssetProfile]:
    """Build the current tradable universe from provider discovery plus stable fallbacks."""
    symbols: list[str] = []
    try:
        from data.pair_discovery import (
            get_trending_crypto_pairs,
            get_trending_fx_pairs,
            get_trending_stock_tickers,
            get_trending_commodity_tickers,
            get_trending_index_tickers,
        )

        for fn in (
            get_trending_crypto_pairs,
            get_trending_fx_pairs,
            get_trending_commodity_tickers,
            get_trending_index_tickers,
            get_trending_stock_tickers,
        ):
            try:
                symbols.extend(fn(limit_per_class) or [])
            except Exception:
                continue
    except Exception:
        pass
    static_explicit = str(os.getenv("ALLOW_STATIC_ASSET_FALLBACK", "0") or "0").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }
    # Never invent a tradable universe merely because the runtime is staging,
    # development or temporarily offline. A deterministic static universe is
    # available only as an explicit diagnostic opt-in and is rejected by the
    # production-readiness/live-execution gates. Tests that need fixtures should
    # inject provider results or set ALLOW_STATIC_ASSET_FALLBACK=1 themselves.
    if not symbols and static_explicit:
        symbols = [
            "BTCUSDT",
            "ETHUSDT",
            "SOLUSDT",
            "EURUSD",
            "GBPUSD",
            "USDJPY",
            "XAUUSD",
            "XAGUSD",
            "SPX500",
            "NAS100",
            "US30",
            "AAPL",
            "NVDA",
        ]
    profiles: list[AssetProfile] = []
    seen: set[str] = set()
    for symbol in symbols:
        profile = build_asset_profile(symbol)
        if profile.canonical_symbol in seen or not profile.enabled:
            continue
        seen.add(profile.canonical_symbol)
        profiles.append(profile)
    return profiles


def filter_profiles(
    profiles: Iterable[AssetProfile],
    *,
    asset_classes: Iterable[str] | None = None,
    trade_profile: str | None = None,
) -> list[AssetProfile]:
    wanted_classes = {str(x).lower().strip() for x in (asset_classes or []) if str(x).strip()}
    wanted_profile = str(trade_profile or "").lower().strip()
    out: list[AssetProfile] = []
    for profile in profiles:
        if wanted_classes and profile.asset_class not in wanted_classes:
            continue
        if wanted_profile and wanted_profile != "all" and wanted_profile not in profile.recommended_profiles:
            continue
        out.append(profile)
    return out
