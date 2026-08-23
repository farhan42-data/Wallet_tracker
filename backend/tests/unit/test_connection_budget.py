"""The connection budget is a SAFETY boundary, not a tuning parameter.

THE INCIDENT
------------
Supabase's session pooler admits 15 client connections per tenant and
refuses the rest:

    asyncpg.exceptions.InternalServerError: (EMAXCONNSESSION)
    max clients reached in session mode - max clients are limited
    to pool_size: 15

The application was configured at `pool_size=20, max_overflow=10` — a
single process could ask for 30, double the cap. Combined with an
activity endpoint that briefly used four connections per request, the
pooler saturated and refused every new connection for roughly ten
minutes, including the diagnostic queries needed to investigate. The
application locked out its own operators.

Measured on the server during the incident: `max_connections` 60, role
`rolconnlimit` -1, database `datconnlimit` -1. None of those was the
binding limit; the pooler's client cap was.

These tests make the budget checkable instead of a comment someone
raises "just for now".
"""

from __future__ import annotations

import inspect

import pytest

from app.core.config import settings


class TestTheApplicationCannotConsumeTheWholePooler:
    """The invariant. Everything else here supports this one."""

    def test_ceiling_is_strictly_below_pooler_capacity(self):
        ceiling = settings.DATABASE_POOL_SIZE + settings.DATABASE_MAX_OVERFLOW
        assert ceiling < settings.SUPAVISOR_CLIENT_CAPACITY, (
            f"the application may open {ceiling} connections against a "
            f"pooler capacity of {settings.SUPAVISOR_CLIENT_CAPACITY} — it "
            f"can lock itself, and its operators, out"
        )

    def test_meaningful_headroom_is_reserved(self):
        """A ceiling of 14 of 15 is not headroom.

        Migrations, a psql session, a diagnostic script and a second
        process all need slots. Reserve enough that ordinary operational
        access never contends with the running application.
        """
        ceiling = settings.DATABASE_POOL_SIZE + settings.DATABASE_MAX_OVERFLOW
        headroom = settings.SUPAVISOR_CLIENT_CAPACITY - ceiling
        assert headroom >= 5, (
            f"only {headroom} connection(s) reserved outside the "
            f"application; migrations and diagnostics need room"
        )

    def test_the_budget_is_for_ONE_application_process(self):
        """Multiple simultaneous backend instances are NOT supported.

        An earlier version of this test asserted
        `ceiling * 2 <= capacity + 1`, i.e. that two 8-connection
        processes reaching 16 against an observed capacity of 15 was
        acceptable. That is not an invariant, it is a rounding error
        dressed as one, and it hid the real question.

        The real answer is that there is only ever one process:

          * `docker-compose.yml` runs `uvicorn app.main:app` with NO
            `--workers`; the Dockerfile CMD is the same. One process,
            one event loop.
          * `RuntimeServiceManager` is a module-level singleton that
            opens a WebSocket listener and subscribes wallets. A second
            instance would duplicate every subscription.
          * `scripts/gate_h_run.py` REFUSES to start when it finds a
            competing `uvicorn app.main` process, precisely because
            "two listeners make the evidence unattributable".

        So the supported deployment is a single process, and the
        invariant is that a single process cannot exhaust capacity.
        Horizontal scaling would need the listener and the durable
        workers to become leader-elected first; the connection budget is
        not the binding constraint on it, and inventing multi-instance
        headroom here would imply support that does not exist.
        """
        ceiling = settings.DATABASE_POOL_SIZE + settings.DATABASE_MAX_OVERFLOW
        assert ceiling < settings.SUPAVISOR_CLIENT_CAPACITY, (
            "one application process must not be able to exhaust the "
            "pooler's client capacity"
        )

    def test_the_single_process_deployment_is_documented_in_compose(self):
        """If `--workers` ever appears, this budget needs revisiting."""
        import pathlib

        root = pathlib.Path(__file__).resolve().parents[3]
        compose = (root / "docker-compose.yml").read_text()
        assert "--workers" not in compose, (
            "docker-compose now starts multiple uvicorn workers; each "
            "worker gets its own connection pool, so the single-process "
            "budget in core/config.py no longer holds"
        )


