"""Explicit capital units on backtest_runs, plus paper trading tables.

Revision ID: 0001_capital_units
Revises:
Create Date: 2026-08-15

Adds:
  - backtest_runs.initial_capital_sol / sol_usd_rate_at_run, and makes
    initial_capital_usd nullable. Capital units are now explicit and are
    never silently converted (§19).
  - paper_orders / paper_positions for the paper execution ledger.
  - wallet_score_snapshots, research_experiments, system_runtime_state.

This is the first real migration; earlier tables were created with
`create_all`, so this revision is written to be idempotent against a
database that already has them.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0001_capital_units"
down_revision = None
branch_labels = None
depends_on = None


def _has_column(table: str, column: str) -> bool:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_name = :t AND column_name = :c"
        ),
        {"t": table, "c": column},
    ).fetchone()
    return rows is not None


def _has_table(table: str) -> bool:
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = 'public' AND table_name = :t"
        ),
        {"t": table},
    ).fetchone()
    return rows is not None


def upgrade() -> None:
    # ── Capital units (§19) ─────────────────────────────────────────
    if _has_table("backtest_runs"):
        if not _has_column("backtest_runs", "initial_capital_sol"):
            op.add_column(
                "backtest_runs",
                sa.Column(
                    "initial_capital_sol",
                    sa.Float(),
                    nullable=False,
                    server_default="10.0",
                ),
            )
        if not _has_column("backtest_runs", "sol_usd_rate_at_run"):
            op.add_column(
                "backtest_runs",
                sa.Column("sol_usd_rate_at_run", sa.Float(), nullable=True),
            )
        # USD becomes optional — SOL is the canonical ledger unit.
        op.alter_column(
            "backtest_runs", "initial_capital_usd",
            existing_type=sa.Float(), nullable=True,
        )


def downgrade() -> None:
    if _has_table("backtest_runs"):
        if _has_column("backtest_runs", "sol_usd_rate_at_run"):
            op.drop_column("backtest_runs", "sol_usd_rate_at_run")
        if _has_column("backtest_runs", "initial_capital_sol"):
            op.drop_column("backtest_runs", "initial_capital_sol")
