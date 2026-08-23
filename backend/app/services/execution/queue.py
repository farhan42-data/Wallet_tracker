"""Durable ownership of a LIVE trade intent: claim, lease, fence.

The same mechanism `inbox/claim.py` uses on `event_observations`, applied
to `trade_intents`. Deliberately the same and not a variation: two
different answers to "who owns this work" is how a system ends up with
one of them subtly wrong.

WHY BOTH MECHANISMS ARE NEEDED, RESTATED FOR THIS TABLE

`FOR UPDATE SKIP LOCKED` stops two workers selecting the same intent at
the same instant. It says nothing about a worker that claimed an intent,
stalled past its lease, had it reclaimed, and then woke up still
believing it owns the trade — row locks die with their transaction, and
the stalled worker's transaction is long gone.

`claim_generation` is the fence for that case, and here it is guarding
money rather than a record: two workers acting on one intent means two
broadcasts, which means the same source trade copied twice.

THE TTL IS A SEPARATE THING FROM THE LEASE

`expires_at` (existing, 120s) is how long the DECISION stays actionable:
a meme-coin entry priced two minutes ago is not the trade the strategy
approved. `lease_expires_at` (new) is how long one WORKER owns the row.
An intent can be inside its lease and past its TTL — that is a stale
trade held by a live worker, and the worker refuses it on TTL grounds.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger, safe_error

logger = get_logger(__name__)

#: Must exceed the realistic worst case for one live attempt: quote +
#: build + sign + simulate + submit + up to SWAP_CONFIRM_TIMEOUT_SECONDS
#: of polling. 90s of confirmation plus network overhead fits inside
#: 240s with headroom. Too short and a healthy worker gets reclaimed
#: mid-broadcast, which is the one thing this must never allow.
DEFAULT_LEASE_SECONDS = 240

#: A live attempt is retried at most this many times, and ONLY when
#: nothing was broadcast. Lower than the inbox's budget because each
#: attempt here can cost a transaction fee.
MAX_ATTEMPTS = 3

#: Backoff between attempts.
RETRY_BACKOFF_SECONDS = 30


@dataclass
class IntentClaim:
    """An owned intent. `generation` is the fence token."""

    intent_id: uuid.UUID
    generation: int
    attempt_number: int
    worker_id: str
    user_id: uuid.UUID
    decision_id: uuid.UUID
    correlation_id: Optional[str]
    #: Set on SELL intents only: which real position this exit closes.
    position_id: Optional[uuid.UUID]
    side: str
    token_address: str
    amount_sol: Optional[float]
    expires_at: Optional[datetime]
    created_at: Optional[datetime]
    lease_expires_at: datetime
    reclaimed: bool


#: One statement: select a claimable intent, take ownership, bump the
#: fence, allocate the attempt number.
#:
#: `execution_mode = 'LIVE'` is what keeps every historical intent — and
#: every paper intent — permanently unclaimable. Paper fills happen
#: inline and never reach this queue.
#:
#: Two eligible cases only:
#:   APPROVED, due            never attempted, or backing off
#:   SUBMITTING, lease expired the previous owner is gone
#:
#: CONFIRMED, FAILED, REJECTED and UNKNOWN appear in no branch.
#: UNKNOWN's absence is the important one: an intent whose broadcast
#: outcome we could not establish must NEVER be picked up again, because
#: the transaction may still land.
#: A CTE, so `reclaimed` can be computed from the row's state BEFORE the
#: update. A plain `UPDATE ... RETURNING` cannot: RETURNING yields the
#: NEW row, so `claimed_by IS DISTINCT FROM :worker_id` is evaluated
#: against the value this statement just wrote and is always false.
#:
#: The inbox's equivalent uses `claim_generation > 1`, which answers a
#: coarser question — "is this the first claim?" — and so reports a
#: routine retry as a reclaim. Here the two are worth telling apart: a
#: retry is expected, while taking an intent from a worker that died
#: mid-flight is a fault worth seeing in a log.
_CLAIM_SQL = text("""
    WITH candidate AS (
        SELECT id, state AS prev_state
          FROM trade_intents
         WHERE execution_mode = 'LIVE'
           AND (
                 (
                   state = 'APPROVED'
                   AND (next_attempt_at IS NULL OR next_attempt_at <= now())
                 )
                 OR (
                   state = 'SUBMITTING'
                   AND lease_expires_at IS NOT NULL
                   AND lease_expires_at < now()
                   -- THE DOUBLE-BUY GUARD.
                   --
                   -- An expired lease means the previous owner is gone.
                   -- It does NOT mean the previous owner sent nothing.
                   -- If a signature was recorded, a transaction is or
                   -- was in flight, and re-claiming this row would
                   -- broadcast a second buy for the same source trade.
                   --
                   -- Such rows are handled by `execution/recovery.py`,
                   -- which resolves the outstanding signature against
                   -- the chain instead of guessing.
                   AND submitted_signature IS NULL
                 )
               )
         ORDER BY created_at
         FOR UPDATE SKIP LOCKED
         LIMIT 1
    )
    UPDATE trade_intents t SET
        state             = 'SUBMITTING',
        claim_generation  = COALESCE(t.claim_generation, 0) + 1,
        attempts          = COALESCE(t.attempts, 0) + 1,
        claimed_by        = :worker_id,
        claimed_at        = now(),
        lease_expires_at  = now() + make_interval(secs => :lease_seconds),
        updated_at        = now()
    FROM candidate c
    WHERE t.id = c.id
    RETURNING
        t.id, t.claim_generation, t.attempts, t.user_id, t.decision_id,
        t.correlation_id, t.position_id, t.side, t.token_address,
        t.amount_sol,
        t.expires_at, t.created_at, t.lease_expires_at,
        -- Only a SUBMITTING row can be taken on lease expiry; an
        -- APPROVED one was waiting in the queue.
        (c.prev_state = 'SUBMITTING') AS was_other
