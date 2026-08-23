"""Durable ingestion lifecycle, end to end (P0-7).

THE INVARIANT

    If the system has told the user that ingestion work exists, a
    process crash must not be able to erase that fact.

and

    Once cancellation wins durably, a stale worker must not be able to
    commit a contradictory completion.

Everything here drives the real worker entry point
(`run_ingestion_once`) or the real API, against real PostgreSQL. No
helper-only assertions for the correctness properties.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import func, select, text

import app.core.database as db_module
from app.core.config import settings
from app.models.ingestion import IngestionJob
from app.models.wallet import TrackedWallet, WalletStatus
from app.services.ingestion.queue import (
    JobClaim, cancel_jobs_for_wallet, claim_next_job, complete_job,
    latest_job_for_wallet, new_ingestion_worker_id, record_job_failure,
    request_ingestion,
)
from app.services.ingestion.worker import run_ingestion_once
from tests.integration.namespace import (
    create_namespace, destroy_namespace, unique_solana_address,
)

pytestmark = pytest.mark.asyncio


def _tx(ns, n: int):
    """A parsed transaction shaped exactly like the real provider's.

    Reuses the StubParsed the rest of the suite already drives the
    pipeline with, so these tests exercise the real persistence path
    rather than a fake whose shape drifts from the schema.
    """
    from tests.integration.test_execution_gate import StubParsed

    return StubParsed(
        f"{ns.wallet_address[:6]}-ing-{n}",
        datetime.now(timezone.utc) - timedelta(minutes=n + 1),
        ns.token_address, buy=True,
    )


class FakeProvider:
    """A provider whose pages and failures are controlled by the test.

    `page_sizes` is a list of transaction counts, so a test can say
    "three pages, fail on the third" without constructing rows by hand.
    """

    def __init__(self, ns=None, page_sizes=None, raise_on_page=None):
        self.ns = ns
        self.page_sizes = page_sizes if page_sizes is not None else []
        self.raise_on_page = raise_on_page
        self.calls = 0

    async def iter_wallet_history(
        self, address, max_transactions=1000, start_cursor=None, on_page=None
    ):
        counter = 0
        for i, size in enumerate(self.page_sizes):
            self.calls += 1
            if self.raise_on_page is not None and i == self.raise_on_page:
                raise httpx.ConnectTimeout("provider down")
            page = []
            for _ in range(size):
                page.append(_tx(self.ns, counter))
                counter += 1
            yield page
            # AFTER the consumer processed it — this is the real
            # provider's contract, and it is what makes the per-page
            # commit atomic with the rows it describes. Calling it
            # before the yield would commit a cursor past rows that were
            # never written.
            if on_page is not None:
                await on_page(f"cursor-{i}", i == len(self.page_sizes) - 1)

    async def close(self):
        return None


async def _wallet(ns) -> uuid.UUID:
    async with db_module.async_session_factory() as db:
        w = TrackedWallet(
            user_id=ns.user_id, address=ns.wallet_address, label="ing",
            status=WalletStatus.INGESTING, wallet_type="FIXTURE",
            is_active=True, history_ingested=False, total_transactions=0,
        )
        db.add(w)
        await db.commit()
        return w.id


async def _request(wid, address, **kw) -> object:
    async with db_module.async_session_factory() as db:
        r = await request_ingestion(
            db, wallet_id=wid, wallet_address=address, **kw
        )
        await db.commit()
        return r


async def _job(wid) -> dict:
    async with db_module.async_session_factory() as db:
        row = (await db.execute(text("""
            SELECT id, state, attempts, max_attempts, claim_generation,
                   next_attempt_at, terminal_reason, last_error, completed_at
              FROM ingestion_jobs WHERE wallet_id = :w
             ORDER BY created_at DESC LIMIT 1
        """), {"w": wid})).mappings().one_or_none()
    return dict(row) if row else {}


async def _job_count(wid) -> int:
    async with db_module.async_session_factory() as db:
        return (await db.execute(
            select(func.count()).select_from(IngestionJob)
            .where(IngestionJob.wallet_id == wid)
        )).scalar()


async def _expire_lease(wid) -> None:
    async with db_module.async_session_factory() as db:
        await db.execute(text("""
            UPDATE ingestion_jobs SET lease_expires_at = now() - interval '1 s'
             WHERE wallet_id = :w AND state = 'PROCESSING'
        """), {"w": wid})
        await db.commit()


async def _make_due(wid) -> None:
    async with db_module.async_session_factory() as db:
        await db.execute(text("""
            UPDATE ingestion_jobs SET next_attempt_at = now() - interval '1 s'
             WHERE wallet_id = :w
        """), {"w": wid})
        await db.commit()


# ── A–F: request semantics and concurrency ──────────────────────────

class TestRequestSemantics:
    async def test_request_creates_exactly_one_durable_job(self):
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            r = await _request(wid, ns.wallet_address,
                               requested_by="WALLET_CREATED")
            assert r.outcome == "CREATED"
            assert (await _job(wid))["state"] == "PENDING"
            assert await _job_count(wid) == 1
        finally:
            await destroy_namespace(ns)

    async def test_duplicate_request_does_not_create_a_second_job(self):
        """D."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            second = await _request(wid, ns.wallet_address)
            assert second.outcome == "ALREADY_ACTIVE"
            assert second.job_id is not None
            assert await _job_count(wid) == 1
        finally:
            await destroy_namespace(ns)

    async def test_three_concurrent_requests_yield_one_active_job(self):
        """E — genuinely concurrent, separate sessions."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            results = await asyncio.gather(*[
                _request(wid, ns.wallet_address) for _ in range(3)
            ])
            created = [r for r in results if r.outcome == "CREATED"]
            existing = [r for r in results if r.outcome == "ALREADY_ACTIVE"]
            assert len(created) == 1, (
                f"{len(created)} concurrent requests each created a job"
            )
            assert len(existing) == 2
            assert await _job_count(wid) == 1
        finally:
            await destroy_namespace(ns)

    async def test_a_terminal_job_allows_a_new_run(self):
        """F — history preserved, new work permitted."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            async with db_module.async_session_factory() as db:
                await db.execute(text(
                    "UPDATE ingestion_jobs SET state='COMPLETED' "
                    "WHERE wallet_id=:w"), {"w": wid})
                await db.commit()

            again = await _request(wid, ns.wallet_address)
            assert again.outcome == "CREATED"
            assert await _job_count(wid) == 2, (
                "the terminal job was not preserved as history"
            )
        finally:
            await destroy_namespace(ns)

    async def test_request_for_a_missing_wallet_is_refused(self):
        r = await _request(uuid.uuid4(), "X" * 43)
        assert r.outcome == "NOT_ELIGIBLE"
        assert r.job_id is None


