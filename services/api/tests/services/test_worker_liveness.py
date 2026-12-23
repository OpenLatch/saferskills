"""The API pages Slack when Postgres shows no worker activity."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from procrastinate.schema import SchemaManager
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from app.core.config import Settings
from app.services import worker_liveness

_SETTINGS = Settings(
    slack_alerts_webhook_url="https://hooks.slack.com/services/T000/B000/xxxx",
    worker_idle_alert_s=4 * 3600,
    ingestion_alert_cooldown_s=4 * 3600,
)


@pytest_asyncio.fixture
async def conn(db_engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """A rolled-back transaction with Procrastinate's real tables and no events."""
    async with db_engine.connect() as connection:
        outer = await connection.begin()
        schema = f"liveness_{uuid4().hex}"
        await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        await connection.execute(text(f'SET LOCAL search_path TO "{schema}", public'))
        raw: Any = (await connection.get_raw_connection()).driver_connection
        await raw.execute(SchemaManager.get_schema())
        await connection.execute(text("DELETE FROM ingestion_events"))
        try:
            yield connection
        finally:
            await outer.rollback()
            # The enum types above are gone; don't reuse statements prepared with them.
            await connection.invalidate()


@pytest.fixture
def pages(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    sent: list[str] = []

    async def _post(_url: str, message: str) -> None:
        sent.append(message)

    monkeypatch.setattr(worker_liveness, "post_slack", _post)
    return sent


async def _job_event(conn: AsyncConnection, type_: str, hours_ago: float) -> None:
    await conn.execute(
        text(
            "WITH j AS (INSERT INTO procrastinate_jobs (queue_name, task_name) "
            "VALUES ('periodic', 't') RETURNING id) "
            "INSERT INTO procrastinate_events (job_id, type, at) SELECT id, "
            "CAST(:t AS procrastinate_job_event_type), now() - make_interval(secs => :s) FROM j"
        ),
        {"t": type_, "s": hours_ago * 3600},
    )


async def _ingestion_event(conn: AsyncConnection, hours_ago: float) -> None:
    await conn.execute(
        text(
            "INSERT INTO ingestion_events "
            "(source, source_id, http_status, body_sha256, fetched_at) "
            "VALUES ('npm', 'x', 200, :h, now() - make_interval(secs => :s))"
        ),
        {"h": "0" * 64, "s": hours_ago * 3600},
    )


@pytest.mark.asyncio
async def test_no_history_does_not_page(conn: AsyncConnection, pages: list[str]) -> None:
    assert await worker_liveness.check_worker(conn, _SETTINGS, None) is None
    assert pages == []


@pytest.mark.asyncio
@pytest.mark.parametrize("event", ["started", "succeeded", "failed", "deferred_for_retry"])
async def test_recent_job_activity_does_not_page(
    conn: AsyncConnection, pages: list[str], event: str
) -> None:
    await _job_event(conn, event, 3)
    assert await worker_liveness.check_worker(conn, _SETTINGS, None) is None
    assert pages == []


@pytest.mark.asyncio
async def test_long_crawl_does_not_page(conn: AsyncConnection, pages: list[str]) -> None:
    """Every slot busy with crawls: no job events for hours, but items keep coming."""
    await _job_event(conn, "started", 20)
    await _ingestion_event(conn, 1)
    assert await worker_liveness.check_worker(conn, _SETTINGS, None) is None
    assert pages == []


@pytest.mark.asyncio
async def test_dead_worker_pages_once_per_cooldown_then_rearms(
    conn: AsyncConnection, pages: list[str]
) -> None:
    await _job_event(conn, "succeeded", 5)
    await _ingestion_event(conn, 6)
    # Newer, but written by the API / the scheduler: not a sign of life.
    await _job_event(conn, "deferred", 0)

    paged = await worker_liveness.check_worker(conn, _SETTINGS, None)
    assert paged is not None
    assert len(pages) == 1
    assert pages[0].startswith(f"[{_SETTINGS.env}] ")
    assert "5.0h" in pages[0]

    assert await worker_liveness.check_worker(conn, _SETTINGS, paged) == paged
    assert len(pages) == 1

    after_cooldown = paged - _SETTINGS.ingestion_alert_cooldown_s - 1
    await worker_liveness.check_worker(conn, _SETTINGS, after_cooldown)
    assert len(pages) == 2

    await _job_event(conn, "started", 0)
    assert await worker_liveness.check_worker(conn, _SETTINGS, paged) is None


@pytest.mark.asyncio
async def test_failed_slack_post_is_retried(
    conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def _fail(_url: str, _message: str) -> None:
        raise RuntimeError("slack down")

    monkeypatch.setattr(worker_liveness, "post_slack", _fail)
    await _job_event(conn, "succeeded", 5)
    assert await worker_liveness.check_worker(conn, _SETTINGS, None) is None


@pytest.mark.asyncio
async def test_only_one_machine_checks_and_another_takes_over(
    db_engine: AsyncEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    checked = {name: asyncio.Event() for name in ("first", "second", "third")}

    async def _check(*_a: object) -> None:
        task = asyncio.current_task()
        assert task is not None
        checked[task.get_name()].set()

    monkeypatch.setattr(worker_liveness, "check_worker", _check)

    def machine(name: str) -> asyncio.Task[None]:
        return asyncio.create_task(
            worker_liveness._check_while_leader(  # pyright: ignore[reportPrivateUsage]
                db_engine, _SETTINGS, 0.02
            ),
            name=name,
        )

    first = machine("first")
    await asyncio.wait_for(checked["first"].wait(), 5)
    await asyncio.wait_for(machine("second"), 5)  # not the leader: returns at once
    assert not checked["second"].is_set()

    first.cancel()
    await asyncio.wait({first}, timeout=5)
    third = machine("third")  # the lock went away with the first machine
    await asyncio.wait_for(checked["third"].wait(), 5)
    third.cancel()
    await asyncio.wait({third}, timeout=5)
