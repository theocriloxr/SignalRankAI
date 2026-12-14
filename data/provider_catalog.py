"""Canonical provider capability and certification catalogue.

This module is deliberately side-effect free.  Importing it never opens a
network or Redis connection.  Live certification is performed explicitly by
``scripts/certify_providers.py``.

The catalogue is the authoritative mapping between product asset classes and
implemented connector adapters.  A connector being importable is *not* proof
that the provider is production certified; certification status is recorded
separately by the certification script.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from enum import Enum
import math
import os
from typing import Any, Callable, Iterable, Mapping, Sequence


class CertificationStatus(str, Enum):
    IMPLEMENTED_NOT_LIVE_VERIFIED = "IMPLEMENTED_NOT_LIVE_VERIFIED"
    IMPLEMENTED_AND_PUBLIC_ENDPOINT_VERIFIED = "IMPLEMENTED_AND_PUBLIC_ENDPOINT_VERIFIED"
    IMPLEMENTED_AND_SANDBOX_VERIFIED = "IMPLEMENTED_AND_SANDBOX_VERIFIED"
    IMPLEMENTED_AND_LIVE_VERIFIED = "IMPLEMENTED_AND_LIVE_VERIFIED"
    IMPLEMENTED_AND_MOCK_VERIFIED = "IMPLEMENTED_AND_MOCK_VERIFIED"
    BLOCKED_MISSING_CREDENTIAL = "BLOCKED_MISSING_CREDENTIAL"
    BLOCKED_REGION = "BLOCKED_REGION"
    BLOCKED_NETWORK = "BLOCKED_NETWORK"
    BLOCKED_ACCOUNT_APPROVAL = "BLOCKED_ACCOUNT_APPROVAL"
    BLOCKED_PAID_PLAN = "BLOCKED_PAID_PLAN"
    BLOCKED_RATE_LIMIT = "BLOCKED_RATE_LIMIT"
    DEPRECATED = "DEPRECATED"
    UNSUITABLE_FOR_PRODUCTION = "UNSUITABLE_FOR_PRODUCTION"
    ANALYSIS_ONLY = "ANALYSIS_ONLY"
    DISABLED = "DISABLED"
    FAILED = "FAILED"


@dataclass(frozen=True, slots=True)
class ProviderSpec:
    key: str
    display_name: str
    connector_module: str | None
    connector_attr: str | None
    asset_classes: tuple[str, ...]
    market_types: tuple[str, ...]
    timeframes: tuple[str, ...]
    roles: tuple[str, ...]
    docs_url: str
    required_env: tuple[str, ...] = ()
    required_env_all: tuple[tuple[str, ...], ...] = ()
    public_endpoint: bool = False
    sandbox: bool = False
    realtime_capable: bool = True
    regional_caveat: str | None = None
    enabled_env: str | None = None
    default_enabled: bool = True
    sample_symbol: str | None = None
    sample_timeframe: str = "1h"
    notes: str = ""

    def configured(self, env: Mapping[str, str] | None = None) -> bool:
        source = os.environ if env is None else env
        any_group_ok = (
            True if not self.required_env else any(str(source.get(name, "")).strip() for name in self.required_env)
        )
        all_groups_ok = all(any(str(source.get(name, "")).strip() for name in group) for group in self.required_env_all)
        return any_group_ok and all_groups_ok

    def enabled(self, env: Mapping[str, str] | None = None) -> bool:
        if not self.enabled_env:
            return self.default_enabled
        source = os.environ if env is None else env
        raw = source.get(self.enabled_env)
        if raw is None:
            return self.default_enabled
        return str(raw).strip().lower() in {"1", "true", "yes", "on"}

    def execution_data_allowed(self, env: Mapping[str, str] | None = None) -> bool:
        """Feed policy only; this never certifies an account or an order."""
        source = os.environ if env is None else env
        if not self.realtime_capable:
            return False
        if self.key == "alpaca":
            return str(source.get("ALPACA_DATA_FEED", "iex")).strip().lower() in {"iex", "sip"}
        if self.key == "marketdata":
            return str(source.get("MARKETDATA_MODE", "live")).strip().lower() == "live"
        return True

    def resolve_connector(self) -> Callable[..., Any] | None:
        """Resolve only connectors explicitly compiled into the provider catalogue."""
        if not self.connector_module or not self.connector_attr:
            return None

        key = (self.connector_module, self.connector_attr)
        if key == ("data.connectors.coinbase_adapter", "get_candles"):
            from data.connectors.coinbase_adapter import get_candles as value
        elif key == ("data.connectors.okx_adapter", "get_candles"):
            from data.connectors.okx_adapter import get_candles as value
        elif key == ("data.connectors.kraken_adapter", "get_candles"):
            from data.connectors.kraken_adapter import get_candles as value
        elif key == ("data.connectors.kucoin_adapter", "get_candles"):
            from data.connectors.kucoin_adapter import get_candles as value
        elif key == ("data.connectors.bybit_adapter", "get_candles"):
            from data.connectors.bybit_adapter import get_candles as value
        elif key == ("data.connectors.binance_adapter", "get_candles"):
            from data.connectors.binance_adapter import get_candles as value
        elif key == ("data.connectors.cryptocompare_adapter", "cryptocompare_get_candles_sync"):
            from data.connectors.cryptocompare_adapter import cryptocompare_get_candles_sync as value
        elif key == ("data.connectors.yfinance_adapter", "get_candles"):
            from data.connectors.yfinance_adapter import get_candles as value
        elif key == ("data.connectors.twelvedata_adapter", "get_candles"):
            from data.connectors.twelvedata_adapter import get_candles as value
        elif key == ("data.connectors.fcs_adapter", "get_candles"):
            from data.connectors.fcs_adapter import get_candles as value
        elif key == ("data.connectors.polygon_adapter", "get_candles"):
            from data.connectors.polygon_adapter import get_candles as value
        elif key == ("data.connectors.tiingo_adapter", "get_candles"):
            from data.connectors.tiingo_adapter import get_candles as value
        elif key == ("data.connectors.fmp_adapter", "get_candles"):
            from data.connectors.fmp_adapter import get_candles as value
        elif key == ("data.connectors.alphavantage_adapter", "get_candles"):
            from data.connectors.alphavantage_adapter import get_candles as value
        elif key == ("data.connectors.oanda_adapter", "get_candles"):
            from data.connectors.oanda_adapter import get_candles as value
        elif key == ("data.connectors.ecb_adapter", "get_candles"):
            from data.connectors.ecb_adapter import get_candles as value
        elif key == ("data.connectors.deribit_adapter", "get_candles"):
            from data.connectors.deribit_adapter import get_candles as value
        elif key == ("data.connectors.eodhd_adapter", "get_candles"):
            from data.connectors.eodhd_adapter import get_candles as value
        elif key == ("data.connectors.marketstack_adapter", "get_candles"):
            from data.connectors.marketstack_adapter import get_candles as value
        elif key == ("data.connectors.finnhub_adapter", "get_candles"):
            from data.connectors.finnhub_adapter import get_candles as value
        elif key == ("data.connectors.alpaca_adapter", "get_candles"):
            from data.connectors.alpaca_adapter import get_candles as value
        elif key == ("data.connectors.sdk_adapters", "marketdata_get_candles"):
            from data.connectors.sdk_adapters import marketdata_get_candles as value
        elif key == ("data.connectors.sdk_adapters", "ccxt_get_candles"):
            from data.connectors.sdk_adapters import ccxt_get_candles as value
        elif key == ("data.connectors.sdk_adapters", "ibkr_get_candles"):
            from data.connectors.sdk_adapters import ibkr_get_candles as value
        elif key == ("data.connectors.tradier_adapter", "get_candles"):
            from data.connectors.tradier_adapter import get_candles as value
        elif key == ("data.connectors.nasdaq_data_link_adapter", "get_candles"):
            from data.connectors.nasdaq_data_link_adapter import get_candles as value
        elif key == ("data.connectors.stooq_adapter", "get_candles"):
            from data.connectors.stooq_adapter import get_candles as value
        elif key == ("data.connectors.coingecko_adapter", "get_candles"):
            from data.connectors.coingecko_adapter import get_candles as value
        elif key == ("data.connectors.coinmetrics_adapter", "get_candles"):
            from data.connectors.coinmetrics_adapter import get_candles as value
        else:
            raise LookupError(
                f"connector_not_allowlisted:{self.connector_module}.{self.connector_attr}"
            )
        if not callable(value):
            raise TypeError(f"{self.connector_module}.{self.connector_attr} is not callable")
        return value

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


PROVIDER_SPECS: tuple[ProviderSpec, ...] = (
    ProviderSpec(
        "marketdata", "Market Data", "data.connectors.sdk_adapters", "marketdata_get_candles",
        ("equity",), ("cash",), ("1m", "5m", "15m", "30m", "1h", "4h", "1d"),
        ("keyed_fallback", "historical"), "https://github.com/MarketDataApp/sdk-py",
        required_env=("MARKETDATA_TOKEN",), enabled_env="MARKETDATA_ENABLED", default_enabled=False,
        sample_symbol="AAPL", sample_timeframe="5m",
        notes="Isolated official SDK. Delayed/cached modes are analysis only. Plan and exchange entitlements apply.",
    ),
    ProviderSpec(
        "ccxt", "CCXT public spot", "data.connectors.sdk_adapters", "ccxt_get_candles",
        ("crypto_spot",), ("spot",), ("1m", "5m", "15m", "30m", "1h", "4h", "1d"),
        ("public", "fallback_realtime"), "https://docs.ccxt.com/",
        required_env=("CCXT_MARKET_DATA_EXCHANGE",), public_endpoint=True,
        enabled_env="CCXT_MARKET_DATA_ENABLED", default_enabled=False,
        sample_symbol="BTCUSDT", sample_timeframe="5m",
        notes="Explicit venue, exact active spot pair. No keys or orders. Venue/interval/region limits apply.",
    ),
    ProviderSpec(
        "ibkr", "Interactive Brokers TWS data", "data.connectors.sdk_adapters", "ibkr_get_candles",
        ("equity", "forex", "index", "commodity_spot"), ("cash", "fx", "index", "spot"),
        ("1m", "5m", "15m", "30m", "1h", "4h", "1d"), ("keyed_fallback", "historical"),
        "https://interactivebrokers.github.io/tws-api/initial_setup.html",
        required_env_all=(("IBKR_MARKET_DATA_HOST",), ("IBKR_MARKET_DATA_PORT",), ("IBKR_MARKET_DATA_CONTRACTS_JSON",)),
        enabled_env="IBKR_MARKET_DATA_ENABLED", default_enabled=False,
        sample_symbol="AAPL", sample_timeframe="5m",
        notes="Read-only Gateway/TWS with subscriptions and exact contract map; isolated pinned legacy PyPI SDK.",
    ),
    ProviderSpec(
        "fcs", "FCS API", "data.connectors.fcs_adapter", "get_candles",
        ("forex", "equity", "index", "commodity_spot", "crypto_spot"),
        ("fx", "cash", "index", "spot"),
        ("1m", "5m", "15m", "30m", "1h", "2h", "4h", "5h", "1d", "1w"),
        ("keyed_fallback", "historical"), "https://fcsapi.com/document/forex-api",
        required_env=("FCS_API_KEY", "FCS_API_SECRET"), enabled_env="FCS_ENABLED",
        sample_symbol="EURUSD", sample_timeframe="5m",
        notes="FCS v4 history; symbol, plan and freshness certification remain required.",
    ),
    ProviderSpec(
        "coinbase",
        "Coinbase Exchange",
        "data.connectors.coinbase_adapter",
        "get_candles",
        ("crypto_spot",),
        ("spot",),
        ("1m", "5m", "15m", "1h", "1d"),
        ("primary_realtime", "public"),
        "https://docs.cdp.coinbase.com/exchange/reference/exchangerestapi_getproductcandles",
        public_endpoint=True,
        sample_symbol="BTCUSD",
        sample_timeframe="5m",
    ),
    ProviderSpec(
        "okx",
        "OKX",
        "data.connectors.okx_adapter",
        "get_candles",
        ("crypto_spot", "crypto_perpetual", "crypto_futures", "crypto_options"),
        ("spot", "swap", "futures", "options"),
        ("1m", "5m", "15m", "1h", "4h", "1d"),
        ("primary_realtime", "public"),
        "https://www.okx.com/docs-v5/en/#rest-api-market-data-get-candlesticks",
        public_endpoint=True,
        sample_symbol="BTCUSDT",
        sample_timeframe="5m",
    ),
    ProviderSpec(
        "kraken",
        "Kraken",
        "data.connectors.kraken_adapter",
        "get_candles",
        ("crypto_spot",),
        ("spot",),
        ("1m", "5m", "15m", "1h", "4h", "1d"),
        ("secondary_realtime", "public"),
        "https://docs.kraken.com/api/docs/rest-api/get-ohlc-data/",
        public_endpoint=True,
        sample_symbol="BTCUSD",
        sample_timeframe="5m",
    ),
    ProviderSpec(
        "kucoin",
        "KuCoin",
        "data.connectors.kucoin_adapter",
        "get_candles",
        ("crypto_spot",),
        ("spot",),
        ("1m", "5m", "15m", "1h", "4h", "1d"),
        ("fallback_realtime", "public"),
        "https://www.kucoin.com/docs/rest/spot-trading/market-data/get-klines",
        public_endpoint=True,
        sample_symbol="BTCUSDT",
        sample_timeframe="5m",
    ),
    ProviderSpec(
        "bybit",
        "Bybit V5",
        "data.connectors.bybit_adapter",
        "get_candles",
        ("crypto_spot", "crypto_perpetual", "crypto_futures", "crypto_options"),
        ("spot", "linear", "inverse", "options"),
        ("1m", "5m", "15m", "1h", "4h", "1d"),
        ("fallback_realtime", "public"),
        "https://bybit-exchange.github.io/docs/v5/market/kline",
        public_endpoint=True,
        sample_symbol="BTCUSDT",
        sample_timeframe="5m",
    ),
    ProviderSpec(
        "binance",
        "Binance",
        "data.connectors.binance_adapter",
        "get_candles",
        ("crypto_spot", "crypto_perpetual", "crypto_futures"),
        ("spot", "linear", "inverse"),
        ("1m", "5m", "15m", "1h", "4h", "1d"),
        ("regional_fallback", "public"),
        "https://developers.binance.com/docs/binance-spot-api-docs/rest-api/market-data-endpoints",
        public_endpoint=True,
        regional_caveat="Public data is read from data-api.binance.vision; api.binance.com is blocked in some regions.",
        enabled_env="BINANCE_MARKET_DATA_ENABLED",
        default_enabled=True,
        sample_symbol="BTCUSDT",
        sample_timeframe="5m",
    ),
    ProviderSpec(
        "cryptocompare",
        "CryptoCompare",
        "data.connectors.cryptocompare_adapter",
        "cryptocompare_get_candles_sync",
        ("crypto_spot",),
        ("spot",),
        ("1m", "5m", "15m", "1h", "4h", "1d"),
        ("guarded_fallback",),
        "https://min-api.cryptocompare.com/documentation",
        required_env=("CRYPTOCOMPARE_API_KEY",),
        public_endpoint=True,
        sample_symbol="BTCUSD",
        sample_timeframe="1h",
    ),
    ProviderSpec(
        "yfinance",
        "Yahoo Finance / yfinance",
        "data.connectors.yfinance_adapter",
        "get_candles",
        ("equity", "index", "commodity_spot", "commodity_future", "forex", "macro", "volatility", "yield"),
        ("cash", "future", "index", "fx", "analysis"),
        ("1m", "5m", "15m", "1h", "4h", "1d"),
        ("best_effort_fallback", "historical"),
        "https://pypi.org/project/yfinance/",
        public_endpoint=True,
        realtime_capable=False,
        sample_symbol="AAPL",
        sample_timeframe="1d",
        notes="Unofficial/best-effort data source; never sole execution truth.",
    ),
    ProviderSpec(
        "twelvedata",
        "Twelve Data",
        "data.connectors.twelvedata_adapter",
        "get_candles",
        ("equity", "index", "forex", "commodity_spot", "crypto_spot"),
        ("cash", "index", "fx", "spot"),
        ("1m", "5m", "15m", "1h", "4h", "1d"),
        ("keyed_primary",),
        "https://twelvedata.com/docs",
        required_env=("TWELVEDATA_API_KEY", "TWELVE_DATA_API_KEY"),
        sample_symbol="AAPL",
        sample_timeframe="1h",
    ),
    ProviderSpec(
        "polygon",
        "Massive (formerly Polygon.io)",
        "data.connectors.polygon_adapter",
        "get_candles",
        ("equity", "index", "forex", "crypto_spot", "equity_option"),
        ("cash", "index", "fx", "spot", "options"),
        ("1m", "5m", "15m", "1h", "4h", "1d"),
        ("keyed_primary",),
        "https://polygon.io/docs/rest",
        required_env=("MASSIVE_API_KEY", "POLYGON_API_KEY"),  # one consolidated secret
        sample_symbol="AAPL",
        sample_timeframe="1h",
    ),
    ProviderSpec(
        "tiingo",
        "Tiingo",
        "data.connectors.tiingo_adapter",
        "get_candles",
        ("equity", "forex", "crypto_spot"),
        ("cash", "fx", "spot"),
        ("1m", "5m", "15m", "1h", "4h", "1d"),
        ("keyed_fallback", "historical"),
        "https://api.tiingo.com/documentation/general/overview",
        required_env=("TIINGO_API_KEY",),
        sample_symbol="AAPL",
        sample_timeframe="1d",
    ),
    ProviderSpec(
        "fmp",
        "Financial Modeling Prep",
        "data.connectors.fmp_adapter",
        "get_candles",
        ("equity", "index", "forex", "commodity_spot", "macro"),
        ("cash", "index", "fx", "analysis"),
        ("1m", "5m", "15m", "1h", "4h", "1d"),
        ("keyed_primary",),
        "https://site.financialmodelingprep.com/developer/docs",
        required_env=("FMP_API_KEY",),
        enabled_env="FMP_ENABLED",
        default_enabled=False,
        sample_symbol="AAPL",
        sample_timeframe="1h",
        notes="Explicit opt-in only; enable after the configured plan passes live candle certification.",
    ),
    ProviderSpec(
        "alphavantage",
        "Alpha Vantage",
        "data.connectors.alphavantage_adapter",
        "get_candles",
        ("equity", "forex", "commodity_spot", "crypto_spot", "macro"),
        ("cash", "fx", "spot", "analysis"),
        ("1m", "5m", "15m", "1h", "1d"),
        ("keyed_fallback",),
        "https://www.alphavantage.co/documentation/",
        required_env=("ALPHAVANTAGE_API_KEY", "ALPHA_VANTAGE_API_KEY"),
        enabled_env="ALPHAVANTAGE_ENABLED",
        default_enabled=False,
        sample_symbol="AAPL",
        sample_timeframe="1h",
        notes="Explicit opt-in only; keep off when the subscribed plan cannot serve the certified timeframe.",
    ),
    ProviderSpec(
        "oanda",
        "OANDA v20",
        "data.connectors.oanda_adapter",
        "get_candles",
        ("forex", "commodity_spot", "index"),
        ("fx", "cfd"),
        ("1m", "5m", "15m", "1h", "4h", "1d"),
        ("practice_broker", "broker_validation"),
        "https://developer.oanda.com/rest-live-v20/instrument-ep/",
        required_env=("OANDA_API_KEY", "OANDA_TOKEN"),
        sandbox=True,
        enabled_env="OANDA_ENABLED",
        default_enabled=False,
        sample_symbol="EURUSD",
        sample_timeframe="1h",
        notes="Explicit opt-in practice/broker-validation source; dormant without operator enablement.",
    ),
    ProviderSpec(
        "ecb",
        "European Central Bank",
        "data.connectors.ecb_adapter",
        "get_candles",
        ("forex", "macro"),
        ("reference_rate", "analysis"),
        ("1d",),
        ("analysis_only",),
        "https://data-api.ecb.europa.eu/",
        public_endpoint=True,
        realtime_capable=False,
        sample_symbol="EURUSD",
        sample_timeframe="1d",
        notes="Daily reference-rate context; not execution or intraday truth.",
    ),
    ProviderSpec(
        "deribit",
        "Deribit",
        "data.connectors.deribit_adapter",
        "get_candles",
        ("crypto_perpetual", "crypto_futures", "crypto_options"),
        ("perpetual", "future", "options"),
        ("1m", "5m", "15m", "1h", "4h", "1d"),
        ("public_derivatives",),
        "https://docs.deribit.com/",
        public_endpoint=True,
        default_enabled=False,
        sample_symbol="BTC-PERPETUAL",
        sample_timeframe="5m",
        notes="Public derivatives connector; enable only after regional/live certification.",
    ),
    ProviderSpec(
        "eodhd",
        "EODHD",
        "data.connectors.eodhd_adapter",
        "get_candles",
        ("equity", "index", "forex", "commodity_future", "crypto_spot"),
        ("cash", "index", "fx", "future"),
        ("1m", "5m", "1h", "1d"),
        ("historical", "delayed_intraday"),
        "https://eodhd.com/financial-apis/",
        required_env=("EODHD_API_KEY", "EODHD_API_TOKEN"),
        realtime_capable=False,
        default_enabled=False,
        sample_symbol="AAPL",
        sample_timeframe="1d",
    ),
    ProviderSpec(
        "marketstack",
        "Marketstack",
        "data.connectors.marketstack_adapter",
        "get_candles",
        ("equity", "index"),
        ("cash", "index"),
        ("1m", "5m", "15m", "1h", "1d"),
        ("historical", "delayed_intraday"),
        "https://marketstack.com/documentation",
        required_env=("MARKETSTACK_API_KEY",),
        realtime_capable=False,
        default_enabled=False,
        sample_symbol="AAPL",
        sample_timeframe="1d",
    ),
    ProviderSpec(
        "finnhub",
        "Finnhub",
        "data.connectors.finnhub_adapter",
        "get_candles",
        ("equity", "forex", "crypto_spot"),
        ("cash", "fx", "spot"),
        ("1m", "5m", "15m", "1h", "1d"),
        ("keyed_fallback",),
        "https://finnhub.io/docs/api",
        required_env=("FINNHUB_API_KEY",),
        default_enabled=False,
        sample_symbol="AAPL",
        sample_timeframe="1h",
    ),
    ProviderSpec(
        "alpaca",
        "Alpaca",
        "data.connectors.alpaca_adapter",
        "get_candles",
        ("equity", "crypto_spot"),
        ("cash", "spot"),
        ("1m", "5m", "15m", "30m", "1h", "4h", "1d"),
        ("keyed_primary", "sandbox"),
        "https://docs.alpaca.markets/docs/market-data",
        required_env_all=(("ALPACA_API_KEY", "APCA_API_KEY_ID"), ("ALPACA_API_SECRET", "APCA_API_SECRET_KEY")),
        sandbox=True,
        enabled_env="ALPACA_MARKET_DATA_ENABLED",
        default_enabled=True,
        sample_symbol="AAPL",
        sample_timeframe="1h",
        notes="IEX is a single exchange; SIP requires entitlement. delayed_sip is analysis only. REST or isolated official SDK.",
    ),
    ProviderSpec(
        "tradier",
        "Tradier",
        "data.connectors.tradier_adapter",
        "get_candles",
        ("equity", "equity_option"),
        ("cash", "options"),
        ("1m", "5m", "15m"),
        ("keyed_fallback", "sandbox"),
        "https://documentation.tradier.com/",
        required_env=("TRADIER_TOKEN",),
        sandbox=True,
        default_enabled=False,
        sample_symbol="AAPL",
        sample_timeframe="5m",
    ),
    ProviderSpec(
        "nasdaq_data_link",
        "Nasdaq Data Link",
        "data.connectors.nasdaq_data_link_adapter",
        "get_candles",
        ("equity", "commodity_future", "macro"),
        ("historical", "analysis"),
        ("1d",),
        ("configured_historical",),
        "https://docs.data.nasdaq.com/",
        required_env_all=(("NASDAQ_DATA_LINK_API_KEY",), ("NASDAQ_DATA_LINK_DATASETS_JSON",)),
        realtime_capable=False,
        default_enabled=False,
        sample_symbol="GC",
        sample_timeframe="1d",
        notes="Requires NASDAQ_DATA_LINK_DATASETS_JSON symbol-to-dataset mapping.",
    ),
    ProviderSpec(
        "stooq",
        "Stooq",
        "data.connectors.stooq_adapter",
        "get_candles",
        ("equity", "index", "forex", "commodity_future"),
        ("historical",),
        ("1d",),
        ("public_historical",),
        "https://stooq.com/q/d/?s=aapl.us&i=d",
        public_endpoint=True,
        realtime_capable=False,
        default_enabled=False,
        sample_symbol="AAPL",
        sample_timeframe="1d",
    ),
    ProviderSpec(
        "coingecko",
        "CoinGecko / GeckoTerminal",
        "data.connectors.coingecko_adapter",
        "get_candles",
        ("crypto_spot",),
        ("spot", "dex_pool"),
        ("1h", "1d"),
        ("discovery", "metadata", "last_resort_fallback"),
        "https://docs.coingecko.com/",
        public_endpoint=True,
        realtime_capable=False,
        default_enabled=True,
        sample_symbol="BTCUSDT",
        sample_timeframe="1h",
        notes="Keyless public discovery/context; free API honestly serves 1h/1d only (finer granularity fails closed). Never the final execution quote.",
    ),
    ProviderSpec(
        "coinmetrics",
        "Coin Metrics Community",
        "data.connectors.coinmetrics_adapter",
        "get_candles",
        ("crypto_spot",),
        ("spot",),
        ("1m", "5m", "15m", "1h", "4h", "1d"),
        ("historical", "network_metrics", "public"),
        "https://docs.coinmetrics.io/api/v4",
        public_endpoint=True,
        realtime_capable=False,
        default_enabled=True,
        sample_symbol="BTCUSDT",
        sample_timeframe="1d",
        notes="Community API is keyless; Pro API activates via COIN_METRICS_API_KEY.",
    ),
    ProviderSpec(
        "defillama",
        "DefiLlama",
        "data.connectors.defillama_adapter",
        None,
        ("onchain_pool", "crypto_spot"),
        ("dex_pool", "stablecoin", "yield_pool"),
        ("1d",),
        ("on_chain", "discovery", "context"),
        "https://defillama.com/docs/api",
        public_endpoint=True,
        realtime_capable=False,
        default_enabled=True,
        sample_symbol="USDCUSDT",
        sample_timeframe="1d",
        notes="Context/discovery only; no candle endpoint, never execution truth.",
    ),
    ProviderSpec(
        "fred",
        "FRED",
        "data.connectors.fred_adapter",
        None,
        ("interest_rate", "macro"),
        ("yield_series", "rate_series", "analysis"),
        ("1d",),
        ("macro", "point_in_time"),
        "https://fred.stlouisfed.org/docs/api/fred/",
        required_env=("FRED_API_KEY",),
        realtime_capable=False,
        enabled_env="FRED_ENABLED",
        default_enabled=False,
        sample_symbol="DGS10",
        sample_timeframe="1d",
        notes="Vintage-aware macro context; explicit opt-in and dormant without FRED_API_KEY.",
    ),
    ProviderSpec(
        "trading_economics",
        "Trading Economics",
        "data.connectors.trading_economics_adapter",
        None,
        ("macro", "interest_rate"),
        ("calendar", "indicator", "analysis"),
        ("1d",),
        ("economic_calendar", "macro"),
        "https://docs.tradingeconomics.com/",
        required_env=("TRADING_ECONOMICS_API_KEY",),
        realtime_capable=False,
        default_enabled=False,
        notes="Consensus-vs-actual calendar; dormant without credentials.",
    ),
    ProviderSpec(
        "coinglass",
        "CoinGlass",
        "data.connectors.coinglass_adapter",
        None,
        ("crypto_perpetual",),
        ("perpetual",),
        ("1m", "5m", "15m", "1h", "4h", "1d"),
        ("derivatives_intelligence", "funding", "open_interest"),
        "https://docs.coinglass.com/",
        required_env=("COINGLASS_API_KEY",),
        realtime_capable=False,
        default_enabled=False,
        notes="Capabilities reflect the subscribed plan; dormant without credentials.",
    ),
    ProviderSpec(
        "dune",
        "Dune",
        "data.connectors.dune_adapter",
        None,
        ("onchain_pool",),
        ("on_chain",),
        ("1d",),
        ("on_chain", "analytics"),
        "https://docs.dune.com/api-reference/",
        required_env=("DUNE_API_KEY",),
        realtime_capable=False,
        default_enabled=False,
        notes="Scheduled SQL queries; dormant without credentials.",
    ),
    ProviderSpec(
        "kaiko",
        "Kaiko",
        "data.connectors.kaiko_adapter",
        None,
        ("crypto_spot", "crypto_perpetual"),
        ("spot", "perpetual"),
        ("1m", "5m", "1h", "1d"),
        ("institutional", "reference_data"),
        "https://docs.kaiko.com/",
        required_env=("KAIKO_API_KEY",),
        realtime_capable=False,
        default_enabled=False,
        notes="Institutional normalized data; dormant without credentials.",
    ),
    ProviderSpec(
        "glassnode",
        "Glassnode",
        "data.connectors.glassnode_adapter",
        None,
        ("crypto_spot", "onchain_pool"),
        ("on_chain",),
        ("1d",),
        ("on_chain", "institutional"),
        "https://docs.glassnode.com/",
        required_env=("GLASSNODE_API_KEY",),
        realtime_capable=False,
        default_enabled=False,
        notes="Paid on-chain API; dormant without credentials.",
    ),
    ProviderSpec(
        "cryptoquant",
        "CryptoQuant",
        "data.connectors.cryptoquant_adapter",
        None,
        ("crypto_spot", "onchain_pool"),
        ("on_chain",),
        ("1d",),
        ("on_chain", "institutional"),
        "https://docs.cryptoquant.com/",
        required_env=("CRYPTOQUANT_API_KEY",),
        realtime_capable=False,
        default_enabled=False,
        notes="Institutional on-chain; dormant without credentials.",
    ),
)

_PROVIDER_BY_KEY = {spec.key: spec for spec in PROVIDER_SPECS}


def get_provider_spec(key: str) -> ProviderSpec:
    try:
        return _PROVIDER_BY_KEY[str(key).strip().lower()]
    except KeyError as exc:
        raise KeyError(f"unknown provider {key!r}") from exc


def list_provider_specs(*, implemented_only: bool = False) -> tuple[ProviderSpec, ...]:
    if not implemented_only:
        return PROVIDER_SPECS
    return tuple(spec for spec in PROVIDER_SPECS if spec.connector_module and spec.connector_attr)


def providers_for_asset_class(asset_class: str, *, enabled_only: bool = False) -> tuple[ProviderSpec, ...]:
    canonical = str(asset_class or "").strip().lower()
    specs = tuple(spec for spec in PROVIDER_SPECS if canonical in spec.asset_classes)
    if enabled_only:
        specs = tuple(spec for spec in specs if spec.enabled())
    return specs


def _parse_timestamp(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    if isinstance(value, (int, float)):
        number = float(value)
        if not math.isfinite(number):
            return None
        # Normalise milliseconds/microseconds/nanoseconds to seconds.
        while number > 10_000_000_000:
            number /= 1000.0
        return number
    text = str(value).strip()
    if not text:
        return None
    try:
        number = float(text)
    except ValueError:
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    return _parse_timestamp(number)


def evaluate_candle_freshness(
    validation: Mapping[str, Any], *, interval_seconds: float, now_epoch: float,
) -> dict[str, Any]:
    """Evaluate an observed candle window without changing source timestamps.

    Historical research supplies its observation time explicitly; current-data
    consumers supply the current UTC epoch. This check does not certify provider
    entitlement, market-open status or execution capability.
    """
    try:
        interval = float(interval_seconds)
        observed = float(now_epoch)
    except (TypeError, ValueError, OverflowError):
        return {"fresh": False, "age_seconds": None, "limit_seconds": None, "reason": "invalid_observation_clock"}
    if not math.isfinite(interval) or interval <= 0 or not math.isfinite(observed):
        return {"fresh": False, "age_seconds": None, "limit_seconds": None, "reason": "invalid_observation_clock"}
    limit = max(180.0, interval * 2.5)
    timestamp = _parse_timestamp(validation.get("last_timestamp"))
    if timestamp is None or timestamp <= 0:
        return {"fresh": False, "age_seconds": None, "limit_seconds": limit, "reason": "missing_freshness_timestamp"}
    age = observed - timestamp
    reason = "future_timestamp" if age < -30.0 else "stale_candles" if age > limit else ""
    return {"fresh": not reason, "age_seconds": age, "limit_seconds": limit, "reason": reason}


def validate_candles(
    candles: Sequence[Mapping[str, Any]] | Iterable[Mapping[str, Any]],
    *,
    minimum: int = 2,
) -> dict[str, Any]:
    """Validate normalized OHLCV candles without provider-specific assumptions."""
    rows = list(candles or [])
    errors: list[str] = []
    timestamps: list[float] = []

    if len(rows) < max(1, int(minimum)):
        errors.append(f"expected at least {minimum} candles, got {len(rows)}")

    for index, candle in enumerate(rows):
        if not isinstance(candle, Mapping):
            errors.append(f"row {index} is not a mapping")
            continue
        values: dict[str, float] = {}
        for field in ("open", "high", "low", "close"):
            try:
                value = float(candle[field])
            except (KeyError, TypeError, ValueError):
                errors.append(f"row {index} has invalid {field}")
                value = math.nan
            if not math.isfinite(value) or value <= 0:
                errors.append(f"row {index} has non-positive/non-finite {field}")
            values[field] = value

        if all(math.isfinite(values[field]) for field in values):
            if values["high"] < max(values["open"], values["close"], values["low"]):
                errors.append(f"row {index} violates high geometry")
            if values["low"] > min(values["open"], values["close"], values["high"]):
                errors.append(f"row {index} violates low geometry")

        volume = candle.get("volume", 0)
        try:
            volume_f = float(volume or 0)
            if not math.isfinite(volume_f) or volume_f < 0:
                errors.append(f"row {index} has invalid volume")
        except (TypeError, ValueError):
            errors.append(f"row {index} has invalid volume")

        timestamp = _parse_timestamp(candle.get("timestamp"))
        if timestamp is None or timestamp <= 0:
            errors.append(f"row {index} has invalid timestamp")
        else:
            timestamps.append(timestamp)

    if len(timestamps) > 1 and timestamps != sorted(timestamps):
        errors.append("timestamps are not ascending")
    if len(timestamps) != len(set(timestamps)):
        errors.append("duplicate timestamps")

    return {
        "valid": not errors,
        "count": len(rows),
        "first_timestamp": min(timestamps) if timestamps else None,
        "last_timestamp": max(timestamps) if timestamps else None,
        "errors": errors,
    }
