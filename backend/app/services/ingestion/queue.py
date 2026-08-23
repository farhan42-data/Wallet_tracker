"""Durable historical-ingestion queue: request, claim, fence (P0-7).

THE INVARIANT

    If the system has told the user that ingestion work exists, a
    process crash must not be able to erase that fact.

`BackgroundTasks` could not provide that: an in-memory list drained
after the response, with duplicate protection in a process-local dict.
A crash between the HTTP response and the task starting erased the work
while `wallet.status` still read INGESTING — and the removed-wallet
reactivation branch never scheduled anything at all.

TWO AUTHORITIES, SEPARATE ON PURPOSE

    ingestion_jobs                  job lifecycle
    tracked_wallets.ingestion_cursor pagination progress

The cursor is not moved here. It is already durable and already
resumable, and duplicating it would create two progress sources that can
disagree. Recovery reads the job row for "work is owed" and the cursor
for "resume here".

SHARED SEMANTICS, EXPLICIT SQL

The state vocabulary, terminal/claimable sets and transition rules come
from `app.services.lifecycle.states`, so this queue and the event inbox
mean the same thing by PROCESSING. The SQL is written literally against
`ingestion_jobs` — no table name is passed through dynamic SQL, because
a whitelist would make such a function injection-safe without making it
readable.
"""

from __future__ import annotations

import os
import socket
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import List, Optional

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger, safe_error
from app.services.lifecycle.states import WorkState

logger = get_logger(__name__)

#: Historical ingestion is minutes of paginated provider work, versus a
#: single-transaction fetch for an inbox observation. The lease is
#: correspondingly longer, and the heartbeat below is what keeps a
#: legitimately long run from being reclaimed underneath itself.
DEFAULT_JOB_LEASE_SECONDS = 900

#: Fewer attempts than the inbox's 8. An ingestion attempt is expensive
#: (thousands of provider rows) and resumes from the cursor rather than
#: restarting, so repeated failure means something is genuinely wrong
#: rather than momentarily unlucky.
DEFAULT_MAX_ATTEMPTS = 5


def new_ingestion_worker_id() -> str:
    return f"ingest:{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


@dataclass
class IngestionRequest:
    """Outcome of asking for ingestion. `outcome` is the API contract."""

    #: CREATED / ALREADY_ACTIVE / NOT_ELIGIBLE
    outcome: str
    job_id: Optional[str] = None
    state: Optional[str] = None
    reason: Optional[str] = None

    @property
    def accepted(self) -> bool:
        return self.outcome in ("CREATED", "ALREADY_ACTIVE")


@dataclass
class JobClaim:
    """An owned ingestion job. `generation` is the fence token."""

    job_id: uuid.UUID
    generation: int
    attempt_number: int
    worker_id: str
    wallet_id: uuid.UUID
    wallet_address: str
    max_transactions: int
    lease_expires_at: datetime
    reclaimed: bool


# ── Request ─────────────────────────────────────────────────────────

