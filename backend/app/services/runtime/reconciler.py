"""Monitoring reconciler — the bridge from wallet STATUS to live SUBSCRIPTION.

Wallet status is a fact in a table. A subscription is a fact in a
process. Something has to carry the first into the second, and nothing
did.

`sync_subscriptions()` already computed the correct diff — desired
MONITORING wallets versus currently subscribed addresses — and applied
it. It was called exactly once, from `RuntimeServiceManager.startup()`.
Both ingestion paths (`ingestion/worker.py`, `worker/jobs.py`) set
`wallet.status = MONITORING` when analysis completes and neither
subscribes, so a wallet added while the process was running became
MONITORING in the database and was never monitored until the next
restart. The frontend already had a name for the resulting drift:
`REQUESTED_NOT_CONFIRMED`, "the database says MONITORING but the
listener holds no subscription for this address".

WHY A LOOP RATHER THAN A CALL AT THE TRANSITION
-----------------------------------------------
Subscribing is a network side effect on a socket. TXN B — the
transaction that flips wallet status — must contain nothing
non-rollbackable; that invariant is what makes a stale worker's whole
attempt disappear on rollback. Calling `subscribe_wallet` inside it
would put an unrollbackable effect in the one place the architecture
forbids, and a rolled-back transaction would leave a live subscription
for a status change that never happened.

So the reconciler reads COMMITTED state and converges to it. That makes
it self-healing for every cause of drift, not just this one:

  - ingestion completing while the process runs   (the original defect)
  - a subscribe that failed or was never confirmed
  - a reconnect that did not restore every subscription
  - a status changed directly in the database
  - a wallet reactivated by another API instance

NUDGE IS LATENCY, POLL IS CORRECTNESS
-------------------------------------
The loop waits on an `asyncio.Event` with a timeout. A committed status
change can set that event to get near-immediate convergence, but losing
the nudge costs latency and nothing else, because the timeout fires
anyway. Correctness never depends on the in-process signal — the same
rule the inbox worker follows for the same reason.

Reconciliation is idempotent: `sync_subscriptions` diffs sets, so a pass
with nothing to do sends no traffic.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Optional

from app.core.logging import get_logger, safe_error

logger = get_logger(__name__)

#: How long a quiet system waits between reconciliation passes. A pass
#: with no drift issues no RPC traffic, so this can be short enough that
#: undetected drift is measured in seconds rather than until a restart.
RECONCILE_INTERVAL_SECONDS = 30.0

#: Backoff after an unexpected error, so a persistent fault (database
#: unreachable) does not spin the loop.
ERROR_BACKOFF_SECONDS = 15.0


#: Set by `request_reconcile()` when a committed change should converge
#: promptly. Module-level because the writers — the ingestion workers —
#: must not need a handle on the runtime manager to signal it, and a
#: missed signal is harmless by design.
_nudge: Optional[asyncio.Event] = None


def request_reconcile() -> bool:
    """Ask for a prompt reconciliation pass. Never raises.

    Safe to call from anywhere, including from code with no running
    loop and no reconciler. Returns whether a waiting reconciler was
    actually signalled — diagnostics only. A False return is not a
    failure: the periodic pass still converges.

    Deliberately called AFTER commit, never inside a transaction. The
    signal means "committed state changed", and a nudge fired before a
    commit that then rolled back would ask the reconciler to converge to
    state that does not exist.
    """
    if _nudge is None:
        return False
    try:
        _nudge.set()
        return True
    except RuntimeError:
        # No running loop bound to this event. Periodic pass covers it.
        return False


class MonitoringReconciler:
    """Keeps live subscriptions converged on MONITORING wallets."""

    def __init__(
        self,
        manager,
        interval: float = RECONCILE_INTERVAL_SECONDS,
        error_backoff: float = ERROR_BACKOFF_SECONDS,
    ):
        # The manager owns the listener; the reconciler owns only the
        # decision to re-run the diff. Passing it in rather than
        # importing the singleton keeps this testable without a live
        # runtime.
        self._manager = manager
        self._interval = interval
        # Injectable so a test can prove RECOVERY after a failed pass
        # without waiting out the production backoff. The default is what
        # production uses; only the test overrides it.
        self._error_backoff = error_backoff
        self._running = False
        self._task: Optional[asyncio.Task] = None

        #: Diagnostics. Never used to decide anything.
        self.passes = 0
        self.errors = 0
        self.last_pass_at: Optional[datetime] = None
        self.last_subscribed_count: Optional[int] = None
        self.last_error: Optional[str] = None

    async def reconcile_once(self) -> Optional[int]:
        """One convergence pass. Returns the desired count, or None.

        None means the pass could not run — no listener — which is
        distinct from "ran and found zero wallets to monitor".
        """
        if self._manager.listener is None:
            return None
        count = await self._manager.sync_subscriptions()
        self.passes += 1
        self.last_pass_at = datetime.now(timezone.utc)
        self.last_subscribed_count = count
        return count

    async def run_forever(self) -> None:
        """Reconcile on a nudge or on a timeout, whichever comes first."""
        global _nudge

        self._running = True
        _nudge = asyncio.Event()
        logger.info("Monitoring reconciler started", interval=self._interval)

        while self._running:
            try:
                await asyncio.wait_for(_nudge.wait(), timeout=self._interval)
                _nudge.clear()
            except asyncio.TimeoutError:
                pass                       # periodic pass; not an error
            except asyncio.CancelledError:
                raise

            if not self._running:
                break

            try:
                before = set(self._manager.listener.subscribed_wallets) if (
                    self._manager.listener is not None
                ) else set()

                count = await self.reconcile_once()

                if count is not None and self._manager.listener is not None:
                    after = set(self._manager.listener.subscribed_wallets)
                    added, dropped = after - before, before - after
                    # Only speak when something actually changed. A quiet
                    # converged system should not fill the log with
                    # "nothing to do" at twice a minute.
                    if added or dropped:
                        logger.info(
                            "Monitoring subscriptions reconciled",
                            added=sorted(a[:12] for a in added),
                            dropped=sorted(d[:12] for d in dropped),
                            subscribed=len(after),
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:                        # noqa: BLE001
                # The loop must survive anything one pass does. Drift is
                # a degraded state, never a reason to stop converging.
                self.errors += 1
                self.last_error = safe_error(exc)
                logger.error(
                    "Monitoring reconciliation failed",
                    error=self.last_error,
                )
                await asyncio.sleep(self._error_backoff)

        _nudge = None
        logger.info(
            "Monitoring reconciler stopped",
            passes=self.passes, errors=self.errors,
        )

    def start(self) -> asyncio.Task:
        self._task = asyncio.create_task(
            self.run_forever(), name="monitoring-reconciler"
        )
        return self._task

    async def stop(self, timeout: float = 5.0) -> None:
        """Ask the loop to finish and wait briefly for the current pass."""
        self._running = False
        request_reconcile()               # wake it so it notices at once
        if self._task is None:
            return
        try:
            await asyncio.wait_for(asyncio.shield(self._task), timeout=timeout)
        except asyncio.TimeoutError:
            logger.warning("Monitoring reconciler did not stop; cancelling")
            self._task.cancel()
        except asyncio.CancelledError:
            pass
        finally:
            self._task = None

    def health(self) -> dict:
        """Real reconciler state for the health endpoint.

        Drift is invisible without this: a stopped reconciler means a
        wallet can sit at MONITORING while nothing is subscribed, which
        is precisely the failure this component exists to prevent.
        """
        if not self._running:
            return {
                "status": "STOPPED",
                "running": False,
                "passes": self.passes,
                "errors": self.errors,
                "last_pass_at": None,
                "detail": "Subscription drift is not being corrected.",
            }
        return {
            # A reconciler that keeps raising is not doing its job, and
            # must not read as healthy.
            "status": "DEGRADED" if self.last_error and self.errors else "RUNNING",
            "running": True,
            "passes": self.passes,
            "errors": self.errors,
            "interval_seconds": self._interval,
            "subscribed_wallets": self.last_subscribed_count,
            "last_pass_at": (
                self.last_pass_at.isoformat() if self.last_pass_at else None
            ),
            "last_error": self.last_error,
        }