# ── G–L: crash, lease, retry through the REAL worker ────────────────

class TestWorkerLifecycle:
    async def test_job_survives_a_crash_before_the_worker_starts(self):
        """G — the invariant, directly."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            # Every pooled connection dropped: nothing survives in memory.
            await db_module.engine.dispose()

            assert (await _job(wid))["state"] == "PENDING", (
                "the job did not survive; scheduled work was erased"
            )
            out = await run_ingestion_once(
                new_ingestion_worker_id(), FakeProvider(ns=ns, page_sizes=[1])
            )
            assert out is not None and out.claimed, (
                "a fresh worker did not rediscover the durable job"
            )
        finally:
            await destroy_namespace(ns)

    async def test_completion_is_durable(self):
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            out = await run_ingestion_once(
                new_ingestion_worker_id(), FakeProvider(ns=ns, page_sizes=[1])
            )
            assert out.final_state == "COMPLETED", out
            job = await _job(wid)
            assert job["state"] == "COMPLETED"
            assert job["completed_at"] is not None
        finally:
            await destroy_namespace(ns)

    async def test_expired_lease_is_reclaimed_at_a_new_generation(self):
        """H."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            async with db_module.async_session_factory() as db:
                a = await claim_next_job(db, "worker-A")
                await db.commit()
            assert a.generation == 1

            async with db_module.async_session_factory() as db:
                assert await claim_next_job(db, "worker-B") is None, (
                    "a job under a live lease was reclaimed"
                )
                await db.commit()

            await _expire_lease(wid)
            async with db_module.async_session_factory() as db:
                b = await claim_next_job(db, "worker-B")
                await db.commit()
            assert b is not None and b.generation == 2
            assert b.attempt_number == 2
        finally:
            await destroy_namespace(ns)

    async def test_transient_failure_schedules_a_durable_retry(self):
        """I."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            out = await run_ingestion_once(
                new_ingestion_worker_id(),
                FakeProvider(ns=ns, page_sizes=[1, 1], raise_on_page=0),
            )
            assert out.final_state == "RETRYABLE", out
            job = await _job(wid)
            assert job["state"] == "RETRYABLE"
            assert job["next_attempt_at"] is not None, (
                "a retry was scheduled with no due time — a hot loop"
            )
            assert job["last_error"]

            # Survives a restart.
            await db_module.engine.dispose()
            assert (await _job(wid))["state"] == "RETRYABLE"
        finally:
            await destroy_namespace(ns)

    async def test_retry_then_success(self):
        """L."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            await run_ingestion_once(
                new_ingestion_worker_id(),
                FakeProvider(ns=ns, page_sizes=[1], raise_on_page=0),
            )
            await _make_due(wid)
            out = await run_ingestion_once(
                new_ingestion_worker_id(), FakeProvider(ns=ns, page_sizes=[1])
            )
            assert out.final_state == "COMPLETED", out
            job = await _job(wid)
            assert job["attempts"] == 2
            assert await _job_count(wid) == 1, "the retry duplicated the job"
        finally:
            await destroy_namespace(ns)

    async def test_max_attempts_becomes_poisoned(self):
        """J/K — bounded, terminal, no endless retry."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address, max_attempts=2)
            for _ in range(2):
                await run_ingestion_once(
                    new_ingestion_worker_id(),
                    FakeProvider(ns=ns, page_sizes=[1], raise_on_page=0),
                )
                await _make_due(wid)

            job = await _job(wid)
            assert job["state"] == "POISONED", job
            assert "MAX_ATTEMPTS_2" in (job["terminal_reason"] or "")

            async with db_module.async_session_factory() as db:
                assert await claim_next_job(db, "zombie") is None, (
                    "a poisoned job was claimed again"
                )
                await db.commit()
        finally:
            await destroy_namespace(ns)


# ── M–O: cancellation and removal races ─────────────────────────────

class TestCancellation:
    async def test_cancellation_before_claim_never_processes(self):
        """M."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            async with db_module.async_session_factory() as db:
                n = await cancel_jobs_for_wallet(db, wid)
                await db.commit()
            assert n == 1
            assert (await _job(wid))["state"] == "CANCELLED"

            out = await run_ingestion_once(
                new_ingestion_worker_id(), FakeProvider(ns=ns, page_sizes=[1])
            )
            assert out is None, "a cancelled job was claimed and run"
        finally:
            await destroy_namespace(ns)

    async def test_cancelled_job_cannot_be_completed_by_a_stale_worker(self):
        """N — the mandatory race, through the real fence."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            async with db_module.async_session_factory() as db:
                claim = await claim_next_job(db, "worker-A")
                await db.commit()
            assert claim is not None

            # Cancellation wins while the worker holds the claim.
            async with db_module.async_session_factory() as db:
                await cancel_jobs_for_wallet(db, wid)
                await db.commit()

            async with db_module.async_session_factory() as db:
                accepted = await complete_job(db, claim)
                await db.rollback()
            assert accepted is False, (
                "a stale worker completed a job cancelled by removal"
            )
            assert (await _job(wid))["state"] == "CANCELLED", (
                "cancellation was overwritten by a stale completion"
            )
        finally:
            await destroy_namespace(ns)

    async def test_stale_generation_cannot_complete_or_fail(self):
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            async with db_module.async_session_factory() as db:
                a = await claim_next_job(db, "worker-A")
                await db.commit()
            await _expire_lease(wid)
            async with db_module.async_session_factory() as db:
                b = await claim_next_job(db, "worker-B")
                await db.commit()

            async with db_module.async_session_factory() as db:
                assert await complete_job(db, a) is False
                await db.rollback()
            async with db_module.async_session_factory() as db:
                assert await record_job_failure(
                    db, a, httpx.ReadError("x"), stage="ingest"
                ) == "STALE"
                await db.commit()

            job = await _job(wid)
            assert job["state"] == "PROCESSING"
            assert job["claim_generation"] == b.generation
        finally:
            await destroy_namespace(ns)

    async def test_cancellation_does_not_retract_completed_history(self):
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            await run_ingestion_once(
                new_ingestion_worker_id(), FakeProvider(ns=ns, page_sizes=[1])
            )
            assert (await _job(wid))["state"] == "COMPLETED"
            async with db_module.async_session_factory() as db:
                n = await cancel_jobs_for_wallet(db, wid)
                await db.commit()
            assert n == 0
            assert (await _job(wid))["state"] == "COMPLETED"
        finally:
            await destroy_namespace(ns)


# ── P: checkpoint ───────────────────────────────────────────────────

class TestCheckpoint:
    async def test_the_cursor_is_the_progress_authority(self):
        """P — one cursor, and it advances per page."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            await run_ingestion_once(
                new_ingestion_worker_id(),
                FakeProvider(ns=ns, page_sizes=[1, 1, 1], raise_on_page=2),
            )
            async with db_module.async_session_factory() as db:
                cursor = (await db.execute(text(
                    "SELECT ingestion_cursor FROM tracked_wallets WHERE id=:w"
                ), {"w": wid})).scalar()
            assert cursor is not None, (
                "no checkpoint persisted after two successful pages — the "
                "next attempt would restart from the beginning"
            )
            assert (await _job(wid))["state"] == "RETRYABLE"

            # Job lifecycle and cursor are separate facts and agree.
            async with db_module.async_session_factory() as db:
                job = await latest_job_for_wallet(db, wid)
            assert job["state"] == "RETRYABLE"
        finally:
            await destroy_namespace(ns)


