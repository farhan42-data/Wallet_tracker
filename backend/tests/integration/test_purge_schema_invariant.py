"""Purge safety is a SCHEMA invariant, not a migration exit code.

Migration 0012 exists to certify that PURGE_ALL_DATA can complete. An
Alembic run that finishes without raising proves only that Alembic
finished — it does not prove the constraints are in the intended state.
Demonstrated: with the migration mutated to skip a missing constraint,
`alembic upgrade head` reported success while only three of the four
foreign keys onto `decisions` were CASCADE, and a purge of any wallet
with a risk event would still have failed.

So the invariant is asserted against live database metadata.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text

import app.core.database as db_module

pytestmark = pytest.mark.asyncio

#: Every FK onto `decisions`. All must cascade, or a purge stops partway
#: through — after the subscription is dropped and the inbox cancelled.
REQUIRED_CASCADES = {
    "risk_events": "risk_events_decision_id_fkey",
    "paper_orders": "paper_orders_decision_id_fkey",
    "user_positions": "user_positions_decision_id_fkey",
    "trade_intents": "trade_intents_decision_id_fkey",
}


async def _fks_onto_decisions() -> dict:
    async with db_module.async_session_factory() as db:
        rows = (await db.execute(text("""
            -- Cast in SQL: asyncpg returns PostgreSQL "char" as
            -- BYTES (b'c'), so an un-cast comparison against 'c'
            -- fails for a schema that is actually correct.
            SELECT rel.relname, con.conname, con.confdeltype::text
              FROM pg_constraint con
              JOIN pg_class rel ON rel.oid = con.conrelid
              JOIN pg_class cf ON cf.oid = con.confrelid
             WHERE con.contype = 'f' AND cf.relname = 'decisions'
        """))).all()
    return {table: (name, rule) for table, name, rule in rows}


class TestPurgeSchemaInvariant:
    async def test_every_expected_foreign_key_exists(self):
        found = await _fks_onto_decisions()
        missing = set(REQUIRED_CASCADES) - set(found)
        assert not missing, (
            f"foreign key(s) onto decisions are MISSING: {sorted(missing)}. "
            f"Migration 0012 may have skipped them, which would certify "
            f"purge safety it never checked."
        )

    @pytest.mark.parametrize("table", sorted(REQUIRED_CASCADES))
    async def test_the_delete_rule_is_cascade(self, table):
        found = await _fks_onto_decisions()
        assert table in found, f"{table} has no FK onto decisions"
        name, rule = found[table]
        assert rule == "c", (
            f"{name} on {table} is ON DELETE "
            f"{ {'a': 'NO ACTION', 'n': 'SET NULL', 'r': 'RESTRICT'}.get(rule, rule) }"
            f", not CASCADE. A purge of any wallet with rows in {table} "
            f"will fail partway through."
        )

    async def test_no_unexpected_non_cascading_reference(self):
        """A NEW table referencing decisions would break purge silently."""
        found = await _fks_onto_decisions()
        offenders = {
            t: n for t, (n, rule) in found.items() if rule != "c"
        }
        assert not offenders, (
            f"table(s) reference decisions without CASCADE: {offenders}. "
            f"Purge deletes the wallet and relies on cascades; any "
            f"NO ACTION reference blocks it."
        )
