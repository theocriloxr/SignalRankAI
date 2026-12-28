"""N+1 guard (28 Dec 2026): these functions must not run a database query inside a per-row loop."""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB_CALLS = {"execute", "scalar", "scalars"}

GUARDED = {
    "services/broadcaster.py": ["_get_eligible_users"],
    "services/daily_teaser.py": ["publish_once"],
    "services/weekly_scorecard.py": ["publish_once"],
    "services/platform/webhooks.py": ["_claim_batch"],
    "db/pg_features.py": ["queue_outcome_notifications_for_outcome", "delete_old_signals"],
    "engine/signal_validator.py": ["notify_signal_correction"],
}


def _loop_queries(func: ast.AST) -> list[int]:
    lines = []
    for loop in ast.walk(func):
        if isinstance(loop, (ast.For, ast.AsyncFor)):
            for node in ast.walk(loop):
                if (isinstance(node, ast.Await) and isinstance(node.value, ast.Call)
                        and isinstance(node.value.func, ast.Attribute) and node.value.func.attr in DB_CALLS
                        and "session" in ast.unparse(node.value.func.value)):
                    lines.append(node.lineno)
    return lines


def test_no_query_per_row_in_guarded_functions():
    for rel, names in GUARDED.items():
        tree = ast.parse((ROOT / rel).read_text())
        funcs = [n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name in names]
        assert len(funcs) == len(names), (rel, names)
        for func in funcs:
            hits = _loop_queries(func)
            assert not hits, f"{rel}:{func.name} queries inside a loop at lines {hits}"


def test_bot_and_engine_batched_lookups_present():
    bot = (ROOT / "signalrank_telegram" / "bot.py").read_text()
    assert "Outcome.signal_id.in_(_sids)" in bot and "MT5Execution.user_id.in_(_ids)" in bot
    core = (ROOT / "engine" / "core.py").read_text()
    assert "User.id.in_(user_ids)" in core
    tracker = (ROOT / "engine" / "realtime_outcome_tracker.py").read_text()
    assert "User.telegram_user_id.in_(_tg_ids)" in tracker
    pg = (ROOT / "db" / "pg_features.py").read_text()
    assert "_pg_distinct_on(Outcome.signal_id)" in pg
