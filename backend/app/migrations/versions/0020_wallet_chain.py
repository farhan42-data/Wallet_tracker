"""Which chain a tracked wallet lives on.

Revision ID: 0020_wallet_chain
Revises: 0019_token_logo_uri
Create Date: 2026-09-10

WHY THIS IS NEEDED THE MOMENT A SECOND CHAIN EXISTS

`tracked_wallets.address` was implicitly a Solana address, because there
was nowhere else for it to be. Switching the deployment to Robinhood
Chain makes that assumption actively dangerous, and in a specific way
worth spelling out.

The EVM listener derives a log filter from an address:

    topic = "0x" + "0" * 24 + address.lower()[2:]

Given a base58 Solana address that produces a well-formed 32-byte topic
made of nonsense. `eth_subscribe` accepts it, the node matches nothing
against it, and the listener reports CONNECTED with zero events —
forever. No error is raised at any point, because nothing is wrong from
the node's perspective. It is precisely the failure this migration
exists to make impossible: a system that looks healthy and is not.

This database has three MONITORING wallets, all base58. Without a column
saying so, every one of them would have been silently converted into a
subscription that can never fire.

STRICTLY ADDITIVE. One column with a server-side default, so existing
rows are correctly labelled SOLANA without a data migration and without
a moment where the column is null.

The default is deliberately SOLANA rather than the newly active chain:
every row that exists when this runs IS a Solana wallet, and defaulting
to the new chain would relabel real history as something it is not.
New rows get their chain from the application, which knows what it just
validated.

ROLLBACK: drops the column. Safe — nothing in the schema depends on it,
and the information is recoverable from the address format itself.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0020_wallet_chain"
down_revision = "0019_token_logo_uri"
branch_labels = None
depends_on = None

TABLE = "tracked_wallets"
COLUMN = "chain"


def _has_column(bind, table: str, column: str) -> bool:
    return bool(bind.execute(
        sa.text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = :t AND column_name = :c"
        ),
        {"t": table, "c": column},
    ).scalar())


def upgrade() -> None:
    bind = op.get_bind()
    if not _has_column(bind, TABLE, "address"):
        return
    if _has_column(bind, TABLE, COLUMN):
        return

    op.add_column(
        TABLE,
        sa.Column(
            COLUMN,
            sa.String(16),
            nullable=False,
            # Server-side, so existing rows are labelled in the same
            # statement that adds the column. An application-side
            # default would leave a window where the value is null and
            # the listener has no way to tell which wallets are safe to
            # subscribe.
            server_default="SOLANA",
        ),
    )

    # The listener asks "which wallets on MY chain are MONITORING?" on
    # every reconciliation pass, so that is the shape of the index.
    op.create_index(
        "ix_tracked_wallets_chain_status",
        TABLE,
        [COLUMN, "status"],
        if_not_exists=True,
    )


def downgrade() -> None:
    bind = op.get_bind()
    if _has_column(bind, TABLE, COLUMN):
        op.drop_index(
            "ix_tracked_wallets_chain_status",
            table_name=TABLE,
            if_exists=True,
        )
        op.drop_column(TABLE, COLUMN)
