"""Wallet lifecycle against the durable inbox (Milestone 6, P0-7/P0-8).

The inbox changed what "stop monitoring" means. Dropping the
subscription only stops FUTURE notifications; observations already
durable keep their claim eligibility, so a removed wallet could still
have work processed minutes later. Removal must therefore reach into the
inbox as well.

It must do so through the EXISTING fence. `cancel_for_wallet` moves
non-terminal rows to CANCELLED, and `complete()` requires
`state = 'PROCESSING'` — so a worker already holding a claim finds its
fenced completion rejected and its whole TXN B rolls back. There is no
second cancellation mechanism and no separate race check.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import func, select, text

import app.core.database as db_module
from app.core.config import settings
from app.models.decision import Decision, Signal
from app.models.inbox import EventObservation, ObservationState, ProcessingAttempt
from app.models.transaction import WalletTransaction
from app.models.wallet import TrackedWallet, WalletStatus
from app.services.inbox.claim import claim_next, complete, new_worker_id
from app.services.inbox.runner import (
    _begin_result, run_once, run_pipeline_in_transaction,
)
from app.services.runtime import state as runtime_state
from app.services.wallets.lifecycle import purge_wallet_data, remove_from_tracking
from app.services.wallets.status import (
    MONITOR_CONNECTED, MONITOR_LISTENER_DOWN, MONITOR_NOT_MONITORED,
    MONITOR_REQUESTED, derive_states,
)
from tests.integration.namespace import create_namespace, destroy_namespace
from tests.integration.test_execution_gate import StubParsed, _seed
from tests.integration.test_transaction_identity import _add_wallet

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _kill_switch_open(monkeypatch):
    monkeypatch.setattr(settings, "TRADING_ENABLED", True)


class GoodProvider:
    def __init__(self, parsed):
        self.parsed = parsed

    async def get_transaction(self, signature, wallet_address=None):
        return self.parsed


async def _wallet(address) -> TrackedWallet:
    async with db_module.async_session_factory() as db:
        return (await db.execute(
            select(TrackedWallet).where(TrackedWallet.address == address)
        )).scalar_one()


async def _wallet_id(address) -> uuid.UUID:
    return (await _wallet(address)).id


async def _observe(wid, address, signature, **kw) -> uuid.UUID:
    async with db_module.async_session_factory() as db:
        obs = EventObservation(
            wallet_id=wid, wallet_address=address, signature=signature,
            detected_at=datetime.now(timezone.utc), event_source="FIXTURE",
            **kw,
        )
        db.add(obs)
        await db.commit()
        return obs.id


async def _obs(obs_id) -> dict:
    async with db_module.async_session_factory() as db:
        return dict((await db.execute(text("""
            SELECT state, claim_generation, terminal_reason, next_attempt_at
              FROM event_observations WHERE id = :id
        """), {"id": obs_id})).mappings().one())


async def _remove(address):
    async with db_module.async_session_factory() as db:
        wallet = (await db.execute(
            select(TrackedWallet).where(TrackedWallet.address == address)
        )).scalar_one()
        result = await remove_from_tracking(db, wallet)
        await db.commit()
        return result


async def _setup(ns, mode="PAPER"):
    await _seed(ns, trading_mode=mode, with_open_position=False)
    async with db_module.async_session_factory() as db:
        st = await runtime_state.get_state(db, ns.user_id)
        st.trading_mode = mode
        st.is_paused = False
        st.emergency_stop_active = False
        await db.commit()
    return await _wallet_id(ns.wallet_address)


# ── P0-8: removal cancels durable inbox work ────────────────────────

class TestRemovalCancelsInboxWork:
    async def test_received_observation_is_cancelled(self):
        """TEST 4."""
        ns = await create_namespace()
        wid = await _setup(ns)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("recv"))
        try:
            result = await _remove(ns.wallet_address)
            assert result.ok, result.steps

            row = await _obs(obs_id)
            assert row["state"] == ObservationState.CANCELLED.value, (
                f"a RECEIVED observation survived removal as {row['state']}"
            )
            assert row["terminal_reason"] == "WALLET_REMOVED"

            async with db_module.async_session_factory() as db:
                assert await claim_next(db, "worker-X") is None, (
                    "a cancelled observation was claimed"
                )
                await db.commit()
        finally:
            await destroy_namespace(ns)

    async def test_retryable_observation_cannot_retry(self):
        """TEST 5."""
        ns = await create_namespace()
        wid = await _setup(ns)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("retry"))
        try:
            # A real failure puts it in RETRYABLE, due immediately.
            class Broken:
                async def get_transaction(self, signature, wallet_address=None):
                    raise httpx.ConnectTimeout("down")

            out = await run_once(new_worker_id(), Broken())
            assert out.final_state == ObservationState.RETRYABLE.value
            async with db_module.async_session_factory() as db:
                await db.execute(text("""
                    UPDATE event_observations
                       SET next_attempt_at = now() - interval '1 second'
                     WHERE id = :id
                """), {"id": obs_id})
                await db.commit()

            await _remove(ns.wallet_address)

            row = await _obs(obs_id)
            assert row["state"] == ObservationState.CANCELLED.value
            assert row["next_attempt_at"] is None, (
                "a cancelled observation kept a retry schedule"
            )
            async with db_module.async_session_factory() as db:
                assert await claim_next(db, "worker-X") is None
                await db.commit()
        finally:
            await destroy_namespace(ns)

    async def test_removal_while_a_worker_owns_the_claim(self):
        """TEST 6 — the mandatory race, through the real pipeline."""
        ns = await create_namespace()
        wid = await _setup(ns)
        sig = ns.signature("inflight")
        obs_id = await _observe(wid, ns.wallet_address, sig)
        parsed = StubParsed(
            sig, datetime.now(timezone.utc) - timedelta(seconds=1),
            ns.token_address, buy=True,
        )
        try:
            async with db_module.async_session_factory() as db:
                claim = await claim_next(db, "worker-A")
                await db.commit()
            assert claim is not None

            # Removal happens while worker A holds the claim.
            await _remove(ns.wallet_address)
            assert (await _obs(obs_id))["state"] == (
                ObservationState.CANCELLED.value
            )

            # Worker A resumes and runs the FULL pipeline, then fences.
            from app.services.pipeline.live import classify_parsed

            result, trace = _begin_result(claim)
            classify_parsed(parsed, result)
            async with db_module.async_session_factory() as db:
                await run_pipeline_in_transaction(
                    db, claim, parsed, result=result, trace=trace
                )
                accepted = await complete(db, claim)
                if accepted:
                    await db.commit()
                else:
                    await db.rollback()

            assert accepted is False, (
                "a worker completed an observation cancelled by removal"
            )

            async with db_module.async_session_factory() as db:
                evidence = (await db.execute(
                    select(func.count()).select_from(WalletTransaction)
                    .where(WalletTransaction.signature == sig)
                )).scalar()
                signals = (await db.execute(
                    select(func.count()).select_from(Signal)
                    .where(Signal.wallet_address == ns.wallet_address)
                )).scalar()
            assert evidence == 0, (
                "stale evidence committed for a removed wallet"
            )
            assert signals == 0, "a signal committed for a removed wallet"
            assert (await _obs(obs_id))["state"] == (
                ObservationState.CANCELLED.value
            )
        finally:
            await destroy_namespace(ns)

    async def test_cancelled_work_does_not_resume_after_restart(self):
        """TEST 7 — restart must not resurrect cancelled work."""
        ns = await create_namespace()
        wid = await _setup(ns)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("restart"))
        try:
            await _remove(ns.wallet_address)

            # Every pooled connection dropped: nothing survives in memory.
            await db_module.engine.dispose()

            out = await run_once(new_worker_id(), GoodProvider(None))
            assert out is None, (
                "a cancelled observation was claimed after a restart"
            )
            assert (await _obs(obs_id))["state"] == (
                ObservationState.CANCELLED.value
            )
        finally:
            await destroy_namespace(ns)

    async def test_removal_reports_what_it_cancelled(self):
        """The operator must see it, not infer it."""
        ns = await create_namespace()
        wid = await _setup(ns)
        for i in range(3):
            await _observe(wid, ns.wallet_address, ns.signature(f"n{i}"))
        try:
            result = await _remove(ns.wallet_address)
            steps = {s["step"]: s for s in result.as_dict()["steps"]}
            # Finding D: the two durable work classes are reported
            # SEPARATELY. One combined count could not tell an operator
            # which class failed to cancel.
            assert "cancel_live_observations" in steps, list(steps)
            assert "cancel_historical_ingestion" in steps, list(steps)
            assert steps["cancel_live_observations"]["status"] == "OK"
            assert steps["cancel_historical_ingestion"]["status"] == "OK"
            assert "3" in steps["cancel_live_observations"]["detail"], (
                f"the observation count was not reported: "
                f"{steps['cancel_live_observations']}"
            )
        finally:
            await destroy_namespace(ns)

    async def test_completed_history_is_not_retracted_by_removal(self):
        """Removal cancels pending work; it does not rewrite history."""
        ns = await create_namespace()
        wid = await _setup(ns)
        sig = ns.signature("done")
        obs_id = await _observe(wid, ns.wallet_address, sig)
        parsed = StubParsed(
            sig, datetime.now(timezone.utc) - timedelta(seconds=1),
            ns.token_address, buy=True,
        )
        try:
            out = await run_once(new_worker_id(), GoodProvider(parsed))
            assert out.final_state == "COMPLETED"

            await _remove(ns.wallet_address)
            assert (await _obs(obs_id))["state"] == (
                ObservationState.COMPLETED.value
            ), "removal retracted completed history"
        finally:
            await destroy_namespace(ns)


class TestPurgeAfterInboxActivity:
    async def test_purge_leaves_no_orphan_processing_records(self):
        """TEST 8."""
        ns = await create_namespace()
        wid = await _setup(ns)
        sig = ns.signature("purge")
        obs_id = await _observe(wid, ns.wallet_address, sig)
        parsed = StubParsed(
            sig, datetime.now(timezone.utc) - timedelta(seconds=1),
            ns.token_address, buy=True,
        )
        try:
            await run_once(new_worker_id(), GoodProvider(parsed))
            await _observe(wid, ns.wallet_address, ns.signature("pending"))

            async with db_module.async_session_factory() as db:
                wallet = (await db.execute(
                    select(TrackedWallet).where(TrackedWallet.id == wid)
                )).scalar_one()
                result = await purge_wallet_data(db, wallet)
                await db.commit()
            assert result.ok, result.steps

            async with db_module.async_session_factory() as db:
                observations = (await db.execute(
                    select(func.count()).select_from(EventObservation)
                    .where(EventObservation.wallet_id == wid)
                )).scalar()
                attempts = (await db.execute(
                    select(func.count()).select_from(ProcessingAttempt)
                    .where(ProcessingAttempt.observation_id == obs_id)
                )).scalar()
            assert observations == 0, (
                f"{observations} observation(s) survived a purge"
            )
            assert attempts == 0, (
                f"{attempts} orphaned processing attempt(s) survived a purge"
            )

            steps = {s["step"]: s for s in result.as_dict()["steps"]}
            assert "cancel_live_observations" in steps, (
                "purge did not cancel live observations before deleting"
            )
            assert "cancel_historical_ingestion" in steps, (
                "purge did not cancel historical ingestion before deleting"
            )
        finally:
            await destroy_namespace(ns)

    async def test_purge_reports_destroyed_forensic_history(self):
        """Option A requires the report to be honest about it."""
        ns = await create_namespace()
        wid = await _setup(ns)
        await _observe(wid, ns.wallet_address, ns.signature("count"))
        try:
            async with db_module.async_session_factory() as db:
                wallet = (await db.execute(
                    select(TrackedWallet).where(TrackedWallet.id == wid)
                )).scalar_one()
                result = await purge_wallet_data(db, wallet)
                await db.commit()

            assert "event_observations" in result.deleted_records, (
                f"the purge report omitted forensic history: "
                f"{result.deleted_records}"
            )
            assert result.deleted_records["event_observations"] == 1
        finally:
            await destroy_namespace(ns)


# ── TEST 9 / 10 — worker observability ──────────────────────────────

class TestWorkerHealth:
    async def test_runtime_health_includes_the_worker(self):
        """TEST 9."""
        from app.services.runtime.manager import RuntimeServiceManager

        mgr = RuntimeServiceManager()
        health = mgr.runtime_health()
        assert "inbox_worker" in health, (
            f"runtime health exposes only {list(health)}; a stopped worker "
            f"would be invisible while the inbox filled up"
        )

    async def test_the_four_operator_visible_states_are_distinguishable(self):
        from app.services.inbox.worker import InboxWorker
        from app.services.runtime.manager import RuntimeServiceManager

        mgr = RuntimeServiceManager()

        # 1 — never started
        assert mgr.worker_health()["status"] == "NOT_STARTED"

        # 2 — present but stopped
        worker = InboxWorker(provider_factory=lambda: GoodProvider(None))
        mgr._worker = worker
        assert mgr.worker_health()["status"] == "STOPPED"

        # 3 — running
        worker._running = True
        worker.processed = 5
        worker.failed = 0
        assert mgr.worker_health()["status"] == "RUNNING"

        # 4 — running but failing
        worker.processed = 0
        worker.failed = 7
        degraded = mgr.worker_health()
        assert degraded["status"] == "DEGRADED", (
            f"a worker failing every attempt reported {degraded['status']}"
        )
        assert "7" in degraded["detail"]

    async def test_health_endpoint_reports_real_worker_state(self):
        """TEST 10 — what the UI's SWR polling actually receives."""
        from httpx import ASGITransport, AsyncClient

        from app.main import app

        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            resp = await client.get("/api/health/detailed")
        assert resp.status_code == 200
        body = resp.json()

        assert "inbox_worker" in body["components"], (
            f"the health payload the UI polls has no inbox_worker "
            f"component: {list(body['components'])}"
        )
        worker = body["components"]["inbox_worker"]
        assert worker["status"] in (
            "NOT_STARTED", "STOPPED", "RUNNING", "DEGRADED"
        ), worker
        assert worker["running"] is False, (
            "no worker is running in this test process, but health "
            "reported one — fabricated success"
        )
        assert worker["detail"], "no operator-readable detail"

    async def test_health_does_not_leak_credentials(self):
        """Health is operator-facing and must stay scrubbed."""
        from httpx import ASGITransport, AsyncClient

        from app.main import app

        sentinel = "sk-HEALTH-SENTINEL-0123456789"
        original = settings.HELIUS_API_KEY
        settings.HELIUS_API_KEY = sentinel
        try:
            transport = ASGITransport(app=app)
            async with AsyncClient(
                transport=transport, base_url="http://test"
            ) as client:
                resp = await client.get("/api/health/detailed")
            assert sentinel not in resp.text, (
                "the health endpoint leaked the API key"
            )
        finally:
            settings.HELIUS_API_KEY = original


