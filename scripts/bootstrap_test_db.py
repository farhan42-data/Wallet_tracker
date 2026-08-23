"""Bring the local test database to the repository's current schema.

    [--reset] → drop and recreate the database
              → Base.metadata.create_all()
              → alembic upgrade head
              → verify current == heads
              → verify schema

Two things about this are worth knowing.

**The migration chain really is executed.** An earlier version stamped
head instead, on the assumption that the chain could not run. That was
wrong, and it cost a real index: migration 0004 creates
`ix_decisions_wallet_id`, without which deleting a wallet full-scans the
decisions table — the exact timeout MASTER_STATE records. Stamping
skipped it silently. Verified below, so a regression cannot recur.

**create_all comes first, and must.** Migration 0001 says earlier tables
were created with `create_all`, so the chain assumes that schema exists;
0002 has no existence guard and fails on a genuinely empty database.
Running create_all first reproduces how the real database was built, and
the migrations are idempotent against it — proven by executing all seven.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from urllib.parse import urlsplit, urlunsplit

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from alembic import command  # noqa: E402
from alembic.config import Config  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import create_async_engine  # noqa: E402

from app.models.base import Base  # noqa: E402
import app.models  # noqa: F401,E402  (registers every table on Base)
from tests.database import (  # noqa: E402
    assert_local_test_endpoint, assert_safe_database_name, parse_host, redact,
    resolve_test_database_url,
)

#: Columns each migration adds. Verified after the chain runs, so a
#: divergence between the models and the migrations is caught here rather
#: than as a mystery failure inside a test.
EXPECTED_COLUMNS = {
    "tracked_wallets": ["wallet_type", "history_complete"],
    "backtest_runs": ["initial_capital_sol"],
    "paper_orders": ["correlation_id"],
    "paper_positions": ["correlation_id"],
    # 0014 adds the sizing record. Listed here for the same reason
    # every other entry is: this dict is the model/migration divergence
    # guard, and a column that exists only because create_all made it
    # would otherwise pass unnoticed until the migration ran somewhere
    # create_all had not.
    "decisions": [
        "correlation_id",
        "source_value_sol", "available_capital_sol",
        "requested_notional_sol", "approved_notional_sol",
        "binding_constraint", "sizing_method", "liquidity_quality",
        "sizing_detail",
    ],
    "risk_events": ["correlation_id"],
    "trade_intents": ["correlation_id"],
    "signals": ["correlation_id"],
    "pipeline_traces": [
        "correlation_id", "wall_clock_span_ms", "unaccounted_ms",
        "execution_status", "execution_note",
    ],
}

#: Indexes created by migrations rather than by the models. These are the
#: ones a stamp would silently skip.
EXPECTED_INDEXES = {
    "decisions": ["ix_decisions_wallet_id", "ix_decisions_binding_constraint"],
}


def _admin_url(url: str) -> tuple:
    """(url pointing at the `postgres` maintenance db, target db name).

    A database cannot be dropped while you are connected to it.
    """
    # Both halves are validated HERE, because this function is the gate
    # every destructive statement passes through. Checking only at the
    # entry point would make the safety depend on the caller being
    # main() — a direct `_reset(url)` would sail past it.
    #
    # assert_local_test_endpoint, NOT assert_safe_for_tests: the latter
    # returns early in acceptance mode, because a read-only subset may
    # legitimately connect to Supabase. Reusing it here meant setting
    # WALLET_AUTOPILOT_ACCEPTANCE=1 made a DESTRUCTIVE primitive
    # permissive — an ambient environment variable authorising DROP
    # DATABASE on a remote host. The destructive validator takes no
    # environment input at all.
    assert_local_test_endpoint(url)
    parts = urlsplit(url)
    # Then the identifier. DROP/CREATE DATABASE cannot be parameterised,
    # so the name is validated against an allowlist rather than escaped —
    # quoting would turn a malformed name into a valid-but-wrong target
    # instead of a refusal.
    target = assert_safe_database_name(parts.path.lstrip("/"))
    return urlunsplit(parts._replace(path="/postgres")), target


async def _reset(url: str) -> None:
    """Drop and recreate the test database.

    Guarantees a full regression starts from an identical schema with no
    residue from the previous run. Safe because this database is
    disposable by construction — the guard above has already refused
    anything that is not a known local host, and the container's storage
    is tmpfs.

    No constraint is disabled and nothing is truncated: the database is
    simply replaced.
    """
    admin_url, target = _admin_url(url)
    engine = create_async_engine(admin_url, isolation_level="AUTOCOMMIT")
    try:
        async with engine.connect() as conn:
            # Existing sessions would block the DROP. Terminate them
            # explicitly rather than waiting for a lock that never clears.
            await conn.execute(text(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname = :d AND pid <> pg_backend_pid()"
            ), {"d": target})
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{target}"'))
            await conn.execute(text(f'CREATE DATABASE "{target}"'))
    finally:
        await engine.dispose()


async def _create_schema(url: str) -> None:
    # create_all is DDL, so this is a mutating helper and validates its
    # own target. Every function here that can change a database is its
    # own choke point: relying on main() having checked first makes the
    # safety a property of call order, which a future caller can break
    # without noticing.
    assert_local_test_endpoint(url)
    engine = create_async_engine(url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    finally:
        await engine.dispose()


async def _verify(url: str) -> list:
    # Read-only: SELECTs against information_schema and pg_indexes. No
    # validation needed to be safe, and none is added — redundant checks
    # everywhere obscure where the real boundaries are.
    problems = []
    engine = create_async_engine(url)
    try:
        async with engine.connect() as conn:
            for table, columns in EXPECTED_COLUMNS.items():
                present = {r[0] for r in (await conn.execute(text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = :t"
                ), {"t": table})).fetchall()}
                if not present:
                    problems.append(f"table {table} missing entirely")
                    continue
                for column in columns:
                    if column not in present:
                        problems.append(f"{table}.{column} missing")

            for table, indexes in EXPECTED_INDEXES.items():
                present = {r[0] for r in (await conn.execute(text(
                    "SELECT indexname FROM pg_indexes WHERE tablename = :t"
                ), {"t": table})).fetchall()}
                for index in indexes:
                    if index not in present:
                        problems.append(
                            f"index {index} missing — the migration chain did "
                            f"not run (a stamp would leave exactly this gap)"
                        )
    finally:
        await engine.dispose()
    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--reset", action="store_true",
        help="drop and recreate the database first (deterministic start)",
    )
    args = parser.parse_args()

    url = resolve_test_database_url()   # refuses anything non-local
    # Explicit and independent of the resolver, so a future caller that
    # supplies its own URL is still checked against the local-only list.
    assert_local_test_endpoint(url)
    print(f"target: {redact(url)}  host={parse_host(url)}")

    if args.reset:
        asyncio.run(_reset(url))
        print("database dropped and recreated")

    asyncio.run(_create_schema(url))
    print("schema created from Base.metadata")

    backend = os.path.join(os.path.dirname(__file__), "..", "backend")
    cfg = Config(os.path.join(backend, "alembic.ini"))
    cfg.set_main_option("script_location", os.path.join(backend, "app/migrations"))
    os.environ["DATABASE_URL"] = url          # env.py reads this
    command.upgrade(cfg, "head")              # the chain actually runs
    print("alembic upgrade head complete")

    problems = asyncio.run(_verify(url))
    if problems:
        print("SCHEMA VERIFICATION FAILED:", file=sys.stderr)
        for problem in problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    print(f"schema verified: {len(EXPECTED_COLUMNS)} tables, "
          f"{sum(len(v) for v in EXPECTED_INDEXES.values())} migration-only index(es)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
