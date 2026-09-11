"""Application runtime service manager (§62, §61, §3).

This is the orchestration layer that was missing. Previously a wallet could
be marked MONITORING in the database while nothing was subscribed to it —
the status was a label, not a fact. This manager makes the two agree:

    wallet.status == MONITORING  <=>  an active WebSocket subscription

It owns the listener lifecycle, reconciles subscriptions against the
database, and reports **actual** runtime state to the health endpoint
rather than a hardcoded string.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any

from sqlalchemy import select

from app.core.config import settings
# Resolved at CALL time via the module, never bound at import. An
# import-time binding captures whichever engine existed when this
# module was first imported, so a test that swaps the engine gets
# ignored and its writes land in the wrong database.
import app.core.database as _database
from app.core.logging import get_logger
from app.models.wallet import TrackedWallet, WalletStatus
from app.models.system import SystemEvent
from app.services.blockchain.listener import BlockchainListener, ListenerStatus
from app.services.execution.marker import PortfolioMarker
from app.services.execution.worker import ExecutionWorker
from app.services.inbox.worker import InboxWorker
from app.services.intelligence.refresh import WalletIntelligenceRefresher
from app.services.runtime.reconciler import MonitoringReconciler
from app.services.ingestion.worker import IngestionWorker
from app.services.runtime import experiment
from app.services.blockchain.chains import active_chain

logger = get_logger(__name__)

#: Consecutive failed processing loops before a worker is DEGRADED.
#: Two rather than one: a single transient error (a dropped
#: connection on a ~940ms link) is normal and self-healing; two in a
#: row is a fault the operator should see.
DEGRADED_LOOP_ERRORS = 2


class RuntimeServiceManager:
    """Single owner of long-lived background services."""

    def __init__(self):
        self._listener: Optional[BlockchainListener] = None
        self._listener_task: Optional[asyncio.Task] = None
        self._started_at: Optional[datetime] = None
        self._start_error: Optional[str] = None
        self._event_handler = None
        self._worker = None
        self._worker_task = None
        self._ingestion_worker = None
        self._ingestion_worker_task = None
        self._execution_worker = None
        self._execution_worker_task = None
        self._marker = None
        self._marker_task = None
        self._refresher = None
        self._refresher_task = None
        self._reconciler = None
        self._reconciler_task = None

    # ── Lifecycle ───────────────────────────────────────────────────

    async def startup(self) -> None:
        """Start services and subscribe every MONITORING wallet (§62)."""
        self._started_at = datetime.now(timezone.utc)
        self._start_error = None

        # Durable workers start FIRST and unconditionally.
        #
        # `startup()` used to return here when no provider key was
        # configured, which stopped the InboxWorker too — coupling
        # "listener unavailable" to "durable work architecture
        # unavailable". Durably queued work must remain visible and
        # claimable regardless of provider capability; a job that cannot
        # progress reports DEGRADED rather than disappearing.
        self._worker = InboxWorker()
        self._worker_task = self._worker.start()
        self._ingestion_worker = IngestionWorker()
        self._ingestion_worker_task = self._ingestion_worker.start()
        # Started unconditionally, like the other durable workers.
        # It claims only `execution_mode = 'LIVE'` intents, of which
        # there are none unless the deployment is configured for live
        # execution — so running it costs one idle poll every two
        # seconds and makes queued work visible rather than invisible.
        self._execution_worker = ExecutionWorker()
        self._execution_worker_task = self._execution_worker.start()
        # Marks are reporting only — no decision reads one — so this
        # starts unconditionally and its failure is never fatal.
        self._marker = PortfolioMarker()
        self._marker_task = self._marker.start()
        # Source-wallet intelligence. UNLIKE the marker, this IS a
        # trading input: `snapshot_for_wallet` builds the decision
        # snapshot from `wallet_trades`, which only `analyze_wallet`
        # writes and which historical ingestion alone ever called. A
        # wallet was therefore scored on its history as of the day it
        # was added, however long it had been trading since. Failure is
        # still never fatal — a stale score is what we already had.
        self._refresher = WalletIntelligenceRefresher()
        self._refresher_task = self._refresher.start()

        if not settings.HELIUS_API_KEY:
            self._start_error = (
                "HELIUS_API_KEY is not configured — the blockchain listener "
                "cannot start. Wallets will not be monitored. Durable "
                "workers are running; queued work is retained."
            )
            logger.warning("Listener not started", reason=self._start_error)
            return

        # Imported here to avoid a circular import at module load.
        #
        # The receiver's handler is the DURABLE RECEIVE BOUNDARY, not
        # the pipeline (Milestone 5, P0-4). It performs one indexed
        # INSERT and returns; provider fetch, parsing, decision, risk and
        # execution all happen later in a worker, behind a claim.
        #
        # It used to be `handle_wallet_event`, so the receive loop was
        # blocked for the whole pipeline — five notifications with a
        # 300ms handler took 1511ms, fully serialized — and a handler
        # exception was swallowed after the in-memory dedup had already
        # recorded the signature, permanently consuming the event.
        from app.services.inbox.receive import receive_observation

        self._event_handler = receive_observation
        # Whichever chain this deployment trades. The registry is the
        # only place that decides, so a listener and a parser can never
        # be built for different chains.
        from app.services.blockchain.chains import listener_for

        self._listener = listener_for(on_event=self._event_handler)

        # start() runs an infinite reconnect loop, so it must not be awaited.
        self._listener_task = asyncio.create_task(
            self._listener.start(), name="blockchain-listener"
        )

        # Give the socket a moment to establish before subscribing.
        await asyncio.sleep(1.5)
        count = await self.sync_subscriptions()

        # Startup reconciliation is a snapshot, and a snapshot goes stale
        # the moment anything changes. Both ingestion paths set
        # status=MONITORING when analysis finishes and neither subscribes,
        # so without a running reconciler a wallet added after startup was
        # never monitored until the next restart. The loop keeps the
        # listener converged on committed database state from here on.
        self._reconciler = MonitoringReconciler(self)
        self._reconciler_task = self._reconciler.start()

        logger.info(
            "Runtime services started",
            listener_status=self._listener.status,
            subscribed=count,
            inbox_worker=self._worker.worker_id,
        )

    async def shutdown(self) -> None:
        """Stop services cleanly (§62).

        The worker is stopped FIRST and cooperatively. An in-flight TXN B
        is allowed to finish — committing or rolling back on its own
        terms is better than tearing it down — and the lease covers the
        case where it cannot: the observation stays PROCESSING, its
        lease expires, and another worker reclaims it. Nothing is lost
        by shutting down mid-attempt.
        """
        if self._worker:
            await self._worker.stop()
        self._worker = None
        self._worker_task = None

        if self._ingestion_worker:
            await self._ingestion_worker.stop()
        self._ingestion_worker = None
        self._ingestion_worker_task = None

        # Stopped cooperatively, like the inbox worker. An in-flight
        # attempt that has already broadcast writes its outcome in a
        # transaction outside the fence, so a shutdown mid-confirm
        # cannot lose the fact that a transaction was sent.
        if self._execution_worker:
            await self._execution_worker.stop()
        self._execution_worker = None
        self._execution_worker_task = None

        if self._marker:
            await self._marker.stop()
        self._marker = None
        self._marker_task = None

        if self._refresher:
            await self._refresher.stop()
        self._refresher = None
        self._refresher_task = None

        # Stopped BEFORE the listener: a pass that ran while the socket
        # was being torn down would try to subscribe through a closing
        # connection and log failures that mean nothing.
        if self._reconciler:
            await self._reconciler.stop()
        self._reconciler = None
        self._reconciler_task = None

        if self._listener:
            await self._listener.stop()
        if self._listener_task:
            self._listener_task.cancel()
            try:
                await self._listener_task
            except (asyncio.CancelledError, Exception):
                pass
        self._listener = None
        self._listener_task = None
        logger.info("Runtime services stopped")

    # ── Subscription reconciliation ─────────────────────────────────

    async def sync_subscriptions(self) -> int:
        """Make live subscriptions match MONITORING wallets in the database.

        Subscribes wallets that should be monitored and unsubscribes those
        that should not, so the two can never silently diverge (§61).
        """
        if not self._listener:
            return 0

        async with _database.async_session_factory() as db:
            rows = (await db.execute(
                select(
                    TrackedWallet.address,
                    TrackedWallet.wallet_type,
                    TrackedWallet.is_active,
                    TrackedWallet.status,
                ).where(
                    TrackedWallet.status == WalletStatus.MONITORING,
                    TrackedWallet.is_active == True,
                    # ONLY WALLETS ON THE CHAIN WE ARE WATCHING.
                    #
                    # Without this a Solana address reaches the EVM
                    # listener, which derives a topic filter from it:
                    #
                    #     "0x" + "0" * 24 + address.lower()[2:]
                    #
                    # A base58 address produces a well-formed 32-byte
                    # topic made of nonsense. The node accepts the
                    # subscription, matches nothing against it, and the
                    # listener reports CONNECTED with zero events
                    # forever — no error anywhere, because nothing is
                    # wrong from the node's point of view.
                    #
                    # This database holds 21 Solana wallets, three of
                    # them MONITORING. Every one would have become a
                    # subscription that can never fire.
                    TrackedWallet.chain == active_chain().value,
                )
            )).all()

        addresses = [r[0] for r in rows]

        # A bounded live experiment restricts this to one explicitly named
        # wallet. Off by default, so ordinary operation is untouched; when
        # on, it fails closed rather than falling back to "everything".
        if experiment.experiment_requested():
            candidates = [
                experiment.WalletCandidate(
                    address=r[0],
                    wallet_type=r[1],
                    is_active=bool(r[2]),
                    status=getattr(r[3], "value", str(r[3])),
                )
                for r in rows
            ]
            addresses = experiment.resolve_targets(candidates)

        desired = set(addresses)
        current = set(self._listener.subscribed_wallets)

        for address in desired - current:
            await self._listener.subscribe_wallet(address)
        for address in current - desired:
            await self._listener.unsubscribe_wallet(address)

        return len(desired)

    async def register_wallet(self, address: str) -> bool:
        """Subscribe a wallet that has just been set to MONITORING."""
        if not self._listener:
            return False
        await self._listener.subscribe_wallet(address)
        return True

    async def unregister_wallet(self, address: str) -> bool:
        """Drop the subscription for a wallet leaving MONITORING."""
        if not self._listener:
            return False
        await self._listener.unsubscribe_wallet(address)
        return True

    # ── Health ──────────────────────────────────────────────────────

    @property
    def listener(self) -> Optional[BlockchainListener]:
        return self._listener

    def listener_health(self) -> Dict[str, Any]:
        """Real listener state for the health endpoint (§8)."""
        if self._listener is None:
            return {
                "status": ListenerStatus.STOPPED.value,
                "connected": False,
                "subscribed_wallet_count": 0,
                "subscribed_wallets": [],
                "last_event_at": None,
                "events_received": 0,
                "reconnect_count": 0,
                "last_error": self._start_error,
                "detail": self._start_error or "Listener has not been started.",
            }

        health = self._listener.health()
        status = health["status"]

        if status == ListenerStatus.CONNECTED.value:
            if health["subscribed_wallet_count"] == 0:
                health["detail"] = (
                    "Connected, but no wallet is set to MONITORING — nothing "
                    "is being watched."
                )
            else:
                health["detail"] = (
                    f"Connected and watching "
                    f"{health['subscribed_wallet_count']} wallet(s)."
                )
        elif status == ListenerStatus.DEGRADED.value:
            health["detail"] = (
                f"Repeated reconnects ({health['reconnect_count']}). "
                f"Last error: {health['last_error']}"
            )
        else:
            health["detail"] = health.get("last_error") or f"Listener {status}."

        return health

    def worker_health(self) -> Dict[str, Any]:
        """Real InboxWorker state. Never fabricated.

        The worker is a first-class production component now: with the
        receiver decoupled, a stopped worker means observations are
        accepted durably and then never processed. A dashboard that
        showed only listener health would report a healthy system while
        the inbox silently filled up.

        Four states an operator must be able to tell apart:

            RUNNING     claiming and processing
            STOPPED     not started, or shut down
            NOT_STARTED runtime never came up (no key, start error)
            DEGRADED    running, but failures dominate outcomes
        """
        if self._worker is None:
            return {
                "status": "NOT_STARTED",
                "running": False,
                "worker_id": None,
                "processed": 0,
                "failed": 0,
                "idle_polls": 0,
                "detail": (
                    self._start_error
                    or "Inbox worker has not been started. Durably accepted "
                       "observations will wait until a worker runs."
                ),
            }

        health = self._worker.health()
        # A worker that cannot even CLAIM work is not running, whatever
        # its attempt counters say.
        #
        # Loop-level errors increment neither `processed` nor `failed` —
        # they happen before an attempt exists — so a worker whose claim
        # query raised on every iteration reported "RUNNING, 0 failed"
        # while doing nothing. Observed against the un-migrated Supabase:
        # 11 UndefinedTableError loop errors logged, health green.
        #
        # Checked BEFORE the outcome-ratio branches below, because those
        # compare counters that a broken claim path never increments.
        loop_errors = health.get("consecutive_loop_errors", 0)
        if health["running"] and loop_errors >= DEGRADED_LOOP_ERRORS:
            return {
                **health,
                "status": "DEGRADED",
                "detail": (
                    f"Inbox worker is running but its last "
                    f"{loop_errors} processing loop(s) failed before any "
                    f"work could be claimed: "
                    f"{health.get('last_loop_error')}"
                ),
            }

        processed = health["processed"]
        failed = health["failed"]

        if not health["running"]:
            status = "STOPPED"
            detail = (
                "Inbox worker is stopped. Observations are still accepted "
                "durably by the receiver, but nothing is processing them."
            )
        elif failed and failed >= max(processed, 1):
            # Failures outnumber successes — running, but not working.
            status = "DEGRADED"
            detail = (
                f"Inbox worker is running but {failed} attempt(s) failed "
                f"against {processed} completed."
            )
        else:
            status = "RUNNING"
            detail = (
                f"Inbox worker running. {processed} observation(s) "
                f"processed, {failed} failed attempt(s)."
            )

        return {**health, "status": status, "detail": detail}

    def ingestion_worker_health(self) -> Dict[str, Any]:
        """Real IngestionWorker state. Never fabricated.

        Deliberately independent of listener health: durably queued
        ingestion can be waiting while the listener is down, and an
        operator must be able to see that the work is retained rather
        than lost.
        """
        if self._ingestion_worker is None:
            return {
                "status": "NOT_STARTED", "running": False, "worker_id": None,
                "processed": 0, "failed": 0, "idle_polls": 0,
                "detail": (
                    "Ingestion worker has not been started. Durably queued "
                    "ingestion jobs are retained and will run when a worker "
                    "starts."
                ),
            }
        health = self._ingestion_worker.health()
        # A worker that cannot even CLAIM work is not running, whatever
        # its attempt counters say.
        #
        # Loop-level errors increment neither `processed` nor `failed` —
        # they happen before an attempt exists — so a worker whose claim
        # query raised on every iteration reported "RUNNING, 0 failed"
        # while doing nothing. Observed against the un-migrated Supabase:
        # 11 UndefinedTableError loop errors logged, health green.
        #
        # Checked BEFORE the outcome-ratio branches below, because those
        # compare counters that a broken claim path never increments.
        loop_errors = health.get("consecutive_loop_errors", 0)
        if health["running"] and loop_errors >= DEGRADED_LOOP_ERRORS:
            return {
                **health,
                "status": "DEGRADED",
                "detail": (
                    f"Ingestion worker is running but its last "
                    f"{loop_errors} processing loop(s) failed before any "
                    f"work could be claimed: "
                    f"{health.get('last_loop_error')}"
                ),
            }

        processed, failed = health["processed"], health["failed"]
        if not health["running"]:
            status, detail = "STOPPED", (
                "Ingestion worker is stopped. Queued jobs are retained but "
                "nothing is processing them."
            )
        elif not settings.HELIUS_API_KEY:
            status, detail = "DEGRADED", (
                "Ingestion worker is running but no blockchain data "
                "provider is configured, so queued jobs cannot progress."
            )
        elif failed and failed >= max(processed, 1):
            status, detail = "DEGRADED", (
                f"Ingestion worker is running but {failed} job(s) failed "
                f"against {processed} completed."
            )
        else:
            status, detail = "RUNNING", (
                f"Ingestion worker running. {processed} job(s) completed, "
                f"{failed} failed."
            )
        return {**health, "status": status, "detail": detail}

    def execution_worker_health(self) -> Dict[str, Any]:
        """Real ExecutionWorker state. Never fabricated.

        Reports the deployment's live-execution capability alongside the
        loop's state, because "not executing" has two very different
        causes an operator must be able to tell apart: the worker is
        broken, or real execution is deliberately not permitted here.
        """
        from app.services.execution.network import execution_permitted

        permitted, blocking = execution_permitted()

        if self._execution_worker is None:
            return {
                "status": "NOT_STARTED", "running": False, "worker_id": None,
                "executed": 0, "refused": 0, "failed": 0, "idle_polls": 0,
                "live_execution_permitted": permitted,
                "blocking_reasons": blocking,
                "detail": (
                    self._start_error
                    or "Execution worker has not been started. Approved "
                       "LIVE intents are retained and will run when a "
                       "worker starts."
                ),
            }

        health = self._execution_worker.health()
        health["live_execution_permitted"] = permitted
        health["blocking_reasons"] = blocking

        loop_errors = health.get("consecutive_loop_errors", 0)
        if health["running"] and loop_errors >= DEGRADED_LOOP_ERRORS:
            health["status"] = "DEGRADED"
            health["detail"] = (
                f"Execution worker is running but its last {loop_errors} "
                f"loop(s) failed before any work could be claimed: "
                f"{health.get('last_loop_error')}"
            )
            return health

        if not health["running"]:
            health["status"] = "STOPPED"
            health["detail"] = (
                "Execution worker is stopped. Approved LIVE intents are "
                "retained but nothing is executing them."
            )
        elif not permitted:
            # Running correctly, and deliberately unable to act. NOT
            # degraded — this is the intended state on a deployment that
            # has not enabled live execution.
            health["status"] = "IDLE_NOT_PERMITTED"
            health["detail"] = (
                "Execution worker is running. Real execution is not "
                "permitted in this deployment, so no intent can be "
                "executed: " + "; ".join(blocking)
            )
        elif health["failed"] and health["failed"] >= max(
            health["executed"], 1
        ):
            health["status"] = "DEGRADED"
            health["detail"] = (
                f"Execution worker is running but {health['failed']} "
                f"attempt(s) failed against {health['executed']} "
                f"confirmed."
            )
        else:
            health["status"] = "RUNNING"
            health["detail"] = (
                f"Execution worker running. {health['executed']} trade(s) "
                f"confirmed, {health['refused']} refused, "
                f"{health['failed']} failed."
            )
        return health

    def marker_health(self) -> Dict[str, Any]:
        """Real PortfolioMarker state. Never fabricated."""
        if self._marker is None:
            return {
                "status": "NOT_STARTED", "running": False, "runs": 0,
                "positions_marked": 0, "errors": 0, "last_run_at": None,
                "detail": (
                    self._start_error
                    or "Portfolio marker has not been started, so open "
                       "positions will report an UNKNOWN mark and "
                       "unrealised P&L will be unavailable."
                ),
            }
        return self._marker.health()

    def refresher_health(self) -> Dict[str, Any]:
        """Real WalletIntelligenceRefresher state. Never fabricated."""
        if self._refresher is None:
            return {
                "status": "NOT_STARTED", "running": False, "runs": 0,
                "wallets_refreshed": 0, "errors": 0, "last_run_at": None,
                "detail": (
                    self._start_error
                    or "Wallet intelligence refresher has not been "
                       "started, so source-wallet P&L, win rate and "
                       "skill score stay frozen at the values computed "
                       "during historical ingestion — including the "
                       "score the live decision path reads."
                ),
            }
        return self._refresher.health()

    def reconciler_health(self) -> Dict[str, Any]:
        """Real MonitoringReconciler state. Never fabricated.

        Without this the drift is invisible: a stopped reconciler means a
        wallet can read MONITORING in the database while the listener
        holds no subscription for it, and every other panel would still
        look healthy.
        """
        if self._reconciler is None:
            return {
                "status": "NOT_STARTED",
                "running": False,
                "passes": 0,
                "errors": 0,
                "last_pass_at": None,
                "detail": (
                    self._start_error
                    or "Monitoring reconciler has not been started, so "
                       "subscription drift is not being corrected."
                ),
            }
        health = self._reconciler.health()
        if health["status"] == "RUNNING":
            health["detail"] = (
                f"Reconciled {health['passes']} time(s); "
                f"{health.get('subscribed_wallets')} wallet(s) subscribed."
            )
        elif health["status"] == "DEGRADED":
            health["detail"] = (
                f"Reconciler is running but {health['errors']} pass(es) "
                f"failed; subscriptions may not match MONITORING wallets."
            )
        return health

    def runtime_health(self) -> Dict[str, Any]:
        return {
            "started_at": self._started_at.isoformat() if self._started_at else None,
            "listener": self.listener_health(),
            "inbox_worker": self.worker_health(),
            "ingestion_worker": self.ingestion_worker_health(),
            "execution_worker": self.execution_worker_health(),
            "portfolio_marker": self.marker_health(),
            "wallet_intelligence_refresher": self.refresher_health(),
            "monitoring_reconciler": self.reconciler_health(),
        }


# Application-wide singleton. The FastAPI lifespan owns its lifecycle.
runtime_manager = RuntimeServiceManager()
