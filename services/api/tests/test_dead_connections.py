"""A database connection that silently dies must raise an error, never hang.

A TCP proxy stands between the driver and the test database. `go_silent()` makes the
connections that are open at that moment swallow all traffic while staying open, which
is what a half-open connection looks like. New connections work normally."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any, cast

import asyncpg
import psycopg
import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from app.core.config import get_settings
from app.core.dead_connections import BoundedAsyncpgConnection, BoundedPsycopgConnection
from app.db.session import engine_connect_args

LIMIT_S = 0.5
# Far above LIMIT_S + the cancel grace: reaching it means the driver hung.
HUNG_S = 8.0


class SilentProxy:
    def __init__(self, host: str, port: int) -> None:
        self._upstream = (host, port)
        self._open: set[object] = set()
        self._silent: set[object] = set()
        self._tasks: list[asyncio.Task[None]] = []
        self._writers: list[asyncio.StreamWriter] = []
        self.port = 0

    def go_silent(self) -> None:
        self._silent |= self._open

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        self._server.close()
        for task in self._tasks:
            task.cancel()
        for writer in self._writers:
            writer.close()

    async def _accept(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        key = object()
        self._open.add(key)
        up_reader, up_writer = await asyncio.open_connection(*self._upstream)
        self._writers += [writer, up_writer]
        self._tasks += [
            asyncio.create_task(self._pipe(key, reader, up_writer)),
            asyncio.create_task(self._pipe(key, up_reader, writer)),
        ]

    async def _pipe(
        self, key: object, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            while data := await reader.read(65536):
                if key not in self._silent:
                    writer.write(data)
        except OSError:
            pass
        if key not in self._silent:
            writer.close()


@pytest_asyncio.fixture
async def proxy(db_engine: object) -> AsyncIterator[SilentProxy]:
    url = cast(AsyncEngine, db_engine).url
    p = SilentProxy(url.host or "127.0.0.1", url.port or 5432)
    await p.start()
    yield p
    await p.stop()


@pytest.fixture
def proxied_url(db_engine: object, proxy: SilentProxy) -> URL:
    return cast(AsyncEngine, db_engine).url.set(host="127.0.0.1", port=proxy.port)


@pytest_asyncio.fixture
async def engine(proxied_url: URL, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[AsyncEngine]:
    monkeypatch.setattr(BoundedAsyncpgConnection, "cancel_grace_s", LIMIT_S)
    settings = get_settings().model_copy(update={"db_command_timeout_s": LIMIT_S})
    eng = create_async_engine(
        proxied_url, pool_pre_ping=True, connect_args=engine_connect_args(settings)
    )
    yield eng
    await eng.dispose()


async def _query_after_drop(s: AsyncSession) -> None:
    await s.execute(text("SELECT 2"))


async def _commit_after_drop(s: AsyncSession) -> None:
    await s.commit()


async def _savepoint_after_drop(s: AsyncSession) -> None:
    async with s.begin_nested():
        await s.execute(text("SELECT 2"))


@pytest.mark.asyncio
@pytest.mark.parametrize("step", [_query_after_drop, _commit_after_drop, _savepoint_after_drop])
async def test_main_pool_raises_and_recovers(
    engine: AsyncEngine, proxy: SilentProxy, step: Callable[[AsyncSession], Awaitable[None]]
) -> None:
    async def use_dropped_connection() -> None:
        async with AsyncSession(engine) as s:
            await s.execute(text("SELECT 1"))
            proxy.go_silent()
            await step(s)

    async with asyncio.timeout(HUNG_S):
        with pytest.raises(Exception):  # noqa: B017 - which error depends on the step
            await use_dropped_connection()
        async with AsyncSession(engine) as s:
            assert (await s.execute(text("SELECT 3"))).scalar() == 3


@pytest.mark.asyncio
async def test_main_pool_recovers_when_connection_died_idle(
    engine: AsyncEngine, proxy: SilentProxy
) -> None:
    async with AsyncSession(engine) as s:
        await s.execute(text("SELECT 1"))
    proxy.go_silent()
    async with asyncio.timeout(HUNG_S):
        with pytest.raises(TimeoutError):  # the checkout ping
            async with AsyncSession(engine) as s:
                await s.execute(text("SELECT 2"))
        async with AsyncSession(engine) as s:
            assert (await s.execute(text("SELECT 3"))).scalar() == 3


@pytest.mark.asyncio
async def test_asyncpg_pool_release_does_not_hang(
    proxied_url: URL, proxy: SilentProxy, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(BoundedAsyncpgConnection, "cancel_grace_s", LIMIT_S)
    dsn = proxied_url.set(drivername="postgresql").render_as_string(hide_password=False)
    create_pool: Any = asyncpg.create_pool  # pyright: ignore
    pool: Any = await create_pool(
        dsn, min_size=1, command_timeout=LIMIT_S, connection_class=BoundedAsyncpgConnection
    )
    try:
        async with asyncio.timeout(HUNG_S):
            with pytest.raises((TimeoutError, asyncpg.ConnectionDoesNotExistError)):
                async with pool.acquire() as conn:
                    proxy.go_silent()
                    await conn.fetchval("SELECT 1")
            assert await pool.fetchval("SELECT 3") == 3
    finally:
        pool.terminate()


@pytest.mark.asyncio
async def test_confirmed_cancel_keeps_the_connection(proxied_url: URL) -> None:
    """On a healthy connection the server confirms the cancel: nothing is dropped."""
    dsn = proxied_url.set(drivername="postgresql").render_as_string(hide_password=False)
    connect: Any = asyncpg.connect  # pyright: ignore
    conn: Any = await connect(
        dsn, command_timeout=LIMIT_S, connection_class=BoundedAsyncpgConnection
    )
    try:
        pid = await conn.fetchval("SELECT pg_backend_pid()")
        with pytest.raises(TimeoutError):
            await conn.execute("SELECT pg_sleep(5)")
        assert await conn.fetchval("SELECT pg_backend_pid()") == pid
    finally:
        await conn.close()


class _QueueConnection(BoundedPsycopgConnection):
    command_timeout_s = LIMIT_S


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True], ids=["query", "cancelled-query"])
async def test_queue_connection_raises(proxied_url: URL, proxy: SilentProxy, cancel: bool) -> None:
    dsn = proxied_url.set(drivername="postgresql").render_as_string(hide_password=False)
    conn = await _QueueConnection.connect(dsn, autocommit=True)
    await conn.execute("SELECT 1")
    proxy.go_silent()
    query = asyncio.create_task(conn.execute("SELECT 2"))
    if cancel:
        await asyncio.sleep(0.1)
        query.cancel()
    done, _ = await asyncio.wait({query}, timeout=HUNG_S)
    assert done, "the query never returned"
    assert query.cancelled() or isinstance(query.exception(), psycopg.OperationalError)
    assert conn.closed


@pytest.mark.asyncio
async def test_idle_listener_outlives_the_limit(proxied_url: URL) -> None:
    """LISTEN is meant to wait: the limit must not close a quiet, healthy listener."""
    dsn = proxied_url.set(drivername="postgresql").render_as_string(hide_password=False)
    async with await _QueueConnection.connect(dsn, autocommit=True) as conn:
        await conn.execute("LISTEN quiet_channel")
        assert [n async for n in conn.notifies(timeout=LIMIT_S * 3)] == []
        await conn.execute("SELECT 1")


def test_queue_pool_uses_the_bounded_connection() -> None:
    from app.ingestion import (
        QueueConnection,
        _queue_pool,  # pyright: ignore[reportPrivateUsage]
        procrastinate_app,
    )

    assert QueueConnection.command_timeout_s == get_settings().ingestion_queue_command_timeout_s > 0
    connector: Any = procrastinate_app.connector
    assert connector._pool_factory is _queue_pool