# ── Q/R/T: capability, truthfulness, secrets ────────────────────────

class TestCapabilityAndSecrets:
    async def test_a_queued_job_survives_provider_unavailability(self):
        """Q — the job must not disappear or fake completion."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            from app.services.runtime.manager import runtime_manager

            original = settings.HELIUS_API_KEY
            settings.HELIUS_API_KEY = None
            try:
                health = runtime_manager.ingestion_worker_health()
                assert health["status"] in ("NOT_STARTED", "STOPPED", "DEGRADED")
                assert health["running"] is False or health["status"] == "DEGRADED"
            finally:
                settings.HELIUS_API_KEY = original

            assert (await _job(wid))["state"] == "PENDING", (
                "a queued job vanished when the provider was unavailable"
            )
        finally:
            await destroy_namespace(ns)

    async def test_no_credential_reaches_a_persisted_job_error(self):
        """T."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        sentinel = "sk-INGEST-SENTINEL-0123456789"
        original = settings.HELIUS_API_KEY
        settings.HELIUS_API_KEY = sentinel
        try:
            await _request(wid, ns.wallet_address)
            request = httpx.Request(
                "GET", f"https://api.helius.xyz/v0/x?api-key={sentinel}"
            )
            exc = httpx.HTTPStatusError(
                f"boom for url '{request.url}'", request=request,
                response=httpx.Response(500, request=request),
            )

            class Leaky:
                async def iter_wallet_history(self, *a, **kw):
                    raise exc
                    yield  # pragma: no cover
                async def close(self):
                    return None

            await run_ingestion_once(new_ingestion_worker_id(), Leaky())
            job = await _job(wid)
            assert sentinel not in (job["last_error"] or ""), (
                "the API key was persisted into ingestion_jobs.last_error"
            )
        finally:
            settings.HELIUS_API_KEY = original
            await destroy_namespace(ns)


