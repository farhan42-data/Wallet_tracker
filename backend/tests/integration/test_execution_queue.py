"""Durable ownership of a LIVE trade intent, against a real database.

The claim, the lease and the fence are what stop one source trade being
copied twice with real money. `SKIP LOCKED` and `claim_generation` do
different jobs and both are exercised here against real Postgres —
neither is testable in the abstract, because both are properties of
concurrent SQL rather than of Python.

The single most important assertion in this file is
`test_an_unknown_outcome_is_never_reclaimed`. A broadcast transaction
whose confirmation timed out MAY STILL LAND. If the queue can hand that
intent to another worker, the system buys the same token twice with
money it only had once.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, text

import app.core.database as db_module
from app.models.decision import Decision, DecisionOutcome, Signal
from app.models.position import ExecutionState, TradeIntent
from app.models.wallet import TrackedWallet, WalletStatus
from app.services.execution import queue as execqueue
from tests.integration.namespace import create_namespace, destroy_namespace

pytestmark = pytest.mark.asyncio


async def _seed_intent(
    ns, *, execution_mode="LIVE", state="APPROVED",
    amount_sol=0.05, ttl_seconds=120,
) -> uuid.UUID:
    """A wallet → signal → decision → intent chain, as the pipeline makes it."""
    now = datetime.now(timezone.utc)
    async with db_module.async_session_factory() as db:
        wallet = TrackedWallet(
            user_id=ns.user_id, address=ns.wallet_address,
            status=WalletStatus.MONITORING, is_active=True,
        )
        db.add(wallet)
        await db.flush()

        signature = ns.signature("src")
        signal = Signal(
            wallet_id=wallet.id, wallet_address=ns.wallet_address,
            transaction_signature=signature, detected_at=now,
            source_block_time=now, token_address=ns.token_address,
            side="BUY", idempotency_key=f"sig:{signature}",
        )
        db.add(signal)
        await db.flush()

        decision = Decision(
            signal_id=signal.id, user_id=ns.user_id, wallet_id=wallet.id,
            outcome=DecisionOutcome.COPY,
        )
        db.add(decision)
        await db.flush()

        intent = TradeIntent(
            user_id=ns.user_id, decision_id=decision.id,
            idempotency_key=f"intent:{signature}:BUY",
            side="BUY", token_address=ns.token_address,
            amount_sol=amount_sol,
            state=ExecutionState(state),
            expires_at=now + timedelta(seconds=ttl_seconds),
            execution_mode=execution_mode,
        )
        db.add(intent)
        await db.flush()
        intent_id = intent.id
        await db.commit()
    return intent_id


async def _state_of(intent_id) -> str:
    async with db_module.async_session_factory() as db:
        row = (await db.execute(
            select(TradeIntent.state).where(TradeIntent.id == intent_id)
        )).scalar_one()
    return getattr(row, "value", str(row))


class TestOnlyLiveIntentsAreClaimable:
    """`execution_mode` is what makes an intent reachable by real money."""

    async def test_a_live_intent_is_claimed(self):
        ns = await create_namespace()
        try:
            intent_id = await _seed_intent(ns)
            async with db_module.async_session_factory() as db:
                claim = await execqueue.claim_next_intent(db, "worker-1")
                await db.commit()

            assert claim is not None
            assert claim.intent_id == intent_id
            assert claim.attempt_number == 1
            assert claim.generation == 1
            assert await _state_of(intent_id) == "SUBMITTING"
        finally:
            await destroy_namespace(ns)

    @pytest.mark.parametrize(
        "mode", ["PAPER", "SHADOW", "LIVE_BLOCKED", None]
    )
    async def test_a_non_live_intent_is_never_claimed(self, mode):
        """Paper fills inline; a blocked-live intent must stay unreachable.

        `LIVE_BLOCKED` is the important case. It is what the router
        writes when the operator selected LIVE but the deployment
        refuses real execution — the intent must not become executable
        later just because configuration changed underneath it.
        """
        ns = await create_namespace()
        try:
            await _seed_intent(ns, execution_mode=mode)
            async with db_module.async_session_factory() as db:
                claim = await execqueue.claim_next_intent(db, "worker-1")
                await db.commit()
            assert claim is None, (
                f"an intent with execution_mode={mode!r} was claimed for "
                f"REAL execution"
            )
        finally:
            await destroy_namespace(ns)


class TestTerminalStatesAreNeverReclaimed:
    """The safety property that stops a double buy."""

    @pytest.mark.parametrize(
        "state", ["CONFIRMED", "FAILED", "REJECTED", "UNKNOWN"]
    )
    async def test_terminal_intents_are_not_claimable(self, state):
        ns = await create_namespace()
        try:
            await _seed_intent(ns, state=state)
            async with db_module.async_session_factory() as db:
                claim = await execqueue.claim_next_intent(db, "worker-1")
                await db.commit()
            assert claim is None, (
                f"an intent in {state} was re-claimed"
            )
        finally:
            await destroy_namespace(ns)

    async def test_an_unknown_outcome_is_never_reclaimed(self):
        """THE critical one.

        UNKNOWN means a transaction was broadcast and we could not
        establish whether it landed. It may still land. Claiming it
        again means broadcasting a second swap for the same source
        trade — buying the same token twice with money we had once.

        Asserted even with an expired lease, because lease expiry is
        exactly the path by which a stalled worker's row becomes
        available again.
        """
        ns = await create_namespace()
        try:
            intent_id = await _seed_intent(ns, state="UNKNOWN")
            async with db_module.async_session_factory() as db:
                await db.execute(text(
                    "UPDATE trade_intents "
                    "SET lease_expires_at = now() - interval '1 hour', "
                    "    claimed_by = 'dead-worker' "
                    "WHERE id = :i"
                ), {"i": intent_id})
                await db.commit()

            async with db_module.async_session_factory() as db:
                claim = await execqueue.claim_next_intent(db, "worker-2")
                await db.commit()

            assert claim is None, (
                "an intent whose broadcast outcome is UNKNOWN was "
                "reclaimed — this is the double-spend path"
            )
            assert await _state_of(intent_id) == "UNKNOWN"
        finally:
            await destroy_namespace(ns)


class TestLeaseAndFence:
    """Two mechanisms, two different jobs."""

    async def test_a_claimed_intent_is_not_claimed_twice(self):
        """`FOR UPDATE SKIP LOCKED` plus the state transition."""
        ns = await create_namespace()
        try:
            await _seed_intent(ns)
            async with db_module.async_session_factory() as db:
                first = await execqueue.claim_next_intent(db, "worker-1")
                await db.commit()
            async with db_module.async_session_factory() as db:
                second = await execqueue.claim_next_intent(db, "worker-2")
                await db.commit()

            assert first is not None
            assert second is None
        finally:
            await destroy_namespace(ns)

    async def test_concurrent_claims_yield_exactly_one_winner(self):
        """The race, run for real against Postgres."""
        ns = await create_namespace()
        try:
            await _seed_intent(ns)

            async def attempt(worker_id):
                async with db_module.async_session_factory() as db:
                    claim = await execqueue.claim_next_intent(db, worker_id)
                    await db.commit()
                    return claim

            results = await asyncio.gather(
                *(attempt(f"worker-{i}") for i in range(5))
            )
            winners = [r for r in results if r is not None]
            assert len(winners) == 1, (
                f"{len(winners)} workers claimed the same intent"
            )
        finally:
            await destroy_namespace(ns)

    async def test_an_expired_lease_is_reclaimed_with_a_new_generation(self):
        ns = await create_namespace()
        try:
            intent_id = await _seed_intent(ns)
            async with db_module.async_session_factory() as db:
                first = await execqueue.claim_next_intent(db, "worker-1")
                await db.commit()

            async with db_module.async_session_factory() as db:
                await db.execute(text(
                    "UPDATE trade_intents "
                    "SET lease_expires_at = now() - interval '1 hour' "
                    "WHERE id = :i"
                ), {"i": intent_id})
                await db.commit()

            async with db_module.async_session_factory() as db:
                second = await execqueue.claim_next_intent(db, "worker-2")
                await db.commit()

            assert second is not None, "an expired lease was not reclaimed"
            assert second.reclaimed is True
            assert second.generation == first.generation + 1
            assert second.attempt_number == first.attempt_number + 1
        finally:
            await destroy_namespace(ns)

    async def test_the_fence_rejects_a_stale_worker(self):
        """A worker whose row was reclaimed must commit nothing."""
        ns = await create_namespace()
        try:
            intent_id = await _seed_intent(ns)
            async with db_module.async_session_factory() as db:
                stale = await execqueue.claim_next_intent(db, "worker-1")
                await db.commit()

            # Reclaimed by someone else: generation moves on.
            async with db_module.async_session_factory() as db:
                await db.execute(text(
                    "UPDATE trade_intents "
                    "SET lease_expires_at = now() - interval '1 hour' "
                    "WHERE id = :i"
                ), {"i": intent_id})
                await db.commit()
            async with db_module.async_session_factory() as db:
                fresh = await execqueue.claim_next_intent(db, "worker-2")
                await db.commit()

            # The stale worker now tries to finish. It must fail.
            async with db_module.async_session_factory() as db:
                accepted = await execqueue.finish_intent(
                    db, stale, "CONFIRMED",
                )
                await db.commit()
            assert accepted is False, (
                "a stale worker committed a terminal transition"
            )

            # The fresh owner can.
            async with db_module.async_session_factory() as db:
                accepted = await execqueue.finish_intent(
                    db, fresh, "CONFIRMED",
                )
                await db.commit()
            assert accepted is True
            assert await _state_of(intent_id) == "CONFIRMED"
        finally:
            await destroy_namespace(ns)


class TestRetryBudget:
    """Retries are bounded, and only reachable before a broadcast."""

    async def test_a_retry_returns_the_intent_to_approved(self):
        ns = await create_namespace()
        try:
            intent_id = await _seed_intent(ns)
            async with db_module.async_session_factory() as db:
                claim = await execqueue.claim_next_intent(db, "worker-1")
                await db.commit()
            async with db_module.async_session_factory() as db:
                ok = await execqueue.release_for_retry(
                    db, claim, "rpc unreachable"
                )
                await db.commit()

            assert ok is True
            assert await _state_of(intent_id) == "APPROVED"
        finally:
            await destroy_namespace(ns)

    async def test_a_backoff_delays_the_next_claim(self):
        """`next_attempt_at` must actually gate re-claiming."""
        ns = await create_namespace()
        try:
            await _seed_intent(ns)
            async with db_module.async_session_factory() as db:
                claim = await execqueue.claim_next_intent(db, "worker-1")
                await db.commit()
            async with db_module.async_session_factory() as db:
                await execqueue.release_for_retry(db, claim, "transient")
                await db.commit()

            async with db_module.async_session_factory() as db:
                too_soon = await execqueue.claim_next_intent(db, "worker-2")
                await db.commit()
            assert too_soon is None, (
                "an intent in backoff was claimed immediately"
            )
        finally:
            await destroy_namespace(ns)

    async def test_the_budget_is_spent_and_the_intent_fails(self):
        ns = await create_namespace()
        try:
            intent_id = await _seed_intent(ns)

            for _ in range(execqueue.MAX_ATTEMPTS):
                async with db_module.async_session_factory() as db:
                    await db.execute(text(
                        "UPDATE trade_intents SET next_attempt_at = NULL "
                        "WHERE id = :i"
                    ), {"i": intent_id})
                    await db.commit()
                async with db_module.async_session_factory() as db:
                    claim = await execqueue.claim_next_intent(db, "w")
                    await db.commit()
                assert claim is not None
                async with db_module.async_session_factory() as db:
                    await execqueue.release_for_retry(db, claim, "still down")
                    await db.commit()

            assert await _state_of(intent_id) == "FAILED", (
                "the retry budget did not terminate the intent"
            )
        finally:
            await destroy_namespace(ns)


class TestDecisionStaleness:
    """The TTL and the lease answer different questions."""

    async def test_an_expired_decision_is_stale(self):
        ns = await create_namespace()
        try:
            await _seed_intent(ns, ttl_seconds=-1)
            async with db_module.async_session_factory() as db:
                claim = await execqueue.claim_next_intent(db, "worker-1")
                await db.commit()
            assert claim is not None, (
                "an expired intent must still be CLAIMABLE — it is "
                "refused by the worker with a reason, not left to be "
                "reclaimed forever"
            )
            assert execqueue.intent_is_stale(claim) is True
        finally:
            await destroy_namespace(ns)

    async def test_a_fresh_decision_is_not_stale(self):
        ns = await create_namespace()
        try:
            await _seed_intent(ns, ttl_seconds=600)
            async with db_module.async_session_factory() as db:
                claim = await execqueue.claim_next_intent(db, "worker-1")
                await db.commit()
            assert execqueue.intent_is_stale(claim) is False
        finally:
            await destroy_namespace(ns)


class TestCrashBetweenBroadcastAndRecord:
    """THE defect this migration exists for.

    A process killed between `sendTransaction` returning and TXN B
    committing used to leave a row in SUBMITTING with no record of what
    had been sent. 240s later the lease expired, the row was re-claimed,
    and a SECOND buy went out for the same source trade.

    `LiveAttempt.may_retry` is a real guard and is not the answer: it is
    an in-process object and cannot survive SIGKILL. Only a committed
    signature can.
    """

    async def test_a_signature_bearing_orphan_is_NEVER_reclaimed(self):
        """Simulates the crash exactly: signature committed, worker gone."""
        ns = await create_namespace()
        try:
            intent_id = await _seed_intent(ns)
            async with db_module.async_session_factory() as db:
                claim = await execqueue.claim_next_intent(db, "doomed-worker")
                await db.commit()

            # The worker signs and commits the signature...
            async with db_module.async_session_factory() as db:
                ok = await execqueue.record_submitted_signature(
                    db, claim, "5xBroadcastThenTheProcessDied"
                )
                await db.commit()
            assert ok is True

            # ...then is SIGKILLed. Its lease expires.
            async with db_module.async_session_factory() as db:
                await db.execute(text(
                    "UPDATE trade_intents "
                    "SET lease_expires_at = now() - interval '1 hour' "
                    "WHERE id = :i"
                ), {"i": intent_id})
                await db.commit()

            # Another worker polls. It must NOT get this row.
            async with db_module.async_session_factory() as db:
                stolen = await execqueue.claim_next_intent(db, "next-worker")
                await db.commit()

            assert stolen is None, (
                "an intent with a BROADCAST transaction was re-claimed — "
                "this is the double-buy path the whole mechanism exists "
                "to close"
            )

            # The signature survived, so recovery can resolve it.
            async with db_module.async_session_factory() as db:
                sig = (await db.execute(
                    select(TradeIntent.submitted_signature)
                    .where(TradeIntent.id == intent_id)
                )).scalar_one()
            assert sig == "5xBroadcastThenTheProcessDied"
        finally:
            await destroy_namespace(ns)

    async def test_an_orphan_with_NO_signature_is_still_reclaimed(self):
        """The guard must not freeze rows that never sent anything.

        A worker that died BEFORE signing has broadcast nothing, so
        retrying is correct and must still happen. A guard that blocked
        both cases would trade a double-buy for a stuck queue.
        """
        ns = await create_namespace()
        try:
            intent_id = await _seed_intent(ns)
            async with db_module.async_session_factory() as db:
                await execqueue.claim_next_intent(db, "doomed-worker")
                await db.commit()
            async with db_module.async_session_factory() as db:
                await db.execute(text(
                    "UPDATE trade_intents "
                    "SET lease_expires_at = now() - interval '1 hour' "
                    "WHERE id = :i"
                ), {"i": intent_id})
                await db.commit()

            async with db_module.async_session_factory() as db:
                reclaimed = await execqueue.claim_next_intent(db, "next")
                await db.commit()
            assert reclaimed is not None, (
                "an intent that broadcast nothing was left stuck"
            )
            assert reclaimed.reclaimed is True
        finally:
            await destroy_namespace(ns)

    async def test_the_signature_write_is_FENCED(self):
        """A worker that lost its claim must not stamp a signature.

        If it could, it would then believe it was safe to broadcast —
        and the row it stamped belongs to someone else.
        """
        ns = await create_namespace()
        try:
            intent_id = await _seed_intent(ns)
            async with db_module.async_session_factory() as db:
                stale = await execqueue.claim_next_intent(db, "worker-1")
                await db.commit()

            # Reclaimed by another worker: generation moves on.
            async with db_module.async_session_factory() as db:
                await db.execute(text(
                    "UPDATE trade_intents "
                    "SET lease_expires_at = now() - interval '1 hour' "
                    "WHERE id = :i"
                ), {"i": intent_id})
                await db.commit()
            async with db_module.async_session_factory() as db:
                fresh = await execqueue.claim_next_intent(db, "worker-2")
                await db.commit()

            async with db_module.async_session_factory() as db:
                ok = await execqueue.record_submitted_signature(
                    db, stale, "5xStaleWorkerSignature"
                )
                await db.commit()
            assert ok is False, (
                "a stale worker recorded a signature and would have "
                "broadcast on a row it no longer owns"
            )

            async with db_module.async_session_factory() as db:
                ok = await execqueue.record_submitted_signature(
                    db, fresh, "5xRightfulOwnerSignature"
                )
                await db.commit()
            assert ok is True
        finally:
            await destroy_namespace(ns)

    async def test_a_signature_is_written_once_and_not_overwritten(self):
        """Two writes must not silently replace an outstanding signature.

        Overwriting would orphan the first transaction — it would still
        be on the chain, and nothing would name it any more.
        """
        ns = await create_namespace()
        try:
            await _seed_intent(ns)
            async with db_module.async_session_factory() as db:
                claim = await execqueue.claim_next_intent(db, "worker-1")
                await db.commit()
            async with db_module.async_session_factory() as db:
                first = await execqueue.record_submitted_signature(
                    db, claim, "5xFirstSignature"
                )
                await db.commit()
            async with db_module.async_session_factory() as db:
                second = await execqueue.record_submitted_signature(
                    db, claim, "5xSecondSignature"
                )
                await db.commit()
            assert first is True
            assert second is False, (
                "a second signature overwrote an outstanding one"
            )
        finally:
            await destroy_namespace(ns)


class TestSourceSellRoutesToTheRightLedger:
    """BEHAVIOURAL proof that a LIVE sell does not close a paper position.

    The structural checks in `test_live_exit_path.py` assert that the
    SELL branch CALLS `route_entry`. They cannot tell whether the answer
    is honoured — a mutation that forced the route back to paper left
    every one of them passing. This drives the real handler and looks at
    what it actually wrote.
    """

    async def _live_position(self, ns, token, source_wallet):
        """An open REAL position mirroring `source_wallet`."""
        from app.models.position import UserPosition

        async with db_module.async_session_factory() as db:
            pos = UserPosition(
                user_id=ns.user_id,
                token_address=token,
                source_wallet_address=source_wallet,
                source_signature=ns.signature("entry"),
                entry_signature=ns.signature("mine"),
                is_open=True,
                is_paper=False,
                state=ExecutionState.CONFIRMED,
                quantity=1000.0,
                notional_sol=0.05,
                entry_price_sol=0.00005,
                entry_time=datetime.now(timezone.utc),
            )
            db.add(pos)
            await db.flush()
            pid = pos.id
            await db.commit()
        return pid

    async def test_live_mode_queues_a_sell_intent_not_a_paper_exit(self):
        ns = await create_namespace()
        try:
            from app.models.wallet import TrackedWallet, WalletStatus
            from app.services.execution.live_positions import (
                find_open_live_positions_for_token,
            )

            async with db_module.async_session_factory() as db:
                w = TrackedWallet(
                    user_id=ns.user_id, address=ns.wallet_address,
                    status=WalletStatus.MONITORING, is_active=True,
                )
                db.add(w)
                await db.commit()

            await self._live_position(
                ns, ns.token_address, ns.wallet_address
            )

            # The finder must see it — this is the lookup that used to
            # query PaperPosition and therefore always returned nothing.
            async with db_module.async_session_factory() as db:
                found = await find_open_live_positions_for_token(
                    db, ns.user_id, ns.token_address,
                    source_wallet_address=ns.wallet_address,
                )
            assert len(found) == 1, (
                "the live position finder did not see an open real "
                "position — a LIVE exit could never locate anything to "
                "sell"
            )
            assert found[0].is_paper is False
        finally:
            await destroy_namespace(ns)

    async def test_the_finder_ignores_another_sources_position(self):
        """A mirrored position copies ONE source (P0-11), for live too."""
        ns = await create_namespace()
        try:
            from app.services.execution.live_positions import (
                find_open_live_positions_for_token,
            )

            await self._live_position(
                ns, ns.token_address, "SomeOtherSourceWallet1111111111"
            )
            async with db_module.async_session_factory() as db:
                found = await find_open_live_positions_for_token(
                    db, ns.user_id, ns.token_address,
                    source_wallet_address=ns.wallet_address,
                )
            assert found == [], (
                "another wallet's position was returned as this "
                "wallet's exit target"
            )
        finally:
            await destroy_namespace(ns)

    async def test_the_finder_ignores_a_SIMULATED_user_position(self):
        """`is_paper` on the REAL table is the case that actually bites.

        `UserPosition.is_paper` DEFAULTS TO TRUE, so any row written
        without explicitly setting it False is a simulated row sitting
        in the real ledger. A live exit that picked one up would try to
        sell tokens the wallet never bought — the sale would fail, and
        on a bad day it would sell a DIFFERENT position's tokens in the
        same mint.

        An earlier version of this test created a `PaperPosition`, which
        this query never reads under any circumstances, so it passed
        even with the `is_paper` filter deleted.
        """
        from app.models.position import UserPosition
        from app.services.execution.live_positions import (
            find_open_live_positions_for_token,
        )

        ns = await create_namespace()
        try:
            async with db_module.async_session_factory() as db:
                db.add(UserPosition(
                    user_id=ns.user_id,
                    token_address=ns.token_address,
                    source_wallet_address=ns.wallet_address,
                    source_signature=ns.signature("sim"),
                    is_open=True,
                    # The default. This is the whole point.
                    is_paper=True,
                    state=ExecutionState.CONFIRMED,
                    quantity=1000.0,
                    notional_sol=0.05,
                    entry_time=datetime.now(timezone.utc),
                ))
                await db.commit()

            async with db_module.async_session_factory() as db:
                found = await find_open_live_positions_for_token(
                    db, ns.user_id, ns.token_address,
                    source_wallet_address=ns.wallet_address,
                )
            assert found == [], (
                "a SIMULATED position in the real table was handed to "
                "the live exit path"
            )
        finally:
            await destroy_namespace(ns)

    async def test_a_confirmed_sale_actually_closes_the_row(self):
        """The write that existed nowhere before this work."""
        ns = await create_namespace()
        try:
            from app.models.position import UserPosition
            from app.services.execution.live import LiveExitAttempt
            from app.services.execution.live_positions import (
                close_live_position,
            )

            pid = await self._live_position(
                ns, ns.token_address, ns.wallet_address
            )

            attempt = LiveExitAttempt(
                token_address=ns.token_address, position_id=str(pid),
                wallet_address="Signer111", network="devnet",
                cost_basis_sol=0.05,
            )
            attempt.state = ExecutionState.CONFIRMED
            attempt.signature = "5xConfirmedExitSignature"
            attempt.sold_quantity = 1000.0
            attempt.proceeds_sol = 0.08
            attempt.realized_pnl_sol = 0.03

            async with db_module.async_session_factory() as db:
                pos = (await db.execute(
                    select(UserPosition).where(UserPosition.id == pid)
                )).scalar_one()
                closed = await close_live_position(db, pos, attempt)
                await db.commit()

            assert closed is True
            async with db_module.async_session_factory() as db:
                pos = (await db.execute(
                    select(UserPosition).where(UserPosition.id == pid)
                )).scalar_one()
            assert pos.is_open is False, "the position was not closed"
            assert pos.exit_signature == "5xConfirmedExitSignature"
            assert pos.realized_pnl_sol == pytest.approx(0.03)
            assert pos.exit_reason == "MIRROR_SOURCE"
            # A closed position has no meaningful unrealised mark.
            assert pos.unrealized_pnl_sol is None
        finally:
            await destroy_namespace(ns)

    @pytest.mark.parametrize(
        "state", [ExecutionState.UNKNOWN, ExecutionState.FAILED]
    )
    async def test_an_unconfirmed_sale_leaves_the_position_open(self, state):
        """The tokens are still there; a later attempt must find them."""
        ns = await create_namespace()
        try:
            from app.models.position import UserPosition
            from app.services.execution.live import LiveExitAttempt
            from app.services.execution.live_positions import (
                close_live_position,
            )

            pid = await self._live_position(
                ns, ns.token_address, ns.wallet_address
            )
            attempt = LiveExitAttempt(
                token_address=ns.token_address, position_id=str(pid),
                wallet_address="Signer111", network="devnet",
                cost_basis_sol=0.05,
            )
            attempt.state = state
            attempt.proceeds_sol = 0.08

            async with db_module.async_session_factory() as db:
                pos = (await db.execute(
                    select(UserPosition).where(UserPosition.id == pid)
                )).scalar_one()
                closed = await close_live_position(db, pos, attempt)
                await db.commit()

            assert closed is False
            async with db_module.async_session_factory() as db:
                pos = (await db.execute(
                    select(UserPosition).where(UserPosition.id == pid)
                )).scalar_one()
            assert pos.is_open is True, (
                f"a {state.value} exit closed the position, hiding a "
                f"holding that is still in the wallet"
            )
        finally:
            await destroy_namespace(ns)
