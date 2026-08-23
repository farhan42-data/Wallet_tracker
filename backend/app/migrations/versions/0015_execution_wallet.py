"""Give the system a wallet it can actually trade from.

Revision ID: 0015_execution_wallet
Revises: 0014_decision_sizing_record
Create Date: 2026-08-21

WHAT WAS MISSING

Everything up to `trade_intents` existed and worked: observations,
signals, decisions with a full sizing record, risk verdicts, intents.
What did not exist anywhere in the schema was the answer to "from which
wallet, with what authority, and with what result?".

`user_positions` and `executions` were built for exactly that and had
been carrying zero rows since the project began, because they had no
way to name an execution wallet, no SOL-denominated ledger columns, no
transaction signature for OUR side of the trade, and no mark. The paper
executor therefore grew a parallel pair (`paper_orders`,
`paper_positions`) that had all of it. This revision brings the real
tables up to the simulated ones so the two can be read side by side
rather than one substituting for the other.

THREE ADDITIONS

1. `execution_wallets` — a new table, and a new domain concept. See the
   model docstring for why IDENTITY and SIGNER are separate rows. The
   secret column holds AES-GCM ciphertext only; the wrapping key lives
   in the environment, so a database dump is not a key.

2. `executions` gains route, quote snapshot, priority fee, network,
   attempt number, correlation id and the signing wallet. A fill's
   route cannot be reconstructed after the fact — liquidity moves — so
   it is snapshotted at submission or it is lost.

3. `user_positions` gains the SOL ledger, marks, exit reason, source
   attribution, our own entry/exit signatures, and the signing wallet.

IDEMPOTENCY

`uq_user_pos_source_observation` is a partial unique index on
(user_id, source_wallet_address, source_signature). The PRIMARY
protection against copying one source trade twice remains upstream —
`trade_intents.idempotency_key` is unique on (wallet, signature, side),
so a replayed observation cannot reach execution a second time. This is
a second line at the table that holds money, because a duplicated
position is the failure a user would actually feel. Partial because
existing rows have NULL signatures and must stay legal.

`uq_execution_wallet_active_signer` allows at most one active
DELEGATED_SIGNER per user per network. Two would split the book across
two balances while every P&L figure still reported one portfolio.

STRICTLY ADDITIVE. One new table, two enum types, and nullable columns
on two tables that contain no rows. No existing column is altered and
nothing is backfilled.

ROLLBACK: `downgrade()` drops the added columns and the table. Dropping
`execution_wallets` DESTROYS the encrypted signing keys it holds, which
strands any funds in those wallets. The downgrade therefore refuses
while an active DELEGATED_SIGNER row exists — sweep the funds and
deactivate it first. That refusal is deliberate: a migration that can
silently make money unrecoverable is not one that should run quietly.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0015_execution_wallet"
down_revision = "0014_decision_sizing_record"
branch_labels = None
depends_on = None


EXECUTION_WALLET_KIND = "execution_wallet_kind"
SOLANA_NETWORK = "solana_network"

#: (name, type). Every one nullable — the tables carry no rows, but a
#: NOT NULL would still make this revision unrunnable against any future
#: database that does.
EXECUTION_COLUMNS = (
    ("correlation_id", sa.String(64)),
    ("execution_wallet_id", postgresql.UUID(as_uuid=True)),
    ("route", sa.String(32)),
    ("quote_snapshot", postgresql.JSONB(astext_type=sa.Text())),
    ("priority_fee_lamports", sa.BigInteger()),
    ("network", sa.String(16)),
    ("attempt_no", sa.Integer()),
)

USER_POSITION_COLUMNS = (
    ("correlation_id", sa.String(64)),
    ("execution_wallet_id", postgresql.UUID(as_uuid=True)),
    ("source_wallet_address", sa.String(64)),
    ("source_signature", sa.String(128)),
    ("entry_signature", sa.String(128)),
    ("exit_signature", sa.String(128)),
    ("quantity", sa.Float()),
    ("notional_sol", sa.Float()),
    ("entry_fees_sol", sa.Float()),
    ("exit_fees_sol", sa.Float()),
    ("realized_pnl_sol_total", sa.Float()),
    ("mark_price_sol", sa.Float()),
    ("mark_at", sa.DateTime(timezone=True)),
    ("unrealized_pnl_sol", sa.Float()),
    ("mark_quality", sa.String(24)),
    ("exit_reason", sa.String(48)),
    ("hold_duration_seconds", sa.Integer()),
)


def _columns(bind, table: str) -> set:
    """Columns a table actually has right now.

    Guarded rather than assumed, matching 0007 and 0014. The local
    bootstrap runs `Base.metadata.create_all()` before the migration
    chain, reproducing how the real database was built — so by the time
    this revision runs the model's columns may already exist and a bare
    `add_column` raises DuplicateColumnError.
    """
    rows = bind.execute(
        sa.text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = :t"
        ),
        {"t": table},
    ).scalars().all()
    return set(rows)


def _table_exists(bind, table: str) -> bool:
    return bool(bind.execute(
        sa.text("SELECT to_regclass(:t)"), {"t": f"public.{table}"}
    ).scalar())


def upgrade() -> None:
    bind = op.get_bind()

    # ── 1. execution_wallets ────────────────────────────────────────
    #
    # `create_type=False` on the Enum columns with an explicit
    # `checkfirst` create above: SQLAlchemy would otherwise try to
    # CREATE TYPE a second time when create_all has already made it.
    kind_enum = postgresql.ENUM(
        "PHANTOM_IDENTITY", "DELEGATED_SIGNER",
        name=EXECUTION_WALLET_KIND, create_type=False,
    )
    network_enum = postgresql.ENUM(
        "DEVNET", "MAINNET",
        name=SOLANA_NETWORK, create_type=False,
    )
    kind_enum.create(bind, checkfirst=True)
    network_enum.create(bind, checkfirst=True)

    if not _table_exists(bind, "execution_wallets"):
        op.create_table(
            "execution_wallets",
            sa.Column(
                "id", postgresql.UUID(as_uuid=True), primary_key=True,
            ),
            sa.Column(
                "user_id", postgresql.UUID(as_uuid=True),
                sa.ForeignKey("users.id", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column("address", sa.String(64), nullable=False),
            sa.Column("label", sa.String(128), nullable=True),
            sa.Column("kind", kind_enum, nullable=False),
            sa.Column("network", network_enum, nullable=False),
            sa.Column(
                "is_active", sa.Boolean(), nullable=False,
                server_default=sa.text("true"),
            ),
            # AES-GCM ciphertext. Never plaintext, never returned by an
            # API, never logged. See services/execution/keyvault.py.
            sa.Column("encrypted_secret", sa.Text(), nullable=True),
            sa.Column("key_version", sa.String(32), nullable=True),
            sa.Column(
                "verified_at", sa.DateTime(timezone=True), nullable=True,
            ),
            sa.Column("verification_nonce", sa.String(64), nullable=True),
            sa.Column("last_balance_lamports", sa.BigInteger(), nullable=True),
            sa.Column(
                "last_balance_at", sa.DateTime(timezone=True), nullable=True,
            ),
            sa.Column("last_balance_error", sa.String(512), nullable=True),
            sa.Column(
                "created_at", sa.DateTime(timezone=True),
                server_default=sa.text("now()"), nullable=False,
            ),
            sa.Column(
                "updated_at", sa.DateTime(timezone=True),
                server_default=sa.text("now()"), nullable=False,
            ),
            sa.UniqueConstraint(
                "user_id", "address",
                name="uq_execution_wallet_user_address",
            ),
        )

    # At most one ACTIVE signer per user per network.
    op.create_index(
        "uq_execution_wallet_active_signer",
        "execution_wallets",
        ["user_id", "network"],
        unique=True,
        postgresql_where=sa.text("kind = 'DELEGATED_SIGNER' AND is_active"),
        if_not_exists=True,
    )
    op.create_index(
        "ix_execution_wallets_user_kind",
        "execution_wallets",
        ["user_id", "kind", "is_active"],
        if_not_exists=True,
    )

    # Key material may exist ONLY on a row that is allowed to sign.
    # A Phantom identity row holding ciphertext would be an identity
    # with signing power, which is precisely the confusion the two
    # kinds exist to prevent — so the database refuses it rather than
    # trusting every future writer to remember.
    if not _constraint_exists(
        bind, "execution_wallets",
        "ck_execution_wallets_secret_only_for_signer",
    ):
        op.create_check_constraint(
            "ck_execution_wallets_secret_only_for_signer",
            "execution_wallets",
            "encrypted_secret IS NULL OR kind = 'DELEGATED_SIGNER'",
        )

    # ── 2. executions ───────────────────────────────────────────────
    if _table_exists(bind, "executions"):
        have = _columns(bind, "executions")
        for name, type_ in EXECUTION_COLUMNS:
            if name not in have:
                op.add_column(
                    "executions", sa.Column(name, type_, nullable=True),
                )
        op.create_index(
            "ix_executions_correlation_id", "executions",
            ["correlation_id"], if_not_exists=True,
        )

    # ── 3. user_positions ───────────────────────────────────────────
    if _table_exists(bind, "user_positions"):
        have = _columns(bind, "user_positions")
        for name, type_ in USER_POSITION_COLUMNS:
            if name not in have:
                op.add_column(
                    "user_positions", sa.Column(name, type_, nullable=True),
                )
        op.create_index(
            "ix_user_pos_correlation_id", "user_positions",
            ["correlation_id"], if_not_exists=True,
        )
        op.create_index(
            "ix_user_pos_source_sig", "user_positions",
            ["source_signature"], if_not_exists=True,
        )
        # Second-line idempotency at the table that holds the money.
        op.create_index(
            "uq_user_pos_source_observation",
            "user_positions",
            ["user_id", "source_wallet_address", "source_signature"],
            unique=True,
            postgresql_where=sa.text("source_signature IS NOT NULL"),
            if_not_exists=True,
        )


def _constraint_exists(bind, table: str, name: str) -> bool:
    return bool(bind.execute(
        sa.text(
            "SELECT 1 FROM pg_constraint c "
            "JOIN pg_class t ON t.oid = c.conrelid "
            "WHERE t.relname = :t AND c.conname = :n"
        ),
        {"t": table, "n": name},
    ).scalar())


def downgrade() -> None:
    """Refuses while an active signer holds key material.

    Dropping `execution_wallets` destroys the only copy of every
    delegated secret key. Any SOL held at those addresses becomes
    unrecoverable — not "hard to recover", unrecoverable. A migration
    that can do that silently is a migration that will eventually do it
    by accident, so this one stops and says what to do instead.
    """
    bind = op.get_bind()

    if _table_exists(bind, "execution_wallets"):
        live = bind.execute(sa.text(
            "SELECT count(*) FROM execution_wallets "
            "WHERE kind = 'DELEGATED_SIGNER' AND is_active "
            "AND encrypted_secret IS NOT NULL"
        )).scalar() or 0
        if live:
            raise RuntimeError(
                f"Refusing to downgrade: {live} active delegated signing "
                f"key(s) would be destroyed and any SOL held at those "
                f"addresses would be unrecoverable. Sweep the balances to "
                f"your Phantom wallet and deactivate the signer(s) first, "
                f"then re-run this downgrade."
            )

    if _table_exists(bind, "user_positions"):
        for idx in (
            "uq_user_pos_source_observation",
            "ix_user_pos_source_sig",
            "ix_user_pos_correlation_id",
        ):
            op.drop_index(idx, table_name="user_positions", if_exists=True)
        have = _columns(bind, "user_positions")
        for name, _ in reversed(USER_POSITION_COLUMNS):
            if name in have:
                op.drop_column("user_positions", name)

    if _table_exists(bind, "executions"):
        op.drop_index(
            "ix_executions_correlation_id",
            table_name="executions", if_exists=True,
        )
        have = _columns(bind, "executions")
        for name, _ in reversed(EXECUTION_COLUMNS):
            if name in have:
                op.drop_column("executions", name)

    op.drop_index(
        "ix_execution_wallets_user_kind",
        table_name="execution_wallets", if_exists=True,
    )
    op.drop_index(
        "uq_execution_wallet_active_signer",
        table_name="execution_wallets", if_exists=True,
    )
    op.drop_table("execution_wallets")

    postgresql.ENUM(name=SOLANA_NETWORK).drop(bind, checkfirst=True)
    postgresql.ENUM(name=EXECUTION_WALLET_KIND).drop(bind, checkfirst=True)
