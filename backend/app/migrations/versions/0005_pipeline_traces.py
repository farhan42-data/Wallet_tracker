"""Pipeline traces and correlation ids (G2-B Gates I and L).

Revision ID: 0005_pipeline_traces
Revises: 0004_index_decisions_wallet
Create Date: 2026-08-16

Adds:
  - pipeline_traces: one row per processing run of one source event, keyed
    by the canonical correlation_id, holding real per-stage timestamps.
    Stage latency was previously unmeasurable — the analytics endpoint
    reported nulls for every stage except detection because no stage
    boundaries were ever recorded.
  - correlation_id on signals, decisions, risk_events, trade_intents,
    paper_orders and paper_positions, so a trace joins to what it produced.

Indexes cover correlation_id (the primary lookup), source_signature (to
find every processing run of one transaction) and event_received_at (for
time-ranged latency queries).

All columns are nullable: existing rows predate tracing and must not be
back-filled with invented values.

Idempotent against a database that already has them.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005_pipeline_traces"
down_revision = "0004_index_decisions_wallet"
branch_labels = None
depends_on = None

CORRELATED_TABLES = (
    "signals",
    "decisions",
    "risk_events",
    "trade_intents",
    "paper_orders",
    "paper_positions",
)

STAGES = ("fetch", "parse", "decision", "risk", "funding", "execution", "persist")


def _has_table(bind, name: str) -> bool:
    return bool(bind.execute(sa.text(
        "SELECT 1 FROM information_schema.tables WHERE table_name = :n"
    ), {"n": name}).scalar())


def _columns(bind, table: str) -> set:
    rows = bind.execute(sa.text(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = :t"
    ), {"t": table}).fetchall()
    return {r[0] for r in rows}


def upgrade() -> None:
    bind = op.get_bind()

    if not _has_table(bind, "pipeline_traces"):
        cols = [
            sa.Column("id", sa.dialects.postgresql.UUID(as_uuid=True),
                      primary_key=True,
                      server_default=sa.text("gen_random_uuid()")),
            sa.Column("correlation_id", sa.String(64), nullable=False),
            sa.Column("source_signature", sa.String(128), nullable=True),
            sa.Column("wallet_address", sa.String(64), nullable=True),
            sa.Column("event_source", sa.String(24), nullable=False,
                      server_default="UNKNOWN"),
            sa.Column("event_received_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("outcome_stage", sa.String(32), nullable=True),
            sa.Column("end_to_end_ms", sa.Float(), nullable=True),
            sa.Column("unaccounted_ms", sa.Float(), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True),
                      server_default=sa.func.now(), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True),
                      server_default=sa.func.now(), nullable=False),
        ]
        for stage in STAGES:
            cols.extend([
                sa.Column(f"{stage}_started_at", sa.DateTime(timezone=True), nullable=True),
                sa.Column(f"{stage}_completed_at", sa.DateTime(timezone=True), nullable=True),
                sa.Column(f"{stage}_ms", sa.Float(), nullable=True),
                sa.Column(f"{stage}_status", sa.String(16), nullable=True),
            ])
        op.create_table("pipeline_traces", *cols)
        op.create_unique_constraint(
            "uq_pipeline_traces_correlation", "pipeline_traces", ["correlation_id"]
        )
        op.create_index(
            "ix_pipeline_traces_received", "pipeline_traces", ["event_received_at"]
        )
        op.create_index(
            "ix_pipeline_traces_signature", "pipeline_traces", ["source_signature"]
        )

    # correlation_id on every table an event produces.
    for table in CORRELATED_TABLES:
        if not _has_table(bind, table):
            continue
        if "correlation_id" in _columns(bind, table):
            continue
        op.add_column(table, sa.Column("correlation_id", sa.String(64), nullable=True))
        op.create_index(
            f"ix_{table}_correlation_id", table, ["correlation_id"]
        )


def downgrade() -> None:
    bind = op.get_bind()
    for table in CORRELATED_TABLES:
        if _has_table(bind, table) and "correlation_id" in _columns(bind, table):
            op.drop_index(f"ix_{table}_correlation_id", table_name=table)
            op.drop_column(table, "correlation_id")
    if _has_table(bind, "pipeline_traces"):
        op.drop_table("pipeline_traces")
