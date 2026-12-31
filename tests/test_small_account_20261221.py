"""Small-account sizing on signal cards (owner, 21 Dec 2026: accounts as low as $10)."""
from signalrank_telegram.tier_signal_formatter import _micro_lot_risk_text, _small_account_text


def test_gold_micro_lot_flags_too_large_for_ten_dollars():
    text = _micro_lot_risk_text("XAUUSD", 5.0, 2600.0)  # $5 stop at 0.01 lot = $5 risk
    assert "0.01 lot risks about $5.00" in text and "Too large for a $10 account" in text


def test_usd_base_pair_converts_quote_currency():
    text = _micro_lot_risk_text("USDJPY", 0.30, 150.0)  # 30 pips: 1000 units * 0.30 / 150 = $2.00
    assert "about $2.00" in text


def test_crypto_fractional_size_for_ten_dollars(monkeypatch):
    monkeypatch.setattr("services.asset_mapper.classify_asset", lambda a: "crypto")
    text = _small_account_text("BTCUSDT", 100000.0, 1000.0)  # $0.20 / $1000 = 0.0002 BTC = $20
    assert "0.0002 units" in text and "2.0x leverage" in text
    text = _small_account_text("XRPUSDT", 2.0, 0.2)  # 1 unit = $2 position, below $5 minimum
    assert "minimum order" in text and "$0.50 (5%)" in text


def test_fx_cross_and_unknown_assets_stay_silent(monkeypatch):
    monkeypatch.setattr("services.asset_mapper.classify_asset", lambda a: "forex")
    assert _micro_lot_risk_text("EURJPY", 0.5, 160.0) is None
    assert _small_account_text("EURJPY", 160.0, 0.5) is None
