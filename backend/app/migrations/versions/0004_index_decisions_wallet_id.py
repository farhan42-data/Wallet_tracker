"""Index decisions.wallet_id so cascade deletes do not full-scan (G2-B).

Revision ID: 0004_index_decisions_wallet
Revises: 0003_resumable_ingestion
Create Date: 2026-08-16

Every foreign key onto `tracked_wallets` is ON DELETE CASCADE. Postgres
must find the referencing rows before it can delete them, and
`decisions.wallet_id` was the only one of the eight without an index — so
deleting a wallet sequentially scanned the whole `decisions` table.

This surfaced as `QueryCanceledError: canceling statement due to statement
timeout` when integration tests removed their fixture wallet, but it is
not a test-only problem: the wallet purge added in G1 would time out the
same way against a production-sized decisions table.

Created CONCURRENTLY so the index build does not lock writes, which means
this revision runs outside a transaction.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004_index_decisions_wallet"
down_revision = "0003_resumable_ingestion"
branch_labels = None
depends_on = None

INDEX_NAME = "ix_decisions_wallet_id"


def upgrade() -> None:
    bind = op.get_bind()
    exists = bind.execute(sa.text(
        "SELECT 1 FROM pg_indexes WHERE indexname = :name"
    ), {"name": INDEX_NAME}).scalar()
    if exists:
        return

    # CONCURRENTLY cannot run inside a transaction block.
    with op.get_context().autocommit_block():
        op.create_index(
            INDEX_NAME, "decisions", ["wallet_id"], postgresql_concurrently=True
        )


def downgrade() -> None:
    bind = op.get_bind()
    exists = bind.execute(sa.text(
        "SELECT 1 FROM pg_indexes WHERE indexname = :name"
    ), {"name": INDEX_NAME}).scalar()
    if not exists:
        return
    with op.get_context().autocommit_block():
        op.drop_index(
            INDEX_NAME, table_name="decisions", postgresql_concurrently=True
        )