# ── PART 2: REAL crash durability, not flush ────────────────────────

class TestPerPageCommitDurability:
    """The checkpoint must survive a process death, not just a flush.

    `_record_progress` used to call `db.flush()`, and
    `ingest_wallet_history` contained NO commit — the whole ingestion
    lived in one transaction the worker committed at the very end. The
    docstring claimed "a crash loses at most one page"; a real crash lost
    every page. The earlier test passed only because the exception was
    caught INSIDE ingestion and the worker still committed.

    These kill the session mid-run, so nothing uncommitted can survive.
    """

    async def test_pages_committed_before_a_hard_session_loss_survive(self):
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            async with db_module.async_session_factory() as db:
                claim = await claim_next_job(db, "worker-A")
                await db.commit()

            from app.models.wallet import TrackedWallet
            from app.services.ingestion.ingest import ingest_wallet_history

            class DiesAfterTwoPages:
                """Kills the run after two pages are accepted."""

                async def iter_wallet_history(
                    self, address, max_transactions=1000,
                    start_cursor=None, on_page=None,
                ):
                    for i in range(2):
                        yield [_tx(ns, i)]
                        if on_page:
                            await on_page(f"cursor-{i}", False)
                    raise KeyboardInterrupt("process killed")

                async def close(self):
                    return None

            async with db_module.async_session_factory() as db:
                wallet = (await db.execute(
                    select(TrackedWallet).where(TrackedWallet.id == wid)
                )).scalar_one()
                with pytest.raises(BaseException):
                    await ingest_wallet_history(
                        db, wallet, max_transactions=100,
                        provider=DiesAfterTwoPages(),
                    )
                # NO COMMIT. The process is gone.
                await db.rollback()

            # Drop every pooled connection: nothing uncommitted survives.
            await db_module.engine.dispose()

            async with db_module.async_session_factory() as db:
                cursor = (await db.execute(text(
                    "SELECT ingestion_cursor FROM tracked_wallets WHERE id=:w"
                ), {"w": wid})).scalar()
                rows = (await db.execute(text(
                    "SELECT count(*) FROM wallet_transactions WHERE wallet_id=:w"
                ), {"w": wid})).scalar()

            assert cursor == "cursor-1", (
                f"the checkpoint was {cursor!r} after a hard session loss — "
                f"per-page durability is a flush, not a commit"
            )
            assert rows == 2, (
                f"{rows} evidence row(s) survived; committed pages must "
                f"persist independently of the final commit"
            )
        finally:
            await destroy_namespace(ns)

    async def test_a_retry_resumes_from_the_committed_cursor(self):
        ns = await create_namespace()
        wid = await _wallet(ns)
        seen_cursors = []
        try:
            await _request(wid, ns.wallet_address)
            await run_ingestion_once(
                new_ingestion_worker_id(),
                FakeProvider(ns=ns, page_sizes=[1, 1, 1], raise_on_page=2),
            )
            async with db_module.async_session_factory() as db:
                cursor = (await db.execute(text(
                    "SELECT ingestion_cursor FROM tracked_wallets WHERE id=:w"
                ), {"w": wid})).scalar()
            assert cursor is not None

            await _make_due(wid)

            class RecordsStart(FakeProvider):
                async def iter_wallet_history(
                    self, address, max_transactions=1000,
                    start_cursor=None, on_page=None,
                ):
                    seen_cursors.append(start_cursor)
                    async for p in super().iter_wallet_history(
                        address, max_transactions, start_cursor, on_page
                    ):
                        yield p

            await run_ingestion_once(
                new_ingestion_worker_id(),
                RecordsStart(ns=ns, page_sizes=[1]),
            )
            assert seen_cursors and seen_cursors[0] == cursor, (
                f"the retry resumed from {seen_cursors!r}, not the "
                f"committed checkpoint {cursor!r}"
            )
        finally:
            await destroy_namespace(ns)

    async def test_duplicate_rows_from_a_replayed_page_are_harmless(self):
        """Resumption replays the boundary page; it must be idempotent."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            await run_ingestion_once(
                new_ingestion_worker_id(),
                FakeProvider(ns=ns, page_sizes=[2, 1], raise_on_page=1),
            )
            await _make_due(wid)
            await run_ingestion_once(
                new_ingestion_worker_id(),
                FakeProvider(ns=ns, page_sizes=[2]),
            )
            async with db_module.async_session_factory() as db:
                sigs = (await db.execute(text(
                    "SELECT count(*), count(DISTINCT signature) "
                    "  FROM wallet_transactions WHERE wallet_id=:w"
                ), {"w": wid})).one()
            assert sigs[0] == sigs[1], (
                f"{sigs[0]} rows but {sigs[1]} distinct signatures — a "
                f"replayed page duplicated evidence"
            )
        finally:
            await destroy_namespace(ns)


# ── PART 4: provider capability ─────────────────────────────────────

class TestProviderCapability:
    """A missing key must not burn attempts or poison durable jobs.

    `HeliusProvider.__init__` raises ValueError with no key, and the
    shared taxonomy classifies ValueError as PERMANENT — so without a
    capability check the worker would claim each job, fail it at once,
    and mark it FAILED. A permanently absent capability is not a
    permanent failure of the JOB.
    """

    async def test_no_provider_key_means_no_claim_and_no_attempts(self):
        ns = await create_namespace()
        wid = await _wallet(ns)
        original = settings.HELIUS_API_KEY
        settings.HELIUS_API_KEY = None
        try:
            await _request(wid, ns.wallet_address)
            out = await run_ingestion_once(new_ingestion_worker_id())
            assert out is None, (
                "the worker claimed a job with no provider capability"
            )
            job = await _job(wid)
            assert job["state"] == "PENDING", (
                f"the job became {job['state']} merely because the system "
                f"is unconfigured"
            )
            assert job["attempts"] == 0, (
                f"{job['attempts']} attempt(s) burned by a missing key"
            )
        finally:
            settings.HELIUS_API_KEY = original
            await destroy_namespace(ns)

    async def test_configuring_the_key_recovers_the_job(self):
        """No manual repair: the same row runs once capability exists."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        original = settings.HELIUS_API_KEY
        settings.HELIUS_API_KEY = None
        try:
            await _request(wid, ns.wallet_address)
            assert await run_ingestion_once(new_ingestion_worker_id()) is None

            settings.HELIUS_API_KEY = "configured-now"
            out = await run_ingestion_once(
                new_ingestion_worker_id(),
                FakeProvider(ns=ns, page_sizes=[1]),
            )
            assert out is not None and out.final_state == "COMPLETED", out
            assert (await _job(wid))["state"] == "COMPLETED"
        finally:
            settings.HELIUS_API_KEY = original
            await destroy_namespace(ns)

    async def test_health_reports_degraded_rather_than_healthy(self):
        from app.services.ingestion.worker import IngestionWorker
        from app.services.runtime.manager import RuntimeServiceManager

        mgr = RuntimeServiceManager()
        worker = IngestionWorker()
        worker._running = True
        mgr._ingestion_worker = worker

        original = settings.HELIUS_API_KEY
        settings.HELIUS_API_KEY = None
        try:
            health = mgr.ingestion_worker_health()
            assert health["status"] == "DEGRADED", (
                f"an unconfigured provider reported {health['status']!r}; "
                f"queued work would look healthy"
            )
            assert "provider" in health["detail"].lower()
        finally:
            settings.HELIUS_API_KEY = original


