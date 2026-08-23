"""Durable execution of historical-ingestion jobs (P0-7).

Replaces `run_wallet_pipeline_job`'s orchestration. The DOMAIN logic —
`ingest_wallet_history`, `analyze_wallet` — is unchanged and reused; what
moves is ownership, duplicate protection, retries, cancellation and
recovery, which now come from `ingestion_jobs` instead of a
process-local dict.

There is deliberately no second execution architecture left behind:
`run_wallet_pipeline_job` is retained only as a thin compatibility
wrapper that routes through this path.

BOUNDARIES

    TXN A   claim ownership, generation, lease         COMMIT
    ---     ingestion + analysis                       long, chunked,
                                                       cursor persisted
                                                       per page
    TXN B   fenced terminal transition                 COMMIT or ROLLBACK

Ingestion cannot be one transaction: it is minutes of paginated provider
work and thousands of rows, and holding a transaction open across that
would be far worse than the crash window it closes. The per-page cursor
is what makes partial progress safe — a crash loses at most one page,
and the next attempt resumes.

That is a REAL difference from the event pipeline's TXN B, and it is
stated rather than papered over: ingestion evidence written before a
cancellation is KEPT. It is real chain data, correctly attributed, and
discarding it would mean re-fetching thousands of rows for nothing. What
cancellation guarantees is that the JOB cannot reach COMPLETED and the
wallet cannot be marked analysed by a worker that no longer owns it.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Optional

import app.core.database as _database
from app.core.logging import get_logger, safe_error
from app.services.ingestion.queue import (
    JobClaim, claim_next_job, complete_job, extend_job_lease,
    new_ingestion_worker_id, record_job_failure, still_owns,
)
from app.services.lifecycle.states import WorkState

logger = get_logger(__name__)

#: How often the heartbeat renews the lease during a long run. Well
#: inside DEFAULT_JOB_LEASE_SECONDS so a healthy run is never reclaimed.
HEARTBEAT_INTERVAL_SECONDS = 60

IDLE_POLL_SECONDS = 2.0
ERROR_BACKOFF_SECONDS = 5.0


@dataclass
class JobOutcome:
    job_id: Optional[str] = None
    claimed: bool = False
    final_state: Optional[str] = None
    stage: Optional[str] = None
    error_class: Optional[str] = None
    duration_ms: Optional[float] = None
    transactions_ingested: int = 0
    stopped_early: bool = False


def provider_capability_available(provider=None) -> bool:
    """Can ingestion actually run right now?

    Checked BEFORE claiming, deliberately. `HeliusProvider.__init__`
    raises `ValueError` when no API key is configured, and the shared
    taxonomy classifies `ValueError` as PERMANENT — so an unconfigured
    system would claim each job, fail it immediately, and mark it FAILED
    with no way back except manual repair. A permanently absent
    capability is not a permanent failure OF THE JOB; the job is fine and
    the system is not ready for it.

    So the worker does not claim at all while capability is missing.
    Jobs stay PENDING, remain visible, and are picked up unchanged the
    moment a key is configured — no operator repair, no burnt attempts.
    """
    if provider is not None:
        return True
    from app.core.config import settings

    return bool(settings.HELIUS_API_KEY)


async def run_ingestion_once(
    worker_id: str, provider=None
) -> Optional[JobOutcome]:
    """Claim one ingestion job and run it. None if the queue is empty."""
    started = time.perf_counter()

    if not provider_capability_available(provider):
        # Nothing is claimed. Queued work is retained untouched; the
        # health endpoint reports DEGRADED so this is visible.
        return None

    # ── TXN A: claim ────────────────────────────────────────────────
    async with _database.async_session_factory() as db:
        claim = await claim_next_job(db, worker_id)
        await db.commit()

    if claim is None:
        return None

    outcome = JobOutcome(job_id=str(claim.job_id), claimed=True)
    heartbeat = asyncio.create_task(_heartbeat(claim))
    stage = "ingest"

    try:
        # ── Ingestion. Long, chunked, cursor persisted per page ─────
        async with _database.async_session_factory() as db:
            from sqlalchemy import select

            from app.models.wallet import TrackedWallet
            from app.services.ingestion.ingest import ingest_wallet_history
            from app.services.inbox.failure import PermanentFailure

            wallet = (await db.execute(
                select(TrackedWallet).where(
                    TrackedWallet.id == claim.wallet_id
                )
            )).scalar_one_or_none()
            if wallet is None:
                raise PermanentFailure(
                    f"Wallet {claim.wallet_id} no longer exists; ingestion "
                    f"cannot proceed."
                )

            async def _should_continue() -> bool:
                # Responsiveness only. The fence below is correctness.
                async with _database.async_session_factory() as probe:
                    return await still_owns(probe, claim)

            ingestion = await ingest_wallet_history(
                db, wallet, max_transactions=claim.max_transactions,
                provider=provider, should_continue=_should_continue,
            )
            await db.commit()

        outcome.transactions_ingested = ingestion.inserted
        outcome.stopped_early = ingestion.stopped_early

        if ingestion.failure is not None:
            # Re-raise the ORIGINAL exception so the shared taxonomy sees
            # its real type. Synthesising a RuntimeError from the scrubbed
            # error strings turned a ConnectTimeout (RETRYABLE, budget 5)
            # into UNKNOWN (budget 3) labelled UNCLASSIFIED_RuntimeError.
            raise ingestion.failure
        if ingestion.errors:
            # Errors recorded without an exception object — keep the
            # scrubbed text, and do not pretend to know the class.
            raise RuntimeError(
                "Ingestion reported errors: " + "; ".join(ingestion.errors[:3])
            )

        if ingestion.stopped_early:
            # Ownership was lost or the job was cancelled mid-run. Do not
            # analyse, do not complete. The fenced transition below will
            # refuse anyway; returning here avoids doing the work twice.
            outcome.final_state = "STALE"
            outcome.stage = stage
            outcome.duration_ms = round(
                (time.perf_counter() - started) * 1000, 2
            )
            return outcome

        # ── Analysis ────────────────────────────────────────────────
        stage = "analyse"
        async with _database.async_session_factory() as db:
            from sqlalchemy import select

            from app.models.system import SystemEvent
            from app.models.wallet import TrackedWallet, WalletStatus
            from app.services.intelligence.pipeline import analyze_wallet
            from app.services.wallets.status import (
                analysis_note, status_after_ingestion,
            )

            wallet = (await db.execute(
                select(TrackedWallet).where(
                    TrackedWallet.id == claim.wallet_id
                )
            )).scalar_one_or_none()
            if wallet is None:
                from app.services.inbox.failure import PermanentFailure

                raise PermanentFailure("Wallet removed during ingestion.")

            analysis = await analyze_wallet(db, wallet)
            # ONE definition, shared with worker/jobs.py. Monitoring is a
            # forward-looking capability and is no longer conditional on
            # backward-looking reconstruction succeeding — see
            # `status_after_ingestion` for the full rationale.
            wallet.status = status_after_ingestion(
                analysis.trades_reconstructed
            )
            db.add(SystemEvent(
                event_type="WALLET_INGESTION_COMPLETE",
                severity="INFO",
                source="ingestion_worker",
                message=analysis_note(analysis.trades_reconstructed),
                details={
                    "wallet_address": wallet.address,
                    "trades_reconstructed": analysis.trades_reconstructed,
                    "status": wallet.status.value,
                },
            ))

            # ── TXN B: the fence, in the SAME transaction as the
            #    wallet status change it authorises.
            if not await complete_job(db, claim):
                await db.rollback()
                outcome.final_state = "STALE"
                outcome.stage = stage
                outcome.duration_ms = round(
                    (time.perf_counter() - started) * 1000, 2
                )
                return outcome
            await db.commit()

        # AFTER the commit, and outside the session, on purpose.
        #
        # The status change above is what makes this wallet eligible for a
        # live subscription, but subscribing is a socket side effect and
        # must never sit inside TXN B — a rollback cannot take it back,
        # and a stale worker would leave a subscription behind for a
        # status change that never happened.
        #
        # This is a latency hint only. If nothing is listening, the
        # reconciler's periodic pass converges anyway, so a lost nudge
        # costs seconds and never correctness.
        from app.services.runtime.reconciler import request_reconcile

        request_reconcile()

        outcome.final_state = WorkState.COMPLETED.value

    except BaseException as exc:                          # noqa: BLE001
        from app.services.inbox.failure import classify

        outcome.error_class = classify(exc)[1]
        async with _database.async_session_factory() as db:
            outcome.final_state = await record_job_failure(
                db, claim, exc, stage=stage
            )
            await db.commit()
        logger.warning(
            "Ingestion job failed",
            job_id=str(claim.job_id), stage=stage,
            state=outcome.final_state, error=safe_error(exc),
        )
    finally:
        heartbeat.cancel()
        try:
            await heartbeat
        except (asyncio.CancelledError, Exception):
            pass

    outcome.stage = stage
    outcome.duration_ms = round((time.perf_counter() - started) * 1000, 2)
    return outcome


async def _heartbeat(claim: JobClaim) -> None:
    """Renew the lease while a legitimately long run is in progress."""
    while True:
        await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)
        try:
            async with _database.async_session_factory() as db:
                held = await extend_job_lease(db, claim)
                await db.commit()
            if not held:
                # Lost ownership. Stop renewing; the fence will refuse
                # the completion and `_should_continue` will stop the
                # pagination at its next page boundary.
                return
        except Exception as exc:                          # noqa: BLE001
            logger.warning(
                "Ingestion heartbeat failed",
                job_id=str(claim.job_id), error=safe_error(exc),
            )


class IngestionWorker:
    """Drains the ingestion queue. Restart-safe by construction."""

    def __init__(self, provider_factory=None, worker_id: Optional[str] = None):
        self._provider_factory = provider_factory
        self.worker_id = worker_id or new_ingestion_worker_id()
        self._running = False
        self._task: Optional[asyncio.Task] = None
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
        return None          # ingest_wallet_history builds its own

    async def run_forever(self) -> None:
        self._running = True
        logger.info("Ingestion worker started", worker_id=self.worker_id)
        while self._running:
            try:
                outcome = await run_ingestion_once(
                    self.worker_id, self._provider()
                )
                # Any completed iteration — including an idle poll —
                # proves the claim path works.
                self.consecutive_loop_errors = 0
                if outcome is None:
                    self.idle_polls += 1
                    await asyncio.sleep(IDLE_POLL_SECONDS)
                    continue
                if outcome.final_state == WorkState.COMPLETED.value:
                    self.processed += 1
                else:
                    self.failed += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:                      # noqa: BLE001
                self.consecutive_loop_errors += 1
                self.loop_errors_total += 1
                self.last_loop_error = safe_error(exc)
                logger.error(
                    "Ingestion worker loop error",
                    worker_id=self.worker_id, error=safe_error(exc),
                )
                await asyncio.sleep(ERROR_BACKOFF_SECONDS)
        logger.info(
            "Ingestion worker stopped", worker_id=self.worker_id,
            processed=self.processed, failed=self.failed,
        )

    def start(self) -> asyncio.Task:
        self._task = asyncio.create_task(
            self.run_forever(), name=f"ingestion-worker-{self.worker_id}"
        )
        return self._task

    async def stop(self, timeout: float = 10.0) -> None:
        self._running = False
        if self._task is None:
            return
        try:
            await asyncio.wait_for(asyncio.shield(self._task), timeout=timeout)
        except asyncio.TimeoutError:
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
