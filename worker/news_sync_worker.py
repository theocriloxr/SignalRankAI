"""
News Sync Worker - Background task to sync economic events to database.

This worker fetches economic calendar data from Finnhub and other sources,
then stores them in the economic_events table for the news filter to use.

Runs every 6 hours (configurable) to keep the calendar up-to-date.
"""

import asyncio
import logging
from datetime import datetime, timezone, timedelta
from typing import List, Dict, Any
import os
from sqlalchemy import select

logger = logging.getLogger("news_sync_worker")

# Internal dependencies are part of the production image. Failing import at
# process start is safer than entering a latent fallback that raises later.
from services.economic_calendar import fetch_economic_events
from db.session import get_session, is_db_configured
from db.models import EconomicEvent
from sqlalchemy import delete
from utils.timeutils import now_utc_naive


# Configuration
SYNC_INTERVAL_HOURS = int(os.getenv("NEWS_SYNC_INTERVAL_HOURS", "6"))
# Two weeks of high/medium events across all currencies exceed 50; the old cap dropped the rest.
MAX_EVENTS_PER_SYNC = int(os.getenv("NEWS_MAX_EVENTS_PER_SYNC", "1000"))
# History is kept for research (10 Dec 2026); it was deleted two days after each release.
RETENTION_DAYS = int(os.getenv("NEWS_EVENT_RETENTION_DAYS", "3650"))


def _figure(value: Any) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text[:32] or None
ENABLE_NEWS_SYNC = os.getenv("ENABLE_NEWS_SYNC", "1") == "1"
REDIS_EVENTS_KEY = "signalrankai:economic_events:cached"


async def sync_economic_events_to_db() -> Dict[str, Any]:
    """
    Fetch economic events from external APIs and store in database.

    Returns:
        Dict with 'synced', 'skipped', 'failed' counts and any errors.
    """
    if not ENABLE_NEWS_SYNC:
        logger.info("[news_sync] Disabled by ENABLE_NEWS_SYNC=0")
        return {"status": "disabled", "synced": 0, "skipped": 0, "failed": 0}

    if not is_db_configured():
        logger.warning("[news_sync] Database not configured, skipping sync")
        return {"status": "no_db", "synced": 0, "skipped": 0, "failed": 0}

    result = {"status": "success", "synced": 0, "skipped": 0, "failed": 0, "errors": []}

    try:
        # Fetch economic calendar for next 7 days
        logger.info("[news_sync] Fetching economic calendar...")
        events = await fetch_economic_events(force_refresh=True)

        if not events:
            logger.info("[news_sync] No events fetched from API")
            result["skipped"] = 0
            return result

        logger.info(f"[news_sync] Fetched {len(events)} events from API")

        # Process and store events
        async with get_session() as session:
            if session is None:
                logger.warning("[news_sync] Could not get DB session")
                result["status"] = "no_session"
                return result

            # Delete events older than the retention window (default ten years; history feeds research).
            # event_date is a timestamp without time zone holding UTC; compare naive to naive.
            cutoff = now_utc_naive() - timedelta(days=max(2, RETENTION_DAYS))
            try:
                await session.execute(delete(EconomicEvent).where(EconomicEvent.event_date < cutoff))
                await session.commit()
                logger.info("[news_sync] Cleaned up old events")
            except Exception as e:
                logger.warning("[news_sync] Cleanup failed: %s", e)
                await session.rollback()

            # Insert new events
            synced = 0
            failed = 0

            for event_data in events[:MAX_EVENTS_PER_SYNC]:
                try:
                    # Parse event data
                    # fetch_economic_events() names it event_time; older payloads used the others.
                    event_date = event_data.get("event_time") or event_data.get("event_date") or event_data.get("datetime")
                    if isinstance(event_date, str):
                        try:
                            event_date = datetime.fromisoformat(event_date.replace("Z", "+00:00"))
                        except:
                            try:
                                event_date = datetime.strptime(event_date, "%Y-%m-%d %H:%M:%S")
                            except:
                                event_date = None

                    if event_date is None:
                        continue

                    # Store naive UTC: the column has no time zone and asyncpg refuses aware values.
                    if event_date.tzinfo is not None:
                        event_date = event_date.astimezone(timezone.utc).replace(tzinfo=None)

                    currency = event_data.get("currency", "USD")[:8]
                    title = event_data.get("title", "")[:256]
                    impact = event_data.get("impact", "low")[:8]
                    source = event_data.get("source", "finnhub")[:64]

                    # Don't store low-impact events to reduce noise
                    if impact.lower() not in ["high", "medium", "low"]:
                        impact = "low"

                    # Check if event already exists (by title + date + currency)
                    existing = await session.execute(
                        select(EconomicEvent).where(
                            EconomicEvent.title == title,
                            EconomicEvent.event_date == event_date,
                            EconomicEvent.currency == currency,
                        )
                    )
                    existing_event = existing.scalar_one_or_none()
                    figures = {k: _figure(event_data.get(k)) for k in ("forecast", "previous", "actual")}

                    if existing_event:
                        # Fill released figures and corrections; never blank a stored figure.
                        changed = False
                        for column, value in figures.items():
                            if value is not None and getattr(existing_event, column, None) != value:
                                setattr(existing_event, column, value)
                                changed = True
                        if impact and existing_event.impact != impact:
                            existing_event.impact, changed = impact, True
                        if changed:
                            existing_event.updated_at = now_utc_naive()
                            result["updated"] = result.get("updated", 0) + 1
                        else:
                            result["skipped"] += 1
                        continue

                    # Create new event
                    new_event = EconomicEvent(
                        event_date=event_date,
                        currency=currency,
                        title=title,
                        impact=impact,
                        source=source,
                        fetched_at=now_utc_naive(),
                        **figures,
                    )
                    session.add(new_event)
                    synced += 1

                except Exception as e:
                    logger.warning("[news_sync] Failed to process event: %s", e)
                    failed += 1
                    result["errors"].append(str(e))
                    continue

            # Commit all changes
            try:
                await session.commit()
                result["synced"] = synced
                result["failed"] = failed

                # Also update Redis cache for fast access
                try:
                    from core.redis_state import state
                    import json

                    # Get all stored events for Redis. Reuse this session: a nested
                    # default session waited on it (one critical lane) and timed out,
                    # so the cache was never refreshed.
                    redis_session = session
                    if redis_session is not None:
                        now = now_utc_naive()
                        window_end = now + timedelta(days=7)
                        # Keep just-past events so the blackout after a release still applies.
                        window_start = now - timedelta(hours=2)
                        result_db = await redis_session.execute(
                            select(EconomicEvent).where(
                                EconomicEvent.event_date >= window_start, EconomicEvent.event_date <= window_end
                            )
                        )
                        redis_events = result_db.scalars().all()
                        events_list = [
                            {
                                "title": e.title,
                                "currency": e.currency,
                                "impact": e.impact,
                                "event_time": e.event_date.replace(tzinfo=timezone.utc).isoformat() if e.event_date else None,
                                "source": e.source or "db",
                            }
                            for e in redis_events
                        ]
                        state.set_sync(REDIS_EVENTS_KEY, json.dumps(events_list), ex=43200)  # 12 hour TTL
                        logger.info(f"[news_sync] Updated Redis cache with {len(events_list)} events")
                except Exception as e:
                    logger.debug(f"[news_sync] Redis cache update failed: {e}")
                logger.info(f"[news_sync] Synced {synced} events, {failed} failed")
            except Exception as e:
                logger.error("[news_sync] Commit failed: %s", e)
                await session.rollback()
                result["failed"] = failed + 1
                result["errors"].append(str(e))

    except Exception as e:
        logger.error("[news_sync] Sync failed: %s", e)
        result["status"] = "error"
        result["errors"].append(str(e))

    return result


