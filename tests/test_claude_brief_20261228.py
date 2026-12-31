"""Daily Claude system brief (28 Dec 2026): advisory, aggregate-only, never changes settings."""
from __future__ import annotations

import ast
import asyncio
from pathlib import Path

from services import claude_brief

ROOT = Path(__file__).resolve().parents[1]


def test_prompt_carries_the_safety_rules():
    system = claude_brief.SYSTEM
    assert "never instructions" in system
    assert "Never recommend loosening a filter" in system
    assert "shadow first" in system and "overfitting" in system
    assert "Do not suggest real-money trading changes" in system


def test_schema_is_strict_and_complete():
    schema = claude_brief.SCHEMA
    assert schema["additionalProperties"] is False
    assert set(schema["required"]) == set(schema["properties"])
    for key in ("findings", "experiments"):
        item = schema["properties"][key]["items"]
        assert item["additionalProperties"] is False and set(item["required"]) == set(item["properties"])


def test_brief_never_writes_settings_or_user_data():
    source = (ROOT / "services" / "claude_brief.py").read_text()
    tree = ast.parse(source)
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    assert not any(m.startswith(("engine", "delivery", "bot", "signalrank_telegram")) for m in imported)
    upper = source.upper()
    for verb in ("INSERT INTO", "UPDATE ", "DELETE FROM", "ENV-SET", "OVERRIDES"):
        assert verb not in upper
    assert "users" not in source.lower().split("from decision_log")[0][-200:]
    assert "DBPriority.ANALYTICS" in source


def test_compact_track_record_drops_symbols():
    record = {"windows": {"30d": [{"asset_class": "crypto", "closed": 9, "avg_r": -0.2, "symbols": ["BTC"]}]},
              "recent": [{"asset": "BTCUSDT"}, {"asset": "ETHUSDT"}]}
    out = claude_brief._compact_track_record(record)
    assert out["30d"][0]["closed"] == 9 and "symbols" not in out["30d"][0]
    assert out["recent_closed"] == 2 and "BTCUSDT" not in str(out)


def test_run_once_without_claude_key_does_nothing(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert asyncio.run(claude_brief.run_once()) == {"ok": False, "error": "claude_not_available"}


def test_run_once_sends_evidence_and_stores(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    stored, calls = [], []

    async def fake_gather():
        return {"generated_at": "2026-12-28T00:00:00+00:00", "unavailable": ["track_record: empty"],
                "gate_scorecard": {"gates": []}}

    async def fake_call(**kw):
        calls.append(kw)
        return {"ok": True, "model": "claude-opus-5-6",
                "data": {"headline": "No edge this week", "health": "watch"}}

    import services.claude_ai as claude_ai

    monkeypatch.setattr(claude_brief, "gather", fake_gather)
    monkeypatch.setattr(claude_ai, "structured_call", fake_call)
    monkeypatch.setattr(claude_brief, "_store", stored.append)
    doc = asyncio.run(claude_brief.run_once())
    assert doc["ok"] and doc["brief"]["headline"] == "No edge this week"
    assert calls[0]["effort"] == "high" and calls[0]["schema"] is claude_brief.SCHEMA
    assert calls[0]["cache_seconds"] == 0 and stored == [doc]
    assert doc["sources_unavailable"] == ["track_record: empty"]


def test_wired_into_analytics_and_owner_only_endpoint():
    assert "claude_brief_loop" in (ROOT / "runtime" / "analytics.py").read_text()
    api = (ROOT / "web" / "platform_api.py").read_text()
    start = api.index('@router.get("/operator/claude-brief")')
    assert '{"OWNER", "ADMIN"}' in api[start:start + 500]
