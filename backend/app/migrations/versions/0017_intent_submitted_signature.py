"""Record the signature BEFORE broadcasting, so a crash cannot double-buy.

Revision ID: 0017_intent_submitted_signature
Revises: 0016_execution_queue
Create Date: 2026-08-21

THE DEFECT

`execution/worker.py` claimed an intent (TXN A), then did quote, build,
sign, simulate, submit and confirm with NO transaction open, then
recorded the outcome (TXN B). Correct in shape — the network must not
run inside a transaction — but the signature existed only as
`LiveAttempt.signature`, in process memory, for the whole of that
window.

`trade_intents` had no column to hold it. So a process killed between
`sendTransaction` returning and TXN B committing left a row in
`SUBMITTING` with no record of what had been sent. 240 seconds later the
lease expired and the claim query's second branch —
`state = 'SUBMITTING' AND lease_expires_at < now()` — legitimately
re-claimed it and broadcast a SECOND buy for the same source trade.

`LiveAttempt.may_retry` returning False once a signature exists is a
real guard and it is not the answer here: it is an in-process object and
cannot survive SIGKILL. The comment on `TradeIntent.execution_mode`
claimed a dying process "leaves a durable row, and the outcome of the
signature it already sent can be established later". That was FALSE as
written — nothing persisted the signature — and this migration is what
makes it true.

WHY THIS IS POSSIBLE AT ALL

A Solana transaction's signature is the ed25519 signature over its
message, and ed25519 is deterministic (RFC 8032). It is therefore fully
known once the transaction is SIGNED and before it is sent. Verified
directly: signing the same message twice yields an identical 88-char
base58 signature.

That is what closes the window. The order becomes:

    sign  ->  extract signature  ->  COMMIT it  ->  simulate  ->  send

so by the time anything can be in flight, the database already knows
what it is. A crash now leaves a row that names its own outstanding
transaction, and `execution/recovery.py` resolves it against the chain.

STRICTLY ADDITIVE. One nullable column and one partial index on a table
holding 13 rows. Existing rows get NULL, which correctly means "no
transaction was ever broadcast for this intent".

ROLLBACK: safe, and re-opens the double-broadcast window. The downgrade
refuses while any intent still has an unresolved signature, because
dropping the column would discard the only record that a transaction is
outstanding.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0017_intent_submitted_signature"
down_revision = "0016_execution_queue"
branch_labels = None
depends_on = None

COLUMN = "submitted_signature"
INDEX_NAME = "ix_trade_intents_submitted_signature"


def _columns(bind, table: str) -> set:
    return set(bind.execute(
        sa.text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = :t"
        ),
        {"t": table},
    ).scalars().all())


def upgrade() -> None:
    bind = op.get_bind()
    have = _columns(bind, "trade_intents")
    if not have:
        return

    if COLUMN not in have:
        op.add_column(
            "trade_intents",
            sa.Column(COLUMN, sa.String(128), nullable=True),
        )

    # Partial: only intents that actually broadcast something are ever
    # looked up this way, and they are a small minority of rows.
    # Recovery asks "which signatures are outstanding?", which is a scan
    # of exactly this set.
    op.create_index(
        INDEX_NAME,
        "trade_intents",
        [COLUMN],
        postgresql_where=sa.text(f"{COLUMN} IS NOT NULL"),
        if_not_exists=True,
    )


def downgrade() -> None:
    """Refuses while a broadcast transaction is still unresolved.

    Dropping this column would discard the only record that a
    transaction is in flight, and the reclaim branch would then be free
    to broadcast it a second time. That is the exact defect this
    revision exists to remove, so the downgrade will not do it silently.
    """
    bind = op.get_bind()
    have = _columns(bind, "trade_intents")

    if COLUMN in have:
        unresolved = bind.execute(sa.text(
            f"SELECT count(*) FROM trade_intents "
            f"WHERE {COLUMN} IS NOT NULL "
            f"AND state IN ('SUBMITTING', 'CONFIRMING')"
        )).scalar() or 0
        if unresolved:
            raise RuntimeError(
                f"Refusing to downgrade: {unresolved} intent(s) have a "
                f"broadcast transaction whose outcome is not yet "
                f"resolved. Dropping {COLUMN} would lose the only record "
                f"that they are in flight and could allow a duplicate "
                f"buy. Let the recovery pass settle them first."
            )

    op.drop_index(INDEX_NAME, table_name="trade_intents", if_exists=True)
    if COLUMN in have:
        op.drop_column("trade_intents", COLUMN)
