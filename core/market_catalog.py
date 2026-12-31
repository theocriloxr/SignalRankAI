"""One table for the markets added on 30 Dec 2026 (metals, energies, softs, indices, FX, ETFs).

Owner request: support every folder of the broker's symbol list (crypto, energies, equities, ETFs,
forex major/minor/exotic/micro, metals, soft commodities, stock indices). Each market used to need
an entry in a dozen separate tables (registry, Yahoo, OANDA, sessions, live quotes, pip sizes,
price limits, broker names); those tables now read this one, so a new market is one row here.

Prices use the exchange's own unit, the one the free candle feed uses: coffee, sugar, cotton and
orange juice in US cents per pound, corn, wheat and soybeans in US cents per bushel. A quote source
in dollars is converted with ``quote_scale``.

``session`` holds the local opening hours as ``(open, close)`` minutes. A window whose open is later
than its close starts the evening before (futures: Sunday evening opens Monday's session).

``spread_bp`` is the usual spread in 1/100 of a percent, measured on 30 Dec 2026 where a free quote
exists. The engine drops an idea in these markets when the spread would eat too much of its risk.

"Forex micro" symbols are the normal pairs with an account suffix (services/broker_symbols.py maps
them); "conversions" are the broker's own helper pairs for account currencies, not trade ideas.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Iterable
from zoneinfo import ZoneInfo


def _m(text: str) -> tuple[int, int]:
    start, end = text.split("-")
    return tuple(int(part[:2]) * 60 + int(part[3:]) for part in (start, end))  # type: ignore[return-value]


@dataclass(frozen=True, slots=True)
class Market:
    symbol: str
    asset_class: str
    subtype: str
    label: str
    timezone: str = "UTC"
    calendar: str = "commodity_23_5"
    session: tuple[tuple[int, int], ...] = ()
    aliases: tuple[str, ...] = ()
    yahoo: str | None = None
    oanda: str | None = None
    tradingview: str | None = None
    quote_scale: float = 1.0
    unit: str = ""
    pip: float = 0.01
    contract: float = 1.0
    bounds: tuple[float, float] | None = None
    spread_bp: float | None = None


_NY = "America/New_York"
_GRAIN = (_m("20:00-08:45"), _m("09:30-14:20"))
_CENTS_BU = "US cents per bushel"
_CENTS_LB = "US cents per pound"

_ROWS: tuple[Market, ...] = (
    # Metals and energies trade the normal 23-hour commodity session.
    Market("XPTUSD", "commodity", "metal", "Platinum", aliases=("PLATINUM",), yahoo="PL=F", oanda="XPT_USD",
           tradingview="TVC:PLATINUM", unit="US dollars per ounce", pip=0.1, contract=100.0, bounds=(200.0, 10000.0),
           spread_bp=26.0),
    Market("XPDUSD", "commodity", "metal", "Palladium", aliases=("PALLADIUM",), yahoo="PA=F", oanda="XPD_USD",
           unit="US dollars per ounce", pip=0.1, contract=100.0, bounds=(200.0, 10000.0), spread_bp=60.0),
    Market("COPPER", "commodity", "metal", "Copper", aliases=("XCUUSD", "COPPERUSD"), yahoo="HG=F", oanda="XCU_USD",
           tradingview="OANDA:XCUUSD", unit="US dollars per pound", pip=0.001, contract=25000.0, bounds=(1.0, 50.0),
           spread_bp=5.0),
    Market("NATGAS", "commodity", "energy", "Natural gas", aliases=("XNGUSD", "NATURALGAS", "NGAS"), yahoo="NG=F",
           oanda="NATGAS_USD", tradingview="OANDA:NATGASUSD", unit="US dollars per MMBtu", pip=0.001,
           contract=10000.0, bounds=(0.25, 100.0), spread_bp=36.0),
    # Soft commodities and grains keep their own exchange hours (New York time).
    Market("COFFEE", "commodity", "soft", "Coffee (Arabica)", _NY, "softs", (_m("04:15-13:30"),),
           ("COFFEEUSD", "ARABICA"), "KC=F", unit=_CENTS_LB, pip=0.05, contract=37500.0, bounds=(30.0, 3000.0),
           spread_bp=20.0),
    Market("COCOA", "commodity", "soft", "Cocoa", _NY, "softs", (_m("04:45-13:30"),), ("COCOAUSD",), "CC=F",
           unit="US dollars per tonne", pip=1.0, contract=10.0, bounds=(500.0, 50000.0), spread_bp=20.0),
    Market("SUGAR", "commodity", "soft", "Sugar", _NY, "softs", (_m("03:30-13:00"),), ("SUGARUSD",), "SB=F",
           "SUGAR_USD", "OANDA:SUGARUSD", 100.0, _CENTS_LB, 0.01, 112000.0, (2.0, 200.0), 18.0),
    Market("COTTON", "commodity", "soft", "Cotton", _NY, "softs", (_m("21:00-14:20"),), ("COTTONUSD",), "CT=F",
           unit=_CENTS_LB, pip=0.01, contract=50000.0, bounds=(10.0, 1000.0), spread_bp=20.0),
    Market("ORANGEJUICE", "commodity", "soft", "Orange juice", _NY, "softs", (_m("08:00-14:00"),), ("OJUSD",), "OJ=F",
           unit=_CENTS_LB, pip=0.05, contract=15000.0, bounds=(20.0, 3000.0), spread_bp=40.0),
    Market("CORN", "commodity", "grain", "Corn", _NY, "softs", _GRAIN, ("CORNUSD",), "ZC=F", "CORN_USD",
           "OANDA:CORNUSD", 100.0, _CENTS_BU, 0.25, 5000.0, (50.0, 5000.0), 28.0),
    Market("WHEAT", "commodity", "grain", "Wheat", _NY, "softs", _GRAIN, ("WHEATUSD",), "ZW=F", "WHEAT_USD",
           "OANDA:WHEATUSD", 100.0, _CENTS_BU, 0.25, 5000.0, (50.0, 5000.0), 24.0),
    Market("SOYBEAN", "commodity", "grain", "Soybeans", _NY, "softs", _GRAIN, ("SOYBEANS", "SOYBNUSD"), "ZS=F",
           "SOYBN_USD", "OANDA:SOYBNUSD", 100.0, _CENTS_BU, 0.25, 5000.0, (100.0, 10000.0), 16.0),
    # Cash indices, scored in their home session like the others.
    Market("ESP35", "index", "index_cfd", "Spain 35", "Europe/Madrid", "europe_equity", (),
           ("SPA35", "ES35", "IBEX35", "SPAIN35", "^IBEX"), "^IBEX", "ESPIX_EUR", "TVC:IBEX35", pip=1.0,
           bounds=(2000.0, 100000.0)),
    Market("IT40", "index", "index_cfd", "Italy 40", "Europe/Rome", "europe_equity", (),
           ("ITA40", "ITALY40", "FTSEMIB"), "FTSEMIB.MI", None, "TVC:FTMIB", pip=1.0, bounds=(5000.0, 200000.0)),
    Market("NTH25", "index", "index_cfd", "Netherlands 25", "Europe/Amsterdam", "europe_equity", (),
           ("NL25", "NETH25", "AEX25", "AEX", "^AEX"), "^AEX", "NL25_EUR", "TVC:AEX", pip=0.1, bounds=(100.0, 10000.0)),
    Market("SWI20", "index", "index_cfd", "Switzerland 20", "Europe/Zurich", "europe_equity", (),
           ("SMI20", "SUI20", "SWISS20", "CH20", "SMI", "^SSMI"), "^SSMI", "CH20_CHF", "TVC:SSMI", pip=1.0,
           bounds=(2000.0, 100000.0)),
    Market("SGP30", "index", "index_cfd", "Singapore 30", "Asia/Singapore", "singapore_equity", (),
           ("SING30", "SG30", "STI", "^STI"), "^STI", None, "TVC:STI", pip=0.1, bounds=(500.0, 50000.0)),
)

_ETF_LABELS = {
    "SPY": "S&P 500 ETF", "QQQ": "Nasdaq 100 ETF", "IWM": "Russell 2000 ETF", "DIA": "Dow Jones ETF",
    "GLD": "Gold ETF", "SLV": "Silver ETF", "GDX": "Gold miners ETF", "USO": "Oil ETF", "TLT": "20-year Treasuries ETF",
    "HYG": "High-yield bond ETF", "XLE": "Energy sector ETF", "XLF": "Financial sector ETF",
    "XLK": "Technology sector ETF", "XLV": "Health sector ETF", "SMH": "Semiconductor ETF", "ARKK": "Innovation ETF",
    "EEM": "Emerging markets ETF", "EFA": "Developed markets ETF", "FXI": "China large-cap ETF", "EWZ": "Brazil ETF",
}
ETFS: tuple[Market, ...] = tuple(
    Market(symbol, "stock", "etf", label, _NY, "us_equity", yahoo=symbol, spread_bp=2.0)
    for symbol, label in _ETF_LABELS.items()
)

#: Usual spreads of the exotic and thinner pairs (1/100 of a percent). Pairs pegged to the dollar or
#: euro (HKD, DKK) are known to the registry but not scanned: they barely move.
FX_SPREADS_BP = {
    "USDTRY": 25.0, "USDZAR": 14.0, "USDMXN": 10.0, "USDCNH": 5.0, "USDPLN": 14.0, "USDCZK": 14.0, "USDHUF": 30.0,
    "USDSEK": 8.0, "USDNOK": 8.0, "USDSGD": 4.0, "EURSEK": 8.0, "EURNOK": 8.0, "EURPLN": 12.0, "EURHUF": 25.0,
    "EURCZK": 12.0, "EURTRY": 30.0, "EURZAR": 18.0, "EURMXN": 14.0, "EURSGD": 5.0, "GBPSGD": 6.0, "GBPZAR": 20.0,
    "GBPSEK": 10.0, "GBPNOK": 10.0, "AUDSGD": 6.0, "NZDSGD": 7.0, "SGDJPY": 6.0, "NOKJPY": 12.0, "SEKJPY": 12.0,
    "ZARJPY": 20.0, "MXNJPY": 14.0, "CHFSGD": 8.0,
}

#: Liquid US shares beyond the broker's first list. The broker offers 455; these are the ones with
#: enough trading for the usual stop sizes. Discovery can still add others.
STOCKS = (
    "AVGO", "JPM", "V", "MA", "BAC", "GS", "UNH", "LLY", "JNJ", "ABBV", "MRK", "PFE", "XOM", "CVX", "WMT",
    "COST", "HD", "PG", "KO", "PEP", "MCD", "NKE", "DIS", "ORCL", "CRM", "ADBE", "INTC", "QCOM", "MU", "TXN", "PLTR",
    "UBER", "COIN", "PYPL", "BA", "CAT", "GE", "BABA", "SHOP",
)

MARKETS: dict[str, Market] = {row.symbol: row for row in (*_ROWS, *ETFS)}
_BY_ALIAS = {alias: row.symbol for row in _ROWS for alias in (row.symbol, *row.aliases)}


def compact(symbol: object) -> str:
    raw = str(symbol or "").upper().strip()
    raw = raw.split(":", 1)[-1]
    return raw if raw.startswith("^") else raw.replace("/", "").replace("_", "").replace("-", "")


def get_market(symbol: object) -> Market | None:
    key = compact(symbol)
    return MARKETS.get(_BY_ALIAS.get(key, key))


def rows(*asset_classes: str) -> tuple[Market, ...]:
    return tuple(row for row in MARKETS.values() if not asset_classes or row.asset_class in asset_classes)


def extended_symbols() -> tuple[str, ...]:
    """Everything scanned in the slow rotation, one class after another so each gets its turn."""
    groups: list[list[str]] = [
        [r.symbol for r in _ROWS if r.asset_class == "commodity"],
        list(FX_SPREADS_BP),
        [r.symbol for r in _ROWS if r.asset_class == "index"],
        [r.symbol for r in ETFS],
        list(STOCKS),
    ]
    mixed: list[str] = []
    while any(groups):
        mixed.extend(group.pop(0) for group in groups if group)
    return tuple(mixed)


def extended_scan_list(already_scanned: Iterable[str]) -> list[str]:
    """Catalogue markets the main scan list does not already hold (``ENGINE_EXTENDED_MARKETS=0`` = none)."""
    if str(os.getenv("ENGINE_EXTENDED_MARKETS", "1")).strip().lower() in {"0", "false", "no", "off"}:
        return []
    present = {compact(symbol) for symbol in already_scanned}
    present |= {market.symbol for market in map(get_market, tuple(present)) if market is not None}
    return [symbol for symbol in extended_symbols() if symbol not in present]


def usual_spread_bp(symbol: object) -> float | None:
    key = compact(symbol)
    market = get_market(key)
    return market.spread_bp if market is not None else FX_SPREADS_BP.get(key)


_CURRENCIES = frozenset(
    "USD EUR GBP JPY CHF AUD CAD NZD SEK NOK DKK SGD HKD ZAR MXN TRY PLN HUF CZK CNH THB ILS BRL IDR ARS INR".split()
)


def looks_like_pair(symbol: object) -> bool:
    """Six letters ending in a currency: EURUSD and XAUUSD, but not COPPER, COFFEE or NATGAS."""
    key = compact(symbol)
    return len(key) == 6 and key.isalpha() and key[3:] in _CURRENCIES


# --------------------------------------------------------------------------------------------------
# Sessions
# --------------------------------------------------------------------------------------------------


def _windows(market: Market, first: datetime, last: datetime) -> Iterable[tuple[datetime, datetime]]:
    """UTC trading windows that can touch ``first``..``last``."""
    from data.market_hours import CME_HOLIDAYS

    zone = ZoneInfo(market.timezone)
    day = first.astimezone(zone).date() - timedelta(days=1)
    final = last.astimezone(zone).date() + timedelta(days=1)
    while day <= final:
        if day.weekday() < 5 and day not in CME_HOLIDAYS:
            midnight = datetime(day.year, day.month, day.day)
            for opened, closed in market.session:
                start = midnight + timedelta(minutes=opened, days=-1 if opened > closed else 0)
                end = midnight + timedelta(minutes=closed)
                yield start.replace(tzinfo=zone).astimezone(timezone.utc), end.replace(tzinfo=zone).astimezone(timezone.utc)
        day += timedelta(days=1)


def is_open(market: Market, now: datetime) -> bool:
    return any(start <= now < end for start, end in _windows(market, now, now))


def open_seconds_between(market: Market, start: datetime, end: datetime) -> float:
    """Trading time between two moments. Zero for a gap that is only the exchange being closed."""
    if end <= start:
        return 0.0
    total = 0.0
    for opened, closed in _windows(market, start, end):
        total += max(0.0, (min(end, closed) - max(start, opened)).total_seconds())
    return total


def last_close_before(market: Market, now: datetime) -> datetime | None:
    closes = [end for _, end in _windows(market, now - timedelta(days=6), now) if end <= now]
    return max(closes) if closes else None


__all__ = [
    "ETFS", "FX_SPREADS_BP", "MARKETS", "Market", "STOCKS", "compact", "extended_scan_list", "extended_symbols", "get_market", "is_open",
    "last_close_before", "looks_like_pair", "open_seconds_between", "rows", "usual_spread_bp",
]
