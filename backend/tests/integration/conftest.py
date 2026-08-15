"""Integration test setup.

These tests talk to the real database. Two constraints shape this file:

1. asyncpg binds a connection to the event loop that created it, so all
   tests share one session-scoped loop.
2. A shared connection pool produces "another operation is in progress"
   when a connection is reused while still busy. Tests therefore use their
   own NullPool engine — a fresh connection per checkout — rather than the
   application pool.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from app.core.config import settings
import app.core.database as db_module


@pytest.fixture(scope="session")
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture(scope="session", autouse=True)
async def _test_engine():
    """Swap in a NullPool engine for the duration of the test session."""
    engine = create_async_engine(
        settings.DATABASE_URL,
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
