"""Bring an empty local test database to the repository's current schema.

Why this is not simply `alembic upgrade head`:

Migration 0001 says it plainly — "earlier tables were created with
`create_all`, so this revision is written to be idempotent against a
database that already has them". Alembic is therefore NOT the authority
for the base schema in this project; it layers changes on top of a schema
that `Base.metadata` defines. Revision 0002 has no existence guard, so
running the chain against a genuinely empty database fails at
`ALTER TABLE tracked_wallets` — the table nothing ever created.

So the test database is built the same way the real one was:

1. `Base.metadata.create_all()` — the models define the schema.
2. `alembic stamp head` — record that the schema is current, because the
   migrations' changes are already present in the models.

The schema is then verified against what the migration chain claims to
add, so a drift between models and migrations shows up here rather than
as a mystery failure inside a test.
"""

from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from app.models.base import Base  # noqa: E402
import app.models  # noqa: F401,E402  (registers every table on Base)
from tests.database import redact, resolve_test_database_url  # noqa: E402

#: Columns each migration adds. Verified after create_all so a divergence
#: between the models and the migration chain is caught immediately.
EXPECTED_AFTER_MIGRATIONS = {
    "tracked_wallets": ["wallet_type", "history_complete"],
    "backtest_runs": ["initial_capital_sol"],
    "paper_orders": ["correlation_id"],
    "paper_positions": ["correlation_id"],
    "decisions": ["correlation_id"],
    "risk_events": ["correlation_id"],
    "trade_intents": ["correlation_id"],
    "signals": ["correlation_id"],
    "pipeline_traces": [
        "correlation_id", "wall_clock_span_ms", "unaccounted_ms",
        "execution_status", "execution_note",
    ],
}


async def _create_schema(url: str) -> None:
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    finally:
        await engine.dispose()


async def _verify(url: str) -> list:
    from sqlalchemy import text

    problems = []
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            for table, columns in EXPECTED_AFTER_MIGRATIONS.items():
                present = {
                    r[0] for r in (await conn.execute(text(
                        "SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = :t"
                    ), {"t": table})).fetchall()
                }
                if not present:
                    problems.append(f"table {table} missing entirely")
                    continue
                for column in columns:
                    if column not in present:
                        problems.append(f"{table}.{column} missing")
    finally:
        await engine.dispose()
    return problems


def main() -> int:
    url = resolve_test_database_url()          # refuses anything remote
    print(f"bootstrap target: {redact(url)}")

    asyncio.run(_create_schema(url))
    print("schema created from Base.metadata")

    backend = os.path.join(os.path.dirname(__file__), "..", "backend")
    cfg = Config(os.path.join(backend, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(backend, "app/migrations"))
    # env.py reads DATABASE_URL from the environment.
    os.environ["DATABASE_URL"] = url
    command.stamp(cfg, "head")
    print("alembic stamped at head")

    problems = asyncio.run(_verify(url))
    if problems:
        print("SCHEMA VERIFICATION FAILED:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 1
    print(f"schema verified: {len(EXPECTED_AFTER_MIGRATIONS)} tables carry "
          f"every column the migration chain adds")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
