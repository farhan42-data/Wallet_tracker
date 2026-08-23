"""P0-7 audit: does adding a wallet actually start ingestion? (REOPENED.)

Milestone 6 fixed `POST /api/wallets` for a NEW wallet and reported P0-7
closed. An independent review found the reactivation branch returns
BEFORE that scheduling logic, so a previously-removed wallet can be
re-added, receive `is_active=True, status=INGESTING`, and have no job
scheduled at all — the exact defect P0-7 existed to remove, surviving in
the one path the fix did not cover.

These tests drive the REAL route and observe real scheduling effects.
They are written to FAIL against the current implementation; that is the
point of the audit.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select, text

import app.core.database as db_module
from app.core.config import settings
from app.main import app
from app.models.wallet import TrackedWallet, WalletStatus
from tests.integration.namespace import unique_solana_address

pytestmark = pytest.mark.asyncio


async def _post(path: str, payload: dict):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        return await c.post(path, json=payload)


async def _delete(path: str):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        return await c.delete(path)


async def _cleanup(address: str) -> None:
    async with db_module.async_session_factory() as db:
        await db.execute(text(
            "DELETE FROM wallet_metrics WHERE wallet_id IN "
            "(SELECT id FROM tracked_wallets WHERE address = :a)"
        ), {"a": address})
        await db.execute(text(
            "DELETE FROM tracked_wallets WHERE address = :a"
        ), {"a": address})
        await db.commit()


async def _wallet_row(address: str) -> dict:
    async with db_module.async_session_factory() as db:
        row = (await db.execute(text(
            "SELECT status::text AS status, is_active, history_ingested, "
            "       last_ingestion_error, ingestion_cursor "
            "  FROM tracked_wallets WHERE address = :a"
        ), {"a": address})).mappings().one_or_none()
    return dict(row) if row else {}


async def _jobs_for(address: str) -> list:
    """Durable ingestion jobs for a wallet. THE evidence.

    This replaces counting calls to `run_wallet_pipeline_job`. Asserting
    that a function was invoked proved only that a task object was
    appended to an in-memory list — the exact thing that a process crash
    erased. A committed row is checkable, survives the process, and is
    what any worker rediscovers.
    """
    async with db_module.async_session_factory() as db:
        rows = (await db.execute(text("""
            SELECT j.id, j.state, j.requested_by, j.attempts
              FROM ingestion_jobs j
              JOIN tracked_wallets w ON w.id = j.wallet_id
             WHERE w.address = :a
             ORDER BY j.created_at
        """), {"a": address})).mappings().all()
    return [dict(r) for r in rows]


@pytest.fixture
def scheduled():
    """Retained so existing call sites read naturally; unused."""
    return []


class TestReactivationSchedulesIngestion:
    """The reported defect, driven through the real API."""

    async def test_reactivated_wallet_schedules_ingestion(
        self, monkeypatch, scheduled
    ):
        """A — with a provider key configured."""
        monkeypatch.setattr(settings, "HELIUS_API_KEY", "key-not-used-here")
        address = unique_solana_address()
        try:
            created = await _post("/api/wallets", {"address": address})
            assert created.status_code == 201, created.text
            jobs_after_create = await _jobs_for(address)
            assert len(jobs_after_create) == 1, (
                f"creation produced no durable ingestion job: "
                f"{jobs_after_create}"
            )
            assert jobs_after_create[0]["requested_by"] == "WALLET_CREATED"

            wallet_id = created.json()["id"]
            removed = await _delete(f"/api/wallets/{wallet_id}")
            assert removed.status_code in (200, 204), removed.text

            again = await _post("/api/wallets", {"address": address})
            assert again.status_code == 201, again.text

            jobs_after = await _jobs_for(address)
            active = [
                j for j in jobs_after
                if j["state"] in ("PENDING", "PROCESSING", "RETRYABLE")
            ]
            assert len(active) == 1, (
                f"re-adding a previously removed wallet produced "
                f"{len(active)} active durable job(s): {jobs_after}. The "
                f"wallet would be labelled INGESTING with no work behind "
                f"it — the exact defect P0-7 exists to remove"
            )
            assert active[0]["requested_by"] == "WALLET_REACTIVATED"
        finally:
            await _cleanup(address)

    async def test_reactivation_response_reports_scheduling_truthfully(
        self, monkeypatch, scheduled
    ):
        monkeypatch.setattr(settings, "HELIUS_API_KEY", "key-not-used-here")
        address = unique_solana_address()
        try:
            created = await _post("/api/wallets", {"address": address})
            wallet_id = created.json()["id"]
            await _delete(f"/api/wallets/{wallet_id}")

            again = await _post("/api/wallets", {"address": address})
            body = again.json()
            assert body.get("ingestion_started") is True, (
                f"the reactivation response reports "
                f"ingestion_started={body.get('ingestion_started')!r} while "
                f"status={body.get('status')!r} — an optimistic label with "
                f"no scheduled work behind it"
            )
        finally:
            await _cleanup(address)

    async def test_reactivation_without_a_provider_key_is_honest(
        self, monkeypatch, scheduled
    ):
        """B — no key means no ingestion; INGESTING would be a lie."""
        monkeypatch.setattr(settings, "HELIUS_API_KEY", "key-not-used-here")
        address = unique_solana_address()
        try:
            created = await _post("/api/wallets", {"address": address})
            wallet_id = created.json()["id"]
            await _delete(f"/api/wallets/{wallet_id}")

            monkeypatch.setattr(settings, "HELIUS_API_KEY", None)
            before = len(await _jobs_for(address))
            again = await _post("/api/wallets", {"address": address})
            body = again.json()

            assert len(await _jobs_for(address)) == before, (
                "an ingestion job was created with no provider key"
            )
            assert body.get("status") != WalletStatus.INGESTING.value, (
                f"a reactivated wallet was labelled "
                f"{body.get('status')!r} with no provider key, so no "
                f"ingestion could possibly run"
            )
            assert body.get("ingestion_started") is False
        finally:
            await _cleanup(address)

    async def test_no_wallet_is_ever_ingesting_without_scheduled_work(
        self, monkeypatch, scheduled
    ):
        """The invariant, stated directly and checked against the DB."""
        monkeypatch.setattr(settings, "HELIUS_API_KEY", "key-not-used-here")
        address = unique_solana_address()
        try:
            created = await _post("/api/wallets", {"address": address})
            wallet_id = created.json()["id"]
            await _delete(f"/api/wallets/{wallet_id}")

            await _post("/api/wallets", {"address": address})
            row = await _wallet_row(address)
            active = [
                j for j in await _jobs_for(address)
                if j["state"] in ("PENDING", "PROCESSING", "RETRYABLE")
            ]

            if row.get("status") == WalletStatus.INGESTING.value:
                assert active, (
                    "the database says INGESTING but no durable job is owed "
                    "work; the status is an optimistic label, not evidence"
                )
        finally:
            await _cleanup(address)


class TestIngestionCancellationIsDurable:
    """Cancellation must change durable state, not a process-local set.

    `request_cancel()` wrote to `_cancelled` and `is_cancelled()` was
    called from nowhere, so removal had no effect on a running
    ingestion and nothing survived a restart. The mechanism is now
    `cancel_jobs_for_wallet`, which moves the job row to CANCELLED.
    """

    async def test_removal_cancels_a_queued_ingestion_job(self, monkeypatch):
        monkeypatch.setattr(settings, "HELIUS_API_KEY", "key-not-used-here")
        address = unique_solana_address()
        try:
            created = await _post("/api/wallets", {"address": address})
            wallet_id = created.json()["id"]
            assert (await _jobs_for(address))[0]["state"] == "PENDING"

            removed = await _delete(f"/api/wallets/{wallet_id}")
            assert removed.status_code in (200, 204), removed.text

            jobs_now = await _jobs_for(address)
            assert jobs_now and jobs_now[0]["state"] == "CANCELLED", (
                f"removal left the ingestion job as {jobs_now}"
            )
        finally:
            await _cleanup(address)

    async def test_a_cancelled_job_is_never_claimed(self, monkeypatch):
        from app.services.ingestion.queue import claim_next_job

        monkeypatch.setattr(settings, "HELIUS_API_KEY", "key-not-used-here")
        address = unique_solana_address()
        try:
            created = await _post("/api/wallets", {"address": address})
            await _delete(f"/api/wallets/{created.json()['id']}")

            async with db_module.async_session_factory() as db:
                claim = await claim_next_job(db, "worker-probe")
                await db.commit()
            assert claim is None or str(claim.wallet_address) != address, (
                "a cancelled ingestion job was claimed by a worker"
            )
        finally:
            await _cleanup(address)

    async def test_the_ingestion_path_has_a_cancellation_checkpoint(self):
        """Responsiveness: pagination must be interruptible."""
        import inspect

        from app.services.ingestion.ingest import ingest_wallet_history

        assert "should_continue" in inspect.signature(
            ingest_wallet_history
        ).parameters, (
            "ingest_wallet_history has no cancellation checkpoint, so a "
            "cancelled job would paginate to completion"
        )