# ── Correction pass: fail-closed cancellation (finding 1) ───────────

class _CancelFails:
    """Substitutes the claim module so `cancel_for_wallet` really raises."""

    def __init__(self, real):
        self._real = real

    async def cancel_for_wallet(self, db, wallet_id, reason="WALLET_REMOVED"):
        from sqlalchemy.exc import OperationalError
        raise OperationalError("UPDATE", {}, Exception("connection reset"))

    def __getattr__(self, name):
        return getattr(self._real, name)


class TestCancellationFailsClosed:
    """A wallet must NOT be removed if its inbox work cannot be cancelled.

    Otherwise: unsubscribe succeeds, cancellation fails, the wallet is
    deactivated anyway, and its queued observations remain claimable — a
    removed wallet still producing signals while the operator was told
    removal succeeded. A warning is not sufficient for that.
    """

    async def test_remove_aborts_and_wallet_stays_active(self):
        """A + C."""
        ns = await create_namespace()
        wid = await _setup(ns)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("fc1"))
        import app.services.inbox.claim as claim_mod
        import app.services.wallets.lifecycle as lifecycle_mod

        try:
            # The lifecycle imports the symbol inside the function, so
            # the module object is the seam.
            import sys
            real = sys.modules["app.services.inbox.claim"]
            sys.modules["app.services.inbox.claim"] = _CancelFails(real)
            try:
                result = await _remove(ns.wallet_address)
            finally:
                sys.modules["app.services.inbox.claim"] = real

            assert result.ok is False, (
                "removal reported success despite failing to cancel durable "
                "inbox work"
            )

            wallet = await _wallet(ns.wallet_address)
            assert wallet.is_active is True, (
                "the wallet was deactivated even though its queued "
                "observations remain claimable"
            )
            assert wallet.status != WalletStatus.DISABLED

            # And the observation is genuinely still live.
            assert (await _obs(obs_id))["state"] == (
                ObservationState.RECEIVED.value
            )
        finally:
            await destroy_namespace(ns)

    async def test_purge_aborts_and_wallet_still_exists(self):
        """B + D."""
        ns = await create_namespace()
        wid = await _setup(ns)
        await _observe(wid, ns.wallet_address, ns.signature("fc2"))
        try:
            import sys
            real = sys.modules["app.services.inbox.claim"]
            sys.modules["app.services.inbox.claim"] = _CancelFails(real)
            try:
                async with db_module.async_session_factory() as db:
                    wallet = (await db.execute(
                        select(TrackedWallet).where(TrackedWallet.id == wid)
                    )).scalar_one()
                    result = await purge_wallet_data(db, wallet)
                    await db.commit()
            finally:
                sys.modules["app.services.inbox.claim"] = real

            assert result.ok is False, (
                "purge reported success despite failing to cancel inbox work"
            )
            async with db_module.async_session_factory() as db:
                still_there = (await db.execute(
                    select(func.count()).select_from(TrackedWallet)
                    .where(TrackedWallet.id == wid)
                )).scalar()
            assert still_there == 1, (
                "the wallet was deleted after a failed cancellation — a "
                "partial purge reported as success"
            )
        finally:
            await destroy_namespace(ns)

    async def test_the_failure_is_explicitly_visible(self):
        """E + F — the operator must see WHY, not infer it."""
        ns = await create_namespace()
        wid = await _setup(ns)
        await _observe(wid, ns.wallet_address, ns.signature("fc3"))
        try:
            import sys
            real = sys.modules["app.services.inbox.claim"]
            sys.modules["app.services.inbox.claim"] = _CancelFails(real)
            try:
                result = await _remove(ns.wallet_address)
            finally:
                sys.modules["app.services.inbox.claim"] = real

            steps = {s["step"]: s for s in result.as_dict()["steps"]}
            assert steps["cancel_live_observations"]["status"] == "FAILED", steps
            assert any("ABORTED" in w for w in result.warnings), (
                f"the abort was not reported: {result.warnings}"
            )
            assert "deactivate" not in steps, (
                "a deactivate step was recorded after an aborted removal"
            )
        finally:
            await destroy_namespace(ns)


