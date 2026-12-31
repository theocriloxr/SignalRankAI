"""Claude (Anthropic) as an AI signal reviewer (owner request, 8 Nov 2026).

OpenAI is unavailable, so Claude joins the provider chain
(``AI_PROVIDER_ORDER``, default ``openai,claude,gemini,local``). It receives the
same instructions and the same secret-free evidence as the other reviewers
(``services.openai_ai.SIGNAL_REVIEW_SYSTEM`` / ``_signal_context``) and returns
the same JSON shape, so the router, consensus and the engine treat it like
any other provider. It is advisory only: deterministic freshness, risk,
exposure and execution gates are applied by the engine regardless.

Configuration (all optional except the key):
  ANTHROPIC_API_KEY             enables the provider
  CLAUDE_AI_ENABLED             default true
  CLAUDE_REVIEW_MODEL           default claude-opus-5-6 (needs 30-day data retention on the
                                Anthropic organization; set claude-opus-5-5 under zero retention)
  CLAUDE_REVIEW_EFFORT          default low (low|medium|high|xhigh|max)
  CLAUDE_REVIEW_MAX_CALLS_PER_HOUR  default 120 (0 disables the provider)
  CLAUDE_REVIEW_TIMEOUT_SECONDS default 30
  CLAUDE_REVIEW_FALLBACKS       default true: server-side refusal fallback
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from typing import Any, Mapping, Sequence

logger = logging.getLogger(__name__)

PROVIDER = "claude"
DEFAULT_MODEL = "claude-opus-5-6"
_EFFORTS = {"low", "medium", "high", "xhigh", "max"}
_FALLBACK_BETA = "server-side-fallback-2026-07-01"
_FAILED_STOPS = {"refusal", "max_tokens", "schema_enforcement_failed"}

_LOCK = threading.Lock()
_WINDOW_STARTED = 0.0
_WINDOW_CALLS = 0
_CIRCUIT_UNTIL = 0.0
_CIRCUIT_REASON = ""
_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}
_client = None


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_int(name: str, default: int, minimum: int = 0, maximum: int = 100000) -> int:
    try:
        value = int(float(os.getenv(name, str(default)) or default))
    except (TypeError, ValueError):
        value = default
    return max(minimum, min(maximum, value))


def _api_key() -> str:
    return str(os.getenv("ANTHROPIC_API_KEY") or "").strip()


def claude_available() -> bool:
    return bool(_api_key() and _env_bool("CLAUDE_AI_ENABLED", True)
                and _env_int("CLAUDE_REVIEW_MAX_CALLS_PER_HOUR", 120) > 0)


def model() -> str:
    return str(os.getenv("CLAUDE_REVIEW_MODEL") or DEFAULT_MODEL).strip()


def _effort() -> str:
    value = str(os.getenv("CLAUDE_REVIEW_EFFORT") or "low").strip().lower()
    return value if value in _EFFORTS else "low"


def _schema_for_claude(schema: Mapping[str, Any]) -> dict[str, Any]:
    """Drop numeric bounds; the router clamps scores and confidences itself."""
    def walk(node: Any) -> Any:
        if isinstance(node, Mapping):
            return {k: walk(v) for k, v in node.items() if k not in {"minimum", "maximum"}}
        if isinstance(node, list):
            return [walk(v) for v in node]
        return node
    return walk(schema)


def _admit() -> tuple[bool, str]:
    global _WINDOW_STARTED, _WINDOW_CALLS
    now = time.monotonic()
    with _LOCK:
        if _CIRCUIT_UNTIL and now < _CIRCUIT_UNTIL:
            return False, f"circuit_open_{_CIRCUIT_REASON or 'provider'}"
        if not _WINDOW_STARTED or now - _WINDOW_STARTED > 3600:
            _WINDOW_STARTED, _WINDOW_CALLS = now, 0
        if _WINDOW_CALLS >= _env_int("CLAUDE_REVIEW_MAX_CALLS_PER_HOUR", 120):
            return False, "budget_hourly_calls"
        _WINDOW_CALLS += 1
    return True, ""


def _open_circuit(reason: str, seconds: int) -> None:
    global _CIRCUIT_UNTIL, _CIRCUIT_REASON
    with _LOCK:
        _CIRCUIT_UNTIL = time.monotonic() + max(1, seconds)
        _CIRCUIT_REASON = reason[:60]


ERROR_HELP = {
    "no_credit": "The Anthropic account has no API credit. Add credit at platform.claude.com under Billing.",
    "data_retention": ("This model needs 30-day data retention, which the Anthropic organization has turned off. "
                       "Run: sudo sr env-set CLAUDE_REVIEW_MODEL=claude-opus-5-5 backend"),
    "auth": "Anthropic rejected the key. Create a new one and set it again with: sudo sr env-set ANTHROPIC_API_KEY backend",
    "permission": "The key is valid but is not allowed to use this model or workspace.",
    "bad_request": "Anthropic rejected the request. Its reason is in the service log ([claude_ai] ... reason=).",
}


def _rejection(task: str, exc: Any) -> str:
    """Name and log why Anthropic refused a request; it was only "status=400" before (28 Dec 2026)."""
    body = getattr(exc, "body", None)
    detail = body.get("error") if isinstance(body, Mapping) else None
    message = str((detail.get("message") if isinstance(detail, Mapping) else None) or getattr(exc, "message", "") or "")
    key = _api_key()
    if key:
        message = message.replace(key, "[redacted]")
    lowered = message.lower()
    status = getattr(exc, "status_code", None)
    if status == 402 or "credit balance" in lowered:
        code = "no_credit"
    elif "data retention" in lowered:
        code = "data_retention"
    else:
        code = "bad_request"
    logger.warning("[claude_ai] task=%s refused status=%s code=%s request_id=%s reason=%s", task, status or "?", code,
                   getattr(exc, "request_id", None) or "-", " ".join(message.split())[:300])
    return code


def _get_client():
    global _client
    if _client is None:
        import anthropic

        _client = anthropic.AsyncAnthropic(
            api_key=_api_key(),
            timeout=float(_env_int("CLAUDE_REVIEW_TIMEOUT_SECONDS", 30, minimum=5, maximum=600)),
            max_retries=1,
        )
    return _client


def _usage(response: Any) -> dict[str, Any]:
    usage = getattr(response, "usage", None)
    out: dict[str, Any] = {}
    for key in ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
        value = getattr(usage, key, None)
        if isinstance(value, (int, float)):
            out[key] = value
    return out


async def structured_call(*, task: str, system: str, payload: Mapping[str, Any],
                          schema: Mapping[str, Any], max_tokens: int = 4000,
                          cache_seconds: int = 600, effort: str | None = None,
                          model_name: str | None = None, max_chars: int = 24000,
                          timeout_seconds: float | None = None) -> dict[str, Any]:
    """One structured Claude request. Never raises; failures come back as ``ok: False``.

    ``effort``, ``model_name`` and ``timeout_seconds`` override the review defaults for heavier
    tasks (code patches, governance reviews); ``max_chars`` bounds the serialised payload.
    """
    name = (model_name or model()).strip()
    if not claude_available():
        return {"ok": False, "provider": PROVIDER, "model": name, "error": "not_available"}
    chosen_effort = effort if effort in _EFFORTS else _effort()
    body = json.dumps(payload, default=str, sort_keys=True, separators=(",", ":"))[:max(1000, int(max_chars))]
    cache_key = f"{task}:{name}:{chosen_effort}:{hash(system)}:{hash(body)}"
    hit = _CACHE.get(cache_key)
    if hit and time.monotonic() - hit[0] < cache_seconds:
        return {**hit[1], "cache_hit": True}
    admitted, reason = _admit()
    if not admitted:
        return {"ok": False, "provider": PROVIDER, "model": name, "error": reason}

    import anthropic

    from services import ai_cost_ledger

    # Reserve worst-case spend first; an exhausted budget skips this advisory step.
    admission = await ai_cost_ledger.admit(
        provider=PROVIDER, model=name, task=task,
        estimated_prompt_tokens=ai_cost_ledger.estimate_tokens(system + body),
        max_output_tokens=max_tokens,
    )
    if not admission.admitted:
        return admission.refusal()
    started = time.perf_counter()

    async def settle(outcome: str, *, usage: Mapping[str, Any] | None = None, billable: bool = True,
                     error: str | None = None) -> None:
        prompt_tokens, completion_tokens = ai_cost_ledger.claude_usage_tokens(usage)
        await ai_cost_ledger.settle(admission, outcome=outcome, prompt_tokens=prompt_tokens,
                                    completion_tokens=completion_tokens,
                                    latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                                    error=error, billable=billable)

    params: dict[str, Any] = {
        "model": name,
        "max_tokens": max_tokens,
        "system": system,
        "messages": [{"role": "user", "content": body}],
        "output_config": {"effort": chosen_effort,
                          "format": {"type": "json_schema", "schema": _schema_for_claude(schema)}},
    }
    try:
        client = _get_client()
        if timeout_seconds:
            client = client.with_options(timeout=float(timeout_seconds))
        if _env_bool("CLAUDE_REVIEW_FALLBACKS", True):
            response = await client.beta.messages.create(betas=[_FALLBACK_BETA], fallbacks="default", **params)
        else:
            response = await client.messages.create(**params)
    except anthropic.AuthenticationError:
        _open_circuit("auth", 1800)
        await settle("error", billable=False, error="auth")
        return {"ok": False, "provider": PROVIDER, "model": name, "error": "auth"}
    except anthropic.PermissionDeniedError:
        _open_circuit("permission", 1800)
        await settle("error", billable=False, error="permission")
        return {"ok": False, "provider": PROVIDER, "model": name, "error": "permission"}
    except anthropic.RateLimitError:
        _open_circuit("rate_limit", 120)
        await settle("error", billable=False, error="rate_limit")
        return {"ok": False, "provider": PROVIDER, "model": name, "error": "rate_limit"}
    except anthropic.BadRequestError as exc:
        code = _rejection(task, exc)
        _open_circuit(code, 600)
        await settle("error", billable=False, error=code)
        return {"ok": False, "provider": PROVIDER, "model": name, "error": code}
    except anthropic.APITimeoutError:
        await settle("timeout", error="timeout")  # may still be billed
        return {"ok": False, "provider": PROVIDER, "model": name, "error": "timeout"}
    except anthropic.APIStatusError as exc:
        status = int(getattr(exc, "status_code", 0) or 0)
        if status == 402:
            code = _rejection(task, exc)
            _open_circuit(code, 600)
            await settle("error", billable=False, error=code)
            return {"ok": False, "provider": PROVIDER, "model": name, "error": code}
        if status >= 500:
            _open_circuit("server", 60)
        await settle("error", billable=False, error=f"provider_http_{status}")
        return {"ok": False, "provider": PROVIDER, "model": name, "error": f"provider_http_{status}"}
    except anthropic.APIConnectionError:
        await settle("error", error="connection")
        return {"ok": False, "provider": PROVIDER, "model": name, "error": "connection"}
    except Exception as exc:  # never break the signal pipeline
        logger.warning("[claude_ai] task=%s failed error=%s", task, type(exc).__name__)
        await settle("error", error=type(exc).__name__)
        return {"ok": False, "provider": PROVIDER, "model": name, "error": type(exc).__name__}

    served = str(getattr(response, "model", "") or name)
    usage = _usage(response)
    stop = getattr(response, "stop_reason", None)
    await settle("ok" if stop not in _FAILED_STOPS else "error", usage=usage, error=None)
    if stop in _FAILED_STOPS:
        # refusal: the whole fallback chain declined; max_tokens: cut off mid-answer;
        # schema_enforcement_failed: the output never matched the schema, so discard it.
        return {"ok": False, "provider": PROVIDER, "model": served, "error": str(stop)}
    text = next((getattr(b, "text", "") for b in response.content if getattr(b, "type", "") == "text"), "")
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        return {"ok": False, "provider": PROVIDER, "model": served, "error": "invalid_json"}
    if not isinstance(data, dict):
        return {"ok": False, "provider": PROVIDER, "model": served, "error": "invalid_json"}
    result = {
        "ok": True,
        "provider": PROVIDER,
        "model": served,
        "task": task,
        "data": data,
        "latency_ms": round((time.perf_counter() - started) * 1000.0, 2),
        "response_id": str(getattr(response, "id", "") or "")[:128],
        "usage": usage,
        "cache_hit": False,
    }
    _CACHE[cache_key] = (time.monotonic(), result)
    if len(_CACHE) > 512:
        for key in sorted(_CACHE, key=lambda k: _CACHE[k][0])[:128]:
            _CACHE.pop(key, None)
    return result


async def research_call(*, task: str, system: str, prompt: str, max_searches: int = 8,
                        max_tokens: int = 16000, effort: str = "high", model_name: str | None = None,
                        timeout_seconds: float = 300.0, max_turns: int = 4) -> dict[str, Any]:
    """Claude with the web search server tool (28 Dec 2026). Returns the final text and the cited URLs.

    Never raises. Spend goes through the AI cost ledger like every other call (search fees,
    $10 per 1,000 searches, are on top and capped by ``max_searches``). Search results are
    third-party content: callers must treat the text as untrusted research notes.
    """
    name = (model_name or model()).strip()
    if not claude_available():
        return {"ok": False, "provider": PROVIDER, "model": name, "error": "not_available"}
    admitted, reason = _admit()
    if not admitted:
        return {"ok": False, "provider": PROVIDER, "model": name, "error": reason}

    import anthropic

    from services import ai_cost_ledger

    admission = await ai_cost_ledger.admit(
        provider=PROVIDER, model=name, task=task,
        estimated_prompt_tokens=ai_cost_ledger.estimate_tokens(system + prompt) * 6,  # search results add input
        max_output_tokens=max_tokens * max_turns,
    )
    if not admission.admitted:
        return admission.refusal()
    started = time.perf_counter()
    totals: dict[str, int] = {}
    messages: list[dict[str, Any]] = [{"role": "user", "content": prompt}]
    tools = [{"type": "web_search_20260318", "name": "web_search", "max_uses": max(1, int(max_searches))}]
    response = None
    error = None
    try:
        client = _get_client().with_options(timeout=float(timeout_seconds))
        for _turn in range(max(1, int(max_turns))):
            params = {"model": name, "max_tokens": max_tokens, "system": system, "messages": messages,
                      "tools": tools, "output_config": {"effort": effort if effort in _EFFORTS else "high"}}
            if _env_bool("CLAUDE_REVIEW_FALLBACKS", True):
                response = await client.beta.messages.create(betas=[_FALLBACK_BETA], fallbacks="default", **params)
            else:
                response = await client.messages.create(**params)
            for key, value in _usage(response).items():
                totals[key] = totals.get(key, 0) + int(value)
            if getattr(response, "stop_reason", None) != "pause_turn":
                break
            messages.append({"role": "assistant", "content": response.content})
    except anthropic.AuthenticationError:
        _open_circuit("auth", 1800)
        error = "auth"
    except anthropic.RateLimitError:
        _open_circuit("rate_limit", 120)
        error = "rate_limit"
    except anthropic.BadRequestError as exc:
        error = _rejection(task, exc)
    except anthropic.APITimeoutError:
        error = "timeout"
    except anthropic.APIStatusError as exc:
        status = int(getattr(exc, "status_code", 0) or 0)
        error = _rejection(task, exc) if status == 402 else f"provider_http_{status}"
    except Exception as exc:
        error = type(exc).__name__
    prompt_tokens, completion_tokens = ai_cost_ledger.claude_usage_tokens(totals)
    stop = getattr(response, "stop_reason", None) if response is not None else None
    failed = error is not None or stop in _FAILED_STOPS or stop == "pause_turn"
    await ai_cost_ledger.settle(admission, outcome="error" if failed else "ok", prompt_tokens=prompt_tokens,
                                completion_tokens=completion_tokens,
                                latency_ms=round((time.perf_counter() - started) * 1000.0, 2),
                                error=error or (str(stop) if failed else None), billable=bool(totals))
    if failed:
        return {"ok": False, "provider": PROVIDER, "model": name, "error": error or str(stop)}
    texts, urls = [], []
    for block in response.content:
        if getattr(block, "type", "") == "text":
            texts.append(getattr(block, "text", "") or "")
            for cite in getattr(block, "citations", None) or []:
                url = getattr(cite, "url", None)
                if url and url not in urls:
                    urls.append(str(url))
    return {"ok": True, "provider": PROVIDER, "model": str(getattr(response, "model", "") or name),
            "text": "\n".join(texts).strip(), "sources": urls[:40], "usage": totals,
            "latency_ms": round((time.perf_counter() - started) * 1000.0, 2)}


async def review_signal(signal: Mapping[str, Any], candles: Sequence[Mapping[str, Any]] | None = None,
                        news_sentiment: float | None = None) -> dict[str, Any]:
    from services.openai_ai import _SIGNAL_REVIEW_SCHEMA, SIGNAL_REVIEW_SYSTEM, _signal_context

    return await structured_call(task="signalrank_trade_review", system=SIGNAL_REVIEW_SYSTEM,
                                 payload=_signal_context(signal, candles, news_sentiment),
                                 schema=_SIGNAL_REVIEW_SCHEMA)


async def choose_direction(asset: str, timeframe: str, long_candidates: Sequence[Mapping[str, Any]],
                           short_candidates: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    from services.openai_ai import DIRECTION_SYSTEM, direction_payload

    schema = {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "winner": {"type": "string", "enum": ["long", "short", "none"]},
            "confidence": {"type": "number"},
            "reason": {"type": "string"},
        },
        "required": ["winner", "confidence", "reason"],
    }
    return await structured_call(task="signalrank_direction_arbitration", system=DIRECTION_SYSTEM,
                                 payload=direction_payload(asset, timeframe, long_candidates, short_candidates),
                                 schema=schema)


def provider_status() -> dict[str, Any]:
    """Secret-free configuration and circuit state for the owner pulse."""
    now = time.monotonic()
    with _LOCK:
        circuit = max(0.0, _CIRCUIT_UNTIL - now)
        calls = _WINDOW_CALLS
    return {
        "provider": PROVIDER,
        "configured": bool(_api_key()),
        "available": claude_available(),
        "model": model(),
        "effort": _effort(),
        "calls_this_hour": calls,
        "max_calls_per_hour": _env_int("CLAUDE_REVIEW_MAX_CALLS_PER_HOUR", 120),
        "circuit_open_seconds": round(circuit, 1),
        "circuit_reason": _CIRCUIT_REASON if circuit else "",
    }
