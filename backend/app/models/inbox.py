"""Durable event inbox — the processing lifecycle (P0-2, P0-3, P0-4).

Three concepts were collapsed into `(wallet_id, signature)`:

    observation identity   "we were told about this"
    transaction evidence   "this is what the chain says"
    completion marker      "we finished processing it"

The third role is the damaging one. `wallet_transactions` committed
before the decision path ran, and the replay guard treated the presence
of that row as "already done" — so a crash between the two commits
stranded the event permanently. Reproduced: raw row present, `signals=0`,
`decisions=0`, replay returns `stage=duplicate` forever.

This module adds the missing concept and takes the completion role away
from `wallet_transactions`, which goes back to being purely evidence:

    event_observations    one row per (wallet, signature) we were told
                          about; carries the processing state machine
    processing_attempts   append-only, one row per attempt ever made

`wallet_transactions` is deliberately UNCHANGED. Eight modules read it
(analytics, reconstruction, eligibility, activity, price series), and
rewriting them is a separate problem from the event lifecycle.

ACTION GRANULARITY IS NOT SOLVED HERE. One signature can contain several
economically distinct actions — routed swaps, partial exits — and today
they collapse into one row. `instruction_index` exists on
`wallet_transactions` and is populated in zero of 2210 production rows.
The eventual `observation_actions` table hangs off `event_observations`
by `(observation_id, instruction_index)`, which is why observation
identity is introduced now: adding actions later is then a pure
addition, needing no second identity migration and no backfill. Until
that exists, this schema does not claim to represent multi-action
transactions.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer,
    String, Text, UniqueConstraint, text,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class ObservationState(str, enum.Enum):
    """Where an observation is in its lifecycle.

    Stored as a plain string rather than a database ENUM: adding a state
    to a PostgreSQL enum needs a migration and cannot run inside a
    transaction on older servers, and this set will grow.
    """

    #: Durably recorded by the receiver. Nothing has been attempted.
    RECEIVED = "RECEIVED"
    #: Owned by a worker under an unexpired lease.
    PROCESSING = "PROCESSING"
    #: Finished. Terminal, and the ONLY state meaning "processing done".
    COMPLETED = "COMPLETED"
    #: Failed transiently; eligible again at `next_attempt_at`.
    RETRYABLE = "RETRYABLE"
    #: Failed for a reason retrying cannot fix. Terminal.
    FAILED = "FAILED"
    #: Retryable failure that exhausted its attempts. Terminal.
    POISONED = "POISONED"
    #: The wallet was removed while this was queued or in flight.
    #: Terminal, and deliberately distinct from FAILED: nothing went
    #: wrong, the work simply stopped being wanted (P0-8).
    CANCELLED = "CANCELLED"


#: States from which no transition is permitted.
TERMINAL_STATES = frozenset({
    ObservationState.COMPLETED,
    ObservationState.FAILED,
    ObservationState.POISONED,
    ObservationState.CANCELLED,
})

#: States a claim may legitimately pick up.
CLAIMABLE_STATES = frozenset({
    ObservationState.RECEIVED,
    ObservationState.RETRYABLE,
})


class EventObservation(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One (wallet, signature) we were told about, and its lifecycle."""

    __tablename__ = "event_observations"

    # ── Identity ────────────────────────────────────────────────────
    wallet_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tracked_wallets.id", ondelete="CASCADE"),
        nullable=False,
    )
    wallet_address: Mapped[str] = mapped_column(String(64), nullable=False)
    signature: Mapped[str] = mapped_column(String(128), nullable=False)

    # ── Raw evidence, retained so recovery never needs the provider ──
    #
    # A retry after a restart must not depend on Helius still serving the
    # transaction, or "durable" means "durable while the provider agrees".
    raw_notification: Mapped[Optional[dict]] = mapped_column(
        JSONB, nullable=True
    )
    subscription_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, nullable=True
    )
    slot: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    detected_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    #: REAL_EXTERNAL / FIXTURE / INJECTED / UNKNOWN, resolved at the
    #: ingestion boundary. Never inferred from the row's contents.
    event_source: Mapped[str] = mapped_column(
        String(32), nullable=False, default="UNKNOWN",
        server_default="UNKNOWN",
    )

    # ── Lifecycle ───────────────────────────────────────────────────
    state: Mapped[str] = mapped_column(
        String(24), nullable=False, default=ObservationState.RECEIVED.value,
        server_default=ObservationState.RECEIVED.value,
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=8, server_default="8"
    )
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # ── Ownership and fencing ───────────────────────────────────────
    #
    # `claim_generation` is the fence, and it is why `claimed_by` alone
    # is not enough. FOR UPDATE SKIP LOCKED stops two workers SELECTing
    # the same row; it does nothing about a worker that stalled, lost its
    # lease to a reclaim, and then woke up still believing it owns the
    # event. Every ownership-sensitive write carries
    # `AND claim_generation = :generation`, so a stale worker's UPDATE
    # matches zero rows and its whole transaction rolls back.
    claim_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    claimed_by: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    claimed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    heartbeat_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # ── Outcome ─────────────────────────────────────────────────────
    #: Summary of the MOST RECENT failure only. The authoritative record
    #: is `processing_attempts`, which is append-only — overwriting the
    #: reason an earlier attempt failed destroys exactly the evidence
    #: needed to understand a poisoned event.
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    terminal_reason: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        # Observation identity. Matches `uq_wallet_tx_wallet_signature`
        # so the inbox and the evidence table agree on what "the same
        # event" means.
        UniqueConstraint(
            "wallet_id", "signature", name="uq_event_obs_wallet_signature",
        ),
        # An unrecognised state is neither claimable nor terminal, so a
        # typo would strand an event forever in a way nothing detects —
        # exactly the failure class the inbox exists to remove. Enforced
        # in the database because raw SQL bypasses the Python enum.
        CheckConstraint(
            "state IN ('RECEIVED','PROCESSING','COMPLETED','RETRYABLE',"
            "'FAILED','POISONED','CANCELLED')",
            name="ck_event_obs_state_valid",
        ),
        # A negative generation would let a stale worker's fence compare
        # equal to a newer one. Cheap to forbid, catastrophic to allow.
        CheckConstraint(
            "claim_generation >= 0 AND attempts >= 0 AND max_attempts >= 1",
            name="ck_event_obs_counters_sane",
        ),
        # The claim query's index: claimable rows ordered by due time.
        Index(
            "ix_event_obs_claimable", "next_attempt_at", "detected_at",
            postgresql_where=text("state IN ('RECEIVED','RETRYABLE')"),
        ),
        # The reclaim query's index: expired leases.
        Index(
            "ix_event_obs_expired_leases", "lease_expires_at",
            postgresql_where=text("state = 'PROCESSING'"),
        ),
        # Operator inspection: "show me everything that failed".
        Index("ix_event_obs_state", "state", "created_at"),
        Index("ix_event_obs_wallet_state", "wallet_id", "state"),
    )


