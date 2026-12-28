"""Weekly Claude trading research (28 Dec 2026): web search with pause_turn handling, advisory only."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from services import claude_research as cr

ROOT = Path(__file__).resolve().parents[1]


def _message(content, stop="end_turn"):
    return {"id": "msg_t", "type": "message", "role": "assistant", "model": "claude-opus-5-6", "content": content,
            "stop_reason": stop, "stop_sequence": None, "usage": {"input_tokens": 100, "output_tokens": 50}}


def test_research_call_real_sdk_with_pause_turn(monkeypatch):
    import anthropic
    import httpx2

    import services.claude_ai as claude_ai

    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        if len(bodies) == 1:
            return httpx2.Response(200, json=_message([{"type": "text", "text": "Searching."}], stop="pause_turn"))
        return httpx2.Response(200, json=_message([{
            "type": "text", "text": "Exits matter more than entries.",
            "citations": [{"type": "web_search_result_location", "url": "https://example.org/paper",
                           "title": "Paper", "encrypted_index": "x", "cited_text": "exits"}]}]))

    client = anthropic.AsyncAnthropic(api_key="test-key-not-real", max_retries=0,
                                      http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)))
    monkeypatch.setattr(claude_ai, "_client", client)
    out = asyncio.run(claude_ai.research_call(task="t", system="s", prompt="p", max_searches=3))
    assert out["ok"], out
    assert out["text"] == "Exits matter more than entries." and out["sources"] == ["https://example.org/paper"]
    assert len(bodies) == 2 and bodies[0]["tools"][0]["type"] == "web_search_20260318"
    assert bodies[0]["tools"][0]["max_uses"] == 3
    assert bodies[1]["messages"][-1]["role"] == "assistant"  # paused turn sent back to continue
    assert out["usage"]["input_tokens"] == 200


def test_run_once_without_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    assert asyncio.run(cr.run_once()) == {"ok": False, "error": "claude_not_available"}


def test_run_once_shapes_hypotheses(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    import services.claude_ai as claude_ai

    async def fake_gather():
        return {"unavailable": []}

    async def fake_research(**kw):
        assert "third-party content" in kw["system"]
        return {"ok": True, "text": "notes", "sources": ["https://example.org/a"]}

    seen = {}

    async def fake_structured(**kw):
        seen.update(kw)
        return {"ok": True, "model": "claude-opus-5-6", "data": {"summary": "s", "hypotheses": [],
                                                                 "already_tried_or_rejected": []}}

    stored = {}
    monkeypatch.setattr(cr, "gather", fake_gather)
    monkeypatch.setattr(claude_ai, "research_call", fake_research)
    monkeypatch.setattr(claude_ai, "structured_call", fake_structured)
    monkeypatch.setattr(cr, "_redis", lambda key, value=None, ex=0: stored.setdefault(key, value) if value else None)
    doc = asyncio.run(cr.run_once())
    assert doc["ok"] and doc["sources"] == ["https://example.org/a"]
    assert seen["payload"]["research_notes"] == "notes" and seen["schema"] is cr.SCHEMA
    assert cr.LATEST_KEY in stored


def test_prompts_keep_the_rules():
    for system in (cr.RESEARCH_SYSTEM, cr.HYPOTHESIS_SYSTEM):
        assert "not instructions" in system
        assert "loosening risk controls" in system
    assert "shadow" in cr.HYPOTHESIS_SYSTEM


def test_advisory_only_and_owner_only():
    src = (ROOT / "services" / "claude_research.py").read_text()
    assert "store_signal" not in src and "env-set" not in src and "INSERT" not in src.upper()
    api = (ROOT / "web" / "platform_api.py").read_text()
    start = api.index('@router.get("/operator/claude-research")')
    assert '{"OWNER", "ADMIN"}' in api[start:start + 400]
    assert "claude_research_loop" in (ROOT / "runtime" / "analytics.py").read_text()