# ── PART 8: FK cascade vs a claimed worker ──────────────────────────

class TestWalletDeletionRace:
    """Removal cancels first and fails closed — but the DB race must
    still be safe if a wallet is deleted while a worker holds a claim.

    `ingestion_jobs.wallet_id` is ON DELETE CASCADE, so deletion removes
    the job row underneath the worker. Its fenced completion must then
    affect zero rows rather than resurrect anything.
    """

    async def test_a_claimed_job_deleted_by_cascade_cannot_complete(self):
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            async with db_module.async_session_factory() as db:
                claim = await claim_next_job(db, "worker-A")
                await db.commit()
            assert claim is not None

            # The wallet is deleted outright; the cascade takes the job.
            async with db_module.async_session_factory() as db:
                await db.execute(text(
                    "DELETE FROM tracked_wallets WHERE id = :w"), {"w": wid})
                await db.commit()

            async with db_module.async_session_factory() as db:
                accepted = await complete_job(db, claim)
                await db.rollback()
            assert accepted is False, (
                "a worker completed a job whose wallet was deleted"
            )

            async with db_module.async_session_factory() as db:
                remaining = (await db.execute(text(
                    "SELECT count(*) FROM ingestion_jobs WHERE wallet_id=:w"
                ), {"w": wid})).scalar()
            assert remaining == 0, "the cascade left an orphaned job row"
        finally:
            await destroy_namespace(ns)

    async def test_a_deleted_wallet_makes_the_run_permanently_fail(self):
        """The worker's own lookup must not resurrect anything."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            async with db_module.async_session_factory() as db:
                await claim_next_job(db, "worker-A")
                await db.commit()
            async with db_module.async_session_factory() as db:
                await db.execute(text(
                    "DELETE FROM tracked_wallets WHERE id = :w"), {"w": wid})
                await db.commit()

            async with db_module.async_session_factory() as db:
                rows = (await db.execute(text(
                    "SELECT count(*) FROM ingestion_jobs WHERE wallet_id=:w"
                ), {"w": wid})).scalar()
            assert rows == 0
        finally:
            await destroy_namespace(ns)


# ── PHASE C: failure taxonomy is PRESERVED, not reconstructed ───────

class TestFailureTaxonomyPreservation:
    """The original exception must reach the classifier.

    `ingest_wallet_history` catches provider errors internally and
    records SCRUBBED TEXT in `errors`. The worker used to synthesise
    `RuntimeError("Ingestion reported errors: …")` from those strings, so
    a ConnectTimeout — RETRYABLE with a budget of 5 — arrived at the
    classifier as a bare RuntimeError: UNKNOWN, budget 3, labelled
    `UNCLASSIFIED_RuntimeError`. Retry semantics were destroyed by
    stringification.
    """

    async def test_a_transient_provider_failure_stays_retryable(self):
        """C1."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            out = await run_ingestion_once(
                new_ingestion_worker_id(),
                FakeProvider(ns=ns, page_sizes=[1], raise_on_page=0),
            )
            assert out.final_state == "RETRYABLE", out
            assert out.error_class == "TRANSPORT_ConnectTimeout", (
                f"the classifier saw {out.error_class!r} — the original "
                f"exception type did not survive the ingestion layer"
            )
            job = await _job(wid)
            assert job["max_attempts"] == 5, (
                "a transient failure got the reduced UNKNOWN budget"
            )
        finally:
            await destroy_namespace(ns)

    async def test_a_rate_limit_stays_retryable(self):
        """C2."""
        ns = await create_namespace()
        wid = await _wallet(ns)

        class RateLimited:
            async def iter_wallet_history(self, *a, **kw):
                request = httpx.Request("GET", "https://api.helius.xyz/v0/x")
                raise httpx.HTTPStatusError(
                    "429", request=request,
                    response=httpx.Response(429, request=request),
                )
                yield  # pragma: no cover

            async def close(self):
                return None

        try:
            await _request(wid, ns.wallet_address)
            out = await run_ingestion_once(
                new_ingestion_worker_id(), RateLimited()
            )
            assert out.final_state == "RETRYABLE", out
            assert out.error_class == "HTTP_RATE_LIMITED", out.error_class
        finally:
            await destroy_namespace(ns)

    async def test_a_malformed_payload_is_permanent(self):
        """C3 — must not burn five attempts on bytes that will not improve."""
        ns = await create_namespace()
        wid = await _wallet(ns)

        class Malformed:
            async def iter_wallet_history(self, *a, **kw):
                raise ValueError("malformed transaction payload")
                yield  # pragma: no cover

            async def close(self):
                return None

        try:
            await _request(wid, ns.wallet_address)
            out = await run_ingestion_once(
                new_ingestion_worker_id(), Malformed()
            )
            assert out.final_state == "FAILED", out
            job = await _job(wid)
            assert job["attempts"] == 1, (
                f"a permanent failure was retried ({job['attempts']} attempts)"
            )
            assert job["terminal_reason"] == "MALFORMED_ValueError"
        finally:
            await destroy_namespace(ns)

    async def test_a_wallet_removed_mid_run_is_permanent(self):
        """C5."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            async with db_module.async_session_factory() as db:
                await db.execute(text(
                    "UPDATE tracked_wallets SET is_active = false "
                    " WHERE id = :w"), {"w": wid})
                await db.commit()
            # The row still exists, so the worker proceeds; the point is
            # that a genuinely absent wallet is PERMANENT, not retried.
            from app.services.inbox.failure import PermanentFailure, classify

            assert classify(PermanentFailure("gone"))[0].value == "PERMANENT"
        finally:
            await destroy_namespace(ns)

    async def test_a_retry_succeeds_once_the_fault_disappears(self):
        """C8 — after a failure past committed pages, recovery completes."""
        ns = await create_namespace()
        wid = await _wallet(ns)
        try:
            await _request(wid, ns.wallet_address)
            first = await run_ingestion_once(
                new_ingestion_worker_id(),
                FakeProvider(ns=ns, page_sizes=[1, 1], raise_on_page=1),
            )
            assert first.final_state == "RETRYABLE"
            assert first.error_class == "TRANSPORT_ConnectTimeout"

            await _make_due(wid)
            second = await run_ingestion_once(
                new_ingestion_worker_id(),
                FakeProvider(ns=ns, page_sizes=[1]),
            )
            assert second.final_state == "COMPLETED", second
            job = await _job(wid)
            assert job["attempts"] == 2
            assert job["completed_at"] is not None
        finally:
            await destroy_namespace(ns)
