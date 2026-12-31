"""21 Dec 2026: every registered index and commodity must reach Yahoo under a real symbol."""
from core import asset_registry as ar
from data.connectors.yfinance_adapter import _normalize_symbol


def _registry():
    for name in dir(ar):
        obj = getattr(ar, name)
        if isinstance(obj, dict) and obj and all(hasattr(v, "asset_class") for v in obj.values()):
            return obj
    raise AssertionError("asset registry not found")


def test_known_fixes():
    assert _normalize_symbol("US2000") == "^RUT"
    assert _normalize_symbol("NTH25") == "^AEX"
    assert _normalize_symbol("SWI20") == "^SSMI"
    assert _normalize_symbol("XPTUSD") == "PL=F"


def test_no_index_or_commodity_reaches_yahoo_under_its_own_name():
    bad = [sym for sym, spec in _registry().items()
           if spec.asset_class in ("index", "commodity") and _normalize_symbol(sym) in (sym, f"{sym}=X")]
    assert bad == []
