"""Resumable ingestion state (G2 §4).

Revision ID: 0003_resumable_ingestion
Revises: 0002_wallet_provenance
Create Date: 2026-08-16

Adds:
  - tracked_wallets.ingestion_cursor — the Helius `before` signature after
    the last successfully persisted page. An interrupted ingestion resumes
    from here instead of re-walking the entire history.
  - tracked_wallets.history_complete — true only when pagination genuinely
    exhausted. `history_ingested` was previously set even when the run
    stopped at the max_transactions cap, which marked a partially ingested
    wallet as complete and let it into research.
  - ingestion_started_at / ingestion_completed_at — real timestamps rather
    than an inferred state.

Backfills history_complete from the existing history_ingested flag: those
wallets were reported complete, so the migration does not silently
re-classify them, but any future run records the truth.

Idempotent against a database that already has the columns.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003_resumable_ingestion"
down_revision = "0002_wallet_provenance"
branch_labels = None
depends_on = None

_COLUMNS = {
    "ingestion_cursor": sa.Column("ingestion_cursor", sa.String(128), nullable=True),
    "history_complete": sa.Column(
        "history_complete", sa.Boolean(), nullable=False, server_default=sa.false()
    ),
    "ingestion_started_at": sa.Column(
        "ingestion_started_at", sa.DateTime(timezone=True), nullable=True
    ),
    "ingestion_completed_at": sa.Column(
        "ingestion_completed_at", sa.DateTime(timezone=True), nullable=True
    ),
}


def _existing(bind) -> set:
    rows = bind.execute(sa.text(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = 'tracked_wallets'"
    )).fetchall()
    return {r[0] for r in rows}


def upgrade() -> None:
    bind = op.get_bind()
    have = _existing(bind)

    for name, column in _COLUMNS.items():
        if name not in have:
            op.add_column("tracked_wallets", column)

    # Preserve the existing claim rather than re-deciding it here.
    bind.execute(sa.text(
        "UPDATE tracked_wallets SET history_complete = history_ingested "
        "WHERE history_complete = false AND history_ingested = true"
    ))


def downgrade() -> None:
    bind = op.get_bind()
    have = _existing(bind)
    for name in reversed(list(_COLUMNS)):
        if name in have:
            op.drop_column("tracked_wallets", name)
