"""Pages Slack when the ingestion worker has stopped working. Runs in the API.

`alert_evaluator` is itself a worker job, so a dead worker can't report its own
death (Dec 2026: 8 silent days in production). This loop runs in the web process
and reads the worker's traces from Postgres: the newest job start/finish event, or
the newest ingestion event (long crawls write one per item).

The worker's own stall watchdog (`app/worker_main.py`) restarts it after
`worker_stall_timeout_s`, so with `worker_idle_alert_s` set higher, a page means
the restart did not help or the worker is not running at all.

Several API Machines run this loop. The one holding a session advisory lock does
the checking, on the same connection that holds the lock, so losing the connection
also gives up the role. The cooldown lives in that process: a deploy during an
incident can page once more.
"""

from __future__ import annotations

import asyncio
import time

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.config import Settings, get_settings
from app.ingestion.framework.alerts import post_slack

logger = structlog.get_logger(__name__)

# Next free advisory key after the Slack-invite probe (0x5AFE5C14).
_LIVENESS_LOCK_KEY = 0x5AFE5C15
_CHECK_INTERVAL_S = 300.0

# `deferred` / `scheduled` / `cancelled` events are left out: the API writes those
# too, so they say nothing about the worker. NULL when there is no history yet.
_IDLE_SECONDS = text("""
    SELECT EXTRACT(EPOCH FROM now() - GREATEST(
        (SELECT at
           FROM procrastinate_events
          WHERE type IN ('started', 'succeeded', 'failed', 'deferred_for_retry', 'aborted')
          ORDER BY id DESC
          LIMIT 1),
        (SELECT max(e.fetched_at)
           FROM crawler_cursors c
          CROSS JOIN LATERAL (
                SELECT fetched_at
                  FROM ingestion_events
                 WHERE source = c.source
                 ORDER BY fetched_at DESC
                 LIMIT 1
          ) e)
    ))::float
""")


async def check_worker(
    conn: AsyncConnection, settings: Settings, last_paged: float | None
) -> float | None:
    """One check. Returns when we last paged (monotonic), or None once recovered."""
    idle_s = (await conn.execute(_IDLE_SECONDS)).scalar_one()
    if idle_s is None or idle_s <= settings.worker_idle_alert_s:
        return None
    now = time.monotonic()
    if last_paged is not None and now - last_paged < settings.ingestion_alert_cooldown_s:
        return last_paged
    logger.error("worker_liveness.idle", idle_seconds=round(idle_s))
    if settings.slack_alerts_webhook_url:
        try:
            await post_slack(
                settings.slack_alerts_webhook_url,
                f"[{settings.env}] :rotating_light: *Ingestion worker is not working* — "
                f"no job activity for {idle_s / 3600:.1f}h. Ingestion, bulk scans and the "
                "per-source alerts are all stopped. Check the worker app and restart it.",
            )
        except Exception:
            # Not marked as paged, so the next check tries again.
            logger.warning("worker_liveness.slack_post_failed")
            return last_paged
    return now


async def _check_while_leader(engine: AsyncEngine, settings: Settings, interval_s: float) -> None:
    """Return at once if another Machine is checking; else check until an error."""
    async with engine.connect() as raw:
        conn = await raw.execution_options(isolation_level="AUTOCOMMIT")
        got = await conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": _LIVENESS_LOCK_KEY})
        if not got.scalar_one():
            return
        last_paged: float | None = None
        try:
            while True:
                last_paged = await check_worker(conn, settings, last_paged)
                await asyncio.sleep(interval_s)
        finally:
            # Close the connection instead of pooling it: that releases the lock.
            await conn.invalidate()


async def run_worker_liveness_loop(interval_s: float = _CHECK_INTERVAL_S) -> None:
    """Check forever. A failed check is logged and retried on the next interval."""
    from app.db.session import async_engine

    while True:
        try:
            await _check_while_leader(async_engine, get_settings(), interval_s)
        except Exception as exc:
            logger.warning("worker_liveness.check_failed", error_class=type(exc).__name__)
        await asyncio.sleep(interval_s)
