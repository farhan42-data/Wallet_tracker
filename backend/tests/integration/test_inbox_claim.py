"""Durable ownership under concurrency (Milestone 2).

Real PostgreSQL, real concurrent AsyncSessions. Nothing here is
sequential calls dressed up as workers: every concurrency test runs its
workers under `asyncio.gather` against separate sessions, so the
database is genuinely the arbiter.

The scenario that motivates the whole design:

    Worker A claims X            generation 1
    Worker A stalls
    Lease expires
    Worker B reclaims X          generation 2
    Worker A wakes up            still believes it owns X

`FOR UPDATE SKIP LOCKED` does nothing here — A's row lock died with its
transaction long ago. Only the generation fence stops A, and it must stop
A from COMPLETING and from leaving downstream side effects behind.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select, text

import app.core.database as db_module
from app.models.inbox import EventObservation, ObservationState, ProcessingAttempt
from app.services.inbox import claim as claim_mod
from app.services.inbox.claim import (
    claim_next, complete, extend_lease, expired_processing, new_worker_id, owns,
)
from tests.integration.namespace import create_namespace, destroy_namespace
from tests.integration.test_transaction_identity import _add_wallet

pytestmark = pytest.mark.asyncio


async def _wallet_id(address: str) -> uuid.UUID:
    from app.models.wallet import TrackedWallet
    async with db_module.async_session_factory() as db:
        return (await db.execute(
            select(TrackedWallet.id).where(TrackedWallet.address == address)
        )).scalar_one()


async def _observe(wid, address, signature, **kw) -> uuid.UUID:
    async with db_module.async_session_factory() as db:
        obs = EventObservation(
            wallet_id=wid, wallet_address=address, signature=signature,
            detected_at=kw.pop("detected_at", datetime.now(timezone.utc)),
            event_source="FIXTURE", **kw,
        )
        db.add(obs)
        await db.commit()
        return obs.id


async def _claim_in_own_session(worker_id, lease=120):
    """One worker, one session — a genuinely independent connection."""
    async with db_module.async_session_factory() as db:
        c = await claim_next(db, worker_id, lease_seconds=lease)
        await db.commit()
        return c


async def _state(obs_id) -> dict:
    async with db_module.async_session_factory() as db:
        return dict((await db.execute(text("""
            SELECT state, claim_generation, attempts, claimed_by
              FROM event_observations WHERE id = :id
        """), {"id": obs_id})).mappings().one())


async def _expire_lease(obs_id) -> None:
    """Move the lease into the past. Real column, no clock mocking."""
    async with db_module.async_session_factory() as db:
        await db.execute(text("""
            UPDATE event_observations
               SET lease_expires_at = now() - interval '1 second'
             WHERE id = :id
        """), {"id": obs_id})
        await db.commit()


class TestCompetingWorkers:
    async def test_only_one_of_two_workers_claims_an_observation(self):
        """TEST 1 — genuinely concurrent, not sequential."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("race"))
        try:
            a, b = await asyncio.gather(
                _claim_in_own_session(new_worker_id()),
                _claim_in_own_session(new_worker_id()),
            )
            winners = [c for c in (a, b) if c is not None]
            assert len(winners) == 1, (
                f"{len(winners)} workers claimed the same observation"
            )
            assert winners[0].generation == 1
            assert winners[0].attempt_number == 1

            row = await _state(obs_id)
            assert row["state"] == ObservationState.PROCESSING.value
            assert row["claim_generation"] == 1
            assert row["attempts"] == 1, (
                f"attempts={row['attempts']} — the counter moved more than "
                f"once for a single successful claim"
            )
        finally:
            await destroy_namespace(ns)

    async def test_only_one_attempt_row_exists(self):
        """The unique constraint is the last line of defence."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("att1"))
        try:
            await asyncio.gather(
                _claim_in_own_session(new_worker_id()),
                _claim_in_own_session(new_worker_id()),
                _claim_in_own_session(new_worker_id()),
                return_exceptions=True,
            )
            async with db_module.async_session_factory() as db:
                n = (await db.execute(
                    select(func.count()).select_from(ProcessingAttempt)
                    .where(ProcessingAttempt.observation_id == obs_id)
                )).scalar()
            assert n == 1, f"{n} attempt rows for one claim"
        finally:
            await destroy_namespace(ns)

    async def test_concurrent_workers_claim_different_observations(self):
        """TEST 2 — the queue must not serialize on one row."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        for i in range(4):
            await _observe(wid, ns.wallet_address, ns.signature(f"multi{i}"),
                           detected_at=datetime.now(timezone.utc)
                           - timedelta(seconds=10 - i))
        try:
            claims = await asyncio.gather(*[
                _claim_in_own_session(new_worker_id()) for _ in range(4)
            ])
            got = [c for c in claims if c is not None]
            assert len(got) == 4, (
                f"only {len(got)} of 4 observations were claimed; workers "
                f"blocked each other instead of skipping locked rows"
            )
            ids = {c.observation_id for c in got}
            assert len(ids) == 4, "two workers claimed the same observation"
        finally:
            await destroy_namespace(ns)


