"""Persist WHY a copy was the size it was.

Revision ID: 0014_decision_sizing_record
Revises: 0013_ingestion_jobs
Create Date: 2026-08-20

`decisions` recorded what the strategy concluded — outcome, copy score,
component scores, reasons, risk verdict — and nothing at all about
capital. The size itself only ever reached the database as
`trade_intents.amount_sol`, and a TradeIntent is created **only when the
decision was to trade**. So for every SKIP, the entire sizing story was
lost: how much the source staked, what capital was free, what the
strategy asked for, which limit cut it down, and whether the refusal was
"the wallet is not good enough" or "we could not fund it".

Those are completely different failures with completely different fixes,
and the schema could not tell them apart.

STRICTLY ADDITIVE. Eight nullable columns on one table. No existing
column is altered, no row is rewritten, nothing is backfilled — a NULL
here means "decided before sizing was recorded", which is true and is
the honest value. Rows predating this migration are not retro-explained.

`sizing_detail` is JSONB and holds the full constraint ladder: every cap
that was evaluated, its value, whether its input was available, and
which one bound. It is deliberately the whole ladder rather than just
the binding cap, because "which limits did NOT apply" is half of what an
audit needs — a position capped by TOTAL_EXPOSURE with SOURCE_SIZE
nowhere near binding tells a different story from one where both were
tight.

`liquidity_quality` exists so a reader can never mistake an absent depth
signal for a measured one. The sizer sizes down when depth is unknown
rather than vetoing; that is only safe if the uncertainty travels with
the record instead of being inferred from a number that looks fine.

ROLLBACK: dropping these columns loses the sizing audit trail for
decisions taken while they existed. No evidence is lost — signals,
transactions, intents and orders are untouched.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0014_decision_sizing_record"
down_revision = "0013_ingestion_jobs"
branch_labels = None
depends_on = None


#: (name, type). Every one nullable — see the module docstring.
COLUMNS = (
    # What the source did. The input that the old sizing formula carried
    # in context and never actually read.
    ("source_value_sol", sa.Float()),
    # What we had to work with, after the fee reserve was withheld.
    ("available_capital_sol", sa.Float()),
    # What conviction asked for, before any cap.
    ("requested_notional_sol", sa.Float()),
    # What survived the ladder. 0.0 is a real answer here, distinct from
    # NULL: it means sizing ran and produced nothing.
    ("approved_notional_sol", sa.Float()),
    # Which single constraint decided the number.
    ("binding_constraint", sa.String(48)),
    # Named algorithm, so a future change to sizing is identifiable in
    # historical rows rather than silently reinterpreting them.
    ("sizing_method", sa.String(32)),
    # Was depth measured, or substituted for?
    ("liquidity_quality", sa.String(32)),
    # The complete ladder.
    ("sizing_detail", postgresql.JSONB(astext_type=sa.Text())),
)


INDEX_NAME = "ix_decisions_binding_constraint"


def _columns(bind) -> set:
    """Columns `decisions` actually has right now.

    Guarded rather than assumed, matching 0007. The local bootstrap runs
    `Base.metadata.create_all()` before the migration chain, reproducing
    how the real database was built — so by the time this revision runs,
    the model's columns may already exist and a bare `add_column` raises
    DuplicateColumnError. The chain has to be idempotent against a
    create_all schema or the whole test bootstrap stops working.
    """
    rows = bind.execute(
        sa.text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = 'decisions'"
        )
    ).scalars().all()
    return set(rows)


def upgrade() -> None:
    bind = op.get_bind()
    have = _columns(bind)
    if not have:
        # No `decisions` table at all: this revision has nothing to add,
        # and creating one here would duplicate 0001's authority.
        return

    for name, type_ in COLUMNS:
        if name not in have:
            op.add_column("decisions", sa.Column(name, type_, nullable=True))

    # "Which decisions were refused for capital reasons rather than
    # strategy reasons" is the question this migration exists to make
    # answerable, and it is a filter on this column.
    op.create_index(
        INDEX_NAME,
        "decisions",
        ["binding_constraint"],
        postgresql_where=sa.text("binding_constraint IS NOT NULL"),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="decisions", if_exists=True)
    bind = op.get_bind()
    have = _columns(bind)
    for name, _ in reversed(COLUMNS):
        if name in have:
            op.drop_column("decisions", name)
