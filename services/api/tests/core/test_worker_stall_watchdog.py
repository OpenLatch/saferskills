"""A worker whose event loop is alive but which does no work gets restarted.

Regression for Dec 2026: production did nothing for 8 days and staging for 10, and
the event-loop watchdog never fired. These tests run a real Procrastinate worker on
an in-memory queue and only fake `os._exit` and the Slack post.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
import time
from collections.abc import AsyncGenerator
from typing import Any

import pytest
from procrastinate import App
from procrastinate.testing import InMemoryConnector

import app.worker_main as wm
from app.core import worker_progress
from app.ingestion.job_manager import ResilientJobManager

_WEBHOOK = "https://hooks.slack.com/services/T000/B000/xxxx"


@pytest.fixture
def exits(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    codes: list[int] = []

    def _fake_exit(code: int) -> None:
        codes.append(code)
        raise SystemExit  # ends the watchdog thread, as the real exit would

    monkeypatch.setattr(wm.os, "_exit", _fake_exit)
    return codes


@pytest.fixture
def slack(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    messages: list[str] = []

    def _post(_url: str, *, json: dict[str, str], timeout: float) -> None:
        messages.append(json["text"])

    monkeypatch.setattr(wm.httpx, "post", _post)
    return messages


def _queue_app() -> App:
    queue_app = App(connector=InMemoryConnector())
    queue_app.job_manager = ResilientJobManager(connector=queue_app.connector)

    @queue_app.task(name="stuck", queue="q")
    async def stuck() -> None:  # pyright: ignore[reportUnusedFunction]
        await asyncio.Event().wait()

    return queue_app


@contextlib.asynccontextmanager
async def _running_worker(queue_app: App) -> AsyncGenerator[asyncio.Task[None]]:
    async with queue_app.open_async():
        worker = asyncio.create_task(
            queue_app.run_worker_async(
                queues=["q"],
                concurrency=2,
                install_signal_handlers=False,
                listen_notify=False,
                fetch_job_polling_interval=0.02,
                shutdown_graceful_timeout=0.05,
            )
        )
        try:
            yield worker
        finally:
            worker.cancel()
            await asyncio.wait({worker}, timeout=2)


async def _watch(timeout_s: float, for_s: float, monkeypatch: pytest.MonkeyPatch) -> None:
    """Run the stall watchdog in its real thread for `for_s` seconds."""
    stop = threading.Event()
    real_wait = stop.wait

    def _fast_wait(_timeout: float | None = None) -> bool:
        return real_wait(0.02)

    monkeypatch.setattr(stop, "wait", _fast_wait)
    worker_progress.mark_progress()
    thread = threading.Thread(
        target=wm._stall_watchdog_loop,  # pyright: ignore[reportPrivateUsage]
        args=(asyncio.get_running_loop(), stop, timeout_s, "production", _WEBHOOK),
        daemon=True,
    )
    thread.start()
    await asyncio.sleep(for_s)
    stop.set()
    await asyncio.to_thread(thread.join, 2)
    assert not thread.is_alive()


@pytest.mark.asyncio
async def test_all_slots_stuck_forces_exit_and_reports_the_jobs(
    exits: list[int], slack: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    queue_app = _queue_app()
    async with _running_worker(queue_app):
        for _ in range(2):
            await queue_app.configure_task("stuck").defer_async()
        await asyncio.sleep(0.1)
        await _watch(0.3, 1.0, monkeypatch)

    assert exits == [43]
    assert len(slack) == 1
    assert slack[0].startswith("[production] ")
    assert slack[0].count("`stuck[") == 2


@pytest.mark.asyncio
async def test_hung_queue_query_forces_exit(
    exits: list[int], slack: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dead DB connection: the poll never returns and no job is running."""
    queue_app = _queue_app()
    hang = asyncio.Event()

    async with _running_worker(queue_app):

        async def _never(**_: Any) -> dict[str, Any]:
            await hang.wait()
            return {"id": None}

        monkeypatch.setattr(queue_app.connector, "execute_query_one_async", _never)
        await _watch(0.3, 1.0, monkeypatch)
        hang.set()

    assert exits == [43]
    assert "no job was running" in slack[0]


@pytest.mark.asyncio
async def test_idle_worker_is_left_alone(
    exits: list[int], slack: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An empty queue is not a stall: the worker keeps polling."""
    async with _running_worker(_queue_app()):
        await _watch(0.3, 1.0, monkeypatch)
    assert exits == []
    assert slack == []


@pytest.mark.asyncio
async def test_exit_happens_even_if_reporting_hangs(
    exits: list[int], monkeypatch: pytest.MonkeyPatch
) -> None:
    release = threading.Event()

    def _hang(*_a: Any, **_k: Any) -> None:
        release.wait(10)

    monkeypatch.setattr(wm.httpx, "post", _hang)
    monkeypatch.setattr(wm, "_STALL_REPORT_TIMEOUT_S", 0.1)
    started = time.monotonic()
    await _watch(0.05, 0.6, monkeypatch)
    release.set()
    assert exits == [43]
    assert time.monotonic() - started < 5


@pytest.mark.asyncio
async def test_report_names_the_line_a_job_waits_on() -> None:
    from app.core.shutdown import bounded

    task = asyncio.create_task(
        bounded(asyncio.sleep(30), timeout=30, label="x"), name="process job demo[7]"
    )
    await asyncio.sleep(0.01)
    try:
        lines = await asyncio.to_thread(
            wm._describe_running_jobs,  # pyright: ignore[reportPrivateUsage]
            asyncio.get_running_loop(),
        )
    finally:
        task.cancel()
    assert len(lines) == 1
    assert lines[0].startswith("demo[7] at app/core/shutdown.py:")
