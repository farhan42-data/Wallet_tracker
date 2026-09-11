"""Suite-wide database boundary.

Ordinary tests run against local PostgreSQL, never remote Supabase. This
file is the single place that decides, so no individual test can drift.

Two separate mechanisms keep tests apart and both are required:

- The local database isolates the SUITE from development data, real
  research observations and live Helius data.
- `TestNamespace` isolates each TEST from every other, by giving it its
  own user whose cascade deletes exactly its rows.
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

import app.core.database as db_module
from tests.database import (
    assert_collection_permitted, redact, resolve_test_database_url,
)


def pytest_collection_modifyitems(session, config, items):
    """Enforce the remote boundary at collection time.

    This is the structural half of the safety architecture. The shell
    scripts refuse unsafe combinations too, but a shell check only
    protects people who use the shell — `WALLET_AUTOPILOT_ACCEPTANCE=1
    pytest tests/` would sail straight past it and point the destructive
    integration suite at Supabase. Enforcing here means no invocation can
    bypass the policy.
    """
    import pytest

    try:
        assert_collection_permitted(item.fspath for item in items)
    except Exception as exc:
        raise pytest.UsageError(str(exc))


def pytest_report_header(config):
    """State the target database up front, every run.

    A developer should never have to guess which database a test run just
    wrote to.
    """
    try:
        url = resolve_test_database_url()
    except Exception as exc:  # surfaced properly by the fixture below
        return f"database: UNRESOLVED — {exc}"
    from tests.database import acceptance_mode
    kind = "REMOTE ACCEPTANCE" if acceptance_mode() else "local test instance"
    return f"database: {redact(url)} ({kind})"


@pytest.fixture(scope="session", autouse=True)
def _database_is_local():
    """Fail the whole session loudly if the target is not local.

    Deliberately not a silent redirect: the namespace teardown issues real
    DELETEs, so running it against a managed database could destroy real
    data. Better to stop than to guess.
    """
    resolve_test_database_url()


@pytest.fixture(scope="session", autouse=True)
async def _test_engine(_database_is_local):
    """Point the application's session factory at the local test database.

    The swap is by module attribute rather than by re-import, because
    application code resolves `async_session_factory` through the module
    at call time. An import-time binding would capture the original engine
    and quietly write to the wrong database — the defect class this
    project has already been bitten by once.
    """
    engine = create_async_engine(
        resolve_test_database_url(),
        # A fresh connection per checkout. A shared pool produces
        # "another operation is in progress" when asyncpg reuses a
        # connection that is still busy.
        poolclass=NullPool,
        connect_args={"server_settings": {"jit": "off"}},
    )
    factory = async_sessionmaker(engine, expire_on_commit=False)

    original_engine = db_module.engine
    original_factory = db_module.async_session_factory
    db_module.engine = engine
    db_module.async_session_factory = factory

    yield engine

    db_module.engine = original_engine
    db_module.async_session_factory = original_factory
    await engine.dispose()


@pytest.fixture(autouse=True)
def _pin_active_chain():
    """The suite runs on SOLANA unless a test says otherwise.

    WHY THIS IS NEEDED AT ALL

    `Settings.model_config["env_file"] = ".env"`, so pydantic reads the
    developer's `.env` into `Settings` even under pytest — the
    `load_dotenv` guard in `config.py` only stops those values reaching
    `os.environ`, not `Settings`. Every `.env`-backed setting therefore
    leaks into the suite.

    That was survivable while the leaked values were things like
    `TRADING_ENABLED`, which a handful of tests already pin. It stopped
    being survivable with `ACTIVE_CHAIN`: setting it to ROBINHOOD in a
    local `.env` turned 64 tests red at once, because address
    validation, the provider, the listener and inbox claiming all switch
    together. Wallet fixtures use base58 addresses, so every one was
    rejected with "An EVM address starts with 0x".

    Nothing was wrong with the application. The suite had simply started
    asserting Solana behaviour against an EVM configuration, and which
    chain it tested depended on whose machine it ran on.

    Pinned rather than left to the field default because the default is
    itself readable from `.env`. A test that wants the other chain sets
    `settings.ACTIVE_CHAIN` itself, and this fixture restores it
    afterwards.
    """
    from app.core.config import settings

    previous = getattr(settings, "ACTIVE_CHAIN", "SOLANA")
    settings.ACTIVE_CHAIN = "SOLANA"
    try:
        yield
    finally:
        settings.ACTIVE_CHAIN = previous
