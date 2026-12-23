"""Release "ghost" `doing` jobs owned by THIS worker but no longer running in it.

A job is a ghost when its row is `doing` under the live worker's id, but the
worker has no task for it: the job's coroutine finished, but its end-of-job
status write (`finish_job` / `retry_job`) never landed. Heartbeat-based stalled
recovery (`tasks_scan._requeue_stalled_jobs`) cannot see it, because the owner's
heartbeat is fresh. The ghost keeps its execution `lock` forever, so every later
job with that lock waits behind it.

Prod incident (Dec 2026): `ingest_cycle_mcp_registry` job 503703 stayed `doing`
under the healthy worker for 29h+. A live task dump showed no task for it.
`ResilientJobManager` retries the status write for about 2 min only, and the
worker's heartbeat survived, so no restart reassigned the job.

The reaper compares the DB (`status='doing' AND worker_id=<ours>`) against the
worker's in-memory running set. A job missing from the running set on two
consecutive passes (same worker id) is released: retried, or dead-lettered when
a sibling `todo` already holds its `queueing_lock` (the same rule as stalled
recovery). Two passes keep it clear of the instant between `fetch_job` and task
registration.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import structlog
from procrastinate import utils
from procrastinate.exceptions import UniqueViolation
from procrastinate.jobs import Status

if TYPE_CHECKING:
    from procrastinate.manager import JobManager
    from procrastinate.worker import Worker

logger = structlog.get_logger(__name__)

GHOST_SWEEP_INTERVAL_S = 120.0

# A job that ghosts this many times is dead-lettered instead of retried, so a job
# whose status write always fails can't loop forever. Same cap as stalled recovery.
MAX_GHOST_RETRIES = 10

_DOING_FOR_WORKER = """
    SELECT id, attempts, task_name
      FROM procrastinate_jobs
     WHERE status = 'doing' AND worker_id = %(worker_id)s
"""


def running_job_ids(worker: Worker) -> set[int]:
    """Ids of the jobs this worker is executing right now.

    `_running_jobs` is the same map Procrastinate's own abort poller reads; a
    guard test pins it so an upgrade that renames it fails loudly."""
    running: dict[Any, Any] = worker._running_jobs  # pyright: ignore[reportPrivateUsage]
    return {ctx.job.id for ctx in running.values() if ctx.job.id is not None}


async def release_ghost_job(jm: JobManager, job_id: int, attempts: int) -> str:
    """Retry a ghost job, or fail it. Returns the action taken."""
    if attempts >= MAX_GHOST_RETRIES:
        await jm.finish_job_by_id_async(job_id=job_id, status=Status.FAILED, delete_job=False)
        return "failed_max_retries"
    try:
        await jm.retry_job_by_id_async(job_id=job_id, retry_at=utils.utcnow())
        return "retried"
    except UniqueViolation:
        # A sibling `todo` already holds the queueing_lock and will run the same
        # work once this job's execution lock is released.
        await jm.finish_job_by_id_async(job_id=job_id, status=Status.FAILED, delete_job=False)
        return "failed_duplicate_of_waiting_job"


class GhostJobReaper:
    """Two-pass ghost detection for one worker process."""

    def __init__(self, jm: JobManager) -> None:
        self._jm = jm
        self._worker_id: int | None = None
        self._suspects: set[int] = set()

    async def sweep(self, worker: Worker | None) -> list[int]:
        """One pass. Returns the ids of the jobs released in this pass."""
        worker_id = worker.worker_id if worker is not None else None
        if worker is None or worker_id is None:
            self._worker_id, self._suspects = None, set()
            return []
        if worker_id != self._worker_id:
            # A new worker registration: suspects from the old id don't carry over.
            self._worker_id, self._suspects = worker_id, set()

        rows = await self._jm.connector.execute_query_all_async(
            query=_DOING_FOR_WORKER, worker_id=worker_id
        )
        # Read the running set AFTER the DB rows: a job fetched in between is then
        # already registered, so it can't look like a ghost.
        live = running_job_ids(worker)
        doing = {int(r["id"]): r for r in rows}
        suspects = set(doing) - live

        confirmed = suspects & self._suspects
        self._suspects = suspects - confirmed

        released: list[int] = []
        for job_id in sorted(confirmed):
            row = doing[job_id]
            try:
                action = await release_ghost_job(self._jm, job_id, int(row.get("attempts") or 0))
            except Exception as exc:
                logger.warning(
                    "procrastinate.ghost_job_release_failed",
                    job_id=job_id,
                    task_name=row.get("task_name"),
                    error=str(exc)[:160],
                )
                continue
            released.append(job_id)
            logger.warning(
                "procrastinate.ghost_job_released",
                job_id=job_id,
                task_name=row.get("task_name"),
                worker_id=worker_id,
                action=action,
            )
        return released


async def run_ghost_job_reaper(
    jm: JobManager,
    get_worker: Callable[[], Worker | None],
    interval_s: float = GHOST_SWEEP_INTERVAL_S,
) -> None:
    """Sweep forever; a failed pass is logged and retried on the next interval."""
    reaper = GhostJobReaper(jm)
    while True:
        await asyncio.sleep(interval_s)
        try:
            await reaper.sweep(get_worker())
        except Exception as exc:
            logger.warning("procrastinate.ghost_job_sweep_failed", error=str(exc)[:160])
