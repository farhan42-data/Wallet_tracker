"""Transaction identity is (wallet_id, signature), not signature (BLOCKER 3).

Revision ID: 0008_wallet_scoped_signature
Revises: 0007_trace_notes
Create Date: 2026-08-20

`wallet_transactions.signature` was globally UNIQUE. One Solana
transaction can involve more than one tracked wallet, which is routine on
pump.fun — the same swap is observable from both sides of a trade we
follow. The first wallet's observation was persisted and the second was
rejected by the constraint, reported as a duplicate, and discarded. The
attribution was lost with no error and no counter.

Identity is therefore the OBSERVATION — one row per (wallet, signature) —
not the chain transaction.

The safest available design would be full normalisation: a canonical
`chain_transactions` row with N `wallet_transaction_observations`
hanging off it. That is the correct end state and is NOT what this
revision does, because it would rewrite ingestion, analytics,
reconstruction and every query that reads `wallet_transactions`
directly. This revision establishes the correct IDENTITY, which is the
part that silently destroys data today; the shared columns of a
co-observed transaction stay duplicated across observation rows until
normalisation happens.

Data safety: no existing row can violate the new constraint. The old
constraint was strictly stronger — globally unique implies unique per
wallet — so the pair constraint is satisfied by construction and this
revision cannot fail on existing data. Nothing is deleted or rewritten.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008_wallet_scoped_signature"
down_revision = "0007_trace_notes"
branch_labels = None
depends_on = None

TABLE = "wallet_transactions"
NEW_CONSTRAINT = "uq_wallet_tx_wallet_signature"

#: Any UNIQUE constraint whose column list is exactly (signature). Found
#: by shape rather than by name: the name is assigned by whichever tool
#: created the table, so `wallet_transactions_signature_key` from
#: `create_all` and a hand-named constraint must both be caught.
_SOLE_SIGNATURE_UNIQUES = sa.text("""
    SELECT con.conname
      FROM pg_constraint con
      JOIN pg_class rel ON rel.oid = con.conrelid
      JOIN pg_namespace ns ON ns.oid = rel.relnamespace
     WHERE rel.relname = :table
       AND ns.nspname = current_schema()
       AND con.contype = 'u'
       AND (
             SELECT array_agg(att.attname::text ORDER BY att.attname)
               FROM unnest(con.conkey) AS k(attnum)
               JOIN pg_attribute att
                 ON att.attrelid = con.conrelid AND att.attnum = k.attnum
           ) = ARRAY['signature']
""")

_CONSTRAINT_EXISTS = sa.text("""
    SELECT 1
      FROM pg_constraint con
      JOIN pg_class rel ON rel.oid = con.conrelid
      JOIN pg_namespace ns ON ns.oid = rel.relnamespace
     WHERE rel.relname = :table
       AND ns.nspname = current_schema()
       AND con.conname = :name
""")


def upgrade() -> None:
    bind = op.get_bind()

    exists = bind.execute(
        _CONSTRAINT_EXISTS, {"table": TABLE, "name": NEW_CONSTRAINT}
    ).scalar()
    if not exists:
        op.create_unique_constraint(
            NEW_CONSTRAINT, TABLE, ["wallet_id", "signature"]
        )

    # Dropped only AFTER the replacement exists, so there is no window in
    # which the table has no uniqueness guarantee at all.
    for (name,) in bind.execute(_SOLE_SIGNATURE_UNIQUES, {"table": TABLE}):
        op.drop_constraint(name, TABLE, type_="unique")


def downgrade() -> None:
    """Refuses when the data has outgrown the old constraint.

    Restoring a global UNIQUE would fail on any co-observed transaction —
    exactly the rows this revision exists to permit. Failing with an
    explanation beats failing with a constraint violation.
    """
    bind = op.get_bind()

    conflicts = bind.execute(sa.text(f"""
        SELECT count(*) FROM (
            SELECT signature FROM {TABLE}
             GROUP BY signature HAVING count(*) > 1
        ) dupes
    """)).scalar() or 0
    if conflicts:
        raise RuntimeError(
            f"Cannot restore the global UNIQUE on {TABLE}.signature: "
            f"{conflicts} signature(s) are observed by more than one "
            f"tracked wallet. Downgrading would require deleting real "
            f"wallet attributions; decide which to keep explicitly."
        )

    op.create_unique_constraint(
        f"{TABLE}_signature_key", TABLE, ["signature"]
    )
    exists = bind.execute(
        _CONSTRAINT_EXISTS, {"table": TABLE, "name": NEW_CONSTRAINT}
    ).scalar()
    if exists:
        op.drop_constraint(NEW_CONSTRAINT, TABLE, type_="unique")
