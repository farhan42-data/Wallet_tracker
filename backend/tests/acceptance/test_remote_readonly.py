"""Read-only acceptance checks for whichever database is configured.

Run against Supabase by `scripts/test-supabase.sh`, and against the local
instance as part of the ordinary suite — the assertions are true of any
correctly-migrated database, so they are meaningful in both places.

**Every statement here is a SELECT.** No INSERT, UPDATE, DELETE or DDL,
and no fixture that creates rows. That is what makes this subset safe to
point at the real environment: the previous default acceptance target
(`TestProvenanceQueries`) creates and deletes records, so calling it
read-only was wrong.

What is worth checking remotely is agreement, not behaviour: does the
deployed schema match the repository, and are the constraints the code
relies on actually present.
"""

from __future__ import annotations

import time

import pytest
from sqlalchemy import text

import app.core.database as db_module

pytestmark = pytest.mark.asyncio

def _repository_head() -> str:
    """The head of the migration scripts in THIS checkout.

    Read from the scripts rather than written here. This was a constant
    "updated when a migration is added", and three migrations were added
    without updating it — so the check compared the database against a
    head the repository had long since left, and failed against every
    correctly migrated database. A value someone must remember to edit
    is a check that eventually tests the wrong thing.
    """
    import os

    from alembic.config import Config
    from alembic.script import ScriptDirectory

    backend = os.path.dirname(os.path.dirname(os.path.dirname(__file__)))
    config = Config(os.path.join(backend, "alembic.ini"))
    config.set_main_option(
        "script_location", os.path.join(backend, "app", "migrations"),
    )
    return ScriptDirectory.from_config(config).get_current_head()


EXPECTED_HEAD = _repository_head()

#: Tables the application cannot function without.
REQUIRED_TABLES = (
    "users", "tracked_wallets", "wallet_transactions", "wallet_trades",
    "signals", "decisions", "risk_events", "trade_intents",
    # The real execution ledger. Added with 0015: without these the
    # system can decide to copy a trade and has nowhere to record
    # that it did.
    "execution_wallets",
    "paper_orders", "paper_positions", "pipeline_traces",
    "system_runtime_state", "audit_logs",
)


class TestSchemaAgreement:
    async def test_database_is_at_the_repository_migration_head(self):
        async with db_module.async_session_factory() as db:
            version = (await db.execute(
                text("SELECT version_num FROM alembic_version")
            )).scalar()
        assert version == EXPECTED_HEAD, (
            f"database is at {version!r}, repository expects {EXPECTED_HEAD!r}"
        )

    async def test_every_required_table_exists(self):
        async with db_module.async_session_factory() as db:
            present = {r[0] for r in (await db.execute(text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = 'public'"
            ))).fetchall()}
        missing = [t for t in REQUIRED_TABLES if t not in present]
        assert not missing, f"missing tables: {missing}"

    async def test_correlation_id_reaches_every_record_type(self):
        """Gate L depends on this column existing on all six tables."""
        async with db_module.async_session_factory() as db:
            rows = {r[0] for r in (await db.execute(text(
                "SELECT table_name FROM information_schema.columns "
                "WHERE column_name = 'correlation_id' AND table_schema = 'public'"
            ))).fetchall()}
        expected = {
            "signals", "decisions", "risk_events", "trade_intents",
            "paper_orders", "paper_positions", "pipeline_traces",
            # The real execution ledger joined the chain in 0015. A live
            # copy trade is only traceable end to end if its execution
            # and position carry the same correlation id as the signal
            # and decision that produced them.
            "executions", "user_positions",
        }
        assert expected <= rows, f"correlation_id missing from {expected - rows}"

    async def test_trace_status_columns_are_wide_enough(self):
        """COMBINED_WITH_DECISION is 22 chars and silently overflowed 16."""
        async with db_module.async_session_factory() as db:
            width = (await db.execute(text(
                "SELECT character_maximum_length FROM information_schema.columns "
                "WHERE table_name = 'pipeline_traces' AND column_name = 'risk_status'"
            ))).scalar()
        assert width is not None and width >= 22, (
            f"risk_status holds {width} chars; COMBINED_WITH_DECISION needs 22"
        )


class TestConstraintsTheCodeReliesOn:
    async def test_cascade_deletes_are_declared(self):
        """Wallet and user removal depend on these being real."""
        async with db_module.async_session_factory() as db:
            rows = (await db.execute(text(
                "SELECT tc.table_name, rc.delete_rule "
                "FROM information_schema.table_constraints tc "
                "JOIN information_schema.referential_constraints rc "
                "  ON tc.constraint_name = rc.constraint_name "
                "JOIN information_schema.constraint_column_usage ccu "
                "  ON ccu.constraint_name = tc.constraint_name "
                "WHERE tc.constraint_type = 'FOREIGN KEY' "
                "  AND ccu.table_name = 'users'"
            ))).fetchall()
        rules = dict(rows)
        assert rules, "no foreign keys onto users were found at all"
        for table in ("tracked_wallets", "decisions", "paper_orders"):
            assert rules.get(table) == "CASCADE", (
                f"{table} -> users is {rules.get(table)!r}, expected CASCADE"
            )

    async def test_correlation_id_is_unique_on_traces(self):
        """One processing run, one trace row."""
        async with db_module.async_session_factory() as db:
            count = (await db.execute(text(
                "SELECT count(*) FROM pg_indexes "
                "WHERE tablename = 'pipeline_traces' AND indexdef LIKE '%UNIQUE%' "
                "  AND indexdef LIKE '%correlation_id%'"
            ))).scalar()
        assert count >= 1, "pipeline_traces.correlation_id is not unique"

    async def test_decisions_wallet_id_is_indexed(self):
        """Migration 0004. Without it a wallet delete full-scans."""
        async with db_module.async_session_factory() as db:
            names = {r[0] for r in (await db.execute(text(
                "SELECT indexname FROM pg_indexes WHERE tablename = 'decisions'"
            ))).fetchall()}
        assert "ix_decisions_wallet_id" in names, sorted(names)


class TestConnectivity:
    async def test_round_trip_is_measurable(self):
        """Reports the RTT that motivated splitting local from remote."""
        async with db_module.async_session_factory() as db:
            await db.execute(text("SELECT 1"))          # warm
            start = time.perf_counter()
            await db.execute(text("SELECT 1"))
            rtt_ms = (time.perf_counter() - start) * 1000
        print(f"\n    measured round trip: {rtt_ms:.3f}ms")
        assert rtt_ms >= 0
