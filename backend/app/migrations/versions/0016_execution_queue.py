"""Make a trade intent claimable, so real execution can run out of band.

Revision ID: 0016_execution_queue
Revises: 0015_execution_wallet
Create Date: 2026-08-21

THE CONSTRAINT THIS RESOLVES

`inbox/runner.py` runs the whole decision chain inside one transaction
(TXN B) and deliberately keeps every network call outside it. That rule
is load-bearing: the database is ~190 ms away and holding a transaction
open across a provider round trip is how a slow link becomes lock
contention. It is also why paper execution can be inline — it is pure
computation, sub-millisecond, no network.

A real swap is the opposite. Quote, build, sign, simulate, broadcast and
up to 90 seconds of confirmation polling. Running that inside TXN B
would pin a Supabase connection — of eight — for a minute and a half per
trade, and the durable inbox lease is 120 s, so a slow confirmation
would get the observation reclaimed underneath the worker that is
already broadcasting.

So a LIVE intent is committed in state APPROVED and picked up by
`execution/worker.py`. These columns are what make it claimable, using
the same generation-fenced lease `event_observations` already uses —
the same mechanism, not a second one invented for this table.

WHY `execution_mode` IS RECORDED AT CREATION

The worker must not re-derive the mode from current runtime state. An
intent approved while the system was in PAPER could otherwise be claimed
and REALLY executed after an operator switched to LIVE — the decision
and the execution would then describe different systems, and the audit
trail would say a paper decision moved real money. The mode travels with
the intent.

WHY THE UNCONFIRMED CASE NEEDS A DURABLE ROW AT ALL

A broadcast signature whose confirmation times out is UNKNOWN. It may
still land. Without a durable row, a restart loses the fact that a
transaction is outstanding, and the retry path buys the same token
twice. With one, the signature is recorded and its true outcome can be
established later.

STRICTLY ADDITIVE. Nullable columns plus one partial index on a table
holding 13 rows. Nothing is altered or backfilled — NULL
`execution_mode` means "created before live execution existed", and the
claim query requires `= 'LIVE'`, so no existing row is claimable.

ROLLBACK: safe. Dropping these columns removes the queue, not the
intents. Any intent mid-flight would stop being claimable, which is the
correct behaviour for a rollback that removes live execution.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0016_execution_queue"
down_revision = "0015_execution_wallet"
branch_labels = None
depends_on = None


COLUMNS = (
    # Which executor owns this intent. Decided at creation, never
    # re-derived. See the module docstring.
    ("execution_mode", sa.String(16)),
    ("claimed_by", sa.String(128)),
    ("claimed_at", sa.DateTime(timezone=True)),
    # The fence token, mirroring event_observations.claim_generation.
    (
        "claim_generation",
        sa.Integer(),
    ),
    ("lease_expires_at", sa.DateTime(timezone=True)),
    ("attempts", sa.Integer()),
    ("next_attempt_at", sa.DateTime(timezone=True)),
    ("last_error", sa.Text()),
)

#: Counters must never be NULL — `attempts + 1` on a NULL yields NULL,
#: which would silently stop attempt numbering. Defaulted at the column
#: so existing rows get 0 without a backfill statement.
SERVER_DEFAULTS = {
    "claim_generation": sa.text("0"),
    "attempts": sa.text("0"),
}

INDEX_NAME = "ix_trade_intents_claimable"


def _columns(bind, table: str) -> set:
    rows = bind.execute(
        sa.text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = :t"
        ),
        {"t": table},
    ).scalars().all()
    return set(rows)


def upgrade() -> None:
    bind = op.get_bind()
    have = _columns(bind, "trade_intents")
    if not have:
        # No `trade_intents` table: nothing to make claimable, and
        # creating one here would duplicate 0001's authority.
        return

    for name, type_ in COLUMNS:
        if name in have:
            continue
        op.add_column(
            "trade_intents",
            sa.Column(
                name, type_, nullable=True,
                server_default=SERVER_DEFAULTS.get(name),
            ),
        )

    # The claim query's access path. Partial, because the overwhelming
    # majority of rows are terminal and can never be claimed again —
    # indexing them would grow the index without ever being read.
    op.create_index(
        INDEX_NAME,
        "trade_intents",
        ["next_attempt_at"],
        postgresql_where=sa.text(
            "execution_mode = 'LIVE' "
            "AND state IN ('APPROVED', 'SUBMITTING', 'CONFIRMING')"
        ),
        if_not_exists=True,
    )


def downgrade() -> None:
    op.drop_index(INDEX_NAME, table_name="trade_intents", if_exists=True)
    bind = op.get_bind()
    have = _columns(bind, "trade_intents")
    for name, _ in reversed(COLUMNS):
        if name in have:
            op.drop_column("trade_intents", name)
