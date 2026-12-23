"""When did this worker process last make progress?

The event-loop heartbeat in `app/worker_main.py` only proves the loop is alive. A
worker can have a healthy loop and still do nothing for days: every job slot held
by a stuck job, or a queue query waiting on a dead connection. Two things count as
progress:

- a completed `fetch_job` query (`ResilientJobManager.fetch_job`). A worker with a
  free slot polls every few seconds even when the queue is empty, so an idle
  worker always looks alive;
- one item handled by an ingestion cycle (`RegistryAdapter.run_cycle`), so long
  crawls that fill every slot don't look stuck.

Read from the watchdog thread. A float assignment is atomic, so no lock.
"""

from __future__ import annotations

import time

_last_progress = time.monotonic()


def mark_progress() -> None:
    global _last_progress
    _last_progress = time.monotonic()


def seconds_since_progress() -> float:
    return time.monotonic() - _last_progress