""")


#: Commit the signature BEFORE the transaction is sent.
#:
#: A Solana signature is the ed25519 signature over the transaction's
#: message and ed25519 is deterministic, so the value is fully known
#: once the transaction is SIGNED and before it reaches a node. Writing
#: it here — in its own short transaction, ahead of `sendTransaction` —
#: is what makes a crash survivable: the row afterwards names its own
#: outstanding transaction rather than being silently retryable.
#:
#: Fenced like every other ownership-sensitive write. A worker whose
#: lease already expired must not be able to stamp a signature onto a
#: row someone else now owns.
_RECORD_SIGNATURE_SQL = text("""
    UPDATE trade_intents SET
        submitted_signature = :signature,
        updated_at          = now()
    WHERE id = :intent_id
      AND claim_generation = :generation
      AND submitted_signature IS NULL
""")


async def record_submitted_signature(
    db: AsyncSession, claim: "IntentClaim", signature: str,
) -> bool:
    """Persist the signature we are about to broadcast.

    Returns False when the fence rejected the write, which the caller
    MUST treat as "do not send". Losing the fence here means another
    worker owns this intent; broadcasting anyway would be the duplicate
    this whole mechanism exists to prevent.
    """
    result = await db.execute(
        _RECORD_SIGNATURE_SQL,
        {
            "intent_id": claim.intent_id,
            "generation": claim.generation,
            "signature": signature,
        },
    )
    return result.rowcount > 0


async def claim_next_intent(
    db: AsyncSession,
    worker_id: str,
    *,
    lease_seconds: int = DEFAULT_LEASE_SECONDS,
) -> Optional[IntentClaim]:
    """Claim one live intent, or None if none is due."""
    row = (await db.execute(
        _CLAIM_SQL,
        {"worker_id": worker_id, "lease_seconds": lease_seconds},
    )).mappings().first()

    if row is None:
        return None

    return IntentClaim(
        intent_id=row["id"],
        generation=row["claim_generation"],
        attempt_number=row["attempts"],
        worker_id=worker_id,
        user_id=row["user_id"],
        decision_id=row["decision_id"],
        correlation_id=row["correlation_id"],
        position_id=row["position_id"],
        side=row["side"],
        token_address=row["token_address"],
        amount_sol=row["amount_sol"],
        expires_at=row["expires_at"],
        created_at=row["created_at"],
        lease_expires_at=row["lease_expires_at"],
        reclaimed=bool(row["was_other"]),
    )


#: The fence. Every terminal transition carries the generation, so a
#: worker whose lease expired mid-flight matches zero rows and its
#: caller rolls back everything it wrote.
_FINISH_SQL = text("""
    UPDATE trade_intents SET
        state            = :state,
        last_error       = :last_error,
        lease_expires_at = NULL,
        next_attempt_at  = :next_attempt_at,
        updated_at       = now()
    WHERE id = :intent_id
      AND claim_generation = :generation
""")


async def finish_intent(
    db: AsyncSession,
    claim: IntentClaim,
    state: str,
    *,
    last_error: Optional[str] = None,
    retry_in_seconds: Optional[int] = None,
) -> bool:
    """Fenced terminal transition. False means a newer generation owns it.

    MUST be the last statement in the caller's transaction. That
    ordering is the whole invariant: a False here rolls back the
    execution row and the position alongside it, rather than leaving a
    stale worker's writes durable.
    """
    next_attempt = (
        datetime.now(timezone.utc) + timedelta(seconds=retry_in_seconds)
        if retry_in_seconds is not None else None
    )
    result = await db.execute(
        _FINISH_SQL,
        {
            "intent_id": claim.intent_id,
            "generation": claim.generation,
            "state": state,
            "last_error": (
                safe_error(last_error) if last_error else None
            ),
            "next_attempt_at": next_attempt,
        },
    )
    return result.rowcount > 0


async def release_for_retry(
    db: AsyncSession, claim: IntentClaim, reason: str,
) -> bool:
    """Return an intent to APPROVED so a later attempt can claim it.

    Called ONLY when nothing was broadcast. `LiveAttempt.may_retry`
    encodes that condition and is checked by the caller; this function
    does not second-guess it, but it does refuse once the attempt budget
    is spent — an intent that has failed three times is a problem to
    surface, not to keep retrying.
    """
    if claim.attempt_number >= MAX_ATTEMPTS:
        return await finish_intent(
            db, claim, "FAILED",
            last_error=(
                f"Gave up after {claim.attempt_number} attempts. "
                f"Last error: {reason}"
            ),
        )
    return await finish_intent(
        db, claim, "APPROVED",
        last_error=reason,
        retry_in_seconds=RETRY_BACKOFF_SECONDS,
    )


def intent_is_stale(claim: IntentClaim) -> bool:
    """Has the DECISION aged out, regardless of who owns the row?

    A meme-coin entry approved two minutes ago is not the trade the
    strategy evaluated: the price it was sized against is gone. Checked
    separately from the lease because the two answer different
    questions — see the module docstring.
    """
    if claim.expires_at is None:
        return False
    expires = claim.expires_at
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) > expires
