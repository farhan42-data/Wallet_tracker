"""Durable ingestion has exactly ONE authority (P0-7 integrity pass).

An independent review found the previous "P0-7 CLOSED" claim was wrong
in four concrete places:

  A  `_states_for()` derived wallet/UI ingestion state from
     `jobs.job_status(f"wallet:{id}")` — a process-local dict.
  B  `GET /{id}/job` returned that same dict, or "IDLE".
  C  `_stop_ingestion()` called `jobs.request_cancel()`, writing into a
     set the ingestion path never read.
  D  One lifecycle step cancelled two different work classes while
     reporting only `cancel_inbox`.

All four were real. These tests hold the corrected boundary: the
DATABASE is the authority, and a process-local registry cannot affect
API state, lifecycle state, scheduling, cancellation or recovery.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

import app.core.database as db_module
from app.core.config import settings
from app.main import app
from app.models.wallet import TrackedWallet, WalletStatus
from app.services.ingestion.queue import request_ingestion
from app.services.wallets.status import (
    INGEST_NEVER_RUN, INGEST_QUEUED, INGEST_RUNNING,
)
from tests.integration.namespace import create_namespace, destroy_namespace

pytestmark = pytest.mark.asyncio


async def _wallet(ns) -> uuid.UUID:
    """Created under the API's tenant, not the namespace user.

    `GET /api/wallets` filters on `SINGLE_TENANT_USER_ID`, so a wallet
    owned by the namespace user is invisible to the route these tests
    exercise. The row is removed explicitly in teardown.
    """
    from app.services.scope import SINGLE_TENANT_USER_ID
    from app.services.runtime import state as runtime_state

    async with db_module.async_session_factory() as db:
        await runtime_state.get_state(db, SINGLE_TENANT_USER_ID)
        w = TrackedWallet(
            user_id=SINGLE_TENANT_USER_ID, address=ns.wallet_address,
            label="auth", status=WalletStatus.INGESTING,
            wallet_type="FIXTURE", is_active=True, history_ingested=False,
            total_transactions=0,
        )
        db.add(w)
        await db.commit()
        return w.id


async def _cleanup_wallet(address: str) -> None:
    async with db_module.async_session_factory() as db:
        await db.execute(text(
            "DELETE FROM ingestion_jobs WHERE wallet_id IN "
            "(SELECT id FROM tracked_wallets WHERE address = :a)"
        ), {"a": address})
        await db.execute(text(
            "DELETE FROM wallet_metrics WHERE wallet_id IN "
            "(SELECT id FROM tracked_wallets WHERE address = :a)"
        ), {"a": address})
        await db.execute(text(
            "DELETE FROM tracked_wallets WHERE address = :a"
        ), {"a": address})
        await db.commit()


async def _job(wid, address, **kw):
    async with db_module.async_session_factory() as db:
        r = await request_ingestion(
            db, wallet_id=wid, wallet_address=address, **kw
        )
        await db.commit()
        return r


async def _set_state(wid, state):
    async with db_module.async_session_factory() as db:
        await db.execute(text(
            "UPDATE ingestion_jobs SET state = :s WHERE wallet_id = :w"
        ), {"s": state, "w": wid})
        await db.commit()


async def _get(path: str):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        return await c.get(path)


def _clear_local_registry():
    """Simulate a process restart: the in-memory registry is empty."""
    from app.services.worker import jobs

    jobs._running.clear()
    jobs._cancelled.clear()


def _poison_local_registry(wid, value="RUNNING"):
    """Put a CONTRADICTORY value in the obsolete registry.

    If anything still reads it, the durable answer will be overridden and
    these tests fail.
    """
    from app.services.worker import jobs

    jobs._running[f"wallet:{wid}"] = value


# ── FINDING A ───────────────────────────────────────────────────────

class TestWalletStateUsesDurableAuthority:
    async def test_durable_pending_survives_an_empty_local_registry(self):
        """A restart must not make queued ingestion vanish from the API."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _job(wid, ns.wallet_address)
            _clear_local_registry()          # the restart

            resp = await _get("/api/wallets")
            row = next(
                w for w in resp.json()["wallets"]
                if w["address"] == ns.wallet_address
            )
            assert row["states"]["ingestion"] == INGEST_QUEUED, (
                f"a durable PENDING job reported "
                f"{row['states']['ingestion']!r} after a restart — the API "
                f"is still reading process-local state"
            )
        finally:
            await _cleanup_wallet(ns.wallet_address)
            await destroy_namespace(ns)

    async def test_processing_is_reported_from_the_database(self):
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _job(wid, ns.wallet_address)
            await _set_state(wid, "PROCESSING")
            _clear_local_registry()

            resp = await _get("/api/wallets")
            row = next(
                w for w in resp.json()["wallets"]
                if w["address"] == ns.wallet_address
            )
            assert row["states"]["ingestion"] == INGEST_RUNNING
        finally:
            await _cleanup_wallet(ns.wallet_address)
            await destroy_namespace(ns)

    async def test_a_stale_local_registry_cannot_override_the_database(self):
        """The decisive one: contradictory local state must be ignored."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            # No durable job at all, but the obsolete registry claims one.
            _poison_local_registry(wid, "RUNNING")
            try:
                resp = await _get("/api/wallets")
                row = next(
                    w for w in resp.json()["wallets"]
                    if w["address"] == ns.wallet_address
                )
                assert row["states"]["ingestion"] != INGEST_RUNNING, (
                    "a process-local registry entry overrode the database; "
                    "wallet state still depends on the obsolete authority"
                )
                assert row["states"]["ingestion"] == INGEST_NEVER_RUN
            finally:
                _clear_local_registry()
        finally:
            await _cleanup_wallet(ns.wallet_address)
            await destroy_namespace(ns)

    async def test_two_independent_contexts_agree(self):
        """Two readers of the same database must not disagree."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _job(wid, ns.wallet_address)

            first = await _get("/api/wallets")
            _clear_local_registry()
            _poison_local_registry(uuid.uuid4(), "RUNNING")
            second = await _get("/api/wallets")
            _clear_local_registry()

            def state(payload):
                return next(
                    w for w in payload.json()["wallets"]
                    if w["address"] == ns.wallet_address
                )["states"]["ingestion"]

            assert state(first) == state(second), (
                "two contexts reading one database returned different "
                "ingestion states"
            )
        finally:
            await _cleanup_wallet(ns.wallet_address)
            await destroy_namespace(ns)