class TestOverflowIsDisabled:
    """A ceiling that can be exceeded is not a ceiling."""

    def test_max_overflow_is_zero(self):
        assert settings.DATABASE_MAX_OVERFLOW == 0, (
            "max_overflow lets the pool BURST past pool_size under "
            "contention — exactly the connection storm the budget exists "
            "to prevent"
        )

    def test_a_bounded_wait_is_configured(self):
        """Exhaustion must fail cleanly, not hang forever."""
        assert 0 < settings.DATABASE_POOL_TIMEOUT <= 30, (
            "pool_timeout must bound the wait for a connection so a "
            "saturated pool surfaces as an error rather than a hung request"
        )

    def test_the_engine_actually_applies_the_timeout(self):
        import app.core.database as dbmod

        source = inspect.getsource(dbmod)
        assert source.count("pool_timeout=settings.DATABASE_POOL_TIMEOUT") >= 2, (
            "both engine branches (session pooler and transaction pooler) "
            "must apply the bounded wait"
        )


class TestPoolerModeStillDecidedByPort:
    """Guards the fix that made the statement cache work at all."""

    @pytest.mark.parametrize("url,expected", [
        ("postgresql+asyncpg://u:p@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres", False),
        ("postgresql+asyncpg://u:p@aws-0-ap-northeast-1.pooler.supabase.com:6543/postgres", True),
    ])
    def test_session_vs_transaction(self, url, expected):
        from app.core.database import _is_transaction_pooler

        assert _is_transaction_pooler(url) is expected


class TestActivityUsesOneConnectionPerRequest:
    """The endpoint that caused the saturation.

    It briefly ran two `asyncio.gather` waves of three, each query on
    its own session: four connections per request. At the dashboard's
    2-second poll that alone could approach the pooler's cap.

    Re-measured after the statement-cache fix, the fan-out was not even
    buying latency (n=20, real database):

        sequential   p50 1942 ms   p95 2449 ms   1 connection
        2-way        p50 2294 ms   p95 2692 ms   2 connections
        3-way        p50 2576 ms   p95 3398 ms   4 connections

    Prepared statements are cached per connection, so spreading queries
    across pooled connections made each warm its own cache. The
    concurrency was fighting the statement cache it was added to
    compensate for.
    """

    @staticmethod
    def _code_names(module):
        """Every identifier that appears in ACTUAL CODE, not in prose.

        An earlier version of these tests scanned the module source for
        the substrings "asyncio.gather" and "async_session_factory" and
        failed — on the comments that explain why those were REMOVED.
        Scanning text cannot tell an implementation from its own change
        log, so this walks the AST instead.
        """
        import ast

        tree = ast.parse(inspect.getsource(module))
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                names.add(node.id)
            elif isinstance(node, ast.Attribute):
                names.add(node.attr)
        return names

    def test_no_concurrent_fan_out_remains(self):
        from app.services.activity import service

        names = self._code_names(service)
        assert "gather" not in names, (
            "the activity feed is gathering queries again; each concurrent "
            "branch costs another pooler client slot"
        )

    def test_queries_run_on_the_callers_session(self):
        from app.services.activity import service

        sig = inspect.signature(service._fetch)
        assert "session" in sig.parameters, (
            "_fetch opens its own session again — that is one extra "
            "connection per downstream query"
        )

    def test_the_service_opens_no_sessions_of_its_own(self):
        from app.services.activity import service

        names = self._code_names(service)
        assert "async_session_factory" not in names, (
            "the activity service creates sessions independently of its "
            "caller; its connection cost is then unbounded by the route"
        )


class TestOneOffScriptsCannotReserveAnApplicationPool:
    """13 ad-hoc engines amplified the incident."""

    def test_diagnostic_engine_uses_nullpool(self):
        from sqlalchemy.pool import NullPool

        from app.core.database import diagnostic_engine

        engine = diagnostic_engine()
        assert engine.pool.__class__ is NullPool, (
            "a one-off diagnostic is holding a pooled set of connections"
        )

    def test_the_gate_h_runner_uses_it(self):
        """The one project-owned script that connects to the REMOTE db."""
        import pathlib

        root = pathlib.Path(__file__).resolve().parents[3]
        source = (root / "scripts" / "gate_h_run.py").read_text()

        assert "diagnostic_engine()" in source
        assert "create_async_engine(settings.DATABASE_URL)" not in source, (
            "the Gate H runner builds application-sized pools again; it "
            "waits for a live event and would hold those slots throughout"
        )

    def test_the_test_harness_uses_nullpool(self):
        import pathlib

        root = pathlib.Path(__file__).resolve().parents[1]
        source = (root / "conftest.py").read_text()
        assert "NullPool" in source
