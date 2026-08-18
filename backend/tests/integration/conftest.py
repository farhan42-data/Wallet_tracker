"""Integration test setup.

This file used to redefine the `event_loop` fixture to force every test
onto one loop, because asyncpg binds a connection to the loop that
created it. pytest-asyncio deprecated that override in 0.23 and warned on
every run.

The override turned out to be unnecessary. The suite-wide engine uses
NullPool, so each `async with async_session_factory()` opens and closes
its own connection inside the test that uses it — no connection outlives
the loop that created it, and nothing is shared across loops.
`asyncio_default_fixture_loop_scope = session` in pytest.ini keeps the
session-scoped fixtures on one loop, which is all that was actually
needed.

The database engine is configured suite-wide in `tests/conftest.py` — it
is deliberately NOT set up here, so unit and integration tests cannot end
up pointing at different databases.

"""

from __future__ import annotations