class ProcessingAttempt(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One attempt to process an observation. Append-only.

    A single `last_error` column cannot answer "why did this event fail
    four times?" — each write destroys the previous reason. Diagnosing a
    poisoned event is exactly the case where the earlier failures matter
    most, so attempts are never overwritten and never deleted while the
    observation exists.

    This is also where an attempt's `correlation_id` lives. The
    correlation id belongs to a RUN, so a retry legitimately mints a new
    one — and without this table the earlier run's `pipeline_traces` row
    would be orphaned, unreachable from the observation it belongs to.
    """

    __tablename__ = "processing_attempts"

    observation_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("event_observations.id", ondelete="CASCADE"),
        nullable=False,
    )
    #: 1-based, and unique per observation, so attempts cannot be
    #: silently interleaved or double-counted by two workers.
    attempt_number: Mapped[int] = mapped_column(Integer, nullable=False)
    #: The generation that owned the observation during this attempt.
    #: Makes a reclaim visible in the history rather than implicit.
    claim_generation: Mapped[int] = mapped_column(Integer, nullable=False)
    worker_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)

    #: Links this attempt to its `pipeline_traces` row.
    correlation_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True
    )

    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False
    )
    ended_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: SUCCEEDED / RETRYABLE / PERMANENT / POISONED / LEASE_EXPIRED /
    #: CANCELLED. Free-form string for the same reason `state` is.
    outcome: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    #: Which rule classified the failure, so an UNKNOWN classification is
    #: visible to an operator rather than looking like a decided one.
    error_class: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    #: Always written through `safe_error()` — never a raw `str(exc)`.
    error_detail: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    #: How far the pipeline got, for forensics.
    stage: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    __table_args__ = (
        UniqueConstraint(
            "observation_id", "attempt_number",
            name="uq_attempt_observation_number",
        ),
        CheckConstraint(
            "attempt_number >= 1 AND claim_generation >= 1",
            name="ck_attempt_numbers_sane",
        ),
        Index("ix_attempt_observation", "observation_id", "attempt_number"),
        Index("ix_attempt_correlation", "correlation_id"),
    )