class TestLeaseExpiryAndReclaim:
    async def test_expired_lease_is_reclaimed_at_a_new_generation(self):
        """TEST 3."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("lease"))
        try:
            a = await _claim_in_own_session("worker-A")
            assert a is not None and a.generation == 1

            # Not yet expired: nobody may take it.
            assert await _claim_in_own_session("worker-B") is None, (
                "an observation under a live lease was reclaimed"
            )

            await _expire_lease(obs_id)
            b = await _claim_in_own_session("worker-B")
            assert b is not None, "an expired lease was never reclaimed"
            assert b.generation == 2, f"generation is {b.generation}"
            assert b.attempt_number == 2
            assert b.reclaimed is True

            row = await _state(obs_id)
            assert row["claimed_by"] == "worker-B"
        finally:
            await destroy_namespace(ns)

    async def test_expired_leases_are_observable(self):
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("obs"))
        try:
            await _claim_in_own_session("worker-A")
            async with db_module.async_session_factory() as db:
                assert await expired_processing(db) == []
            await _expire_lease(obs_id)
            async with db_module.async_session_factory() as db:
                stuck = await expired_processing(db)
            assert [r["id"] for r in stuck] == [obs_id], (
                "a lost lease is invisible to an operator"
            )
        finally:
            await destroy_namespace(ns)


class TestStaleWorkerFencing:
    async def test_stale_worker_cannot_complete(self):
        """TEST 4 — the core of the fence."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("stale"))
        try:
            a = await _claim_in_own_session("worker-A")
            await _expire_lease(obs_id)
            b = await _claim_in_own_session("worker-B")
            assert b.generation == 2

            # A wakes up and tries to finish.
            async with db_module.async_session_factory() as db:
                accepted = await complete(db, a)
                await db.commit()
            assert accepted is False, (
                "a stale worker completed an observation owned by a newer "
                "generation"
            )

            row = await _state(obs_id)
            assert row["state"] == ObservationState.PROCESSING.value, (
                f"stale completion changed state to {row['state']}"
            )
            assert row["claim_generation"] == 2
            assert row["claimed_by"] == "worker-B", (
                "worker B's ownership was overwritten by a stale worker"
            )

            # And B can still finish normally.
            async with db_module.async_session_factory() as db:
                assert await complete(db, b) is True
                await db.commit()
            assert (await _state(obs_id))["state"] == (
                ObservationState.COMPLETED.value
            )
        finally:
            await destroy_namespace(ns)

    async def test_stale_worker_cannot_extend_its_lease(self):
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("ext"))
        try:
            a = await _claim_in_own_session("worker-A")
            await _expire_lease(obs_id)
            b = await _claim_in_own_session("worker-B")

            async with db_module.async_session_factory() as db:
                assert await extend_lease(db, a) is False, (
                    "a stale worker renewed a lease it no longer holds"
                )
                await db.commit()
            assert (await _state(obs_id))["claim_generation"] == b.generation
        finally:
            await destroy_namespace(ns)

    async def test_stale_side_effects_roll_back_with_the_fence(self):
        """TEST 5 — rowcount==0 is not the assertion; absence of rows is.

        Simulates TXN B: the stale worker writes a downstream row and
        then hits the fence, in ONE transaction. The fence failing must
        take the downstream write with it.
        """
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("rb"))
        marker = f"stale-{uuid.uuid4().hex[:10]}"
        try:
            a = await _claim_in_own_session("worker-A")
            await _expire_lease(obs_id)
            await _claim_in_own_session("worker-B")

            async with db_module.async_session_factory() as db:
                # Downstream side effect, same transaction as the fence.
                await db.execute(text("""
                    INSERT INTO system_events
                        (id, event_type, severity, source, message,
                         created_at, updated_at)
                    VALUES (:id,'STALE_PROBE','INFO','test',:msg,
                            now(), now())
                """), {"id": uuid.uuid4(), "msg": marker})

                if not await complete(db, a):
                    await db.rollback()      # what Milestone 4 will do
                else:
                    await db.commit()

            async with db_module.async_session_factory() as db:
                leaked = (await db.execute(text("""
                    SELECT count(*) FROM system_events WHERE message = :m
                """), {"m": marker})).scalar()

            assert leaked == 0, (
                f"{leaked} downstream row(s) written by a stale worker "
                f"survived; the fence rejected the completion but the side "
                f"effect committed anyway"
            )
            assert (await _state(obs_id))["state"] == (
                ObservationState.PROCESSING.value
            )
        finally:
            await destroy_namespace(ns)


