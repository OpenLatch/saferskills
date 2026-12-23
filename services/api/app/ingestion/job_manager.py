"""Procrastinate JobManager whose job-status write-back survives a DB blip.

When a job ends, Procrastinate persists its outcome with ONE `finish_job` /
`retry_job` query and no retry. If that query hits a dropped connection (a
Postgres restart / Fly-proxy recycle), the job task still exits and leaves the
worker's in-memory running set, but its row stays `doing` under the *live*
worker id. The owner's heartbeat stays fresh, so heartbeat-based stalled
recovery never selects it, and its execution `lock` blocks every later cycle of
the source forever (prod mcp_registry, Oct 2026: zombie `doing` for 15h after a
17:51 connection drop while the worker was otherwise healthy).

Retrying only connection-level failures (`psycopg.OperationalError`, incl.
`PoolTimeout`) over ~2 min covers short blips. It does NOT cover every case: in
Dec 2026 a status write was still lost while the worker's heartbeat kept going, so
no restart moved the job to a stale owner and it stayed `doing` for 29h+. The
backstop for that is the in-process ghost-job reaper (`app/ingestion/ghost_jobs.py`),
which releases `doing` rows owned by this worker that it is no longer running. A replayed write whose first attempt had committed
fails with Procrastinate's "not in doing status" `RaiseException`, which is not
an OperationalError. It is raised, not retried.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from typing import Any

import psycopg
import structlog
from procrastinate.exceptions import ConnectorException
from procrastinate.jobs import Job
from procrastinate.manager import JobManager

from app.core.worker_progress import mark_progress

logger = structlog.get_logger(__name__)

# One query on the two partial unique indexes Procrastinate maintains:
# `queueing_lock` WHERE status='todo' and `lock` WHERE status='doing'.
# `list_jobs_async(queueing_lock=...)` filters on `queueing_lock` with no status
# predicate, so neither partial index applies and Postgres scans the whole jobs
# table, once per call.
_LOCK_BUSY = """
    SELECT EXISTS (
               SELECT 1 FROM procrastinate_jobs
                WHERE status = 'todo' AND queueing_lock = %(lock)s
           )
        OR EXISTS (
               SELECT 1 FROM procrastinate_jobs
                WHERE status = 'doing' AND lock = %(lock)s
           ) AS busy
"""

STATUS_WRITE_RETRY_DELAYS_S: tuple[float, ...] = (1.0, 2.0, 5.0, 15.0, 30.0, 60.0)


def _is_connection_error(exc: ConnectorException) -> bool:
    return isinstance(exc.__cause__, psycopg.OperationalError)


class ResilientJobManager(JobManager):
    async def fetch_job(self, queues: Iterable[str] | None, worker_id: int) -> Job | None:
        job = await super().fetch_job(queues=queues, worker_id=worker_id)
        mark_progress()  # an empty answer counts too: the worker is polling
        return job

    async def _with_retry(self, op: str, job_id: int, call: Any) -> None:
        for delay in (*STATUS_WRITE_RETRY_DELAYS_S, None):
            try:
                return await call()
            except ConnectorException as exc:
                if delay is None or not _is_connection_error(exc):
                    raise
                logger.warning(
                    "procrastinate.status_write_retry",
                    op=op,
                    job_id=job_id,
                    delay_s=delay,
                    error=str(exc.__cause__)[:160],
                )
            await asyncio.sleep(delay)

    async def finish_job_by_id_async(self, job_id: int, *args: Any, **kwargs: Any) -> None:
        parent = super().finish_job_by_id_async
        await self._with_retry("finish_job", job_id, lambda: parent(job_id, *args, **kwargs))

    async def retry_job_by_id_async(self, job_id: int, *args: Any, **kwargs: Any) -> None:
        parent = super().retry_job_by_id_async
        await self._with_retry("retry_job", job_id, lambda: parent(job_id, *args, **kwargs))

    async def lock_busy_async(self, lock: str) -> bool:
        """True when a `todo` job holds `lock` as its queueing lock, or a `doing`
        job holds it as its execution lock.

        Every caller defers jobs whose `lock` and `queueing_lock` are the same
        string (`scan:<url>`, `ingest_cycle_<source>_lock`), so one name covers both."""
        row = await self.connector.execute_query_one_async(query=_LOCK_BUSY, lock=lock)
        return bool(row["busy"])
