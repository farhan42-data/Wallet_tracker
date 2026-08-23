"""Database engine and session management.

Supabase's transaction pooler (pgbouncer, port 6543) multiplexes connections
between transactions, which breaks asyncpg's prepared-statement caching —
statement names collide across pooled backends. We detect a pooled DSN and
disable statement caching plus generate unique statement names.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from uuid import uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool  # noqa: F401

from urllib.parse import urlsplit

from app.core.config import settings


#: pgbouncer transaction-mode port. Session mode is 5432.
TRANSACTION_POOLER_PORT = 6543


def _is_transaction_pooler(url: str) -> bool:
    """Is this pgbouncer in TRANSACTION mode? Decided by PORT, not host.

    This used to also return True for any host containing
    `pooler.supabase.com`, which matched the SESSION pooler on :5432 —
    the URL this project actually uses. Session mode gives each client a
    dedicated backend and supports prepared statements normally; the
    branch below then disabled the statement cache anyway, exactly as
    its own comment warns ("This costs extra round trips").

    Measured against the real database, same connection, `SELECT 1`:

        transaction-mode settings   p50  581 ms
        session-mode settings       p50  190 ms      3.06x

    391 ms wasted on EVERY query, because without a statement cache
    asyncpg re-parses and re-describes each statement — extra round
    trips on a link whose one-way cost dominates everything. Across the
    seven queries of one activity page that was ~2.7 s of pure waste.

    Deciding on the port is also what the docstring always claimed, and
    what the `else` branch below already describes correctly.
    """
    parsed = urlsplit(url)
    try:
        return parsed.port == TRANSACTION_POOLER_PORT
    except ValueError:
        # Unparseable port. Fail SAFE, not fast: assuming transaction
        # mode only costs latency, while wrongly assuming session mode
        # would break prepared statements against pgbouncer.
        return True


_url = settings.DATABASE_URL
_pooled = _is_transaction_pooler(_url)

if _pooled:
    # pgbouncer TRANSACTION mode (:6543) multiplexes connections between
    # transactions, so prepared statements must be disabled and uniquely
    # named. This costs extra round trips — prefer the session pooler.
    engine = create_async_engine(
        _url,
        echo=settings.DATABASE_ECHO,
        pool_size=settings.DATABASE_POOL_SIZE,
        max_overflow=settings.DATABASE_MAX_OVERFLOW,
        pool_timeout=settings.DATABASE_POOL_TIMEOUT,
        pool_recycle=300,
        connect_args={
            "statement_cache_size": 0,
            "prepared_statement_cache_size": 0,
            "prepared_statement_name_func": lambda: f"__asyncpg_{uuid4()}__",
            "server_settings": {"jit": "off"},
        },
    )
else:
    # Direct or SESSION pooler (:5432): each client holds its own server
    # connection, so prepared statements work normally. pool_pre_ping is
    # deliberately off — it costs a full round trip on every checkout, which
    # is expensive against a remote region. pool_recycle handles staleness.
    engine = create_async_engine(
        _url,
        pool_size=settings.DATABASE_POOL_SIZE,
        max_overflow=settings.DATABASE_MAX_OVERFLOW,
        # Bounded wait, then a clean failure — never a burst past the
        # ceiling. See the connection-budget note in core/config.py.
        pool_timeout=settings.DATABASE_POOL_TIMEOUT,
        echo=settings.DATABASE_ECHO,
        pool_recycle=1800,
        connect_args={"server_settings": {"jit": "off"}},
    )

async_session_factory = async_sessionmaker(
    engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Yield a database session for dependency injection.

    Always commits an open transaction. Do NOT try to skip the commit based
    on session.dirty/new/deleted — services call flush() internally, which
    clears those collections while leaving the write uncommitted, so such a
    check silently discards writes on session close.
    """
    async with async_session_factory() as session:
        try:
            yield session
            if session.in_transaction():
                await session.commit()
        except Exception:
            await session.rollback()
            raise


async def check_db_health() -> bool:
    """Verify database connectivity."""
    try:
        async with async_session_factory() as session:
            await session.execute(text("SELECT 1"))
        return True
    except Exception:
        return False


async def db_latency_ms() -> float | None:
    """Measure a round-trip query, for the system health page."""
    import time
    try:
        start = time.perf_counter()
        async with async_session_factory() as session:
            await session.execute(text("SELECT 1"))
        return round((time.perf_counter() - start) * 1000, 1)
    except Exception:
        return None


def diagnostic_engine(url: str | None = None):
    """A throwaway engine for ONE-OFF scripts. NullPool, always.

    Diagnostics, probes, benchmarks and migration helpers are short
    lived and issue a handful of queries. They must not reserve an
    application-sized pool to do it.

    That is not hypothetical. Supabase's session pooler admits 15
    clients per tenant; a run of thirteen ad-hoc diagnostic scripts,
    each constructing `create_async_engine(settings.DATABASE_URL)` with
    the default pool and several never calling `dispose()`, saturated
    it alongside the running backend and refused every new connection
    — including the diagnostics needed to see what was wrong.

    `NullPool` holds nothing between checkouts: a connection is opened
    when needed and closed on release, so a script's footprint is what
    it is actually using at that instant and drops to zero the moment
    it stops. For a one-query probe that is one connection, briefly,
    instead of a reserved slice of the tenant's budget.

    Callers must still `await engine.dispose()`; NullPool bounds the
    footprint, it does not excuse leaking the engine.
    """
    from sqlalchemy.pool import NullPool as _NullPool

    return create_async_engine(
        url or settings.DATABASE_URL,
        poolclass=_NullPool,
        connect_args={"server_settings": {"jit": "off"}},
    )