async def request_ingestion(
    db: AsyncSession,
    *,
    wallet_id: uuid.UUID,
    wallet_address: str,
    requested_by: str = "MANUAL_REQUEST",
    max_transactions: int = 1000,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
) -> IngestionRequest:
    """THE authoritative way to ask for historical ingestion.

    Used by wallet creation, wallet reactivation and
    `POST /{id}/ingest`. There is deliberately no second path: three
    subtly different scheduling branches is how the reactivation defect
    survived a fix that claimed to cover it.

    Idempotent, and the DATABASE decides. The partial unique index over
    the active states is what makes three concurrent requests converge
    on one job — no SELECT-then-INSERT, no Python lock, correct across
    two API instances.

    Caller commits.
    """
    job_id = uuid.uuid4()
    try:
        async with db.begin_nested():
            await db.execute(text("""
                INSERT INTO ingestion_jobs
                    (id, wallet_id, wallet_address, requested_by,
                     max_transactions, state, attempts, max_attempts,
                     claim_generation, created_at, updated_at)
                VALUES
                    (:id, :wallet_id, :address, :requested_by,
                     :max_transactions, :state, 0, :max_attempts,
                     0, now(), now())
            """), {
                "id": job_id, "wallet_id": wallet_id, "address": wallet_address,
                "requested_by": requested_by,
                "max_transactions": max_transactions,
                "state": WorkState.PENDING.value,
                "max_attempts": max_attempts,
            })
    except IntegrityError:
        # Either an active job already exists (the unique index), or the
        # wallet is gone (the foreign key). Distinguish, rather than
        # reporting one as the other.
        existing = await active_job_for_wallet(db, wallet_id)
        if existing is not None:
            return IngestionRequest(
                outcome="ALREADY_ACTIVE",
                job_id=str(existing["id"]),
                state=existing["state"],
                reason=(
                    f"Ingestion is already {existing['state']} for this "
                    f"wallet; the existing job was left alone."
                ),
            )
        return IngestionRequest(
            outcome="NOT_ELIGIBLE",
            reason="Wallet does not exist, so ingestion cannot be requested.",
        )

    logger.info(
        "Ingestion job created",
        job_id=str(job_id), wallet=wallet_address[:12],
        requested_by=requested_by,
    )
    return IngestionRequest(
        outcome="CREATED", job_id=str(job_id), state=WorkState.PENDING.value,
    )


async def active_job_for_wallet(
    db: AsyncSession, wallet_id: uuid.UUID
) -> Optional[dict]:
    row = (await db.execute(text("""
        SELECT id, state, attempts, max_attempts, next_attempt_at,
               claim_generation, last_error, terminal_reason
          FROM ingestion_jobs
         WHERE wallet_id = :wallet_id
           AND state IN ('PENDING', 'PROCESSING', 'RETRYABLE')
    """), {"wallet_id": wallet_id})).mappings().first()
    return dict(row) if row else None


async def latest_job_for_wallet(
    db: AsyncSession, wallet_id: uuid.UUID
) -> Optional[dict]:
    """Active job if there is one, else the most recent terminal job.

    The API needs this: "no active job" and "never requested" are
    different facts, and so are "finished" and "failed".
    """
    active = await active_job_for_wallet(db, wallet_id)
    if active is not None:
        return active
    row = (await db.execute(text("""
        SELECT id, state, attempts, max_attempts, next_attempt_at,
               claim_generation, last_error, terminal_reason
          FROM ingestion_jobs
         WHERE wallet_id = :wallet_id
         ORDER BY created_at DESC
         LIMIT 1
    """), {"wallet_id": wallet_id})).mappings().first()
    return dict(row) if row else None


# ── Claim ───────────────────────────────────────────────────────────

#: One statement: select a claimable job, take ownership, bump the fence
#: and allocate the attempt number. No SELECT-then-UPDATE anywhere.
#:
#: Terminal states appear in no branch, so COMPLETED / FAILED / POISONED
#: / CANCELLED can never be picked up.
_CLAIM_JOB_SQL = text("""
    UPDATE ingestion_jobs SET
        state            = 'PROCESSING',
        claim_generation = claim_generation + 1,
        attempts         = attempts + 1,
        claimed_by       = :worker_id,
        claimed_at       = now(),
        heartbeat_at     = now(),
        started_at       = COALESCE(started_at, now()),
        lease_expires_at = now() + make_interval(secs => :lease_seconds),
        updated_at       = now()
    WHERE id = (
        SELECT id FROM ingestion_jobs
         WHERE (
                 state IN ('PENDING', 'RETRYABLE')
                 AND (next_attempt_at IS NULL OR next_attempt_at <= now())
               )
            OR (
                 state = 'PROCESSING'
                 AND lease_expires_at IS NOT NULL
                 AND lease_expires_at < now()
               )
         ORDER BY created_at
         FOR UPDATE SKIP LOCKED
         LIMIT 1
    )
    RETURNING id, claim_generation, attempts, wallet_id, wallet_address,
              max_transactions, lease_expires_at,
              (claim_generation > 1) AS reclaimed
""")


