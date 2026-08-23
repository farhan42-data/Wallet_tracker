"""Purge cannot complete while FKs onto decisions block it (Milestone 6).

Revision ID: 0012_purge_cascade
Revises: 0011_risk_event_idempotency
Create Date: 2026-08-20

`PURGE_ALL_DATA` deletes the wallet row and relies on cascades. Every FK
onto `tracked_wallets` cascades, so `decisions` are removed — but three
tables reference `decisions` with ON DELETE NO ACTION:

    risk_events.decision_id
    paper_orders.decision_id
    user_positions.decision_id

So purging any wallet that ever produced a risk verdict, a paper fill or
a position fails with a ForeignKeyViolationError partway through, after
the subscription has already been dropped and the inbox cancelled. The
operator is left with a half-removed wallet.

This is PRE-EXISTING and was never caught because no purge test created
a risk event. It surfaced in Milestone 6, whose test runs the real
pipeline to `paper_filled` before purging. Reproduced:

    update or delete on table "decisions" violates foreign key
    constraint "risk_events_decision_id_fkey" on table "risk_events"

The same shape is already documented in `tests/integration/namespace.py`,
which avoids it by deleting the USER — `risk_events.user_id` and
`paper_orders.user_id` both cascade from `users`, so those rows go
first. Purge deletes the WALLET, which has no such path.

CASCADE is the domain-correct resolution under the purge contract
already recorded in MASTER_STATE.md (Option A): PURGE_ALL_DATA "erases
the wallet and everything referencing it", and a risk verdict, a paper
order and a position exist only because of the decision that produced
them. REMOVE_FROM_TRACKING is unaffected — it retains everything and
deletes nothing.

`trade_intents.decision_id` already cascades and is left alone.

COMPATIBILITY CONTRACT: all three constraints must exist under the
names below. There is no verified alternate schema shape, so a
missing constraint raises rather than being skipped — a silent skip
would let this revision certify purge safety it never checked.

No data is deleted BY this revision. It changes only what happens when
an operator later runs an explicit, documented, irreversible purge.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0012_purge_cascade"
down_revision = "0011_risk_event_idempotency"
branch_labels = None
depends_on = None

#: (table, constraint, column). Ordered for readability only.
_TARGETS = [
    ("risk_events", "risk_events_decision_id_fkey", "decision_id"),
    ("paper_orders", "paper_orders_decision_id_fkey", "decision_id"),
    ("user_positions", "user_positions_decision_id_fkey", "decision_id"),
]

_DELETE_RULE = sa.text("""
    SELECT con.confdeltype
      FROM pg_constraint con
      JOIN pg_class rel ON rel.oid = con.conrelid
     WHERE con.conname = :name AND rel.relname = :table
""")


def upgrade() -> None:
    bind = op.get_bind()
    for table, constraint, column in _TARGETS:
        rule = bind.execute(
            _DELETE_RULE, {"name": constraint, "table": table}
        ).scalar()

        if rule is None:
            # FAIL LOUDLY. A missing expected constraint means schema
            # drift, an incomplete migration history, or the wrong
            # database — and this revision exists to certify that purge
            # can complete. Skipping would let it report success while
            # leaving the very FK that blocks a purge unexamined.
            raise RuntimeError(
                f"Expected foreign key {constraint!r} on {table!r} was not "
                f"found. This revision certifies that PURGE_ALL_DATA can "
                f"complete, and it cannot do that for a schema it does not "
                f"recognise. Investigate before re-running: the database may "
                f"have drifted, be at an unexpected revision, or not be the "
                f"database you intended."
            )

        if rule == "c":
            continue                      # already CASCADE

        op.drop_constraint(constraint, table, type_="foreignkey")
        op.create_foreign_key(
            constraint, table, "decisions", [column], ["id"],
            ondelete="CASCADE",
        )


def downgrade() -> None:
    bind = op.get_bind()
    for table, constraint, column in _TARGETS:
        rule = bind.execute(
            _DELETE_RULE, {"name": constraint, "table": table}
        ).scalar()
        if rule is None:
            # Downgrade is tolerant where upgrade is not: a constraint
            # already absent is the state downgrade is heading toward,
            # not evidence of drift.
            continue
        op.drop_constraint(constraint, table, type_="foreignkey")
        op.create_foreign_key(
            constraint, table, "decisions", [column], ["id"],
        )