# ── Correction pass: runtime state is the authority (finding 2) ─────

class _FakeListener:
    def __init__(self, subscribed):
        self._subs = list(subscribed)
        self.unsubscribed = []

    @property
    def subscribed_wallets(self):
        return list(self._subs)

    async def unsubscribe_wallet(self, address):
        self.unsubscribed.append(address)
        if address in self._subs:
            self._subs.remove(address)


class _FakeManager:
    def __init__(self, listener):
        self.listener = listener

    async def unregister_wallet(self, address):
        if self.listener is None:
            return False
        await self.listener.unsubscribe_wallet(address)
        return True


def _install_manager(monkeypatch, listener):
    import app.services.runtime.manager as mgr_mod
    monkeypatch.setattr(mgr_mod, "runtime_manager", _FakeManager(listener))
    return listener


class TestUnsubscribeUsesActualRuntimeState:
    """The DB status is diagnostics. The listener is the authority.

    Removal gated its unsubscribe on `wallet.status == MONITORING`. A
    wallet whose row said DISABLED while the listener still held the
    subscription was therefore never unsubscribed and kept delivering
    notifications after removal reported success.
    """

    async def test_db_monitoring_and_runtime_subscribed(self, monkeypatch):
        """C."""
        ns = await create_namespace()
        wid = await _setup(ns)
        async with db_module.async_session_factory() as db:
            w = (await db.execute(select(TrackedWallet).where(
                TrackedWallet.id == wid))).scalar_one()
            w.status = WalletStatus.MONITORING
            await db.commit()
        listener = _install_manager(
            monkeypatch, _FakeListener([ns.wallet_address])
        )
        try:
            result = await _remove(ns.wallet_address)
            assert result.ok, result.steps
            assert listener.unsubscribed == [ns.wallet_address]
        finally:
            await destroy_namespace(ns)

    async def test_db_not_monitoring_but_runtime_subscribed(self, monkeypatch):
        """D — the divergence that was silently skipped."""
        ns = await create_namespace()
        wid = await _setup(ns)
        async with db_module.async_session_factory() as db:
            w = (await db.execute(select(TrackedWallet).where(
                TrackedWallet.id == wid))).scalar_one()
            w.status = WalletStatus.DISABLED       # row disagrees
            await db.commit()
        listener = _install_manager(
            monkeypatch, _FakeListener([ns.wallet_address])
        )
        try:
            result = await _remove(ns.wallet_address)
            assert result.ok, result.steps
            assert listener.unsubscribed == [ns.wallet_address], (
                "the listener actually held this address but removal never "
                "unsubscribed it, because it trusted the database status"
            )
            assert ns.wallet_address not in listener.subscribed_wallets
        finally:
            await destroy_namespace(ns)

    async def test_db_monitoring_but_runtime_not_subscribed(self, monkeypatch):
        """E — nothing to drop; must not invent a failure."""
        ns = await create_namespace()
        wid = await _setup(ns)
        async with db_module.async_session_factory() as db:
            w = (await db.execute(select(TrackedWallet).where(
                TrackedWallet.id == wid))).scalar_one()
            w.status = WalletStatus.MONITORING
            await db.commit()
        listener = _install_manager(monkeypatch, _FakeListener([]))
        try:
            result = await _remove(ns.wallet_address)
            assert result.ok, result.steps
            assert listener.unsubscribed == []
            steps = {s["step"]: s for s in result.as_dict()["steps"]}
            assert steps["unsubscribe"]["status"] == "NOT_APPLICABLE"
        finally:
            await destroy_namespace(ns)

    async def test_listener_unavailable(self, monkeypatch):
        """F."""
        ns = await create_namespace()
        wid = await _setup(ns)
        _install_manager(monkeypatch, None)
        try:
            result = await _remove(ns.wallet_address)
            assert result.ok, result.steps
            steps = {s["step"]: s for s in result.as_dict()["steps"]}
            assert steps["unsubscribe"]["status"] == "LISTENER_UNAVAILABLE"
            wallet = await _wallet(ns.wallet_address)
            assert wallet.is_active is False
        finally:
            await destroy_namespace(ns)

    async def test_unsubscribe_failure_blocks_removal(self, monkeypatch):
        """G."""
        class Exploding(_FakeListener):
            async def unsubscribe_wallet(self, address):
                raise RuntimeError("socket gone")

        ns = await create_namespace()
        wid = await _setup(ns)
        _install_manager(monkeypatch, Exploding([ns.wallet_address]))
        try:
            result = await _remove(ns.wallet_address)
            assert result.ok is False, (
                "removal continued after unsubscribe failed — events would "
                "keep entering the pipeline for a removed wallet"
            )
            wallet = await _wallet(ns.wallet_address)
            assert wallet.is_active is True
        finally:
            await destroy_namespace(ns)


