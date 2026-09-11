"""Durable ownership: claim, lease, reclaim and fencing (Milestone 2).

This module owns WHO is processing an observation and for how long. It
does not process anything — the pipeline is wired in Milestone 4.

Two mechanisms, doing different jobs, and the distinction matters:

`FOR UPDATE SKIP LOCKED` stops two workers SELECTing the same row at the
same instant. That is all it does. It says nothing about a worker that
claimed a row, stalled for longer than its lease, had the row reclaimed
by someone else, and then woke up still believing it owns the event.
Row-level locks live and die with a transaction; the stalled worker's
transaction is long gone.

`claim_generation` is the fence for that case. It increases by one on
every claim, and every ownership-sensitive write carries
`AND claim_generation = :generation`. A stale worker's UPDATE therefore
matches zero rows. Because Milestone 4 will put the downstream writes and
that fenced UPDATE in ONE transaction, zero rows means the whole
transaction rolls back and the stale worker leaves nothing behind — the
fence is not a check bolted on at the end, it is what makes the
transaction refuse to commit.

Atomicity of attempt numbering matters for the same reason. The claim
does `attempts = attempts + 1` inside the claiming UPDATE and returns the
new value, so the number comes from the same atomic statement that
transfers ownership. A separate `SELECT attempts + 1` would let two
workers read the same number, and the number is what
`uq_attempt_observation_number` uses to keep history honest.
"""

from __future__ import annotations

import os
import socket
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models.inbox import ObservationState

logger = get_logger(__name__)

#: How long a claim is valid without renewal. Must exceed the realistic
#: worst case for one pipeline run (provider fetch + parse + the decision
#: path), or healthy workers get reclaimed out from under themselves and
#: the system live-locks on duplicate work that the fence then discards.
#: The measured live pipeline is ~100ms-27s; 120s leaves wide headroom.
DEFAULT_LEASE_SECONDS = 120


def new_worker_id() -> str:
    """Identity of one worker process, unique across hosts and restarts.

    Host and PID make it diagnosable in a log; the random suffix stops a
    recycled PID on the same host from impersonating a previous worker
    whose lease has not yet expired.
    """
    return f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


@dataclass
class Claim:
    """An owned observation. `generation` is the fence token."""

    observation_id: uuid.UUID
    generation: int
    attempt_number: int
    worker_id: str
    wallet_id: uuid.UUID
    wallet_address: str
    signature: str
    event_source: str
    raw_notification: Optional[dict]
    lease_expires_at: datetime
    #: When the RECEIVE BOUNDARY first saw this event, not when a worker
    #: got round to it. Carried through because the two can be far
    #: apart — a durable observation survives a restart, so anything
    #: derived from "now" at processing time describes the outage, not
    #: the event. See `runner._begin_result`.
    observed_at: Optional[datetime]
    #: True when this claim took the row from a worker whose lease
    #: expired, rather than from the queue.
    reclaimed: bool