# ── FINDING B ───────────────────────────────────────────────────────

class TestJobEndpointReportsDurableState:
    async def test_no_job(self):
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            body = (await _get(f"/api/wallets/{wid}/job")).json()
            assert body["job_status"] == "NO_JOB"
            assert body["job_id"] is None
        finally:
            await _cleanup_wallet(ns.wallet_address)
            await destroy_namespace(ns)

    @pytest.mark.parametrize("state", [
        "PENDING", "PROCESSING", "RETRYABLE",
        "COMPLETED", "FAILED", "POISONED", "CANCELLED",
    ])
    async def test_every_durable_state_is_reported(self, state):
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _job(wid, ns.wallet_address)
            await _set_state(wid, state)
            _clear_local_registry()

            body = (await _get(f"/api/wallets/{wid}/job")).json()
            assert body["job_status"] == state, (
                f"durable state {state} reported as {body['job_status']!r}"
            )
            assert body["ingestion_state"] == state
            assert body["job_id"] is not None
        finally:
            await _cleanup_wallet(ns.wallet_address)
            await destroy_namespace(ns)

    async def test_a_stale_local_registry_cannot_change_the_answer(self):
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _job(wid, ns.wallet_address)
            _poison_local_registry(wid, "RUNNING")
            try:
                body = (await _get(f"/api/wallets/{wid}/job")).json()
                assert body["job_status"] == "PENDING", (
                    f"the endpoint returned {body['job_status']!r} — it is "
                    f"still reading the obsolete registry"
                )
            finally:
                _clear_local_registry()
        finally:
            await _cleanup_wallet(ns.wallet_address)
            await destroy_namespace(ns)

    async def test_the_endpoint_never_returns_the_old_idle_sentinel(self):
        """`IDLE` was the process-local vocabulary. It must be gone."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            body = (await _get(f"/api/wallets/{wid}/job")).json()
            assert body["job_status"] != "IDLE"
        finally:
            await _cleanup_wallet(ns.wallet_address)
            await destroy_namespace(ns)


# ── FINDING C: structural guard against reintroduction ──────────────
