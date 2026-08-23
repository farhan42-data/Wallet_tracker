"""One decision per signal, enforced by the database (BLOCKER 5).

Revision ID: 0009_unique_decision_per_signal
Revises: 0008_wallet_scoped_signature
Create Date: 2026-08-20

`persist_decision` documents itself as "Idempotent per signal" and
implements that with

    SELECT ... WHERE signal_id = :id
    if none: INSERT

Unlike `signals` and `trade_intents`, `decisions` carries no idempotency
key and `signal_id` had no unique index, so nothing stopped two
concurrent runs from both observing "none" and both inserting. The
weakest of the three downstream identities was also the only one with no
constraint behind it.

Verified read-only against the production database before writing this
revision: 0 signals have more than one decision, and 0 decisions have a
NULL signal_id, so the constraint holds on existing data. The check is
repeated at upgrade time rather than trusted, because that observation
ages.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0009_unique_decision_per_signal"
down_revision = "0008_wallet_scoped_signature"
branch_labels = None
depends_on = None

INDEX_NAME = "uq_decisions_signal_id"


def upgrade() -> None:
    bind = op.get_bind()

    exists = bind.execute(sa.text(
        "SELECT 1 FROM pg_indexes WHERE indexname = :name"
    ), {"name": INDEX_NAME}).scalar()
    if exists:
        return

    duplicates = bind.execute(sa.text("""
        SELECT count(*) FROM (
            SELECT signal_id FROM decisions
             WHERE signal_id IS NOT NULL
             GROUP BY signal_id HAVING count(*) > 1
        ) d
    """)).scalar() or 0
    if duplicates:
        raise RuntimeError(
            f"{duplicates} signal(s) already have more than one decision. "
            f"These are the rows BLOCKER 5 permitted. Decide which decision "
            f"is canonical and remove the others before applying this "
            f"revision — this migration will not choose for you."
        )

    # UNIQUE INDEX rather than UNIQUE CONSTRAINT so it can be partial:
    # signal_id is nullable, and several NULLs must stay legal.
    op.create_index(
        INDEX_NAME, "decisions", ["signal_id"], unique=True,
        postgresql_where=sa.text("signal_id IS NOT NULL"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    exists = bind.execute(sa.text(
        "SELECT 1 FROM pg_indexes WHERE indexname = :name"
    ), {"name": INDEX_NAME}).scalar()
    if exists:
        op.drop_index(INDEX_NAME, table_name="decisions")
