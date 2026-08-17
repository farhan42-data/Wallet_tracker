"""Per-stage notes and a separate wall-clock span (G2-B Gates I and L).

Revision ID: 0007_trace_notes
Revises: 0006_widen_trace_status
Create Date: 2026-08-16

Adds:
  - pipeline_traces.wall_clock_span_ms — the wall-clock span, stored
    SEPARATELY from end_to_end_ms, which is a monotonic duration. Mixing
    the two domains in arithmetic is wrong even when the numbers look
    plausible: unaccounted_ms subtracts monotonic stage durations, so its
    minuend must also be monotonic.
  - pipeline_traces.<stage>_note — why a stage was skipped, combined with
    another, or failed, so the API can explain a null instead of showing
    a bare zero.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007_trace_notes"
down_revision = "0006_widen_trace_status"
branch_labels = None
depends_on = None

STAGES = ("fetch", "parse", "decision", "risk", "funding", "execution", "persist")


def _columns(bind) -> set:
    rows = bind.execute(sa.text(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = 'pipeline_traces'"
    )).fetchall()
    return {r[0] for r in rows}


def upgrade() -> None:
    bind = op.get_bind()
    have = _columns(bind)
    if not have:
        return
    if "wall_clock_span_ms" not in have:
        op.add_column(
            "pipeline_traces",
            sa.Column("wall_clock_span_ms", sa.Float(), nullable=True),
        )
    for stage in STAGES:
        col = f"{stage}_note"
        if col not in have:
            op.add_column(
                "pipeline_traces", sa.Column(col, sa.String(512), nullable=True)
            )


def downgrade() -> None:
    bind = op.get_bind()
    have = _columns(bind)
    for stage in STAGES:
        if f"{stage}_note" in have:
            op.drop_column("pipeline_traces", f"{stage}_note")
    if "wall_clock_span_ms" in have:
        op.drop_column("pipeline_traces", "wall_clock_span_ms")
