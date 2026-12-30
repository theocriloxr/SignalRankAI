"""Owner /edge report and the trading-cost line on signal cards (30 Dec 2026)."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

from services import edge_report
from signalrank_telegram import tier_signal_formatter as cards


def test_study_is_complete_and_nothing_is_called_proven_that_is_not():
    rows = edge_report.study()["rows"]
    assert len(rows) > 40 and all(r["trades"] >= 100 for r in rows)
    assert edge_report.verdict({"net_r": 0.2, "t": 2.1}) == "unproven"
    assert edge_report.verdict({"net_r": 0.2, "t": 3.1}) == "profitable"
    assert edge_report.verdict({"net_r": -0.1, "t": -2.5}) == "loses"
    assert "0 of 46 setups proven profitable" in edge_report.format_report()


def test_report_shows_the_recent_record_and_warns_about_one_sided_signals():
    segments = {"macd momentum|1h|short": {"n": 400, "wins": 180}, "macd momentum|15m|short": {"n": 400, "wins": 180},
                "macd momentum|4h|long": {"n": 10, "wins": 9}}
    text = edge_report.format_report(segments, ["short"] * 24 + ["buy"])
    assert "macd momentum 1h short: 45% of 400" in text
    assert "15m" not in text and "4h long" not in text
    assert "1 long, 24 short" in text and "Nearly all on one side" in text
    assert "Nearly all" not in edge_report.format_report({}, ["long", "short"] * 5)


def test_report_survives_a_busy_database(monkeypatch):
    import db.session

    def busy(**_):
        raise RuntimeError("busy")

    monkeypatch.setattr(db.session, "get_session", busy)
    assert "could not be read" in asyncio.run(edge_report.load_report())


def test_edge_command_is_for_the_owner_only(monkeypatch):
    from signalrank_telegram import owner_commands

    sent = []

    async def reply(text):
        sent.append(text)

    async def report():
        return "REPORT"

    update = SimpleNamespace(effective_user=SimpleNamespace(id=5), message=SimpleNamespace(reply_text=reply))
    monkeypatch.setattr(edge_report, "load_report", report)
    for allowed in (False, True):
        async def owner(_id, allowed=allowed):
            return allowed

        monkeypatch.setattr(owner_commands, "_is_strict_owner", owner)
        asyncio.run(owner_commands.edge_command(update, None))
    assert "Strict owner" in sent[0] and sent[1:] == ["REPORT"]


def test_card_says_what_trading_costs():
    line = cards._trading_cost_line
    assert "about 0.12R" in line({"asset": "BTCUSDT", "entry": 100.0, "stop_loss": 101.0})
    assert "That is high" in line({"asset": "BTCUSDT", "entry": 100.0, "stop_loss": 100.3})
    assert line({"asset": "BTCUSDT", "entry": 100.0, "stop_loss": 100.0}) == ""
    assert line({"asset": "BTCUSDT"}) == ""
