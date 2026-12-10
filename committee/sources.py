"""Read-only public data for memecoin candidates: DEX Screener + Solana JSON-RPC (12 Dec 2026).

Endpoints and response fields follow the public documentation (docs.dexscreener.com/api/reference,
solana.com/docs/rpc). They were NOT exercised live from the build environment (its network does
not allow those hosts); tests use fixtures in the documented shapes. Anything a response does not
supply stays ``None`` so the committee fails closed on it. No keys, wallets or signing.

LP lock status is not available from either source; it stays ``None`` (counts as FAIL) unless a
verified rug-check provider is added.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone
from typing import Any, Callable

from committee.models import Candidate, finite

DEXSCREENER = "https://api.dexscreener.com"
SOLANA_RPC = "https://api.mainnet.solana.com"  # shared and rate-limited; use a dedicated RPC for real use

HttpGet = Callable[[str], Any]           # url -> parsed JSON
RpcPost = Callable[[str, dict], Any]     # (url, payload) -> parsed JSON


class SourceError(RuntimeError):
    pass


def _default_get(url: str) -> Any:
    import requests

    resp = requests.get(url, timeout=10, headers={"Accept": "application/json"})
    if resp.status_code in (403, 429):
        raise SourceError(f"rate_limited:{resp.status_code}")
    resp.raise_for_status()
    return resp.json()


def _default_post(url: str, payload: dict) -> Any:
    import requests

    resp = requests.post(url, json=payload, timeout=10)
    if resp.status_code in (403, 429):
        raise SourceError(f"rate_limited:{resp.status_code}")
    resp.raise_for_status()
    return resp.json()


def with_backoff(fn: Callable[[], Any], *, attempts: int = 4, base: float = 1.0,
                 sleep: Callable[[float], None] = time.sleep) -> Any:
    """Retry rate limits (429/403) with exponential backoff; other errors surface at once."""
    for i in range(attempts):
        try:
            return fn()
        except SourceError as exc:
            if not str(exc).startswith("rate_limited") or i == attempts - 1:
                raise
            sleep(base * (2 ** i))
    raise SourceError("unreachable")


def latest_solana_tokens(get: HttpGet = _default_get) -> list[str]:
    """New token profiles, Solana only (documented limit: 60 requests/minute)."""
    rows = with_backoff(lambda: get(f"{DEXSCREENER}/token-profiles/latest/v1")) or []
    out: list[str] = []
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and row.get("chainId") == "solana" and row.get("tokenAddress"):
            address = str(row["tokenAddress"])[:64]
            if address not in out:
                out.append(address)
    return out


def _rpc(post: RpcPost, method: str, params: list, url: str) -> Any:
    reply = with_backoff(lambda: post(url, {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}))
    if not isinstance(reply, dict) or "error" in reply:
        raise SourceError(f"rpc_error:{method}")
    return reply.get("result")


def _ms(value: Any) -> datetime | None:
    number = finite(value)
    return datetime.fromtimestamp(number / 1000.0, tz=timezone.utc) if number and number > 0 else None


def build_candidate(token: str, *, get: HttpGet = _default_get, post: RpcPost = _default_post,
                    rpc_url: str = SOLANA_RPC, now: datetime | None = None,
                    capital_stop_pct: float = 25.0, target_pct: float = 50.0) -> Candidate:
    """Point-in-time candidate for one Solana token. Missing data stays None (fails closed)."""
    now = now or datetime.now(timezone.utc)
    pairs = with_backoff(lambda: get(f"{DEXSCREENER}/token-pairs/v1/solana/{token}")) or []
    pairs = [p for p in (pairs if isinstance(pairs, list) else []) if isinstance(p, dict)]
    main = max(pairs, key=lambda p: finite((p.get("liquidity") or {}).get("usd")) or 0.0, default={})
    price = finite(main.get("priceUsd"))
    txns = (main.get("txns") or {}).get("h24") or {}
    trades = None
    if isinstance(txns, dict) and txns:
        trades = int((finite(txns.get("buys")) or 0) + (finite(txns.get("sells")) or 0))

    mint_authority = freeze_authority = None
    top10 = largest = None
    try:
        info = _rpc(post, "getAccountInfo", [token, {"encoding": "jsonParsed"}], rpc_url)
        parsed = (((info or {}).get("value") or {}).get("data") or {}).get("parsed") or {}
        fields = parsed.get("info") or {}
        if "mintAuthority" in fields:
            mint_authority = fields.get("mintAuthority") is not None
        if "freezeAuthority" in fields:
            freeze_authority = fields.get("freezeAuthority") is not None
        supply = finite((((_rpc(post, "getTokenSupply", [token], rpc_url) or {}).get("value")) or {}).get("uiAmount"))
        holders = ((_rpc(post, "getTokenLargestAccounts", [token], rpc_url) or {}).get("value")) or []
        amounts = sorted((finite(h.get("uiAmount")) or 0.0 for h in holders if isinstance(h, dict)), reverse=True)
        if supply and supply > 0 and amounts:
            largest = amounts[0] / supply * 100.0
            top10 = sum(amounts[:10]) / supply * 100.0
    except SourceError:
        pass  # leave on-chain fields unknown: the committee rejects unknown critical data

    stop = price * (1 - capital_stop_pct / 100.0) if price else None
    target = price * (1 + target_pct / 100.0) if price else None
    return Candidate(
        identifier=f"SOL:{token}"[:64], asset_class="memecoin", decision_time=now, side="long",
        price=price, price_time=now if price else None,
        liquidity_usd=finite((main.get("liquidity") or {}).get("usd")),
        volume_24h_usd=finite((main.get("volume") or {}).get("h24")), trades_24h=trades,
        holder_top10_pct=top10, largest_holder_pct=largest,
        mint_authority_active=mint_authority, freeze_authority_active=freeze_authority,
        transfer_restricted=None, lp_locked=None, pool_created_at=_ms(main.get("pairCreatedAt")),
        stop_loss=stop, target=target, synthetic=False,
        notes="read-only DEX Screener + Solana RPC snapshot; LP lock and creator history unknown",
    )