async def claim_next_job(
    db: AsyncSession,
    worker_id: str,
    lease_seconds: int = DEFAULT_JOB_LEASE_SECONDS,
) -> Optional[JobClaim]:
    """Take ownership of one claimable job, or return None."""
    row = (await db.execute(_CLAIM_JOB_SQL, {
        "worker_id": worker_id, "lease_seconds": lease_seconds,
    })).mappings().first()
    if row is None:
        return None
    return JobClaim(
        job_id=row["id"],
        generation=row["claim_generation"],
        attempt_number=row["attempts"],
        worker_id=worker_id,
        wallet_id=row["wallet_id"],
        wallet_address=row["wallet_address"],
        max_transactions=row["max_transactions"],
        lease_expires_at=row["lease_expires_at"],
        reclaimed=bool(row["reclaimed"]),
    )


async def extend_job_lease(
    db: AsyncSession,
    claim: JobClaim,
    lease_seconds: int = DEFAULT_JOB_LEASE_SECONDS,
) -> bool:
    """Renew a lease. Fenced — a stale worker cannot extend.

    Unlike the inbox, this IS called on a schedule: historical ingestion
    legitimately runs for minutes, and without a heartbeat a healthy long
    run would be reclaimed underneath itself.
    """
    result = await db.execute(text("""
        UPDATE ingestion_jobs SET
            heartbeat_at     = now(),
            lease_expires_at = now() + make_interval(secs => :lease_seconds),
            updated_at       = now()
         WHERE id = :job_id
           AND claim_generation = :gen
           AND state = 'PROCESSING'
    """), {
        "job_id": claim.job_id, "gen": claim.generation,
        "lease_seconds": lease_seconds,
    })
    return result.rowcount == 1


async def still_owns(db: AsyncSession, claim: JobClaim) -> bool:
    """Advisory ownership check for pagination checkpoints.

    A READ, so it can be stale the moment it returns. It exists for
    responsiveness — stopping a cancelled job promptly instead of
    paginating for another minute — and must never be used INSTEAD of
    the fence. The fenced completion is the correctness mechanism.
    """
    found = (await db.execute(text("""
        SELECT 1 FROM ingestion_jobs
         WHERE id = :job_id AND claim_generation = :gen
           AND state = 'PROCESSING'
    """), {"job_id": claim.job_id, "gen": claim.generation})).scalar()
    return found is not None


# ── Terminal transitions, all fenced ────────────────────────────────

async def _fenced(
    db: AsyncSession, claim: JobClaim, *, state: str,
    next_attempt_sql: str, terminal_reason: Optional[str],
    last_error: Optional[str], set_completed: bool,
) -> bool:
    completed = "completed_at = now()," if set_completed else ""
    result = await db.execute(text(f"""
        UPDATE ingestion_jobs SET
            state            = :state,
            next_attempt_at  = {next_attempt_sql},
            terminal_reason  = :terminal_reason,
            last_error       = :last_error,
            {completed}
            claimed_by       = NULL,
            lease_expires_at = NULL,
            updated_at       = now()
         WHERE id = :job_id
           AND claim_generation = :gen
           AND state = 'PROCESSING'
    """), {
        "job_id": claim.job_id, "gen": claim.generation, "state": state,
        "terminal_reason": terminal_reason, "last_error": last_error,
    })
    return result.rowcount == 1


async def complete_job(db: AsyncSession, claim: JobClaim) -> bool:
    """Mark ingestion finished. THE fence.

    Returns False when a newer generation owns the job, or when the job
    was CANCELLED while this worker was running. The caller MUST abandon
    its transaction rather than commit: ownership-sensitive writes live
    in the same transaction, so rolling back is what erases a stale
    worker's effects.

    `state = 'PROCESSING'` is in the predicate as well as the
    generation, which is what makes cancellation win: removal moves the
    row to CANCELLED without touching the generation, and this update
    then matches zero rows.
    """
    ok = await _fenced(
        db, claim, state=WorkState.COMPLETED.value,
        next_attempt_sql="NULL", terminal_reason=None, last_error=None,
        set_completed=True,
    )
    if not ok:
        logger.warning(
            "Fenced ingestion completion refused",
            job_id=str(claim.job_id), generation=claim.generation,
            worker=claim.worker_id,
        )
    return ok


