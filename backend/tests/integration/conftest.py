"""Integration test setup.

asyncpg binds a connection to the event loop that created it, so every
test shares one session-scoped loop.

The database engine itself is configured suite-wide in `tests/conftest.py`
— it is deliberately NOT set up here, so unit and integration tests cannot
end up pointing at different databases.
"""

from __future__ import annotations

import asyncio

import pytest


@pytest.fixture(scope="session")
def event_loop():
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()
