"""Hardening found by running the CI security gates locally (28 Dec 2026)."""
import pytest


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be"])
def test_filings_feed_refuses_entities_hidden_by_wide_encoding(encoding):
    from services.filings_monitor import _parse_xml

    bomb = '<?xml version="1.0" encoding="utf-16"?><!DOCTYPE a [<!ENTITY x "y">]><a>&x;</a>'
    with pytest.raises(ValueError):
        _parse_xml(bomb.encode(encoding))


def test_filings_feed_refuses_a_late_doctype_and_accepts_a_plain_feed():
    from services.filings_monitor import _parse_xml

    with pytest.raises(ValueError):
        _parse_xml(b"<!--" + b"x" * 4000 + b"--><!DOCTYPE a><a/>")
    assert _parse_xml(b"<feed><entry/></feed>").tag == "feed"


def test_desk_calls_are_only_fetched_over_https(monkeypatch):
    import urllib.request

    from strategies import icc_desk_calls

    monkeypatch.setenv("ICC_DESK_CALLS_URL", "file:///etc/hostname")
    monkeypatch.setattr(urllib.request, "urlopen", lambda *a, **k: pytest.fail("must not open a non-https URL"))
    icc_desk_calls._fetch()
    assert icc_desk_calls._state["error"]


def test_pillow_audit_exception_stays_narrow_and_unreachable():
    """docs/security/PYTHON_AUDIT_EXCEPTIONS.md: remove all of this once Pillow ships a fix."""
    import json
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    gates = json.loads((root / "certification/release_manifest.yaml").read_text(encoding="utf-8"))["gates"]
    command = next(g["command"] for g in gates if g["id"] == "security-pip-audit")
    assert re.findall(r"--ignore-vuln[ =](\S+)", command) == ["CVE-2026-137940"]
    assert re.search(r"(?mi)^pillow==13\.0\.0\b", (root / "requirements.lock").read_text(encoding="utf-8")), (
        "Pillow changed: check whether the audit exception can be removed")

    skipped = {"tests", "node_modules", ".git", ".venv", "venv"}
    for path in root.rglob("*.py"):
        if skipped & set(path.relative_to(root).parts):
            continue
        source = path.read_text(encoding="utf-8", errors="ignore")
        assert "ImageMath" not in source, path
        if re.search(r"(?m)^\s*(from PIL|import PIL)", source):
            assert not re.search(r"\bImage\.open\(", source), path
