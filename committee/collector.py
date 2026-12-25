"""Opt-in forward collector: builds a real, survivorship-free replay dataset over time (10 Dec 2026).

``python -m committee.collector scan  data.jsonl``   one snapshot of new Solana tokens (point in time)
``python -m committee.collector track data.jsonl``   append later price/liquidity snapshots to rows

Each scan row is written *before* anything about the token's future is known and is never edited
afterwards except to append ``outcome.path`` snapshots (close-only: ``high``/``low`` equal the snapshot
price, so intrabar stops and targets are missed; the replay report should say so). Tokens that vanish
(no pairs any more) are recorded as ``token_failed`` with zero exit liquidity, not dropped. Read-only
public data; nothing is traded. Not run from the build environment (its network blocks these hosts).
"""
from __future__ import annotations

import json
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from committee import sources
from committee.aggregate import evaluate
from committee.models import finite


def _row(c) -> dict:
    row = {k: (v.isoformat() if isinstance(v, datetime) else v) for k, v in asdict(c).items()}
    row["social_posts"] = []
    row["outcome"] = {"token_failed": False, "path": [], "path_kind": "close_only_snapshots"}
    return row


def scan(path: Path, *, limit: int = 20, list_tokens: Callable[[], list[str]] = sources.latest_solana_tokens,
         build: Callable[[str], object] = sources.build_candidate) -> int:
    seen = set()
    if path.exists():
        seen = {json.loads(line)["identifier"] for line in path.read_text().splitlines() if line.strip()}
    added = 0
    with path.open("a") as fh:
        for token in list_tokens()[:limit]:
            if f"SOL:{token}"[:64] in seen:
                continue
            try:
                c = build(token)
            except Exception:
                continue  # one bad token must not stop the scan
            row = _row(c)
            row["committee_at_scan"] = {"approved": evaluate(c).approved}
            fh.write(json.dumps(row) + "\n")
            added += 1
    return added


def track(path: Path, *, fetch: Callable[[str], list] | None = None, now: datetime | None = None) -> int:
    now = now or datetime.now(timezone.utc)
    fetch = fetch or (lambda token: sources.with_backoff(
        lambda: sources._default_get(f"{sources.DEXSCREENER}/token-pairs/v1/solana/{token}")))
    rows = [json.loads(line) for line in path.read_text().splitlines() if line.strip()] if path.exists() else []
    updated = 0
    for row in rows:
        if row["outcome"].get("token_failed") or now.isoformat() <= row["decision_time"]:
            continue
        try:
            pairs = [p for p in (fetch(row["identifier"].split(":", 1)[1]) or []) if isinstance(p, dict)]
        except Exception:
            continue  # unknown is not failure: try again next time
        main = max(pairs, key=lambda p: finite((p.get("liquidity") or {}).get("usd")) or 0.0, default=None)
        price = finite((main or {}).get("priceUsd"))
        depth = finite(((main or {}).get("liquidity") or {}).get("usd")) or 0.0
        if main is None or price is None:
            row["outcome"]["token_failed"] = True
            row["outcome"]["path"].append({"t": now.isoformat(), "high": 0.0, "low": 0.0, "close": 0.0,
                                           "exit_liquidity_usd": 0.0})
        else:
            row["outcome"]["path"].append({"t": now.isoformat(), "high": price, "low": price, "close": price,
                                           "exit_liquidity_usd": depth})
        updated += 1
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text("".join(json.dumps(r) + "\n" for r in rows))
    tmp.replace(path)
    return updated


if __name__ == "__main__":
    if len(sys.argv) != 3 or sys.argv[1] not in {"scan", "track"}:
        raise SystemExit("usage: python -m committee.collector scan|track data.jsonl")
    target = Path(sys.argv[2])
    count = scan(target) if sys.argv[1] == "scan" else track(target)
    print(f"{sys.argv[1]}: {count} rows")