class TestHeartbeat:
    async def test_a_live_worker_can_extend_and_blocks_reclaim(self):
        """TEST 6."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("hb"))
        try:
            a = await _claim_in_own_session("worker-A", lease=1)
            await _expire_lease(obs_id)

            async with db_module.async_session_factory() as db:
                assert await extend_lease(db, a, lease_seconds=300) is True
                await db.commit()

            assert await _claim_in_own_session("worker-B") is None, (
                "a renewed lease did not prevent reclaim"
            )
            assert (await _state(obs_id))["claim_generation"] == 1
        finally:
            await destroy_namespace(ns)

    async def test_owns_reports_ownership_honestly(self):
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("owns"))
        try:
            a = await _claim_in_own_session("worker-A")
            async with db_module.async_session_factory() as db:
                assert await owns(db, a) is True
            await _expire_lease(obs_id)
            await _claim_in_own_session("worker-B")
            async with db_module.async_session_factory() as db:
                assert await owns(db, a) is False
        finally:
            await destroy_namespace(ns)


class TestReclaimForensics:
    async def test_history_shows_both_generations(self):
        """TEST 7 — earlier evidence must survive the reclaim."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("hist"))
        try:
            await _claim_in_own_session("worker-A")
            await _expire_lease(obs_id)
            b = await _claim_in_own_session("worker-B")
            async with db_module.async_session_factory() as db:
                assert await complete(db, b) is True
                await db.commit()

            async with db_module.async_session_factory() as db:
                rows = (await db.execute(text("""
                    SELECT attempt_number, claim_generation, worker_id, outcome
                      FROM processing_attempts
                     WHERE observation_id = :id
                     ORDER BY attempt_number
                """), {"id": obs_id})).mappings().all()

            assert len(rows) == 2, f"expected 2 attempts, got {len(rows)}"
            assert rows[0]["claim_generation"] == 1
            assert rows[0]["worker_id"] == "worker-A"
            assert rows[0]["outcome"] == "LEASE_EXPIRED", (
                f"attempt 1 outcome is {rows[0]['outcome']!r}; a lost lease "
                f"must be recorded, not left open forever"
            )
            assert rows[1]["claim_generation"] == 2
            assert rows[1]["worker_id"] == "worker-B"
            assert rows[1]["outcome"] == "SUCCEEDED"
        finally:
            await destroy_namespace(ns)


class TestTerminalStatesAreNeverClaimable:
    @pytest.mark.parametrize("state", [
        ObservationState.COMPLETED.value,
        ObservationState.FAILED.value,
        ObservationState.POISONED.value,
        ObservationState.CANCELLED.value,
    ])
    async def test_terminal_state_is_not_claimed(self, state):
        """TEST 8 and TEST 9 (CANCELLED included deliberately)."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address,
                                ns.signature(f"term{state}"))
        try:
            async with db_module.async_session_factory() as db:
                await db.execute(text("""
                    UPDATE event_observations
                       SET state = :s, lease_expires_at = now() - interval '1 hour'
                     WHERE id = :id
                """), {"s": state, "id": obs_id})
                await db.commit()

            assert await _claim_in_own_session("worker-X") is None, (
                f"an observation in terminal state {state} was claimed"
            )
            assert (await _state(obs_id))["state"] == state
        finally:
            await destroy_namespace(ns)

    async def test_a_future_retry_is_not_claimed_early(self):
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("later"))
        try:
            async with db_module.async_session_factory() as db:
                await db.execute(text("""
                    UPDATE event_observations
                       SET state = 'RETRYABLE',
                           next_attempt_at = now() + interval '1 hour'
                     WHERE id = :id
                """), {"id": obs_id})
                await db.commit()
            assert await _claim_in_own_session("worker-X") is None, (
                "a retry scheduled for the future was claimed immediately"
            )
        finally:
            await destroy_namespace(ns)

    async def test_a_due_retry_is_claimed(self):
        """The other direction — backoff must not strand an event."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("due"))
        try:
            async with db_module.async_session_factory() as db:
                await db.execute(text("""
                    UPDATE event_observations
                       SET state = 'RETRYABLE',
                           next_attempt_at = now() - interval '1 second',
                           attempts = 1
                     WHERE id = :id
                """), {"id": obs_id})
                await db.commit()
            c = await _claim_in_own_session("worker-X")
            assert c is not None, "a due retry was never picked up"
            assert c.attempt_number == 2
        finally:
            await destroy_namespace(ns)
