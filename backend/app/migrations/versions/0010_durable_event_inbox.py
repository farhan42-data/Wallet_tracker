"""Durable event inbox and attempt history (P0-2, P0-3, P0-4).

Revision ID: 0010_durable_event_inbox
Revises: 0009_unique_decision_per_signal
Create Date: 2026-08-20

Adds the processing-lifecycle concept that was missing. Three roles were
collapsed into `(wallet_id, signature)` — observation identity,
transaction evidence, and completion marker — and the third caused
permanent data loss: `wallet_transactions` committed before the decision
path ran, and the replay guard read that row as "already processed", so
a crash between the two commits stranded the event forever.

STRICTLY ADDITIVE. Two new tables. No existing table is altered, no
column is dropped, no row is rewritten. `wallet_transactions`,
`signals`, `decisions`, `risk_events`, `trade_intents`, `paper_orders`,
`paper_positions` and `pipeline_traces` are untouched by this revision.

BACKFILL: none, deliberately. An absent observation row means "this
event predates the inbox", which is exactly true and needs no
fabrication. Historical `wallet_transactions` rows keep their meaning as
evidence; they were never lifecycle records and are not retro-fitted
into one. Remote data can therefore stay as it is.

ORDERING: this revision requires 0008 and 0009. 0008 establishes
`(wallet_id, signature)` as the evidence identity, and this inbox uses
the same identity for observations — applying the inbox on top of a
schema where `signature` is still globally unique would produce two
tables that disagree about what "the same event" is. The remote database
is at 0007 at the time of writing; 0008 and 0009 must be applied there
before this one.

ROLLBACK: dropping both tables loses processing history and in-flight
lifecycle state, but no evidence — every `wallet_transactions`,
`signals` and `decisions` row survives untouched. Any observation that
was mid-flight is simply forgotten, which is the pre-inbox behaviour.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0010_durable_event_inbox"
down_revision = "0009_unique_decision_per_signal"
branch_labels = None
depends_on = None

_TABLE_EXISTS = sa.text(
    "SELECT 1 FROM information_schema.tables "
    "WHERE table_schema = current_schema() AND table_name = :name"
)


def _exists(bind, name: str) -> bool:
    return bool(bind.execute(_TABLE_EXISTS, {"name": name}).scalar())


def upgrade() -> None:
    bind = op.get_bind()

    if not _exists(bind, "event_observations"):
        op.create_table(
            "event_observations",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column(
                "wallet_id", postgresql.UUID(as_uuid=True),
                sa.ForeignKey("tracked_wallets.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("wallet_address", sa.String(64), nullable=False),
            sa.Column("signature", sa.String(128), nullable=False),
            sa.Column("raw_notification", postgresql.JSONB, nullable=True),
            sa.Column("subscription_id", sa.BigInteger, nullable=True),
            sa.Column("slot", sa.BigInteger, nullable=True),
            sa.Column("detected_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column(
                "event_source", sa.String(32), nullable=False,
                server_default="UNKNOWN",
            ),
            sa.Column(
                "state", sa.String(24), nullable=False,
                server_default="RECEIVED",
            ),
            sa.Column(
                "attempts", sa.Integer, nullable=False, server_default="0",
            ),
            sa.Column(
                "max_attempts", sa.Integer, nullable=False, server_default="8",
            ),
            sa.Column(
                "next_attempt_at", sa.DateTime(timezone=True), nullable=True,
            ),
            # The fence. See the model docstring: `claimed_by` alone
            # cannot stop a stalled worker that resumes after a reclaim.
            sa.Column(
                "claim_generation", sa.Integer, nullable=False,
                server_default="0",
            ),
            sa.Column("claimed_by", sa.String(128), nullable=True),
            sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "lease_expires_at", sa.DateTime(timezone=True), nullable=True,
            ),
            sa.Column("heartbeat_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("last_error", sa.Text, nullable=True),
            sa.Column("terminal_reason", sa.String(128), nullable=True),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "created_at", sa.DateTime(timezone=True),
                server_default=sa.func.now(), nullable=False,
            ),
            sa.Column(
                "updated_at", sa.DateTime(timezone=True),
                server_default=sa.func.now(), nullable=False,
            ),
            sa.UniqueConstraint(
                "wallet_id", "signature",
                name="uq_event_obs_wallet_signature",
            ),
            sa.CheckConstraint(
                "state IN ('RECEIVED','PROCESSING','COMPLETED','RETRYABLE',"
                "'FAILED','POISONED','CANCELLED')",
                name="ck_event_obs_state_valid",
            ),
            sa.CheckConstraint(
                "claim_generation >= 0 AND attempts >= 0 AND max_attempts >= 1",
                name="ck_event_obs_counters_sane",
            ),
        )

    if not _exists(bind, "processing_attempts"):
        op.create_table(
            "processing_attempts",
            sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
            sa.Column(
                "observation_id", postgresql.UUID(as_uuid=True),
                sa.ForeignKey("event_observations.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("attempt_number", sa.Integer, nullable=False),
            sa.Column("claim_generation", sa.Integer, nullable=False),
            sa.Column("worker_id", sa.String(128), nullable=True),
            sa.Column("correlation_id", sa.String(64), nullable=True),
            sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("ended_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("outcome", sa.String(32), nullable=True),
            sa.Column("error_class", sa.String(64), nullable=True),
            sa.Column("error_detail", sa.Text, nullable=True),
            sa.Column("stage", sa.String(32), nullable=True),
            sa.Column(
                "created_at", sa.DateTime(timezone=True),
                server_default=sa.func.now(), nullable=False,
            ),
            sa.Column(
                "updated_at", sa.DateTime(timezone=True),
                server_default=sa.func.now(), nullable=False,
            ),
            sa.UniqueConstraint(
                "observation_id", "attempt_number",
                name="uq_attempt_observation_number",
            ),
            sa.CheckConstraint(
                "attempt_number >= 1 AND claim_generation >= 1",
                name="ck_attempt_numbers_sane",
            ),
        )

    _create_index_if_absent(
        bind, "ix_event_obs_claimable", """
        CREATE INDEX ix_event_obs_claimable
            ON event_observations (next_attempt_at, detected_at)
         WHERE state IN ('RECEIVED','RETRYABLE')
        """)
    _create_index_if_absent(
        bind, "ix_event_obs_expired_leases", """
        CREATE INDEX ix_event_obs_expired_leases
            ON event_observations (lease_expires_at)
         WHERE state = 'PROCESSING'
        """)
    _create_index_if_absent(
        bind, "ix_event_obs_state", """
        CREATE INDEX ix_event_obs_state
            ON event_observations (state, created_at)
        """)
    _create_index_if_absent(
        bind, "ix_event_obs_wallet_state", """
        CREATE INDEX ix_event_obs_wallet_state
            ON event_observations (wallet_id, state)
        """)
    _create_index_if_absent(
        bind, "ix_attempt_observation", """
        CREATE INDEX ix_attempt_observation
            ON processing_attempts (observation_id, attempt_number)
        """)
    _create_index_if_absent(
        bind, "ix_attempt_correlation", """
        CREATE INDEX ix_attempt_correlation
            ON processing_attempts (correlation_id)
        """)


def _create_index_if_absent(bind, name: str, ddl: str) -> None:
    exists = bind.execute(sa.text(
        "SELECT 1 FROM pg_indexes WHERE indexname = :name"
    ), {"name": name}).scalar()
    if not exists:
        op.execute(sa.text(ddl))


def downgrade() -> None:
    """Drops the lifecycle, keeps every piece of evidence."""
    bind = op.get_bind()
    if _exists(bind, "processing_attempts"):
        op.drop_table("processing_attempts")
    if _exists(bind, "event_observations"):
        op.drop_table("event_observations")
