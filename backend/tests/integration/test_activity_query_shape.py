"""The activity feed must not pay for work it does not use.

Measured against real Supabase (Tokyo) before this change:

    7 sequential round trips, 550-790 ms each   ->  5.1-12.8 s wall
    python assembly                                    14-48 ms
    json serialization                                  1-4 ms
    server-side execution of the slowest query           0.3 ms

None of the cost was the database's. It was round-trip latency paid
seven times in a row over a link whose floor is ~190 ms, plus 378 KB of
`raw_data` JSONB shipped per page for two fields nobody reads.

These tests pin the SHAPE of the work — how many sequential trips, and
which columns — rather than a wall-clock number, because a timing
assertion against a remote database is a flake generator. Shape is what
actually regressed, and shape is checkable offline.
"""

from __future__ import annotations

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.transaction import WalletTransaction
from app.services.activity import service as activity


class TestTheExpensiveColumnsAreNotFetched:
    """`select(WalletTransaction)` pulled the whole row, `raw_data` and all.

    `raw_data` is the complete Helius payload — ~5 KB per row, 378 KB per
    page — and the feed reads exactly two fields from that table.
    """

    def _loaded_columns(self, stmt) -> set:
        compiled = str(stmt.compile())
        prefix = "wallet_transactions."
        return {
            c.name for c in WalletTransaction.__table__.columns
            if f"{prefix}{c.name}" in compiled
        }

    def test_raw_data_is_never_selected(self):
        cols = self._loaded_columns(activity._txs_stmt(["sig1", "sig2"]))
        assert "raw_data" not in cols, (
            "raw_data is being fetched again — ~5 KB per row of Helius "
            "payload for a feed that reads only value_sol and dex"
        )

    def test_only_the_fields_the_feed_reads_are_selected(self):
        cols = self._loaded_columns(activity._txs_stmt(["sig1"]))
        # `signature` is the dict key; `value_sol` and `dex` are rendered.
        # `id` is unavoidable — SQLAlchemy always loads the primary key.
        assert cols <= {"signature", "value_sol", "dex", "id"}, (
            f"unexpected columns fetched: {sorted(cols)}"
        )

    def test_the_sizing_audit_is_still_fetched_in_full(self):
        """Column-limiting must not quietly drop response fields."""
        from app.models.decision import Decision

        compiled = str(activity._decisions_stmt(["x"]).compile())
        for col in ("source_value_sol", "available_capital_sol",
                    "requested_notional_sol", "approved_notional_sol",
                    "binding_constraint", "sizing_method",
                    "liquidity_quality", "sizing_detail"):
            assert f"decisions.{col}" in compiled, (
                f"decisions.{col} is no longer fetched — the sizing audit "
                f"trail would silently become null in the API response"
            )
        del Decision


class TestRoundTripsAreBounded:
    """Six dependent trips became two waves. No N+1 may creep back."""

    async def test_the_feed_makes_a_bounded_number_of_round_trips(
        self, monkeypatch
    ):
        """Counts statements, and asserts they do not scale with rows.

        An N+1 regression — fetching a decision per signal, say — would
        be invisible in a correctness test and catastrophic on a link
        where each trip costs ~190 ms at best.
        """
        calls = []
        real_execute = AsyncSession.execute

        async def counting_execute(self, statement, *a, **kw):
            calls.append(str(statement).split("\n")[0][:40])
            return await real_execute(self, statement, *a, **kw)

        monkeypatch.setattr(AsyncSession, "execute", counting_execute)

        import app.core.database as dbmod

        async with dbmod.async_session_factory() as db:
            await activity.fetch_activity(db, limit=100)

        # 1 signals query + at most 6 downstream lookups. The downstream
        # count is FIXED: it does not depend on how many signals came
        # back, which is the property that rules out N+1.
        assert len(calls) <= 7, (
            f"{len(calls)} statements issued for one page; the feed should "
            f"need at most 7 regardless of row count:\n  "
            + "\n  ".join(calls)
        )

    async def test_downstream_lookups_do_not_fan_out(self):
        """WITHDRAWN INVARIANT, replaced by its opposite.

        An earlier version of this test asserted the lookups MUST be
        gathered into concurrent waves. That was written when every query
        cost ~581 ms, because the statement cache was disabled by the
        hostname-matching pooler bug. Once the cache worked, the fan-out
        was re-measured (n=20, real database):

            sequential   p50 1942 ms   p95 2449 ms   1 connection
            2-way        p50 2294 ms   p95 2692 ms   2 connections
            3-way        p50 2576 ms   p95 3398 ms   4 connections

        Sequential is FASTER as well as cheaper — prepared statements are
        cached per connection, so spreading queries across pooled
        connections made each warm its own cache. The concurrency was
        fighting the statement cache it was added to compensate for.

        Connections are also a safety boundary: Supabase's session pooler
        admits 15 clients per tenant, and at four connections per request
        the dashboard's 2-second poll saturated it and locked the
        application out for ~10 minutes.

        So the invariant is inverted, deliberately, and recorded here
        rather than quietly deleted.
        """
        import ast
        import inspect

        tree = ast.parse(inspect.getsource(activity))
        attrs = {
            n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)
        }
        assert "gather" not in attrs, (
            "the activity feed gathers queries concurrently again; each "
            "branch costs another Supavisor client slot, and it measured "
            "slower than doing the same work on one warm connection"
        )

    async def test_every_query_runs_on_the_callers_session(self):
        """One request must cost exactly one connection."""
        import ast
        import inspect

        tree = ast.parse(inspect.getsource(activity))
        names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
        assert "async_session_factory" not in names, (
            "the activity service opens sessions of its own, so its "
            "connection cost is not bounded by the route that called it"
        )


class TestPoolerModeIsDecidedByPort:
    """The config bug that cost 391 ms on EVERY query.

    `_is_transaction_pooler` matched any host containing
    `pooler.supabase.com`, so the SESSION pooler on :5432 took the
    transaction-mode branch and had its statement cache disabled.
    Without a statement cache asyncpg re-parses and re-describes every
    statement — extra round trips on the slowest part of the system.

    Measured on one connection, same database, `SELECT 1`:
        transaction-mode settings   p50  581 ms
        session-mode settings       p50  190 ms      3.06x
    """

    @pytest.mark.parametrize("url,expected", [
        # The URL this project actually uses. Session mode.
        ("postgresql+asyncpg://u:p@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres", False),
        # Transaction mode, the only case that needs the workaround.
        ("postgresql+asyncpg://u:p@aws-0-ap-northeast-1.pooler.supabase.com:6543/postgres", True),
        ("postgresql+asyncpg://u:p@localhost:5432/wallet", False),
        ("postgresql+asyncpg://u:p@db.example.com:6543/wallet", True),
    ])
    def test_decided_by_port_not_hostname(self, url, expected):
        from app.core.database import _is_transaction_pooler

        assert _is_transaction_pooler(url) is expected

    def test_a_session_pooler_host_is_not_treated_as_transaction_mode(self):
        """The exact regression: hostname matching cost 391 ms per query."""
        from app.core.database import _is_transaction_pooler

        assert _is_transaction_pooler(
            "postgresql+asyncpg://u:p@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres"
        ) is False, (
            "the session pooler is being treated as transaction mode again; "
            "its statement cache will be disabled and every query pays an "
            "extra parse/describe round trip"
        )

    def test_an_unparseable_port_fails_safe(self):
        """Unknown shape must not break prepared statements."""
        from app.core.database import _is_transaction_pooler

        assert _is_transaction_pooler("postgresql+asyncpg://u:p@host:notaport/db") is True
