"""Source-wallet intelligence must not stay frozen at ingestion.

THE DEFECT

`analyze_wallet` is the only writer of `wallet_trades` and of
`WalletMetrics`, and it was called only from the two historical
ingestion paths. The live pipeline writes raw evidence into
`wallet_transactions` and never reconstructs it, so everything DERIVED
about a source wallet stopped changing the moment it was added.

That was reported as a display bug — "the source P&L never updates" —
but it is not only display. `snapshot_for_wallet` builds the live
decision snapshot from `load_wallet_trades`, so a wallet was scored on
its history as of ingestion for as long as it was tracked.

These tests pin the loop that closes it, against real Postgres.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, update

from app.core import database as db_module
from app.models.transaction import WalletTransaction
from app.models.wallet import (
    TrackedWallet, WalletMetrics, WalletStatus,
)
from app.services.intelligence.refresh import (
    find_stale_wallets, refresh_stale_wallets,
)
from tests.integration.namespace import create_namespace, destroy_namespace


async def _wallet(ns, *, status=WalletStatus.MONITORING, active=True):
    """A tracked wallet with a metrics row, as `POST /api/wallets` makes."""
    wallet_id = uuid.uuid4()
    async with db_module.async_session_factory() as db:
        db.add(TrackedWallet(
            id=wallet_id,
            user_id=ns.user_id,
            address=ns.wallet_address,
            label="refresh-test",
            status=status,
            is_active=active,
        ))
        await db.flush()
        db.add(WalletMetrics(wallet_id=wallet_id))
        await db.commit()
    return wallet_id


async def _set_metrics_updated_at(wallet_id, when):
    async with db_module.async_session_factory() as db:
        await db.execute(
            update(WalletMetrics)
            .where(WalletMetrics.wallet_id == wallet_id)
            .values(updated_at=when)
        )
        await db.commit()


#: Any monotonic value; the tests never read it back.
_SLOT = 300_000_000


async def _add_transaction(ns, wallet_id, *, created_at):
    """Raw evidence, as the live pipeline records it.

    Deliberately NOT a swap. Reconstruction therefore produces no trade
    and no metric changes, which is the case that makes the progress
    test meaningful — see `test_a_refreshed_wallet_stops_being_stale`.
    """
    global _SLOT
    _SLOT += 1
    async with db_module.async_session_factory() as db:
        db.add(WalletTransaction(
            wallet_id=wallet_id,
            wallet_address=ns.wallet_address,
            signature=ns.signature("refresh"),
            slot=_SLOT,
            block_time=created_at,
            created_at=created_at,
        ))
        await db.commit()


async def _stale_ids(limit=10):
    async with db_module.async_session_factory() as db:
        return [w.id for w in await find_stale_wallets(db, limit=limit)]


class TestStalenessDetection:
    """Which wallets need re-analysis, and which must be left alone."""

    async def test_evidence_newer_than_metrics_marks_the_wallet_stale(self):
        """The exact production case: a live trade arrives after ingestion."""
        ns = await create_namespace()
        try:
            wid = await _wallet(ns)
            analysed_at = datetime.now(timezone.utc) - timedelta(hours=2)
            await _set_metrics_updated_at(wid, analysed_at)

            assert wid not in await _stale_ids(), (
                "A wallet with no new evidence must not be re-analysed."
            )

            await _add_transaction(
                ns, wid, created_at=datetime.now(timezone.utc)
            )
            assert wid in await _stale_ids(), (
                "A transaction arrived after the last analysis; the "
                "derived figures are now wrong and must be rebuilt."
            )
        finally:
            await destroy_namespace(ns)

    async def test_evidence_OLDER_than_metrics_is_not_stale(self):
        """Guards against the comparison being inverted."""
        ns = await create_namespace()
        try:
            wid = await _wallet(ns)
            await _add_transaction(
                ns, wid,
                created_at=datetime.now(timezone.utc) - timedelta(hours=3),
            )
            await _set_metrics_updated_at(wid, datetime.now(timezone.utc))
            assert wid not in await _stale_ids()
        finally:
            await destroy_namespace(ns)

    async def test_a_disabled_wallet_is_never_refreshed(self):
        """It produces no new evidence, so re-analysis is pure churn."""
        ns = await create_namespace()
        try:
            wid = await _wallet(ns, status=WalletStatus.DISABLED)
            await _set_metrics_updated_at(
                wid, datetime.now(timezone.utc) - timedelta(hours=2)
            )
            await _add_transaction(
                ns, wid, created_at=datetime.now(timezone.utc)
            )
            assert wid not in await _stale_ids()
        finally:
            await destroy_namespace(ns)

    async def test_an_inactive_wallet_is_never_refreshed(self):
        ns = await create_namespace()
        try:
            wid = await _wallet(ns, active=False)
            await _set_metrics_updated_at(
                wid, datetime.now(timezone.utc) - timedelta(hours=2)
            )
            await _add_transaction(
                ns, wid, created_at=datetime.now(timezone.utc)
            )
            assert wid not in await _stale_ids()
        finally:
            await destroy_namespace(ns)


class TestThePassMakesProgress:
    """The loop must terminate, not rebuild the same rows forever."""

    async def test_a_refreshed_wallet_stops_being_stale(self):
        """THE REGRESSION GUARD.

        `updated_at` carries `onupdate=func.now()`, which fires only when
        an UPDATE is actually emitted — and SQLAlchemy emits none when a
        re-analysis produces identical values, which is the common case
        for a wallet whose new transactions were not swaps. Relying on
        `onupdate` alone would leave the row selected on every tick and
        the pass rebuilding `wallet_trades` forever.

        The wallet here has one non-swap transaction, so the analysis
        genuinely computes nothing new. It must still stop being stale.
        """
        ns = await create_namespace()
        try:
            wid = await _wallet(ns)
            await _set_metrics_updated_at(
                wid, datetime.now(timezone.utc) - timedelta(hours=2)
            )
            await _add_transaction(
                ns, wid, created_at=datetime.now(timezone.utc)
            )
            assert wid in await _stale_ids()

            async with db_module.async_session_factory() as db:
                run = await refresh_stale_wallets(db)
                await db.commit()
            assert run.refreshed >= 1
            assert run.errors == 0, run.notes

            assert wid not in await _stale_ids(), (
                "The wallet is still stale after a successful refresh, "
                "so the pass would rebuild it on every tick forever."
            )
        finally:
            await destroy_namespace(ns)

    async def test_the_pass_is_bounded(self):
        """A backlog is worked through steadily, not all at once."""
        ns = await create_namespace()
        try:
            wid = await _wallet(ns)
            await _set_metrics_updated_at(
                wid, datetime.now(timezone.utc) - timedelta(hours=2)
            )
            await _add_transaction(
                ns, wid, created_at=datetime.now(timezone.utc)
            )
            async with db_module.async_session_factory() as db:
                found = await find_stale_wallets(db, limit=1)
            assert len(found) <= 1
        finally:
            await destroy_namespace(ns)


class TestRefreshIsWiredIntoTheRuntime:
    """A loop nothing starts fixes nothing."""

    def test_the_manager_starts_a_refresher(self):
        import inspect
        from app.services.runtime import manager

        src = inspect.getsource(manager.RuntimeServiceManager.startup)
        assert "WalletIntelligenceRefresher()" in src
        assert "_refresher.start()" in src

    def test_the_manager_stops_it(self):
        import inspect
        from app.services.runtime import manager

        src = inspect.getsource(manager.RuntimeServiceManager.shutdown)
        assert "_refresher.stop()" in src

    def test_its_state_is_reported_in_health(self):
        """An operator must be able to see the loop is not running."""
        from app.services.runtime.manager import RuntimeServiceManager

        health = RuntimeServiceManager().refresher_health()
        assert health["status"] == "NOT_STARTED"
        assert health["running"] is False
        # The consequence must be stated, not left to be inferred.
        assert "skill" in health["detail"].lower()


class TestHealthComponentContract:
    """Every component dict must carry `status`.

    `routes/health.py` classifies components with `v["status"]` to decide
    whether the deployment is DEGRADED. A component dict missing that key
    raises KeyError and returns 500 for the WHOLE endpoint — so the
    monitoring surface goes dark exactly when something is already wrong,
    and the healthcheck a platform restarts on starts failing for a
    reason unrelated to the thing that broke.

    This was a real regression: the refresher was added to the health
    payload with a dict that had no `status`, and `/api/health/detailed`
    began returning 500.
    """

    def test_every_worker_health_dict_declares_a_status(self):
        from app.services.execution.marker import PortfolioMarker
        from app.services.intelligence.refresh import (
            WalletIntelligenceRefresher,
        )

        for cls in (PortfolioMarker, WalletIntelligenceRefresher):
            health = cls().health()
            assert "status" in health, (
                f"{cls.__name__}.health() has no 'status' key; "
                f"routes/health.py will KeyError on it and take the "
                f"entire health endpoint down."
            )
            assert isinstance(health["status"], str)

    def test_manager_health_components_all_declare_a_status(self):
        """The same contract, at the level the route actually reads."""
        from app.services.runtime.manager import RuntimeServiceManager

        for name, value in RuntimeServiceManager().runtime_health().items():
            if isinstance(value, dict):
                assert "status" in value, (
                    f"runtime_manager.health()['{name}'] has no 'status'."
                )
