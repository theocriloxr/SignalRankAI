"""A Telegram handler that ignores cancellation must not freeze its queue worker (10 Dec 2026)."""
from __future__ import annotations

import asyncio
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


async def _stubborn(release: asyncio.Event) -> None:
    while not release.is_set():
        try:
            await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            continue  # swallows cancellation, as a buggy handler can


def test_wait_for_hangs_on_a_stubborn_task_but_asyncio_wait_releases():
    async def run():
        release = asyncio.Event()
        # Old pattern: wait_for times out, cancels, then waits for the task to stop -> never returns.
        old = asyncio.create_task(asyncio.wait_for(asyncio.create_task(_stubborn(release)), timeout=0.05))
        await asyncio.sleep(0.4)
        old_stuck = not old.done()
        # New pattern: asyncio.wait returns at the timeout whatever the task does.
        task = asyncio.create_task(_stubborn(release))
        done, _ = await asyncio.wait({task}, timeout=0.05)
        task.cancel()
        new_released = not done
        release.set()
        await asyncio.sleep(0.05)
        old.cancel()
        return old_stuck, new_released

    old_stuck, new_released = asyncio.run(run())
    assert old_stuck and new_released


def test_dispatch_worker_uses_non_blocking_timeouts_and_reports_busy_workers():
    src = (ROOT / "railway_main.py").read_text()
    block = src[src.index("process_task = asyncio.create_task(_bot_application.process_update(update))"):
                src.index('logger.info("[webhook] worker=%s finished update_id=%s"')]
    assert "await asyncio.wait({process_task}, timeout=soft_timeout_s)" in block
    assert "await asyncio.wait({process_task}, timeout=hard_timeout_s)" in block
    assert "wait_for(process_task" not in block and "shield(process_task)" not in block
    assert "_webhook_worker_busy.pop(worker_id, None)" in src
    assert '"longest_busy_seconds"' in src