async def record_job_failure(
    db: AsyncSession,
    claim: JobClaim,
    exc: BaseException,
    *,
    stage: Optional[str] = None,
    jitter: float = 0.0,
) -> str:
    """Classify a failure and move the job. Fenced.

    Uses the SAME taxonomy as the event inbox — a provider timeout means
    the same thing to both subsystems. Only the attempt budget differs,
    and deliberately: see DEFAULT_MAX_ATTEMPTS.

    Returns the resulting state, or "STALE" when the fence refused.
    """
    from app.services.inbox.failure import (
        FailureClass, backoff_seconds, classify, max_attempts_for,
    )

    failure, error_class = classify(exc)
    detail = safe_error(exc)

    budget = max_attempts_for(
        failure, await _configured_max_attempts(db, claim)
    )

    if failure is FailureClass.PERMANENT:
        ok = await _fenced(
            db, claim, state=WorkState.FAILED.value, next_attempt_sql="NULL",
            terminal_reason=error_class, last_error=detail,
            set_completed=True,
        )
        return WorkState.FAILED.value if ok else "STALE"

    if claim.attempt_number >= budget:
        ok = await _fenced(
            db, claim, state=WorkState.POISONED.value, next_attempt_sql="NULL",
            terminal_reason=f"MAX_ATTEMPTS_{budget}:{error_class}",
            last_error=detail, set_completed=True,
        )
        return WorkState.POISONED.value if ok else "STALE"

    delay = backoff_seconds(claim.attempt_number, jitter=jitter)
    ok = await _fenced(
        db, claim, state=WorkState.RETRYABLE.value,
        next_attempt_sql=f"now() + make_interval(secs => {float(delay)})",
        terminal_reason=None, last_error=detail, set_completed=False,
    )
    return WorkState.RETRYABLE.value if ok else "STALE"


async def _configured_max_attempts(db: AsyncSession, claim: JobClaim) -> int:
    value = (await db.execute(text(
        "SELECT max_attempts FROM ingestion_jobs WHERE id = :job_id"
    ), {"job_id": claim.job_id})).scalar()
    return int(value or DEFAULT_MAX_ATTEMPTS)


# ── Cancellation ────────────────────────────────────────────────────

async def cancel_jobs_for_wallet(
    db: AsyncSession, wallet_id: uuid.UUID, reason: str = "WALLET_REMOVED"
) -> int:
    """Cancel every non-terminal ingestion job for a wallet. DURABLE.

    Replaces the process-local `_cancelled` set, which disappeared on
    restart and — more importantly — was never read by the ingestion
    path at all, so `request_cancel()` did nothing.

    NOT generation-fenced, deliberately: removal is an operator action
    and must take effect whichever generation holds the job. The worker
    is still protected, because `complete_job` requires
    `state = 'PROCESSING'` — a worker mid-run finds its fenced
    completion rejected and rolls back.

    Terminal jobs are left alone: a COMPLETED ingestion is history.
    """
    result = await db.execute(text("""
        UPDATE ingestion_jobs SET
            state            = 'CANCELLED',
            terminal_reason  = :reason,
            next_attempt_at  = NULL,
            claimed_by       = NULL,
            lease_expires_at = NULL,
            completed_at     = now(),
            updated_at       = now()
         WHERE wallet_id = :wallet_id
           AND state NOT IN ('COMPLETED', 'FAILED', 'POISONED', 'CANCELLED')
    """), {"wallet_id": wallet_id, "reason": reason})
    return result.rowcount


async def expired_job_leases(db: AsyncSession) -> List[dict]:
    """Jobs whose owner has gone silent. Operator visibility."""
    rows = (await db.execute(text("""
        SELECT id, wallet_address, claimed_by, claim_generation, attempts,
               lease_expires_at
          FROM ingestion_jobs
         WHERE state = 'PROCESSING' AND lease_expires_at < now()
         ORDER BY lease_expires_at
    """))).mappings().all()
    return [dict(r) for r in rows]