async def get_cached_high_impact_events(hours: int = 24) -> List[Dict[str, Any]]:
    """
    Get high-impact events from database cache (for news filter to use).

    This is faster than calling the external API every time.
    """
    if not is_db_configured():
        return []

    try:
        async with get_session() as session:
            if session is None:
                return []

            from datetime import timedelta
            from sqlalchemy import select, and_

            # Get events in the next X hours (event_date is stored as naive UTC)
            now = now_utc_naive()
            window_end = now + timedelta(hours=hours)

            result = await session.execute(
                select(EconomicEvent)
                .where(
                    and_(
                        EconomicEvent.event_date >= now,
                        EconomicEvent.event_date <= window_end,
                        EconomicEvent.impact.in_(["high", "medium"]),
                    )
                )
                .order_by(EconomicEvent.event_date)
            )

            events = result.scalars().all()

            return [
                {
                    "event_date": e.event_date,
                    # Consumers (data.providers -> news gate) read event_time/timestamp.
                    "event_time": e.event_date.replace(tzinfo=timezone.utc) if e.event_date else None,
                    "currency": e.currency,
                    "title": e.title,
                    "impact": e.impact,
                    "source": e.source,
                }
                for e in events
            ]
    except Exception as e:
        logger.warning("[news_sync] Failed to get cached events: %s", e)
        return []


async def run_news_sync_job() -> Dict[str, Any]:
    """
    Main job function - called by scheduler.

    This is the entry point for the scheduled task.
    """
    logger.info("[news_sync] Starting scheduled news sync...")
    result = await sync_economic_events_to_db()
    logger.info(
        f"[news_sync] Completed: status={result['status']}, synced={result['synced']}, failed={result['failed']}"
    )
    return result


async def start_news_sync_worker():
    """
    Start the news sync worker as a background task.

    This runs continuously, syncing every X hours.
    """
    logger.info(f"[news_sync] Starting news sync worker (interval={SYNC_INTERVAL_HOURS}h)...")

    # Initial sync on startup
    logger.info("[news_sync] Running initial sync...")
    try:
        await sync_economic_events_to_db()
    except Exception as e:  # analytics restarts the whole service when one of its tasks dies
        logger.error("[news_sync] Initial sync error: %s", type(e).__name__)

    # Periodic sync
    while True:
        try:
            await asyncio.sleep(SYNC_INTERVAL_HOURS * 3600)  # Convert hours to seconds
            await sync_economic_events_to_db()
        except asyncio.CancelledError:
            logger.info("[news_sync] Worker cancelled, shutting down...")
            break
        except Exception as e:
            logger.error("[news_sync] Sync error: %s", e)
            await asyncio.sleep(60)  # Wait 1 minute before retrying


# Convenience function for one-time sync
async def sync_now() -> Dict[str, Any]:
    """Trigger an immediate sync."""
    return await sync_economic_events_to_db()


# Standalone test
if __name__ == "__main__":
    import asyncio

    async def test():
        print("Testing news sync worker...")
        result = await sync_economic_events_to_db()
        print(f"Result: {result}")

        # Test cached events
        events = await get_cached_high_impact_events(hours=24)
        print(f"High-impact events (next 24h): {len(events)}")
        for e in events[:5]:
            print(f"  - {e.get('title')} ({e.get('impact')}) @ {e.get('event_date')}")

    asyncio.run(test())