#: One statement: select a claimable row, take ownership, bump the fence
#: and allocate the attempt number. Nothing between the read and the
#: write, so two workers cannot both act on the same observed state.
#:
#: The three eligible cases are the whole of Milestone 2's transitions:
#:   RECEIVED             — never attempted
#:   RETRYABLE, now due   — a previous attempt failed transiently
#:   PROCESSING, expired  — the previous owner is gone; reclaim it
#:
#: Terminal states (COMPLETED, FAILED, POISONED, CANCELLED) appear in no
#: branch, so a finished or cancelled event can never be picked up.
_CLAIM_SQL = text("""
    UPDATE event_observations SET
        state             = 'PROCESSING',
        claim_generation  = claim_generation + 1,
        attempts          = attempts + 1,
        claimed_by        = :worker_id,
        claimed_at        = now(),
        heartbeat_at      = now(),
        lease_expires_at  = now() + make_interval(secs => :lease_seconds),
        updated_at        = now()
    WHERE id = (
        SELECT o.id FROM event_observations o
         -- ONLY OBSERVATIONS FOR THE CHAIN THIS DEPLOYMENT TRADES.
         --
         -- The worker fetches a transaction through the ACTIVE chain's
         -- provider. Hand it an observation from another chain and the
         -- identifier is the wrong shape entirely: a base58 Solana
         -- signature sent to an EVM node returns
         --
         --   "cannot unmarshal hex string without 0x prefix"
         --
         -- which is classified as a permanent failure. The observation
         -- is retried to exhaustion and POISONED — destroying durable
         -- evidence because of a configuration change, not because
         -- anything about the observation was wrong.
         --
         -- Measured when this deployment switched to Robinhood Chain:
         -- ~16,000 pending Solana observations, and the worker began
         -- poisoning them within seconds. Filtering at the CLAIM is
         -- what stops that — an observation for another chain is never
         -- picked up, so it keeps its state and its history.
         JOIN tracked_wallets w ON w.id = o.wallet_id
         WHERE w.chain = :chain
           AND (
                 (
                   o.state IN ('RECEIVED', 'RETRYABLE')
                   AND (o.next_attempt_at IS NULL OR o.next_attempt_at <= now())
                 )
              OR (
                   o.state = 'PROCESSING'
                   AND o.lease_expires_at IS NOT NULL
                   AND o.lease_expires_at < now()
                 )
           )
         ORDER BY o.detected_at
         FOR UPDATE OF o SKIP LOCKED
         LIMIT 1
    )
    RETURNING id, claim_generation, attempts, wallet_id, wallet_address,
              signature, event_source, raw_notification, lease_expires_at,
              detected_at,
              (claim_generation > 1) AS reclaimed
""")


