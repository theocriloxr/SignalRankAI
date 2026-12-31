"""Company filings and headline tags for stock signals: SEC EDGAR 8-K items + Yahoo headlines.

A chart can look perfect and still be about to gap on an earnings date, a halt
or a lawsuit. This module reads two free feeds per US-listed ticker and returns
what they say, tagged, newest first:

* SEC EDGAR company Atom feed, 8-K by default. Filings carrying an important
  item (earnings results 2.02, officer change 5.02, impairment 2.06, delisting
  notice 3.01, financials no longer reliable 4.02, bankruptcy 1.03, cyber
  incident 1.05, ...) are marked ``important``. Filings beat headlines.
* Yahoo Finance headline RSS (unofficial; can lag). Headlines are leads, not
  facts: callers show them with their source and link, never as established.

Read only. It never trades, gates or predicts. SEC requires a User-Agent with a
contact (``SEC_USER_AGENT``, e.g. "SignalRank ops@example.com"); without one,
filings are skipped and the result says so. Requests are paced (one at a time,
``_PAUSE_SECONDS`` apart), far inside SEC's 10 requests a second limit, and
results are cached for ``_CACHE_SECONDS``.

Tags and the 8-K item map are adapted from the MIT-licensed trader-news skill
(Jake Schincariol, 2026).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from typing import Any
# nosemgrep: python.lang.security.use-defused-xml.use-defused-xml -- _parse_xml caps size and refuses DTDs, entities and wide encodings
from xml.etree import ElementTree as ET

logger = logging.getLogger(__name__)

SEC_FEED = (
    "https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}&type={form}"
    "&dateb=&owner=include&count={count}&output=atom"
)
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
YAHOO_RSS = "https://feeds.finance.yahoo.com/rss/2.0/headline?s={ticker}&region=US&lang=en-US"
_BROWSER_UA = "Mozilla/5.0 (compatible; SignalRank news monitor)"
_PAUSE_SECONDS = 0.35
_CACHE_SECONDS = 900
_MAX_XML_BYTES = 2_000_000

ITEMS_8K = {
    "1.01": "material agreement", "1.02": "agreement ended", "1.03": "bankruptcy",
    "1.05": "cybersecurity incident", "2.01": "acquisition or sale of assets",
    "2.02": "earnings results", "2.03": "new debt", "2.04": "debt acceleration",
    "2.05": "restructuring costs", "2.06": "impairment", "3.01": "delisting notice",
    "3.02": "unregistered share sale", "3.03": "shareholder rights change",
    "4.01": "auditor change", "4.02": "past financials no longer reliable",
    "5.01": "change in control", "5.02": "director or officer change",
    "5.03": "bylaws or fiscal year change", "5.07": "shareholder vote results",
    "7.01": "Regulation FD disclosure", "8.01": "other events", "9.01": "exhibits",
}
IMPORTANT_ITEMS = frozenset({"1.03", "1.05", "2.02", "2.04", "2.06", "3.01", "4.02", "5.01", "5.02"})
TAG_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = tuple(
    (tag, re.compile(pattern, re.IGNORECASE if tag not in {"people", "regulatory", "macro"} else 0))
    for tag, pattern in (
        ("earnings", r"\bearnings\b|\bresults\b|\bEPS\b|\bguidance\b|\bforecast\b"),
        ("analyst", r"\bupgrade[sd]?\b|\bdowngrade[sd]?\b|price target|\boutperform\b|\bunderperform\b"),
        ("legal", r"\blawsuit\b|\bsued\b|\bprobe\b|\binvestigation\b|\bSEC charges\b|\bantitrust\b|\bjudge\b|\bcourt\b"),
        ("deal", r"\bacqui(?:re|res|red|sition)\b|\bmerger\b|\bbuyout\b|\btakeover\b|\bdeal\b"),
        ("capital", r"\bdividend\b|\bbuyback\b|\brepurchase\b|\bstock split\b|\boffering\b"),
        ("people", r"\bCEO\b|\bCFO\b|\b[Rr]esign|\bsteps down\b|\b[Aa]ppoint"),
        ("risk", r"\brecall\b|\bbankrupt|\bdefault\b|\bdelist|\bhack|\bbreach\b|\boutage\b"),
        ("halt", r"\bhalt(?:s|ed)?\b|\btrading (?:pause|suspen)"),
        ("regulatory", r"\bFDA\b|\b[Aa]pproval\b|\b[Aa]pproves\b|\b[Cc]linical\b|\bFTC\b|\bDOJ\b"),
        ("macro", r"\bFed\b|\bFOMC\b|\bCPI\b|\b[Ii]nflation\b|\bjobs report\b|\b[Pp]ayrolls\b|\b[Tt]ariffs?\b"),
    )
)
EVENT_RISK_TAGS = frozenset({"earnings", "halt", "legal", "regulatory", "risk", "deal"})

_cache: dict[str, tuple[float, Any]] = {}
_lock = asyncio.Lock()
_last_request = 0.0


def tag_text(text: str) -> list[str]:
    """Tags a headline or filing title touches, in a fixed order."""
    return [tag for tag, pattern in TAG_PATTERNS if pattern.search(text or "")]


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def _child_text(element: ET.Element, name: str) -> str:
    for child in element.iter():
        if _local(child.tag) == name:
            return (child.text or "").strip()
    return ""


def _parse_xml(data: bytes) -> ET.Element:
    if len(data) > _MAX_XML_BYTES:
        raise ValueError("feed too large")
    # A UTF-16 document would hide "<!DOCTYPE" from the byte checks below; SEC feeds are single-byte.
    if b"\x00" in data or data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        raise ValueError("feed is not single-byte text; refused")
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise ValueError("feed declares a DTD or entities; refused")
    return ET.fromstring(data)  # nosec B314 - size capped, DTDs and entities refused above


def _parse_time(value: str) -> datetime | None:
    value = (value or "").strip()
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            parsed = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def parse_sec_atom(data: bytes, ticker: str) -> list[dict[str, Any]]:
    """EDGAR company filings Atom feed -> filing items."""
    root = _parse_xml(data)
    company = _child_text(root, "conformed-name")
    out: list[dict[str, Any]] = []
    for entry in root.iter():
        if _local(entry.tag) != "entry":
            continue
        form = _child_text(entry, "filing-type")
        items = re.findall(r"\d+\.\d+", _child_text(entry, "items-desc"))
        labels = [ITEMS_8K.get(i, f"item {i}") for i in items if i != "9.01"]
        link = ""
        for child in entry.iter():
            if _local(child.tag) == "link":
                link = child.get("href", "")
        title = f"{company or ticker} filed a {form}" + (": " + ", ".join(labels) if labels else "")
        tags = tag_text(title)
        if "2.02" in items and "earnings" not in tags:
            tags.insert(0, "earnings")
        when = _parse_time(_child_text(entry, "updated"))
        out.append({
            "id": "sec:" + _child_text(entry, "accession-number"),
            "kind": "filing",
            "source": "SEC EDGAR",
            "ticker": ticker,
            "form": form,
            "title": title,
            "items": items,
            "important": bool(set(items) & IMPORTANT_ITEMS),
            "tags": tags,
            "link": link if link.startswith("https://www.sec.gov/") else "",
            "time": when.isoformat() if when else None,
        })
    return out


def parse_yahoo_rss(data: bytes, ticker: str) -> list[dict[str, Any]]:
    """Yahoo Finance headline RSS -> headline items (leads, not facts)."""
    root = _parse_xml(data)
    out: list[dict[str, Any]] = []
    for item in root.iter():
        if _local(item.tag) != "item":
            continue
        title = _child_text(item, "title")
        if not title:
            continue
        link = _child_text(item, "link")
        when = _parse_time(_child_text(item, "pubDate"))
        out.append({
            "id": "yahoo:" + (_child_text(item, "guid") or link or title)[:200],
            "kind": "headline",
            "source": "Yahoo Finance",
            "ticker": ticker,
            "title": title[:300],
            "tags": tag_text(title),
            "important": False,
            "link": link if link.startswith("https://") else "",
            "time": when.isoformat() if when else None,
        })
    return out


def sec_user_agent() -> str | None:
    value = str(os.getenv("SEC_USER_AGENT") or "").strip()
    return value if value and "@" in value and "example.com" not in value else None


async def _get(url: str, *, user_agent: str) -> bytes:
    global _last_request
    import httpx

    async with _lock:
        gap = time.monotonic() - _last_request
        if gap < _PAUSE_SECONDS:
            await asyncio.sleep(_PAUSE_SECONDS - gap)
        _last_request = time.monotonic()
    async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
        response = await client.get(url, headers={"User-Agent": user_agent, "Accept-Encoding": "gzip"})
        response.raise_for_status()
        return response.content


async def _cached(key: str, loader) -> Any:
    hit = _cache.get(key)
    if hit and time.monotonic() - hit[0] < _CACHE_SECONDS:
        return hit[1]
    value = await loader()
    _cache[key] = (time.monotonic(), value)
    return value


async def _cik_map(user_agent: str) -> dict[str, str]:
    async def load() -> dict[str, str]:
        import json

        data = json.loads((await _get(SEC_TICKERS_URL, user_agent=user_agent)).decode("utf-8"))
        return {
            str(v["ticker"]).upper().replace("-", "."): str(v["cik_str"]).zfill(10)
            for v in data.values()
            if isinstance(v, dict) and v.get("ticker") and v.get("cik_str") is not None
        }

    hit = _cache.get("sec:ciks")
    if hit and time.monotonic() - hit[0] < 86_400:
        return hit[1]
    value = await load()
    _cache["sec:ciks"] = (time.monotonic(), value)
    return value


def _clean_ticker(symbol: str) -> str | None:
    ticker = re.sub(r"[^A-Z.\-]", "", str(symbol or "").upper().split(":")[-1]).replace("-", ".")
    return ticker if 1 <= len(ticker) <= 6 else None


async def company_news(symbol: str, *, hours: int = 72, forms: str = "8-K", headlines: bool = True) -> dict[str, Any]:
    """Filings and headlines for one US-listed ticker within ``hours``, newest first."""
    ticker = _clean_ticker(symbol)
    if not ticker:
        return {"ticker": symbol, "items": [], "notes": ["not a US stock ticker"]}
    notes: list[str] = []
    items: list[dict[str, Any]] = []
    agent = sec_user_agent()
    if agent is None:
        notes.append("SEC filings skipped: set SEC_USER_AGENT (a name and a contact email).")
    else:
        try:
            cik = (await _cik_map(agent)).get(ticker)
            if cik:
                for form in [f.strip() for f in forms.split(",") if f.strip()][:3]:
                    url = SEC_FEED.format(cik=cik, form=form, count=10)
                    items += await _cached(url, lambda url=url: _fetch_parse(url, agent, ticker, "sec"))
            else:
                notes.append(f"{ticker} has no SEC company record (not a US filer).")
        except Exception as exc:
            notes.append(f"SEC feed unavailable ({type(exc).__name__}).")
    if headlines:
        url = YAHOO_RSS.format(ticker=ticker)
        try:
            items += await _cached(url, lambda: _fetch_parse(url, _BROWSER_UA, ticker, "yahoo"))
        except Exception as exc:
            notes.append(f"Headline feed unavailable ({type(exc).__name__}).")
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max(1, min(int(hours), 24 * 30)))
    seen: set[str] = set()
    recent = []
    for item in items:
        when = _parse_time(item.get("time") or "")
        key = re.sub(r"\W+", " ", item["title"].lower()).strip()
        if when is None or when < cutoff or key in seen:
            continue
        seen.add(key)
        recent.append(item)
    recent.sort(key=lambda it: it.get("time") or "", reverse=True)
    return {"ticker": ticker, "hours": hours, "items": recent, "notes": notes,
            "event_risk": event_risk(recent)}


async def _fetch_parse(url: str, agent: str, ticker: str, kind: str) -> list[dict[str, Any]]:
    data = await _get(url, user_agent=agent)
    return parse_sec_atom(data, ticker) if kind == "sec" else parse_yahoo_rss(data, ticker)


def event_risk(items: list[dict[str, Any]]) -> dict[str, Any]:
    """Summary a signal card can show: important filings and event-risk tags. Informational only."""
    important = [it for it in items if it.get("important")]
    tags = sorted({tag for it in items for tag in it.get("tags", []) if tag in EVENT_RISK_TAGS})
    if important:
        level, line = "high", "Important filing: " + important[0]["title"]
    elif tags:
        level, line = "elevated", "Recent news tagged " + ", ".join(tags) + "; an overnight gap can jump past any stop."
    else:
        level, line = "none", ""
    return {"level": level, "tags": tags, "important_filings": len(important), "line": line}
