"""Forms never submit with GET (14 Dec 2026).

Before React hydrates (slow phone connections), a ``<form>`` without a method
submits natively with GET, which put the email and password in the sign-in
page's URL (browser history, proxy and server logs). Every form posts; only
search boxes (``role="search"``, no secrets) may keep GET.
"""
from __future__ import annotations

import re
from pathlib import Path

SRC = Path(__file__).resolve().parents[1] / "frontend" / "src"


def test_every_non_search_form_posts():
    offenders = []
    for path in sorted(SRC.rglob("*.tsx")):
        for match in re.finditer(r"<form\b[^>]*>", path.read_text(encoding="utf-8")):
            tag = match.group(0)
            if 'role="search"' in tag:
                continue
            if 'method="post"' not in tag:
                offenders.append(f"{path.relative_to(SRC)}: {tag[:80]}")
    assert not offenders, offenders


def test_search_forms_hold_no_secrets():
    for path in sorted(SRC.rglob("*.tsx")):
        text = path.read_text(encoding="utf-8")
        for match in re.finditer(r'<form\b[^>]*role="search"[^>]*>(.*?)</form>', text, re.S):
            assert 'type="password"' not in match.group(1), path
