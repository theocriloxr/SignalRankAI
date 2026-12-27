"""Claude replaces OpenAI as the AI backend (27 Dec 2026)."""
from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from services import ai_cost_ledger, claude_ai
import services.openai_ai as ai


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in ("AI_BACKEND", "AI_PROVIDER_ORDER", "AI_PRIMARY_PROVIDER", "CLAUDE_REVIEW_MODEL",
                 "CLAUDE_DEEP_MODEL", "CLAUDE_DEEP_EFFORT", "OPENAI_API_KEY", "CODEX_OPENAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    monkeypatch.setattr(claude_ai, "_CACHE", {})
    monkeypatch.setattr(claude_ai, "_CIRCUIT_UNTIL", 0.0)
    monkeypatch.setattr(claude_ai, "_WINDOW_CALLS", 0)
    monkeypatch.setattr(claude_ai, "_client", None)

    async def _admit(**kw):
        return SimpleNamespace(admitted=True)

    async def _settle(*a, **kw):
        return None

    monkeypatch.setattr(ai_cost_ledger, "admit", _admit)
    monkeypatch.setattr(ai_cost_ledger, "settle", _settle)


class _Messages:
    def __init__(self, payload, stop_reason="end_turn"):
        self.payload, self.stop_reason, self.calls = payload, stop_reason, []

    async def create(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(
            id="msg_1", model=kwargs["model"], stop_reason=self.stop_reason,
            content=[SimpleNamespace(type="thinking", thinking=""),
                     SimpleNamespace(type="text", text=json.dumps(self.payload))],
            usage=SimpleNamespace(input_tokens=500, output_tokens=80, cache_read_input_tokens=0,
                                  cache_creation_input_tokens=0))


def _fake(monkeypatch, payload, stop_reason="end_turn"):
    messages = _Messages(payload, stop_reason)
    timeouts: list[float] = []

    class Client(SimpleNamespace):
        def with_options(self, **kw):
            timeouts.append(kw.get("timeout"))
            return self

    monkeypatch.setattr(claude_ai, "_client", Client(messages=messages, beta=SimpleNamespace(messages=messages)))
    return messages, timeouts


def test_claude_is_the_default_backend_and_order():
    assert ai.ai_backend() == "claude"
    assert ai.preferred_provider() == "claude"
    assert ai.provider_order() == ("claude", "gemini", "local")
    assert ai.openai_available() is True  # served by Claude; no OpenAI key needed


def test_openai_slot_is_served_by_claude_once(monkeypatch):
    monkeypatch.setenv("AI_PROVIDER_ORDER", "openai,claude,gemini,local")
    assert ai.provider_order() == ("claude", "gemini", "local")
    monkeypatch.setenv("AI_BACKEND", "openai")
    assert ai.provider_order() == ("openai", "claude", "gemini", "local")
    assert ai.openai_available() is False  # no OpenAI key in this test


def test_no_ai_without_a_claude_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    assert ai.openai_available() is False
    result = asyncio.run(ai.custom_question("Is BTC trending?"))
    assert result["ok"] is False


def test_every_structured_feature_goes_to_claude(monkeypatch):
    messages, _ = _fake(monkeypatch, {"status": "ok", "message": "fine"})
    result = asyncio.run(ai.test_connection())
    assert result["ok"] and result["connected"] and result["provider"] == "claude"
    call = messages.calls[0]
    assert call["model"] == "claude-opus-5-6"
    assert call["output_config"]["effort"] == "low"
    assert call["output_config"]["format"]["type"] == "json_schema"
    assert call["max_tokens"] >= 4000  # thinking is always on and shares the budget
    assert call["fallbacks"] == "default"
    assert "temperature" not in call and "thinking" not in call
    status = ai.provider_status()
    assert status["provider"] == "claude" and status["backend"] == "claude"
    assert status["signal_model"] == "claude-opus-5-6" and "test-key" not in json.dumps(status)


def test_deep_tasks_use_higher_effort_and_longer_timeout(monkeypatch):
    messages, timeouts = _fake(monkeypatch, {"x": 1})
    result = asyncio.run(ai._structured_response(task="deep_probe", system="s", payload={"a": 1},
                                                 schema={"type": "object"}, deep=True, max_output_tokens=900))
    assert result["ok"]
    assert messages.calls[0]["output_config"]["effort"] == "medium"
    assert messages.calls[0]["max_tokens"] >= 8000
    assert timeouts == [90.0]


@pytest.mark.parametrize("stop", ["refusal", "max_tokens", "schema_enforcement_failed"])
def test_failed_stops_are_discarded(monkeypatch, stop):
    _fake(monkeypatch, {"status": "ok", "message": "x"}, stop_reason=stop)
    result = asyncio.run(ai.test_connection())
    assert result["ok"] is False and result["error"] == stop and result["connected"] is False


def test_governance_review_and_patch_requests_use_claude(monkeypatch):
    from services import codex_governance
    from services.continuous_improvement import refactor_agent

    messages, _ = _fake(monkeypatch, {})
    monkeypatch.setattr(codex_governance, "_coerce_governance_review", lambda data: {"summary": "ok"})
    out = asyncio.run(codex_governance.run_external_codex_aggregate_review({"win_rate": 0.4}, requested=True))
    assert out["ok"] and out["provider"] == "claude"
    assert messages.calls[-1]["output_config"]["effort"] == "medium"

    monkeypatch.setenv("CONTINUOUS_REFACTOR_SOURCE_SHARING_ENABLED", "true")
    monkeypatch.setattr(refactor_agent, "build_codex_task", lambda rec: "task")
    monkeypatch.setattr(refactor_agent, "_proposal_from_payload",
                        lambda data: SimpleNamespace(changes=("one",)))
    proposal = asyncio.run(refactor_agent.request_openai_patch(SimpleNamespace(), {"a.py": "x = 1"}))
    assert proposal.changes == ("one",)
    assert messages.calls[-1]["output_config"]["effort"] == "high"
    assert messages.calls[-1]["max_tokens"] == 16000


def test_real_sdk_request_shape(monkeypatch):
    """Drive the installed SDK through a mocked transport: endpoint, headers, body and parsing."""
    import anthropic
    import httpx2

    seen = {}

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen["url"] = str(request.url)
        seen["headers"] = dict(request.headers)
        seen["body"] = json.loads(request.content)
        return httpx2.Response(200, json={
            "id": "msg_test", "type": "message", "role": "assistant", "model": "claude-opus-5-6",
            "content": [{"type": "thinking", "thinking": "", "signature": "sig"},
                        {"type": "text", "text": json.dumps({"status": "ok", "message": "hi"})}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": 12, "output_tokens": 7, "cache_read_input_tokens": 0,
                      "cache_creation_input_tokens": 0},
        })

    client = anthropic.AsyncAnthropic(api_key="test-key-not-real",
                                      http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler)))
    monkeypatch.setattr(claude_ai, "_client", client)
    result = asyncio.run(ai.test_connection())
    assert result["ok"] and result["data"] == {"status": "ok", "message": "hi"}
    assert seen["url"].split("?")[0].endswith("/v1/messages")
    assert "server-side-fallback-2026-07-01" in seen["headers"].get("anthropic-beta", "")
    body = seen["body"]
    assert body["model"] == "claude-opus-5-6" and body["fallbacks"] == "default"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert "temperature" not in body and "thinking" not in body
