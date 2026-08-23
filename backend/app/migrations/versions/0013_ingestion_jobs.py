"""Durable historical-ingestion jobs (P0-7 REOPENED).

Revision ID: 0013_ingestion_jobs
Revises: 0012_purge_cascade
Create Date: 2026-08-20

Historical ingestion was scheduled through `BackgroundTasks` — an
in-memory list — with duplicate protection in a process-local dict. No
durable row recorded that ingestion had been requested, so a process
death between the HTTP response and the task starting erased the work
while `wallet.status` still read INGESTING. The removed-wallet
reactivation branch never scheduled anything at all.

This table makes the REQUEST durable:

    If the system has told the user that ingestion work exists, a
    process crash must not be able to erase that fact.

IDENTITY: at most one ACTIVE job per wallet, enforced by a PARTIAL
unique index over ('PENDING','PROCESSING','RETRYABLE'). Partial on
purpose — terminal jobs remain as history and must not block a
legitimate later run. PostgreSQL decides, so two concurrent requests and
two API instances converge on one job without cooperating.

CHECKPOINT AUTHORITY IS NOT MOVED. `tracked_wallets.ingestion_cursor`
remains the authority for pagination progress: it is already durable and
already resumable, and duplicating it here would create two cursor
sources with no correctness gain. Crash recovery reads the job row for
"work is owed" and the cursor for "resume here"; they cannot disagree
about progress because only one records it.

STRICTLY ADDITIVE. One new table. No existing table is altered, no
column dropped, no row rewritten. No backfill: wallets whose ingestion
predates this table simply have no job row, which is true — and their
`history_ingested` / `ingestion_cursor` facts are untouched.

FAILS LOUDLY on unexpected schema, per the same reasoning as 0012: this
revision is the durability guarantee for ingestion, and it must not
report success against a schema it does not recognise.

ROLLBACK: dropping the table loses job lifecycle state and history. No
ingestion EVIDENCE is lost — `wallet_transactions`, `ingestion_cursor`,
`history_ingested` and `last_ingestion_error` all survive. In-flight
jobs are forgotten, which is the pre-0013 behaviour.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0013_ingestion_jobs"
down_revision = "0012_purge_cascade"
branch_labels = None
depends_on = None

TABLE = "ingestion_jobs"

#: Kept in step with app.services.lifecycle.states.WorkState. Written
#: literally here because a migration must describe the schema it
#: creates at the time it ran, not import a definition that may move.
_ALL_STATES = (
    "RECEIVED", "PENDING", "PROCESSING", "RETRYABLE",
    "COMPLETED", "FAILED", "POISONED", "CANCELLED",
)
_ACTIVE_STATES = ("PENDING", "PROCESSING", "RETRYABLE")

_TABLE_EXISTS = sa.text(
    "SELECT 1 FROM information_schema.tables "
    "WHERE table_schema = current_schema() AND table_name = :name"
)


def upgrade() -> None:
    bind = op.get_bind()

    # This table hangs off tracked_wallets. If that is missing, the
    # database is not what this revision expects — say so rather than
    # failing later with a confusing FK error.
    if not bind.execute(_TABLE_EXISTS, {"name": "tracked_wallets"}).scalar():
        raise RuntimeError(
            "Expected table 'tracked_wallets' was not found. This revision "
            "creates ingestion_jobs with a foreign key onto it and cannot "
            "run against a schema it does not recognise. Investigate before "
            "re-running: the database may have drifted, be at an unexpected "
            "revision, or not be the database you intended."
        )

    if bind.execute(_TABLE_EXISTS, {"name": TABLE}).scalar():
        return

    states_sql = ", ".join(f"'{s}'" for s in _ALL_STATES)
    active_sql = ", ".join(f"'{s}'" for s in _ACTIVE_STATES)

    op.create_table(
        TABLE,
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "wallet_id", postgresql.UUID(as_uuid=True),
            sa.ForeignKey("tracked_wallets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("wallet_address", sa.String(64), nullable=False),
        sa.Column(
            "requested_by", sa.String(32), nullable=False,
            server_default="MANUAL_REQUEST",
        ),
        sa.Column(
            "max_transactions", sa.Integer, nullable=False,
            server_default="1000",
        ),
        sa.Column(
            "state", sa.String(24), nullable=False, server_default="PENDING",
        ),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column(
            "max_attempts", sa.Integer, nullable=False, server_default="5",
        ),
        sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "claim_generation", sa.Integer, nullable=False, server_default="0",
        ),
        sa.Column("claimed_by", sa.String(128), nullable=True),
        sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text, nullable=True),
        sa.Column("terminal_reason", sa.String(128), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True),
            server_default=sa.func.now(), nullable=False,
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True),
            server_default=sa.func.now(), nullable=False,
        ),
        sa.CheckConstraint(
            f"state IN ({states_sql})", name="ck_ingestion_jobs_state",
        ),
        sa.CheckConstraint(
            "claim_generation >= 0 AND attempts >= 0 AND max_attempts >= 1",
            name="ck_ingestion_jobs_counters",
        ),
    )

    # The concurrency authority. Partial, so terminal jobs stay as
    # history without blocking a later legitimate run.
    op.execute(sa.text(f"""
        CREATE UNIQUE INDEX uq_ingestion_jobs_active_wallet
            ON {TABLE} (wallet_id)
         WHERE state IN ({active_sql})
    """))
    op.execute(sa.text(f"""
        CREATE INDEX ix_ingestion_jobs_claimable
            ON {TABLE} (next_attempt_at, created_at)
         WHERE state IN ('PENDING','RETRYABLE')
    """))
    op.execute(sa.text(f"""
        CREATE INDEX ix_ingestion_jobs_expired_leases
            ON {TABLE} (lease_expires_at)
         WHERE state = 'PROCESSING'
    """))
    op.execute(sa.text(f"""
        CREATE INDEX ix_ingestion_jobs_state ON {TABLE} (state, created_at)
    """))


def downgrade() -> None:
    """Drops job lifecycle. Keeps every piece of ingestion evidence."""
    bind = op.get_bind()
    if bind.execute(_TABLE_EXISTS, {"name": TABLE}).scalar():
        op.drop_table(TABLE)
