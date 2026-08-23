"""Durable historical-ingestion jobs (P0-7 REOPENED).

`BackgroundTasks` is an in-memory list Starlette drains after the
response, and `jobs._running` is a process-local dict. Nothing durable
recorded that ingestion had been requested, so a process death between
the HTTP response and the task starting erased the work with no trace —
while `wallet.status` still said INGESTING.

The reactivation branch was worse: it set `status = INGESTING` and
returned before scheduling anything at all.

This table makes the REQUEST itself durable. The invariant:

    If the system has told the user that ingestion work exists, a
    process crash must not be able to erase that fact.

TWO AUTHORITIES, DELIBERATELY SEPARATE
--------------------------------------
`ingestion_jobs` owns the JOB LIFECYCLE: requested, claimed, attempted,
retried, cancelled, finished.

`tracked_wallets.ingestion_cursor` remains the authority for INGESTION
PROGRESS — the Helius pagination checkpoint. It is not migrated here,
because it is already durable, already resumable, and moving it would
create two cursor sources with no correctness gain.

Crash recovery reads both: the job row says work is owed and how many
attempts it has had; the cursor says where to resume. They cannot
disagree about progress because only one of them records it.

IDENTITY
--------
One ACTIVE job per wallet, enforced by a partial unique index rather
than a Python check — two API instances and two concurrent requests must
converge on one job without cooperating. Terminal jobs are history and
are deliberately NOT covered by the index, so a legitimate later run can
create a new job while the old one remains inspectable.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import (
    CheckConstraint, DateTime, ForeignKey, Index, Integer, String, Text, text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin
from app.services.lifecycle.states import WorkState, state_check_sql

#: States in which a job still owes work. The partial unique index
#: covers exactly these, so at most one is active per wallet.
ACTIVE_JOB_STATES = (
    WorkState.PENDING.value,
    WorkState.PROCESSING.value,
    WorkState.RETRYABLE.value,
)

_ACTIVE_SQL = ", ".join(f"'{s}'" for s in ACTIVE_JOB_STATES)


class IngestionJob(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """One request to ingest a wallet's history, and its lifecycle."""

    __tablename__ = "ingestion_jobs"

    wallet_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tracked_wallets.id", ondelete="CASCADE"),
        nullable=False,
    )
    #: Denormalised for operator queries after the wallet is gone from
    #: view; never used to resolve the wallet.
    wallet_address: Mapped[str] = mapped_column(String(64), nullable=False)

    #: Why this job exists — WALLET_CREATED / WALLET_REACTIVATED /
    #: MANUAL_REQUEST. Diagnostics only; it decides nothing.
    requested_by: Mapped[str] = mapped_column(
        String(32), nullable=False, default="MANUAL_REQUEST",
        server_default="MANUAL_REQUEST",
    )
    max_transactions: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1000, server_default="1000",
    )

    # ── Lifecycle (shared vocabulary — see lifecycle/states.py) ──────
    state: Mapped[str] = mapped_column(
        String(24), nullable=False,
        default=WorkState.PENDING.value, server_default=WorkState.PENDING.value,
    )
    attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default="0"
    )
    max_attempts: Mapped[int] = mapped_column(
        Integer, nullable=False, default=5, server_default="5"
    )
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    # ── Ownership and fencing ───────────────────────────────────────
    #
    # Same mechanism as the inbox, for the same reason: FOR UPDATE SKIP
    # LOCKED stops two workers selecting one row, and does nothing about
    # a worker that stalled, lost its lease, and resumed. Every
    # ownership-sensitive write carries the generation.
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
    #: Always written through `safe_error()` — this is persisted and
    #: surfaced through the API, where the log scrubber cannot reach it.
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    terminal_reason: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    started_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    __table_args__ = (
        # AT MOST ONE ACTIVE JOB PER WALLET, decided by PostgreSQL.
        #
        # Partial on purpose: terminal jobs stay as history and do not
        # block a legitimate new run. A SELECT-then-INSERT or a Python
        # lock cannot survive two API instances; this does.
        Index(
            "uq_ingestion_jobs_active_wallet", "wallet_id", unique=True,
            postgresql_where=text(f"state IN ({_ACTIVE_SQL})"),
        ),
        CheckConstraint(state_check_sql(), name="ck_ingestion_jobs_state"),
        CheckConstraint(
            "claim_generation >= 0 AND attempts >= 0 AND max_attempts >= 1",
            name="ck_ingestion_jobs_counters",
        ),
        Index(
            "ix_ingestion_jobs_claimable", "next_attempt_at", "created_at",
            postgresql_where=text("state IN ('PENDING','RETRYABLE')"),
        ),
        Index(
            "ix_ingestion_jobs_expired_leases", "lease_expires_at",
            postgresql_where=text("state = 'PROCESSING'"),
        ),
        Index("ix_ingestion_jobs_state", "state", "created_at"),
    )
