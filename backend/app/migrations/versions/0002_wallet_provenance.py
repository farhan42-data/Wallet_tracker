"""Wallet provenance and ingestion error reporting (G1).

Revision ID: 0002_wallet_provenance
Revises: 0001_capital_units
Create Date: 2026-08-16

Adds:
  - tracked_wallets.wallet_type — provenance (REAL / FIXTURE / SYNTHETIC /
    DEMO). Fixtures seeded for tests are not research evidence and must
    never inflate a sample size. NULL means "never classified" and is
    resolved structurally at read time, so this column is additive and
    safe against an unclassified row.
  - tracked_wallets.last_ingestion_error — so the UI can report FAILED
    with a reason rather than an ambiguous "not running".

Also backfills wallet_type for existing rows using the same structural
rule the application uses: a Solana public key is base58 and decodes to
exactly 32 bytes. Addresses that cannot be keys are marked SYNTHETIC.

Written to be idempotent against a database that already has the columns.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_wallet_provenance"
down_revision = "0001_capital_units"
branch_labels = None
depends_on = None

_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def _decoded_length(address: str):
    """Byte length of a base58 string, or None if not base58."""
    if not address:
        return None
    n = 0
    for ch in address:
        if ch not in _BASE58:
            return None
        n = n * 58 + _BASE58.index(ch)
    leading = len(address) - len(address.lstrip("1"))
    return leading + (n.bit_length() + 7) // 8


def _existing_columns(bind) -> set:
    rows = bind.execute(sa.text(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_name = 'tracked_wallets'"
    )).fetchall()
    return {r[0] for r in rows}


def upgrade() -> None:
    bind = op.get_bind()
    cols = _existing_columns(bind)

    if "wallet_type" not in cols:
        op.add_column(
            "tracked_wallets",
            sa.Column("wallet_type", sa.String(16), nullable=True),
        )
    if "last_ingestion_error" not in cols:
        op.add_column(
            "tracked_wallets",
            sa.Column("last_ingestion_error", sa.String(512), nullable=True),
        )

    # Backfill provenance structurally — never by name matching.
    rows = bind.execute(sa.text(
        "SELECT id, address FROM tracked_wallets WHERE wallet_type IS NULL"
    )).fetchall()
    for wallet_id, address in rows:
        kind = "REAL" if _decoded_length(address) == 32 else "SYNTHETIC"
        bind.execute(
            sa.text(
                "UPDATE tracked_wallets SET wallet_type = :kind WHERE id = :id"
            ),
            {"kind": kind, "id": wallet_id},
        )


def downgrade() -> None:
    bind = op.get_bind()
    cols = _existing_columns(bind)
    if "last_ingestion_error" in cols:
        op.drop_column("tracked_wallets", "last_ingestion_error")
    if "wallet_type" in cols:
        op.drop_column("tracked_wallets", "wallet_type")
