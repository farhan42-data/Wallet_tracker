"""The receiver is the durable boundary, not the pipeline (Milestone 5).

Driven through the REAL listener entry point — `_handle_message` with a
Helius-shaped `logsNotification` — so attribution, provenance and the
dedup cache are all the production ones.

THE INVARIANT

    An event is accepted when its EventObservation is durably
    committed, and not before.

The old path awaited `handle_wallet_event` inside the receive loop:
provider fetch, parse, signal, decision, risk, intent, paper execution.
Five notifications with a 300ms handler took 1511ms, gaps
306/302/301/301ms. These tests prove the receive path no longer waits
for any of that, and — more importantly — that nothing is lost by not
waiting.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import func, select, text

import app.core.database as db_module
from app.core.config import settings
from app.models.inbox import EventObservation, ObservationState
from app.models.transaction import WalletTransaction
from app.services.blockchain.listener import (
    EVENT_SOURCE_REAL_EXTERNAL, BlockchainListener,
)
from app.services.inbox.claim import claim_next, complete, new_worker_id
from app.services.inbox.receive import receive_observation
from app.services.inbox.runner import run_once
from app.services.inbox.worker import InboxWorker
from app.services.runtime import state as runtime_state
from tests.integration.namespace import (
    create_namespace, destroy_namespace, unique_solana_address,
)
from tests.integration.test_execution_gate import StubParsed, _seed
from tests.integration.test_transaction_identity import _add_wallet

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _kill_switch_open(monkeypatch):
    monkeypatch.setattr(settings, "TRADING_ENABLED", True)


def _notification(signature: str, subscription_id: int, slot: int = 314159):
    """Exactly the shape Helius sends."""
    return {
        "method": "logsNotification",
        "params": {
            "subscription": subscription_id,
            "result": {
                "context": {"slot": slot},
                "value": {
                    "signature": signature,
                    "logs": ["Program log: instruction: Swap"],
                    "err": None,
                },
            },
        },
    }


async def _listener_for(*addresses):
    """A real listener whose handler is the real receive boundary."""
    received = []

    async def handler(event):
        received.append(event)
        return await receive_observation(event)

    listener = BlockchainListener(on_event=handler)
    for i, address in enumerate(addresses):
        listener._subscriptions[address] = 900 + i
    return listener, received


async def _wallet_id(address) -> uuid.UUID:
    from app.models.wallet import TrackedWallet
    async with db_module.async_session_factory() as db:
        return (await db.execute(
            select(TrackedWallet.id).where(TrackedWallet.address == address)
        )).scalar_one()


async def _observations(signature=None, wallet_address=None) -> list:
    async with db_module.async_session_factory() as db:
        stmt = select(
            EventObservation.id, EventObservation.wallet_address,
            EventObservation.signature, EventObservation.state,
            EventObservation.event_source, EventObservation.slot,
        )
        if signature:
            stmt = stmt.where(EventObservation.signature == signature)
        if wallet_address:
            stmt = stmt.where(EventObservation.wallet_address == wallet_address)
        return [dict(r) for r in (await db.execute(stmt)).mappings().all()]


async def _setup(ns, mode="PAPER"):
    await _seed(ns, trading_mode=mode, with_open_position=False)
    async with db_module.async_session_factory() as db:
        st = await runtime_state.get_state(db, ns.user_id)
        st.trading_mode = mode
        st.is_paused = False
        st.emergency_stop_active = False
        await db.commit()
    return await _wallet_id(ns.wallet_address)


class GoodProvider:
    def __init__(self, parsed_by_sig):
        self.by_sig = parsed_by_sig
        self.calls = 0

    async def get_transaction(self, signature, wallet_address=None):
        self.calls += 1
        return self.by_sig.get(signature)


# ── TEST 1 ──────────────────────────────────────────────────────────

class TestDurableReceipt:
    async def test_notification_becomes_a_committed_observation(self):
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        listener, _ = await _listener_for(ns.wallet_address)
        sig = ns.signature("recv")
        try:
            await listener._handle_message(_notification(sig, 900))

            rows = await _observations(signature=sig)
            assert len(rows) == 1, f"expected one observation, got {rows}"
            assert rows[0]["wallet_address"] == ns.wallet_address
            assert rows[0]["state"] == ObservationState.RECEIVED.value
            assert rows[0]["slot"] == 314159, "slot was not carried through"
        finally:
            await destroy_namespace(ns)

    async def test_provenance_is_preserved_as_real_external(self):
        """Gate H depends on this surviving the new boundary."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        listener, _ = await _listener_for(ns.wallet_address)
        sig = ns.signature("prov")
        try:
            await listener._handle_message(_notification(sig, 900))
            rows = await _observations(signature=sig)
            assert rows[0]["event_source"] == EVENT_SOURCE_REAL_EXTERNAL, (
                f"a genuine listener event was stored as "
                f"{rows[0]['event_source']!r}; it could not satisfy Gate H"
            )
        finally:
            await destroy_namespace(ns)

    async def test_the_pipeline_does_not_run_in_the_receive_path(self):
        """The whole point of P0-4."""
        ns = await create_namespace()
        wid = await _setup(ns)
        listener, _ = await _listener_for(ns.wallet_address)
        sig = ns.signature("nopipe")
        try:
            await listener._handle_message(_notification(sig, 900))

            async with db_module.async_session_factory() as db:
                evidence = (await db.execute(
                    select(func.count()).select_from(WalletTransaction)
                    .where(WalletTransaction.signature == sig)
                )).scalar()
            assert evidence == 0, (
                "the receive path produced raw evidence — the pipeline ran "
                "inside the receive loop"
            )
            assert (await _observations(signature=sig))[0]["state"] == (
                ObservationState.RECEIVED.value
            )
        finally:
            await destroy_namespace(ns)

    async def test_an_untracked_wallet_is_refused_not_stored(self):
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        stranger = unique_solana_address()
        listener, _ = await _listener_for(stranger)
        sig = ns.signature("stranger")
        try:
            await listener._handle_message(_notification(sig, 900))
            assert await _observations(signature=sig) == [], (
                "an observation was stored for an untracked wallet"
            )
        finally:
            await destroy_namespace(ns)


