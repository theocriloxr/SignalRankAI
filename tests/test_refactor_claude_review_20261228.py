"""Code-fix proposals on Claude (28 Dec 2026): independent Claude review fallback, truthful labels."""
from __future__ import annotations

import asyncio
from pathlib import Path

from services.continuous_improvement import refactor_agent as ra
from services.continuous_improvement.recommendation_schema import Recommendation, RecommendationKind

ROOT = Path(__file__).resolve().parents[1]


def _rec():
    return Recommendation(recommendation_id="r1", kind=RecommendationKind.CODE, title="t", rationale="r",
                          evidence=("e",), proposed_change={"target_paths": ["services/x.py"]}, risk="low",
                          provider="claude", acceptance_tests=("tests/test_x.py",))


def test_claude_reviews_when_gemini_missing(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    import services.gemini_ml as gm
    import services.claude_ai as claude_ai

    monkeypatch.setattr(gm, "gemini_available", lambda: False)
    calls = []

    async def fake(**kw):
        calls.append(kw)
        return {"ok": True, "data": {"approved": False, "reasons": ["weakens a gate"], "required_tests": []}}

    monkeypatch.setattr(claude_ai, "structured_call", fake)
    decision = asyncio.run(ra.request_gemini_patch_review(_rec(), object(), "PATCH"))
    assert decision.reviewer == "claude" and decision.approved is False
    assert "reject" in calls[0]["system"].lower() and calls[0]["cache_seconds"] == 0
    assert calls[0]["payload"]["patch"] == "PATCH"


def test_no_reviewer_means_rejected(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    import services.gemini_ml as gm

    monkeypatch.setattr(gm, "gemini_available", lambda: False)
    decision = asyncio.run(ra.request_gemini_patch_review(_rec(), object(), "PATCH"))
    assert decision.approved is False


def test_dispatch_accepts_claude_recommendations():
    from services.continuous_improvement.github_dispatch import eligible_refactor_recommendation

    class Report:
        recommendations = (_rec(),)

    assert eligible_refactor_recommendation(Report())["provider"] == "claude"


def test_workflow_uses_claude_and_deploy_branch():
    wf = (ROOT / ".github" / "workflows" / "continuous-refactor.yml").read_text()
    assert "ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}" in wf
    assert "--base main" not in wf and "feat/frontend-rebuild-and-stage1-hardening" in wf
    assert "gh pr create --draft" in wf  # never a merge