# ── P0-7 durability: what is guaranteed, and what is not ────────────

class TestAddWalletIngestionDurability:
    """Honest boundaries for the Add Wallet fix.

    GUARANTEED: creating a wallet SCHEDULES ingestion, and when no
    provider key is configured the wallet is recorded as ERROR with a
    reason rather than labelled INGESTING for work that cannot run.

    NOT GUARANTEED: `BackgroundTasks` is an in-memory list Starlette
    drains after the response, and `jobs._running` is a process-local
    dict. If the process dies between the HTTP response and the task
    starting, ingestion never runs and NOTHING durable records that it
    was ever scheduled. That is a real limitation, documented rather
    than papered over — the durable-inbox machinery covers LIVE events,
    not historical ingestion.
    """

    async def test_creation_schedules_ingestion(self, monkeypatch):
        from httpx import ASGITransport, AsyncClient

        from app.main import app
        from tests.integration.namespace import unique_solana_address

        monkeypatch.setattr(settings, "HELIUS_API_KEY", "key-not-used-here")
        address = unique_solana_address()
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            resp = await client.post("/api/wallets", json={"address": address})

        try:
            assert resp.status_code == 201, resp.text
            body = resp.json()
            assert body["ingestion_started"] is True, (
                "the wallet was created but no ingestion was scheduled — "
                "it would sit in INGESTING forever"
            )
            assert body["status"] == "INGESTING"
            assert body["ingestion_job_created"] is True
            assert body["ingestion_state"] == "PENDING"

            # The DURABLE evidence, not a function call. Counting calls
            # proved only that a task object reached an in-memory list —
            # exactly what a crash erased (P0-7).
            async with db_module.async_session_factory() as db:
                jobs_now = (await db.execute(text("""
                    SELECT j.state FROM ingestion_jobs j
                      JOIN tracked_wallets w ON w.id = j.wallet_id
                     WHERE w.address = :a
                """), {"a": address})).scalars().all()
            assert jobs_now == ["PENDING"], (
                f"expected one durable PENDING job, got {jobs_now}"
            )
        finally:
            async with db_module.async_session_factory() as db:
                await db.execute(text(
                    "DELETE FROM wallet_metrics WHERE wallet_id IN "
                    "(SELECT id FROM tracked_wallets WHERE address = :a)"
                ), {"a": address})
                await db.execute(text(
                    "DELETE FROM tracked_wallets WHERE address = :a"
                ), {"a": address})
                await db.commit()

    async def test_without_a_provider_key_the_status_is_honest(
        self, monkeypatch
    ):
        """No key means no ingestion. INGESTING would be a lie."""
        from httpx import ASGITransport, AsyncClient

        from app.main import app
        from tests.integration.namespace import unique_solana_address

        monkeypatch.setattr(settings, "HELIUS_API_KEY", None)
        address = unique_solana_address()
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            resp = await client.post("/api/wallets", json={"address": address})

        try:
            assert resp.status_code == 201, resp.text
            body = resp.json()
            assert body["ingestion_started"] is False
            assert body["status"] != "INGESTING", (
                "a wallet was labelled INGESTING with no provider key, so "
                "no ingestion could possibly run"
            )
        finally:
            async with db_module.async_session_factory() as db:
                await db.execute(text(
                    "DELETE FROM wallet_metrics WHERE wallet_id IN "
                    "(SELECT id FROM tracked_wallets WHERE address = :a)"
                ), {"a": address})
                await db.execute(text(
                    "DELETE FROM tracked_wallets WHERE address = :a"
                ), {"a": address})
                await db.commit()

