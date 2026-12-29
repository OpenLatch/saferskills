"""Connections that close themselves when the database stops answering.

A network drop can leave a socket open with nobody on the other end. No error ever
arrives, so whoever waits on it waits forever. In Dec 2026 this froze the ingestion
worker for days. Neither driver protects against it alone:

- **psycopg** (job queue) has no client-side query timeout, and cancelling the
  waiting task does not help: it then waits for the server to confirm the cancel.
- **asyncpg** (everything else) has `command_timeout`, but after it fires the next
  call on that connection, usually the rollback, waits for the server to confirm the
  cancel, with no limit.

Both classes below drop the connection instead. The driver then raises its normal
"connection lost" error, and the pool replaces the connection.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import socket
import time
from typing import Any, ClassVar

import asyncpg
import psycopg
from psycopg.abc import RV, PQGen

# Marks a `wait` call whose caller passed no limit of its own.
_NOT_GIVEN: Any = object()


class BoundedPsycopgConnection(psycopg.AsyncConnection[Any]):
    """psycopg connection whose every wait on the server is bounded.

    `wait` is the one method all queries, commits and rollbacks go through. LISTEN
    brings its own limit (psycopg 3.3.11+ passes `timeout`, None while it idles; older
    releases call in 0.1s slices), so an idle listener never reaches the limit."""

    command_timeout_s: ClassVar[float] = 0.0  # 0 = no limit

    async def wait(
        self,
        gen: PQGen[RV],
        interval: float = 0.1,
        timeout: float | None = _NOT_GIVEN,  # noqa: ASYNC109 -- psycopg's own signature
    ) -> RV:
        if timeout is not _NOT_GIVEN:
            return await super().wait(gen, interval, timeout)
        if self.command_timeout_s <= 0:
            return await super().wait(gen, interval)
        timer = asyncio.get_running_loop().call_later(self.command_timeout_s, self._hang_up)
        try:
            return await super().wait(gen, interval)
        finally:
            timer.cancel()

    def _hang_up(self) -> None:
        # Shut the socket down through a duplicate: libpq keeps owning the original
        # descriptor, sees end-of-file on it and raises OperationalError.
        with (
            contextlib.suppress(OSError, psycopg.Error),
            socket.socket(fileno=os.dup(self.fileno())) as sock,
        ):
            sock.shutdown(socket.SHUT_RDWR)


# Every asyncpg protocol method that first waits for a pending cancel.
_WAITS_FOR_CANCEL = frozenset(
    {
        "prepare",
        "bind",
        "bind_execute",
        "bind_execute_many",
        "execute",
        "query",
        "copy_in",
        "copy_out",
        "close_portal",
        "close_statement",
        "close",
    }
)


class _ProtocolGuard:
    """Stands in front of asyncpg's protocol and limits the wait for a pending cancel.

    asyncpg keeps the future it waits on in compiled code, and closing the socket does
    not resolve it, so the wait itself has to be bounded."""

    def __init__(self, protocol: Any, grace_s: float) -> None:
        self._inner = protocol
        self._grace_s = grace_s

    def __getattr__(self, name: str) -> Any:
        if name == "_wait_for_cancellation":  # asyncpg's pool calls this one directly
            return self._settle
        attr = getattr(self._inner, name)
        if name not in _WAITS_FOR_CANCEL or not self._inner._is_cancelling():
            return attr

        async def call(*args: Any, **kwargs: Any) -> Any:
            await self._settle()
            return await attr(*args, **kwargs)

        return call

    async def _settle(self, budget: float | None = None) -> float | None:
        # asyncpg 0.32's pool passes the time it has left and expects what remains back.
        grace_s = self._grace_s if budget is None else min(self._grace_s, budget)
        started = time.monotonic()
        try:
            async with asyncio.timeout(grace_s):
                await self._inner._wait_for_cancellation()
        except TimeoutError:
            self._inner.abort()
            raise asyncpg.ConnectionDoesNotExistError(
                "connection closed: the database stopped answering"
            ) from None
        return None if budget is None else max(budget - (time.monotonic() - started), 0.0)


class BoundedAsyncpgConnection(asyncpg.Connection):
    """asyncpg connection that doesn't wait forever for a cancel to be confirmed.

    Relies on asyncpg internals: `tests/test_dead_connections.py` pins the behaviour."""

    cancel_grace_s: ClassVar[float] = 10.0

    def __init__(self, protocol: Any, *args: Any, **kwargs: Any) -> None:
        guard = _ProtocolGuard(protocol, self.cancel_grace_s)
        super().__init__(guard, *args, **kwargs)  # pyright: ignore[reportUnknownMemberType]
