"""Widen pipeline_traces stage status columns (G2-B Gate I).

Revision ID: 0006_widen_trace_status
Revises: 0005_pipeline_traces
Create Date: 2026-08-16

`0005` created the seven `*_status` columns as VARCHAR(16). The honest
status value for the risk stage is `COMBINED_WITH_DECISION` — 22
characters — because risk is evaluated inside the shared strategy call and
its duration is not independently measurable.

Writing it overflowed the column. Trace persistence is deliberately
wrapped so it can never fail an event, so the insert failed SILENTLY: the
pipeline worked, downstream records were stamped, and the trace row simply
never appeared. Only a test that reads the persisted row back caught it.

Widened to VARCHAR(32).
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006_widen_trace_status"
down_revision = "0005_pipeline_traces"
branch_labels = None
depends_on = None

STAGES = ("fetch", "parse", "decision", "risk", "funding", "execution", "persist")


def upgrade() -> None:
    bind = op.get_bind()
    exists = bind.execute(sa.text(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_name = 'pipeline_traces'"
    )).scalar()
    if not exists:
        return
    for stage in STAGES:
        op.alter_column(
            "pipeline_traces", f"{stage}_status",
            type_=sa.String(32), existing_type=sa.String(16),
            existing_nullable=True,
        )


def downgrade() -> None:
    bind = op.get_bind()
    exists = bind.execute(sa.text(
        "SELECT 1 FROM information_schema.tables "
        "WHERE table_name = 'pipeline_traces'"
    )).scalar()
    if not exists:
        return
    for stage in STAGES:
        op.alter_column(
            "pipeline_traces", f"{stage}_status",
            type_=sa.String(16), existing_type=sa.String(32),
            existing_nullable=True,
        )
