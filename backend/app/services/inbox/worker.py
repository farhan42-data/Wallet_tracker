"""The inbox worker loop (Milestone 5, Phase G).

Option A: a dedicated loop calling `run_once`. Chosen after inspecting
the alternatives rather than by preference.

`app/services/worker/jobs.py` tracks running jobs in a process-local
`_running` set, which is exactly the durability problem the inbox was
built to remove — routing inbox processing through it would reintroduce
process-local state as the coordinator. There is no durable scheduler in
the repository. `RuntimeServiceManager` already owns the listener task
and its lifecycle, so the worker lives beside it, under the same
startup/shutdown. That is one processing architecture, not two.

Correctness does not depend on this loop existing. Observations are
durable the moment the receiver commits; if no worker is running they
simply wait, and any worker — this process or another, now or after a
restart — can claim them. The loop is throughput, not correctness.

Polling rather than an in-memory queue, deliberately. A queue whose loss
loses events would put the handoff back in process memory. An in-process
wake signal is a legitimate latency optimisation on top of polling, but
it must never be the thing that makes an event processable.
"""

from __future__ import annotations

import asyncio
from typing import Optional

from app.core.logging import get_logger, safe_error
from app.services.inbox.claim import new_worker_id
from app.services.inbox.runner import run_once

logger = get_logger(__name__)

#: How long to wait when the inbox is empty. Short enough that a live
#: event is picked up promptly, long enough that an idle system is not
#: hammering the database with claim attempts.
IDLE_POLL_SECONDS = 1.0

#: Backoff after an unexpected loop error, so a persistent fault (the
#: database being unreachable, say) does not spin.
ERROR_BACKOFF_SECONDS = 5.0


class InboxWorker:
    """Claims and processes observations until told to stop."""

    def __init__(self, provider_factory=None, worker_id: Optional[str] = None):
        # Resolved lazily and per attempt: binding a provider at
        # construction would capture whichever instance existed at
        # startup, which is the import-time-binding mistake `live.py`
        # documents at its own provider accessor.
        self._provider_factory = provider_factory
        self.worker_id = worker_id or new_worker_id()
        self._running = False
        self._task: Optional[asyncio.Task] = None
        #: Diagnostics only. Never used to decide anything.
        self.processed = 0
        self.failed = 0
        self.idle_polls = 0
        #: Consecutive iterations that raised OUTSIDE the per-attempt
        #: error handling — the claim query itself, most often a schema
        #: or connectivity fault. Counted separately from `failed`,
        #: which means "an attempt ran and did not complete".
        #:
        #: The distinction is what health reporting was missing. A
        #: worker whose claim query raises never runs an attempt, so
        #: `processed` and `failed` both stay 0 and the component read
        #: RUNNING while it could do nothing at all. Observed against
        #: the un-migrated Supabase: 11 UndefinedTableError loop errors
        #: logged, health still reporting "0 failed".
        #:
        #: CONSECUTIVE, and reset by any successful iteration, so a
        #: single transient blip does not latch the worker to DEGRADED.
        self.consecutive_loop_errors = 0
        self.loop_errors_total = 0
        self.last_loop_error: Optional[str] = None

    def _provider(self):
        if self._provider_factory is not None:
            return self._provider_factory()
        from app.services.pipeline.live import _get_provider

        return _get_provider()

    async def run_forever(self) -> None:
        """The loop. Exits only when `stop()` is called."""
        self._running = True
        logger.info("Inbox worker started", worker_id=self.worker_id)
        while self._running:
            try:
                outcome = await run_once(self.worker_id, self._provider())
                # Any completed iteration — including an idle poll —
                # proves the claim path works.
                self.consecutive_loop_errors = 0
                if outcome is None:
                    self.idle_polls += 1
                    await asyncio.sleep(IDLE_POLL_SECONDS)
                    continue
                if outcome.final_state == "COMPLETED":
                    self.processed += 1
                else:
                    self.failed += 1
            except asyncio.CancelledError:
                # Cooperative shutdown. Any claim held by the current
                # attempt keeps its lease and is reclaimed on expiry —
                # the observation is not lost, only delayed.
                raise
            except Exception as exc:                    # noqa: BLE001
                # The loop must survive anything a single attempt does.
                # `run_once` already converts pipeline failures into
                # durable states; reaching here means something outside
                # that — the claim query itself, most likely.
                self.consecutive_loop_errors += 1
                self.loop_errors_total += 1
                self.last_loop_error = safe_error(exc)
                logger.error(
                    "Inbox worker loop error",
                    worker_id=self.worker_id, error=safe_error(exc),
                )
                await asyncio.sleep(ERROR_BACKOFF_SECONDS)
        logger.info(
            "Inbox worker stopped", worker_id=self.worker_id,
            processed=self.processed, failed=self.failed,
        )

    def start(self) -> asyncio.Task:
        self._task = asyncio.create_task(
            self.run_forever(), name=f"inbox-worker-{self.worker_id}"
        )
        return self._task

    async def stop(self, timeout: float = 10.0) -> None:
        """Ask the loop to finish, then wait briefly for the current attempt.

        Deliberately does NOT cancel mid-attempt if it can be avoided:
        letting the in-flight TXN B commit or roll back cleanly is
        better than tearing it down, and the lease covers us either way.
        """
        self._running = False
        if self._task is None:
            return
        try:
            await asyncio.wait_for(asyncio.shield(self._task), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning(
                "Inbox worker did not stop in time; cancelling",
                worker_id=self.worker_id,
            )
            self._task.cancel()
        except asyncio.CancelledError:
            pass
        finally:
            self._task = None

    def health(self) -> dict:
        return {
            "worker_id": self.worker_id,
            "running": self._running,
            "processed": self.processed,
            "failed": self.failed,
            "idle_polls": self.idle_polls,
            "consecutive_loop_errors": self.consecutive_loop_errors,
            "loop_errors_total": self.loop_errors_total,
            "last_loop_error": self.last_loop_error,
        }
