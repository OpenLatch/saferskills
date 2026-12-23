"""Ghost `doing` jobs under a LIVE worker get released (`app.ingestion.ghost_jobs`).

Regression for the prod mcp_registry outage (Dec 2026): job 503703 stayed `doing`
under the healthy worker 884 for 29h+ while the worker had no task for it (its
end-of-job status write was lost). Heartbeat recovery never selects a job whose
owner is alive, so the job's execution lock blocked every later mcp_registry cycle.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any, cast

from procrastinate.exceptions import UniqueViolation
from procrastinate.jobs import Status

from app.ingestion import ghost_jobs, procrastinate_app
from app.ingestion.ghost_jobs import GhostJobReaper


class _FakeConnector:
    def __init__(self) -> None:
        self.doing: list[dict[str, Any]] = []
        self.queried_worker_ids: list[int] = []

    async def execute_query_all_async(self, query: str, **arguments: Any) -> list[dict[str, Any]]:
        assert "status = 'doing'" in query
        self.queried_worker_ids.append(arguments["worker_id"])
        return [r for r in self.doing if r["worker_id"] == arguments["worker_id"]]


class _FakeJobManager:
    def __init__(self, duplicate_ids: set[int] | None = None) -> None:
        self.connector = _FakeConnector()
        self._duplicates = duplicate_ids or set()
        self.retried: list[int] = []
        self.finished: list[tuple[int, Status]] = []

    async def retry_job_by_id_async(self, job_id: int, retry_at: Any, **_: Any) -> None:
        if job_id in self._duplicates:
            raise UniqueViolation(
                constraint_name="procrastinate_jobs_queueing_lock_idx_v1",
                queueing_lock="ingest_cycle_mcp_registry_lock",
            )
        self.retried.append(job_id)

    async def finish_job_by_id_async(self, job_id: int, status: Status, delete_job: bool) -> None:
        self.finished.append((job_id, status))


class _FakeWorker:
    def __init__(self, worker_id: int | None, running: set[int]) -> None:
        self.worker_id = worker_id
        self._running_jobs = {
            object(): SimpleNamespace(job=SimpleNamespace(id=job_id)) for job_id in running
        }


def _row(job_id: int, worker_id: int = 884, attempts: int = 0) -> dict[str, Any]:
    return {
        "id": job_id,
        "worker_id": worker_id,
        "attempts": attempts,
        "task_name": "ingest_cycle_mcp_registry",
    }


def _reaper(jm: _FakeJobManager) -> GhostJobReaper:
    return GhostJobReaper(cast(Any, jm))


async def test_ghost_job_is_released_on_the_second_pass() -> None:
    jm = _FakeJobManager()
    jm.connector.doing = [_row(503703)]
    worker = cast(Any, _FakeWorker(884, running=set()))
    reaper = _reaper(jm)

    assert await reaper.sweep(worker) == []  # first sighting: suspect only
    assert jm.retried == []

    assert await reaper.sweep(worker) == [503703]
    assert jm.retried == [503703]


async def test_running_job_is_never_released() -> None:
    jm = _FakeJobManager()
    jm.connector.doing = [_row(1), _row(2)]
    worker = cast(Any, _FakeWorker(884, running={1, 2}))
    reaper = _reaper(jm)

    for _ in range(3):
        assert await reaper.sweep(worker) == []
    assert jm.retried == []
    assert jm.finished == []


async def test_job_that_finished_between_passes_is_left_alone() -> None:
    jm = _FakeJobManager()
    jm.connector.doing = [_row(7)]
    worker = cast(Any, _FakeWorker(884, running=set()))
    reaper = _reaper(jm)

    await reaper.sweep(worker)
    jm.connector.doing = []  # its status write landed after all
    assert await reaper.sweep(worker) == []
    assert jm.retried == []


async def test_new_worker_id_resets_suspects() -> None:
    jm = _FakeJobManager()
    jm.connector.doing = [_row(9, worker_id=884), _row(9, worker_id=885)]
    reaper = _reaper(jm)

    await reaper.sweep(cast(Any, _FakeWorker(884, running=set())))
    # The supervisor restarted Procrastinate under a new id before the 2nd pass.
    assert await reaper.sweep(cast(Any, _FakeWorker(885, running=set()))) == []
    assert jm.connector.queried_worker_ids == [884, 885]


async def test_no_worker_or_unregistered_worker_is_a_noop() -> None:
    jm = _FakeJobManager()
    jm.connector.doing = [_row(1)]
    reaper = _reaper(jm)

    assert await reaper.sweep(None) == []
    assert await reaper.sweep(cast(Any, _FakeWorker(None, running=set()))) == []
    assert jm.connector.queried_worker_ids == []


async def test_ghost_with_a_waiting_sibling_is_dead_lettered() -> None:
    # The prod shape: 504020 is `todo` with the same queueing_lock, so retrying
    # 503703 collides. Failing it releases the lock and lets 504020 run.
    jm = _FakeJobManager(duplicate_ids={503703})
    jm.connector.doing = [_row(503703)]
    worker = cast(Any, _FakeWorker(884, running=set()))
    reaper = _reaper(jm)

    await reaper.sweep(worker)
    assert await reaper.sweep(worker) == [503703]
    assert jm.retried == []
    assert jm.finished == [(503703, Status.FAILED)]


async def test_repeat_ghost_is_failed_instead_of_retried() -> None:
    jm = _FakeJobManager()
    jm.connector.doing = [_row(5, attempts=ghost_jobs.MAX_GHOST_RETRIES)]
    worker = cast(Any, _FakeWorker(884, running=set()))
    reaper = _reaper(jm)

    await reaper.sweep(worker)
    await reaper.sweep(worker)
    assert jm.retried == []
    assert jm.finished == [(5, Status.FAILED)]


async def test_release_error_does_not_stop_the_other_ghosts() -> None:
    jm = _FakeJobManager()
    jm.connector.doing = [_row(1), _row(2)]
    worker = cast(Any, _FakeWorker(884, running=set()))
    reaper = _reaper(jm)

    async def _flaky_retry(job_id: int, retry_at: Any, **_: Any) -> None:
        if job_id == 1:
            raise RuntimeError("connection closed")
        jm.retried.append(job_id)

    jm.retry_job_by_id_async = _flaky_retry  # type: ignore[method-assign]

    await reaper.sweep(worker)
    assert await reaper.sweep(worker) == [2]
    assert jm.retried == [2]


def test_procrastinate_worker_still_exposes_running_jobs() -> None:
    # Guard: the reaper reads Worker._running_jobs and Worker.worker_id. If a
    # Procrastinate upgrade renames them, fail here instead of silently in prod.
    from procrastinate.testing import InMemoryConnector

    with procrastinate_app.replace_connector(InMemoryConnector()):
        worker = procrastinate_app._worker(concurrency=1)  # pyright: ignore[reportPrivateUsage]
    try:
        assert worker.worker_id is None
        assert worker._running_jobs == {}  # pyright: ignore[reportPrivateUsage]
        assert ghost_jobs.running_job_ids(worker) == set()
        # WorkerTrackingApp remembered the worker it built.
        assert procrastinate_app.current_worker is worker
    finally:
        procrastinate_app.current_worker = None


def test_reconcile_ticks_cannot_overlap() -> None:
    # Three reconcile ticks ran at once in prod; the execution lock serializes them.
    from app.ingestion.tasks_scan import auto_scan_reconcile

    assert auto_scan_reconcile.lock == "auto_scan_reconcile_lock"
    assert auto_scan_reconcile.queueing_lock == "auto_scan_reconcile_lock"