async def claim_next(
    db: AsyncSession,
    worker_id: str,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> Optional[Claim]:
    """Take ownership of one claimable observation, or return None.

    Caller must commit. The claim is its own short transaction: the
    lease then covers the provider/network work, which deliberately
    happens with NO transaction open.
    """
    from app.services.blockchain.chains import active_chain

    row = (await db.execute(_CLAIM_SQL, {
        "worker_id": worker_id, "lease_seconds": lease_seconds,
        "chain": active_chain().value,
    })).mappings().first()
    if row is None:
        return None

    claim = Claim(
        observation_id=row["id"],
        generation=row["claim_generation"],
        attempt_number=row["attempts"],
        worker_id=worker_id,
        wallet_id=row["wallet_id"],
        wallet_address=row["wallet_address"],
        signature=row["signature"],
        event_source=row["event_source"],
        raw_notification=row["raw_notification"],
        lease_expires_at=row["lease_expires_at"],
        observed_at=row["detected_at"],
        reclaimed=bool(row["reclaimed"]),
    )

    # Close out the abandoned attempt before opening this one, so the
    # history shows WHY generation N-1 stopped instead of leaving an
    # attempt that simply never ends.
    if claim.reclaimed:
        await _close_abandoned_attempt(db, claim)

    await _open_attempt(db, claim)
    return claim


async def _close_abandoned_attempt(db: AsyncSession, claim: Claim) -> None:
    """Mark the previous generation's attempt as having lost its lease."""
    await db.execute(text("""
        UPDATE processing_attempts SET
            outcome     = 'LEASE_EXPIRED',
            ended_at    = now(),
            error_class = 'LEASE_EXPIRED',
            updated_at  = now()
         WHERE observation_id = :obs
           AND attempt_number = :prev
           AND outcome IS NULL
    """), {"obs": claim.observation_id, "prev": claim.attempt_number - 1})


async def _open_attempt(db: AsyncSession, claim: Claim) -> None:
    """Append this attempt. Never overwrites an earlier one.

    `attempt_number` came from the claiming UPDATE, so
    `uq_attempt_observation_number` is what ultimately guarantees two
    workers cannot both record the same attempt.
    """
    await db.execute(text("""
        INSERT INTO processing_attempts
            (id, observation_id, attempt_number, claim_generation,
             worker_id, started_at, created_at, updated_at)
        VALUES
            (:id, :obs, :n, :gen, :worker, now(), now(), now())
    """), {
        "id": uuid.uuid4(), "obs": claim.observation_id,
        "n": claim.attempt_number, "gen": claim.generation,
        "worker": claim.worker_id,
    })


async def extend_lease(
    db: AsyncSession,
    claim: Claim,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> bool:
    """Renew a lease. Fenced: a stale worker cannot extend.

    Returns True if this worker still owns the observation.
    """
    result = await db.execute(text("""
        UPDATE event_observations SET
            heartbeat_at     = now(),
            lease_expires_at = now() + make_interval(secs => :lease_seconds),
            updated_at       = now()
         WHERE id = :obs
           AND claim_generation = :gen
           AND state = 'PROCESSING'
    """), {
        "obs": claim.observation_id, "gen": claim.generation,
        "lease_seconds": lease_seconds,
    })
    return result.rowcount == 1


async def complete(db: AsyncSession, claim: Claim) -> bool:
    """Mark processing finished. THE fence.

    Returns False when a newer generation owns the observation, and the
    caller MUST abandon its transaction rather than commit — in
    Milestone 4 the downstream writes live in this same transaction, so
    rolling back is what erases a stale worker's side effects.

    `state = 'PROCESSING'` is in the predicate as well as the generation:
    a row moved to CANCELLED by wallet removal keeps its generation, and
    completing it anyway would resurrect work that was deliberately
    stopped.
    """
    result = await db.execute(text("""
        UPDATE event_observations SET
            state           = 'COMPLETED',
            completed_at    = now(),
            lease_expires_at = NULL,
            last_error      = NULL,
            updated_at      = now()
         WHERE id = :obs
           AND claim_generation = :gen
           AND state = 'PROCESSING'
    """), {"obs": claim.observation_id, "gen": claim.generation})

    if result.rowcount != 1:
        logger.warning(
            "Fenced completion refused",
            observation_id=str(claim.observation_id),
            generation=claim.generation, worker=claim.worker_id,
        )
        return False

    await db.execute(text("""
        UPDATE processing_attempts SET
            outcome = 'SUCCEEDED', ended_at = now(), updated_at = now()
         WHERE observation_id = :obs AND attempt_number = :n
    """), {"obs": claim.observation_id, "n": claim.attempt_number})
    return True


async def owns(db: AsyncSession, claim: Claim) -> bool:
    """Does this claim still hold the observation?

    Advisory only. It is a read, so it can be stale the instant it
    returns — never use it INSTEAD of the fence, only to abandon early
    and avoid pointless work.
    """
    found = (await db.execute(text("""
        SELECT 1 FROM event_observations
         WHERE id = :obs AND claim_generation = :gen AND state = 'PROCESSING'
    """), {"obs": claim.observation_id, "gen": claim.generation})).scalar()
    return found is not None


async def expired_processing(db: AsyncSession) -> List[dict]:
    """Observations whose owner has gone silent. Operator visibility."""
    rows = (await db.execute(text("""
        SELECT id, wallet_address, signature, claimed_by, claim_generation,
               attempts, lease_expires_at
          FROM event_observations
         WHERE state = 'PROCESSING' AND lease_expires_at < now()
         ORDER BY lease_expires_at
    """))).mappings().all()
    return [dict(r) for r in rows]


# ── Failure transitions (Milestone 3) ───────────────────────────────
#
# Every one is FENCED. A stale worker must not be able to schedule a
# retry, mark an event failed, poison it, or close another worker's
# attempt — those are all writes that would corrupt a newer generation's
# state just as surely as a stale completion would.


async def _close_attempt(
    db: AsyncSession, claim: "Claim", outcome: str,
    error_class: Optional[str], detail: Optional[str], stage: Optional[str],
) -> None:
    """Close THIS attempt's history row. Never touches earlier ones."""
    await db.execute(text("""
        UPDATE processing_attempts SET
            outcome = :outcome, error_class = :error_class,
            error_detail = :detail, stage = :stage,
            ended_at = now(), updated_at = now()
         WHERE observation_id = :obs AND attempt_number = :n
    """), {
        "obs": claim.observation_id, "n": claim.attempt_number,
        "outcome": outcome, "error_class": error_class,
        "detail": detail, "stage": stage,
    })


async def _fenced_transition(
    db: AsyncSession, claim: "Claim", *, state: str,
    next_attempt_at_sql: str, terminal_reason: Optional[str],
    last_error: Optional[str],
) -> bool:
    result = await db.execute(text(f"""
        UPDATE event_observations SET
            state            = :state,
            next_attempt_at  = {next_attempt_at_sql},
            terminal_reason  = :terminal_reason,
            last_error       = :last_error,
            claimed_by       = NULL,
            lease_expires_at = NULL,
            updated_at       = now()
         WHERE id = :obs
           AND claim_generation = :gen
           AND state = 'PROCESSING'
    """), {
        "obs": claim.observation_id, "gen": claim.generation,
        "state": state, "terminal_reason": terminal_reason,
        "last_error": last_error,
    })
    return result.rowcount == 1


async def record_failure(
    db: AsyncSession,
    claim: "Claim",
    exc: BaseException,
    *,
    stage: Optional[str] = None,
    configured_max_attempts: Optional[int] = None,
    jitter: float = 0.0,
) -> str:
    """Classify a failure and move the observation accordingly.

    The single entry point, so classification, attempt history and the
    state transition cannot disagree with each other. Returns the state
    the observation ended in, or "STALE" when the fence rejected it.

    The error detail goes through `safe_error()`: this text is written to
    a database column, where the structlog scrubber cannot reach it, and
    a provider exception embeds the credentialled request URL.
    """
    from app.core.logging import safe_error
    from app.services.inbox.failure import (
        FailureClass, backoff_seconds, classify, max_attempts_for,
    )

    failure, error_class = classify(exc)
    detail = safe_error(exc)

    budget = max_attempts_for(
        failure,
        configured_max_attempts if configured_max_attempts is not None
        else await _configured_max_attempts(db, claim),
    )

    if failure is FailureClass.PERMANENT:
        ok = await _fenced_transition(
            db, claim, state=ObservationState.FAILED.value,
            next_attempt_at_sql="NULL", terminal_reason=error_class,
            last_error=detail,
        )
        if not ok:
            return "STALE"
        await _close_attempt(db, claim, "FAILED", error_class, detail, stage)
        return ObservationState.FAILED.value

    # RETRYABLE and UNKNOWN share the budget rule; only the budget
    # differs. Exhausting it is POISONED — "retryable, but we stopped" —
    # which is deliberately distinct from FAILED, because the two need
    # different operator responses.
    if claim.attempt_number >= budget:
        ok = await _fenced_transition(
            db, claim, state=ObservationState.POISONED.value,
            next_attempt_at_sql="NULL",
            terminal_reason=f"MAX_ATTEMPTS_{budget}:{error_class}",
            last_error=detail,
        )
        if not ok:
            return "STALE"
        await _close_attempt(db, claim, "POISONED", error_class, detail, stage)
        return ObservationState.POISONED.value

    delay = backoff_seconds(claim.attempt_number, jitter=jitter)
    ok = await _fenced_transition(
        db, claim, state=ObservationState.RETRYABLE.value,
        next_attempt_at_sql=f"now() + make_interval(secs => {float(delay)})",
        terminal_reason=None, last_error=detail,
    )
    if not ok:
        return "STALE"
    await _close_attempt(
        db, claim, "RETRY_SCHEDULED", error_class, detail, stage
    )
    return ObservationState.RETRYABLE.value


async def _configured_max_attempts(db: AsyncSession, claim: "Claim") -> int:
    value = (await db.execute(text("""
        SELECT max_attempts FROM event_observations WHERE id = :obs
    """), {"obs": claim.observation_id})).scalar()
    return int(value or 8)


async def cancel_for_wallet(
    db: AsyncSession, wallet_id, reason: str = "WALLET_REMOVED"
) -> int:
    """Cancel every non-terminal observation for a wallet.

    NOT fenced by generation, deliberately. Removal is an operator
    action, not a worker action, and it must take effect regardless of
    which generation currently holds the row. The fence still protects
    the worker: a claim in flight will find its own fenced completion
    rejected, because `complete()` requires `state = 'PROCESSING'` and
    this has moved the row to CANCELLED — so its whole transaction rolls
    back and no side effects survive.

    Terminal rows are left alone: a COMPLETED observation is history, not
    something to retract.
    """
    result = await db.execute(text("""
        UPDATE event_observations SET
            state            = 'CANCELLED',
            terminal_reason  = :reason,
            next_attempt_at  = NULL,
            claimed_by       = NULL,
            lease_expires_at = NULL,
            updated_at       = now()
         WHERE wallet_id = :wallet
           AND state NOT IN ('COMPLETED','FAILED','POISONED','CANCELLED')
    """), {"wallet": wallet_id, "reason": reason})
    return result.rowcount