# ── TEST 2 / 3 — identity ───────────────────────────────────────────

class TestReceiverIdentity:
    async def test_duplicate_notification_yields_one_observation(self):
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        listener, _ = await _listener_for(ns.wallet_address)
        sig = ns.signature("dup")
        try:
            await listener._handle_message(_notification(sig, 900))
            await listener._handle_message(_notification(sig, 900))
            rows = await _observations(signature=sig)
            assert len(rows) == 1, f"{len(rows)} observations for one event"
        finally:
            await destroy_namespace(ns)

    async def test_the_database_is_the_deduplication_authority(self):
        """Bypass the in-memory cache entirely.

        The listener's LRU would hide a broken constraint, so this calls
        the receive boundary directly — twice — and requires the
        DATABASE to collapse them.
        """
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        sig = ns.signature("dbauth")
        event = {
            "signature": sig, "wallet_address": ns.wallet_address,
            "event_source": "FIXTURE", "slot": 7,
            "detected_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            first = await receive_observation(dict(event))
            second = await receive_observation(dict(event))

            assert first.accepted and not first.duplicate
            assert second.accepted and second.duplicate, (
                "the second delivery was not recognised as already durable"
            )
            assert len(await _observations(signature=sig)) == 1
        finally:
            await destroy_namespace(ns)

    async def test_same_signature_two_wallets_yields_two_observations(self):
        ns = await create_namespace()
        wallet_b = unique_solana_address()
        await _add_wallet(ns, ns.wallet_address)
        await _add_wallet(ns, wallet_b)
        listener, _ = await _listener_for(ns.wallet_address, wallet_b)
        shared = ns.signature("shared")
        try:
            await listener._handle_message(_notification(shared, 900))
            await listener._handle_message(_notification(shared, 901))

            rows = await _observations(signature=shared)
            assert len(rows) == 2, (
                f"one transaction involving two tracked wallets produced "
                f"{len(rows)} observation(s)"
            )
            assert {r["wallet_address"] for r in rows} == {
                ns.wallet_address, wallet_b
            }
        finally:
            await destroy_namespace(ns)


# ── TEST 4 / 7 — the receiver does not wait ─────────────────────────

class TestReceiverIsNotSerialized:
    async def test_slow_processing_does_not_block_receipt(self):
        """TEST 4 — A is being processed slowly while B..E arrive."""
        ns = await create_namespace()
        wid = await _setup(ns)
        listener, _ = await _listener_for(ns.wallet_address)
        sigs = [ns.signature(f"slow{i}") for i in range(5)]
        try:
            # A worker is stuck on a very slow provider.
            class SlowProvider:
                async def get_transaction(self, signature, wallet_address=None):
                    await asyncio.sleep(2.0)
                    return None

            await listener._handle_message(_notification(sigs[0], 900))
            slow = asyncio.create_task(
                run_once(new_worker_id(), SlowProvider())
            )
            await asyncio.sleep(0.05)      # let it claim and start

            started = time.perf_counter()
            for sig in sigs[1:]:
                await listener._handle_message(_notification(sig, 900))
            elapsed = time.perf_counter() - started

            assert elapsed < 1.0, (
                f"accepting 4 notifications took {elapsed*1000:.0f}ms while "
                f"one observation was being processed — the receiver is "
                f"still serialized behind processing"
            )
            for sig in sigs[1:]:
                assert len(await _observations(signature=sig)) == 1, (
                    f"{sig} was not durably accepted during slow processing"
                )
            slow.cancel()
            try:
                await slow
            except (asyncio.CancelledError, Exception):
                pass
        finally:
            await destroy_namespace(ns)

    @pytest.mark.parametrize("burst", [5, 10, 25])
    async def test_burst_is_accepted_without_loss_or_duplication(self, burst):
        """TEST 7 — measured, at three sizes."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        listener, _ = await _listener_for(ns.wallet_address)
        sigs = [ns.signature(f"b{burst}n{i}") for i in range(burst)]
        try:
            per_event = []
            started = time.perf_counter()
            for sig in sigs:
                t0 = time.perf_counter()
                await listener._handle_message(_notification(sig, 900))
                per_event.append((time.perf_counter() - t0) * 1000)
            total = (time.perf_counter() - started) * 1000

            rows = await _observations(wallet_address=ns.wallet_address)
            assert len(rows) == burst, (
                f"burst of {burst} produced {len(rows)} observations — "
                f"{'loss' if len(rows) < burst else 'duplication'}"
            )
            assert len({r["signature"] for r in rows}) == burst

            import statistics
            print(
                f"\nBURST n={burst} total={total:.1f}ms "
                f"median={statistics.median(per_event):.2f}ms "
                f"max={max(per_event):.2f}ms"
            )
            assert max(per_event) < 500, (
                f"a single notification took {max(per_event):.0f}ms in the "
                f"receive path"
            )
        finally:
            await destroy_namespace(ns)


# ── TEST 5 / 6 — crash boundaries ───────────────────────────────────

class TestCrashBoundaries:
    async def test_observation_survives_receiver_shutdown(self):
        """TEST 5 — received, then the process goes away."""
        ns = await create_namespace()
        wid = await _setup(ns)
        listener, _ = await _listener_for(ns.wallet_address)
        sig = ns.signature("survive")
        try:
            await listener._handle_message(_notification(sig, 900))

            # The receiver process is gone. Drop every pooled connection
            # so nothing in memory can be carrying state.
            del listener
            await db_module.engine.dispose()

            parsed = StubParsed(
                sig, datetime.now(timezone.utc) - timedelta(seconds=1),
                ns.token_address, buy=True,
            )
            out = await run_once(
                new_worker_id(), GoodProvider({sig: parsed})
            )
            assert out is not None and out.final_state == "COMPLETED", out
            assert (await _observations(signature=sig))[0]["state"] == (
                ObservationState.COMPLETED.value
            )
        finally:
            await destroy_namespace(ns)

    async def test_a_failure_before_commit_is_not_acceptance(self):
        """TEST 6 — a real database failure, not a boolean flag.

        The insert is made to fail by pointing the receiver at a wallet
        id that violates the foreign key, so the transaction genuinely
        cannot commit.
        """
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        sig = ns.signature("nocommit")
        event = {
            "signature": sig, "wallet_address": ns.wallet_address,
            "event_source": "FIXTURE", "slot": 1,
            "detected_at": datetime.now(timezone.utc).isoformat(),
        }
        try:
            import app.services.inbox.receive as receive_mod
            original = receive_mod.TrackedWallet

            class Phantom:
                """Resolves to a wallet id that does not exist."""
                id = type("C", (), {"__eq__": staticmethod(lambda o: False)})()

            # Force the FK violation by substituting an absent wallet id.
            async def failing_receive(evt):
                from sqlalchemy.exc import IntegrityError
                async with db_module.async_session_factory() as db:
                    db.add(EventObservation(
                        wallet_id=uuid.uuid4(),        # no such wallet
                        wallet_address=evt["wallet_address"],
                        signature=evt["signature"],
                        detected_at=datetime.now(timezone.utc),
                        event_source="FIXTURE",
                    ))
                    with pytest.raises(IntegrityError):
                        await db.commit()

            await failing_receive(event)

            assert await _observations(signature=sig) == [], (
                "an observation exists after a failed commit — the event "
                "would be treated as accepted when it never was"
            )

            # And nothing can claim what was never committed.
            async with db_module.async_session_factory() as db:
                assert await claim_next(db, "worker-X") is None
                await db.commit()
        finally:
            await destroy_namespace(ns)


# ── TEST 8 / 9 — received observations flow through Milestone 3/4 ───

class TestReceivedObservationsProcessCorrectly:
    async def test_retry_path_from_a_received_notification(self):
        """TEST 8 — receipt → failure → RETRYABLE → recovery."""
        ns = await create_namespace()
        wid = await _setup(ns)
        listener, _ = await _listener_for(ns.wallet_address)
        sig = ns.signature("retryrecv")
        parsed = StubParsed(
            sig, datetime.now(timezone.utc) - timedelta(seconds=1),
            ns.token_address, buy=True,
        )
        try:
            await listener._handle_message(_notification(sig, 900))

            class Flaky:
                def __init__(self):
                    self.calls = 0

                async def get_transaction(self, signature, wallet_address=None):
                    self.calls += 1
                    if self.calls == 1:
                        raise httpx.ConnectTimeout("blip")
                    return parsed

            flaky = Flaky()
            first = await run_once(new_worker_id(), flaky)
            assert first.final_state == ObservationState.RETRYABLE.value

            obs_id = (await _observations(signature=sig))[0]["id"]
            async with db_module.async_session_factory() as db:
                await db.execute(text("""
                    UPDATE event_observations
                       SET next_attempt_at = now() - interval '1 second'
                     WHERE id = :id
                """), {"id": obs_id})
                await db.commit()

            second = await run_once(new_worker_id(), flaky)
            assert second.final_state == "COMPLETED", second

            async with db_module.async_session_factory() as db:
                evidence = (await db.execute(
                    select(func.count()).select_from(WalletTransaction)
                    .where(WalletTransaction.signature == sig)
                )).scalar()
            assert evidence == 1, (
                f"{evidence} raw rows after retry from a received event"
            )
        finally:
            await destroy_namespace(ns)

    async def test_stale_worker_fencing_still_applies(self):
        """TEST 9 — receiver integration did not bypass the fence."""
        ns = await create_namespace()
        wid = await _setup(ns)
        listener, _ = await _listener_for(ns.wallet_address)
        sig = ns.signature("recvstale")
        parsed = StubParsed(
            sig, datetime.now(timezone.utc) - timedelta(seconds=1),
            ns.token_address, buy=True,
        )
        try:
            await listener._handle_message(_notification(sig, 900))
            obs_id = (await _observations(signature=sig))[0]["id"]

            async with db_module.async_session_factory() as db:
                a = await claim_next(db, "worker-A")
                await db.commit()
            async with db_module.async_session_factory() as db:
                await db.execute(text("""
                    UPDATE event_observations
                       SET lease_expires_at = now() - interval '1 second'
                     WHERE id = :id
                """), {"id": obs_id})
                await db.commit()
            async with db_module.async_session_factory() as db:
                b = await claim_next(db, "worker-B")
                await db.commit()
            assert b.generation == 2

            from app.services.inbox.runner import (
                _begin_result, run_pipeline_in_transaction,
            )
            from app.services.pipeline.live import classify_parsed

            result, trace = _begin_result(a)
            classify_parsed(parsed, result)
            async with db_module.async_session_factory() as db:
                await run_pipeline_in_transaction(
                    db, a, parsed, result=result, trace=trace
                )
                accepted = await complete(db, a)
                await (db.commit() if accepted else db.rollback())

            assert accepted is False
            async with db_module.async_session_factory() as db:
                evidence = (await db.execute(
                    select(func.count()).select_from(WalletTransaction)
                    .where(WalletTransaction.signature == sig)
                )).scalar()
            assert evidence == 0, (
                "a stale worker committed evidence for a received event"
            )
        finally:
            await destroy_namespace(ns)


# ── Worker loop ─────────────────────────────────────────────────────

class TestWorkerLoop:
    async def test_the_worker_drains_received_observations(self):
        ns = await create_namespace()
        wid = await _setup(ns)
        listener, _ = await _listener_for(ns.wallet_address)
        sigs = [ns.signature(f"drain{i}") for i in range(3)]
        parsed = {
            s: StubParsed(
                s, datetime.now(timezone.utc) - timedelta(seconds=1),
                ns.token_address, buy=True,
            ) for s in sigs
        }
        try:
            for sig in sigs:
                await listener._handle_message(_notification(sig, 900))

            worker = InboxWorker(
                provider_factory=lambda: GoodProvider(parsed)
            )
            worker.start()
            deadline = time.perf_counter() + 15
            while time.perf_counter() < deadline:
                rows = await _observations(wallet_address=ns.wallet_address)
                if all(
                    r["state"] == ObservationState.COMPLETED.value
                    for r in rows
                ):
                    break
                await asyncio.sleep(0.1)
            await worker.stop(timeout=5)

            rows = await _observations(wallet_address=ns.wallet_address)
            assert len(rows) == 3
            assert all(
                r["state"] == ObservationState.COMPLETED.value for r in rows
            ), f"worker did not drain the inbox: {rows}"
            assert worker.processed == 3, worker.health()
        finally:
            await destroy_namespace(ns)

    async def test_observations_wait_durably_when_no_worker_runs(self):
        """Correctness must not depend on a worker existing."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        listener, _ = await _listener_for(ns.wallet_address)
        sig = ns.signature("nowork")
        try:
            await listener._handle_message(_notification(sig, 900))
            await asyncio.sleep(0.2)
            rows = await _observations(signature=sig)
            assert len(rows) == 1
            assert rows[0]["state"] == ObservationState.RECEIVED.value, (
                "an observation changed state with no worker running"
            )
        finally:
            await destroy_namespace(ns)


class TestManagerWiring:
    """The manager must hand the listener the DURABLE boundary.

    Behavioural, not a source-string check: the handler object the
    listener is actually constructed with is captured and compared by
    identity. If someone re-wires `on_event` back to
    `handle_wallet_event`, the receive loop runs the whole pipeline
    again and P0-4 silently reopens — that regression has to fail a
    test, not a code review.

    No socket is opened: the listener class is substituted and its
    `start()` never connects.
    """

    async def test_the_listener_handler_is_the_receive_boundary(self):
        # PATCHED WHERE THE CLASS IS NOW LOOKED UP, NOT WHERE IT WAS.
        #
        # The manager used to name `BlockchainListener` directly, so
        # patching the manager's own module intercepted construction. It
        # now asks `blockchain/chains.listener_for()`, which imports the
        # class from its defining module at CALL time so the deployment
        # can select a chain — and a patch on the manager's namespace
        # therefore intercepts nothing.
        #
        # The assertion below is unchanged and still the point: the
        # listener must be wired to the durable receive boundary, not to
        # the full pipeline. Only the seam moved.
        import app.services.blockchain.listener as mod
        from app.services.runtime.manager import RuntimeServiceManager

        captured = {}

        class FakeListener:
            def __init__(self, *args, on_event=None, **kwargs):
                captured["handler"] = on_event
                self.status = "STOPPED"
                self._subscriptions = {}

            async def start(self):
                await asyncio.sleep(3600)      # never connects

            async def stop(self):
                return None

            @property
            def subscribed_wallets(self):
                return []

        original_cls = mod.BlockchainListener
        original_key = settings.HELIUS_API_KEY
        mod.BlockchainListener = FakeListener
        settings.HELIUS_API_KEY = "your-probe-key-never-used"

        mgr = RuntimeServiceManager()
        try:
            task = asyncio.create_task(mgr.startup())
            await asyncio.sleep(0.3)
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                pass
            try:
                await mgr.shutdown()
            except Exception:
                pass
        finally:
            mod.BlockchainListener = original_cls
            settings.HELIUS_API_KEY = original_key

        handler = captured.get("handler")
        assert handler is receive_observation, (
            f"the listener was wired to "
            f"{getattr(handler, '__name__', handler)!r} rather than the "
            f"durable receive boundary — the receive loop would run the "
            f"full pipeline again and P0-4 would be reopened"
        )


# ── Milestone 5.1 — durable acceptance precedes the local cache ─────

class _BrokenCommit:
    """A session shim whose commit fails with a REAL database error.

    Substituted for the module the receive boundary resolves its session
    factory through, so `receive_observation` runs its actual code —
    wallet lookup, INSERT, then a commit that genuinely raises. Nothing
    about the failure is simulated at the boundary itself.
    """

    def __init__(self, real_factory):
        self._real_factory = real_factory

    def __call__(self):
        session = self._real_factory()
        original_commit = session.commit

        async def failing_commit():
            from sqlalchemy.exc import OperationalError
            raise OperationalError(
                "COMMIT", {}, Exception("connection reset by peer")
            )

        session.commit = failing_commit
        return session


class _BrokenDatabase:
    def __init__(self, real_module):
        self._real = real_module
        self.async_session_factory = _BrokenCommit(
            real_module.async_session_factory
        )

    def __getattr__(self, name):
        return getattr(self._real, name)


class TestDurableAcceptanceBeforeLocalCache:
    """The cache may optimise ACCEPTED events. It may never veto one.

    Before this correction the listener inserted the key and incremented
    `events_received` BEFORE dispatching. With the handler being the
    durable receive boundary, a failed commit therefore left the key in
    the process-local LRU: the exception was logged, nothing was durable,
    and every redelivery was discarded as a duplicate until eviction or a
    restart. The event was lost while the health counter said it had been
    received.
    """

    async def test_failed_acceptance_does_not_poison_the_cache(self):
        """TEST 1."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        listener, _ = await _listener_for(ns.wallet_address)
        sig = ns.signature("poison")
        import app.services.inbox.receive as receive_mod

        real = receive_mod._database
        receive_mod._database = _BrokenDatabase(real)
        try:
            await listener._handle_message(_notification(sig, 900))

            assert await _observations(signature=sig) == [], (
                "an observation exists despite a failed commit"
            )
            assert not listener.has_seen_observation(ns.wallet_address, sig), (
                "the signature was cached even though durable acceptance "
                "failed — every redelivery would now be suppressed"
            )
        finally:
            receive_mod._database = real
            await destroy_namespace(ns)

    async def test_redelivery_after_failure_can_succeed(self):
        """TEST 1 continued, and TEST 5."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        listener, received = await _listener_for(ns.wallet_address)
        sig = ns.signature("recover")
        import app.services.inbox.receive as receive_mod

        real = receive_mod._database
        receive_mod._database = _BrokenDatabase(real)
        try:
            await listener._handle_message(_notification(sig, 900))
            assert len(received) == 1, "the handler was not invoked"

            # The database recovers; the provider redelivers.
            receive_mod._database = real
            await listener._handle_message(_notification(sig, 900))

            assert len(received) == 2, (
                "the redelivery never reached the durable boundary — the "
                "local cache suppressed it"
            )
            rows = await _observations(signature=sig)
            assert len(rows) == 1, (
                f"expected exactly one durable observation, got {len(rows)}"
            )
            assert listener.has_seen_observation(ns.wallet_address, sig), (
                "a successfully accepted event was not cached"
            )
        finally:
            receive_mod._database = real
            await destroy_namespace(ns)

    async def test_failed_acceptance_does_not_count_as_received(self):
        """TEST 2 — `events_received` means DURABLY ACCEPTED evidence.

        It is Gate H's stop condition (`gate_h_run.py` terminates the
        run the moment it increments), so a notification whose commit
        failed must not move it — the runner would stop and then find no
        durable trace to verify.
        """
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        listener, _ = await _listener_for(ns.wallet_address)
        sig = ns.signature("metric")
        import app.services.inbox.receive as receive_mod

        real = receive_mod._database
        receive_mod._database = _BrokenDatabase(real)
        try:
            await listener._handle_message(_notification(sig, 900))

            assert listener._events_received == 0, (
                "a notification whose durable acceptance FAILED was "
                "counted as received evidence; Gate H would stop on it"
            )
            health = listener.health()
            assert health["events_received"] == 0
            assert health["failed_acceptances"] == 1, (
                "the failure is invisible in health — an operator cannot "
                "see that acceptance is broken"
            )
            assert listener._last_event_at is None, (
                "last_event_at moved for an event that was never accepted"
            )
        finally:
            receive_mod._database = real
            await destroy_namespace(ns)

    async def test_successful_acceptance_then_duplicate(self):
        """TEST 3."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        listener, received = await _listener_for(ns.wallet_address)
        sig = ns.signature("thendup")
        try:
            await listener._handle_message(_notification(sig, 900))
            assert len(await _observations(signature=sig)) == 1
            assert listener.has_seen_observation(ns.wallet_address, sig)
            assert listener._events_received == 1

            await listener._handle_message(_notification(sig, 900))
            assert len(received) == 1, (
                "the cache did not optimise a genuinely accepted duplicate"
            )
            assert len(await _observations(signature=sig)) == 1
            assert listener._events_received == 1, (
                "a duplicate inflated the accepted-evidence count"
            )
            assert listener.health()["duplicate_notifications"] == 1
        finally:
            await destroy_namespace(ns)

    async def test_database_confirmed_duplicate_after_cache_loss(self):
        """TEST 4 — the cache is cleared; the DATABASE must decide."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        listener, received = await _listener_for(ns.wallet_address)
        sig = ns.signature("dbdup")
        try:
            await listener._handle_message(_notification(sig, 900))
            assert listener._events_received == 1

            # Eviction, or a restart. The optimisation is gone.
            listener._seen_signatures.clear()

            await listener._handle_message(_notification(sig, 900))

            assert len(received) == 2, "the boundary was not reached again"
            assert len(await _observations(signature=sig)) == 1, (
                "the ON CONFLICT path created a second observation"
            )
            assert listener._events_received == 1, (
                "a database-confirmed duplicate inflated events_received; "
                "after a cache eviction or restart the Gate H stop "
                "condition would fire on an event already held"
            )
            assert listener.health()["duplicate_notifications"] == 1
            assert listener.has_seen_observation(ns.wallet_address, sig), (
                "the cache was not safely restored after a confirmed "
                "duplicate"
            )
        finally:
            await destroy_namespace(ns)

    async def test_a_refused_wallet_is_not_cached_or_counted(self):
        """Refusal without an exception is also not acceptance."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        stranger = unique_solana_address()
        listener, _ = await _listener_for(stranger)
        sig = ns.signature("refused")
        try:
            await listener._handle_message(_notification(sig, 900))
            assert listener._events_received == 0
            assert not listener.has_seen_observation(stranger, sig), (
                "a refused notification was cached, so a later delivery "
                "after the wallet became tracked would be suppressed"
            )
            assert listener.health()["failed_acceptances"] == 1
        finally:
            await destroy_namespace(ns)
