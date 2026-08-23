"""Widen `mark_quality` so the marker can record why a mark is missing.

Revision ID: 0018_widen_mark_quality
Revises: 0017_intent_submitted_signature
Create Date: 2026-08-22

THE DEFECT, OBSERVED AT RUNTIME

`execution/marker.py` defines four mark-quality values. Three fit the
column. One does not:

    ROUTER_EXIT_QUOTE           17
    UNKNOWN_NO_ROUTE            16
    UNKNOWN_NO_QUANTITY         19
    UNKNOWN_ROUTER_UNAVAILABLE  26   <-- column was String(24)

`UNKNOWN_ROUTER_UNAVAILABLE` is the value written when the quote router
cannot be reached — which is the common case on a machine with no
outbound route to Jupiter, and the case every open position hit. So the
UPDATE failed with

    asyncpg.exceptions.StringDataRightTruncationError:
    value too long for type character varying(24)

and it failed for the WHOLE PASS, not one row: the marker writes marks
for every open position in one transaction, so a single overlong value
rolled back the marks for all of them. Observed on startup with 13 open
positions, `portfolio_marker.errors = 1` and `positions_marked = 0` on
every cycle since.

The consequence is confined but real. Marks are reporting only — no
trading decision reads one, which is why the marker's own health detail
says a failure here cannot affect what the system trades — but it means
`mark_price_sol`, `mark_at` and `unrealized_pnl_sol` stayed NULL on
every open position, so the dashboard could not show the current state
of anything the system holds.

WHY WIDEN THE COLUMN RATHER THAN SHORTEN THE CONSTANT

The constant is the honest name for the condition, it is persisted, and
it is displayed. Renaming it to fit a column would make the schema
dictate vocabulary, and the next accurate-but-long value would hit the
same wall. 32 leaves room for one and is still narrow enough to stay a
label rather than a free-text field.

STRICTLY ADDITIVE AND NON-DESTRUCTIVE. Widening a varchar is a metadata
change in PostgreSQL: no table rewrite, no row is read, and no existing
value can fail to fit. Two tables carry the column — `paper_positions`
(17 rows) and `user_positions` (0 rows).

ROLLBACK: narrowing back to 24 would truncate, so the downgrade refuses
while any row holds a value that would not survive it.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0018_widen_mark_quality"
down_revision = "0017_intent_submitted_signature"
branch_labels = None
depends_on = None

COLUMN = "mark_quality"
TABLES = ("paper_positions", "user_positions")

OLD_WIDTH = 24
NEW_WIDTH = 32


def _has_column(bind, table: str) -> bool:
    return bool(bind.execute(
        sa.text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = :t AND column_name = :c"
        ),
        {"t": table, "c": COLUMN},
    ).scalar())


def upgrade() -> None:
    bind = op.get_bind()
    for table in TABLES:
        if not _has_column(bind, table):
            continue
        op.alter_column(
            table,
            COLUMN,
            existing_type=sa.String(OLD_WIDTH),
            type_=sa.String(NEW_WIDTH),
            existing_nullable=True,
        )


def downgrade() -> None:
    """Refuses while any stored value would not fit in the old width.

    Narrowing a varchar in PostgreSQL is checked against existing data,
    so this would fail at the ALTER anyway. Refusing first turns an
    opaque driver error into a statement of what is in the way.
    """
    bind = op.get_bind()

    for table in TABLES:
        if not _has_column(bind, table):
            continue

        too_long = bind.execute(sa.text(
            f"SELECT count(*) FROM {table} "
            f"WHERE {COLUMN} IS NOT NULL "
            f"AND length({COLUMN}) > {OLD_WIDTH}"
        )).scalar()

        if too_long:
            raise RuntimeError(
                f"{too_long} row(s) in {table} hold a {COLUMN} longer "
                f"than {OLD_WIDTH} characters. Narrowing the column "
                f"would truncate them. Clear or rewrite those values "
                f"before downgrading."
            )

    for table in TABLES:
        if not _has_column(bind, table):
            continue
        op.alter_column(
            table,
            COLUMN,
            existing_type=sa.String(NEW_WIDTH),
            type_=sa.String(OLD_WIDTH),
            existing_nullable=True,
        )
