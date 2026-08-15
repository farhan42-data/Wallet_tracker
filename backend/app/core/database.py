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

from app.core.config import settings


def _is_transaction_pooler(url: str) -> bool:
    """Supabase transaction pooler runs on :6543 via pgbouncer."""
    return ":6543" in url or "pooler.supabase.com" in url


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
