"""Milestone 1 — observation identity, enforced by the database.

Schema only. Nothing routes live events through the inbox yet, so these
tests assert what the SCHEMA guarantees, not what a worker does.

The point of the inbox is that `wallet_transactions` stops being the
completion marker. These tests establish the two properties that make
that possible: an observation is unique per (wallet, signature), and its
lifecycle state is a separate fact from whether evidence exists.

Asserted against real PostgreSQL constraints. A test that only checks a
Python model would pass while the migration created no constraint at
all — and the migration is what production runs.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

import app.core.database as db_module
from app.models.inbox import (
    CLAIMABLE_STATES, TERMINAL_STATES, EventObservation, ObservationState,
    ProcessingAttempt,
)
from app.models.transaction import TransactionType, WalletTransaction
from tests.integration.namespace import (
    create_namespace, destroy_namespace, unique_solana_address,
)
from tests.integration.test_transaction_identity import _add_wallet

pytestmark = pytest.mark.asyncio


async def _wallet_id(address: str) -> uuid.UUID:
    from app.models.wallet import TrackedWallet
    async with db_module.async_session_factory() as db:
        return (await db.execute(
            select(TrackedWallet.id).where(TrackedWallet.address == address)
        )).scalar_one()


async def _observe(wallet_id, address, signature, **kw) -> uuid.UUID:
    async with db_module.async_session_factory() as db:
        obs = EventObservation(
            wallet_id=wallet_id, wallet_address=address, signature=signature,
            detected_at=kw.pop("detected_at", datetime.now(timezone.utc)),
            event_source=kw.pop("event_source", "FIXTURE"),
            **kw,
        )
        db.add(obs)
        await db.commit()
        return obs.id


class TestObservationIdentity:
    async def test_the_same_observation_cannot_be_recorded_twice(self):
        """Duplicate delivery must collapse to one inbox row."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        sig = ns.signature("dup")
        try:
            await _observe(wid, ns.wallet_address, sig)
            with pytest.raises(IntegrityError):
                await _observe(wid, ns.wallet_address, sig)
        finally:
            await destroy_namespace(ns)

    async def test_two_wallets_may_observe_one_signature(self):
        """The whole reason identity is (wallet, signature), not signature."""
        ns = await create_namespace()
        wallet_b = unique_solana_address()
        await _add_wallet(ns, ns.wallet_address)
        await _add_wallet(ns, wallet_b)
        sig = ns.signature("shared")
        try:
            await _observe(await _wallet_id(ns.wallet_address),
                           ns.wallet_address, sig)
            await _observe(await _wallet_id(wallet_b), wallet_b, sig)

            async with db_module.async_session_factory() as db:
                rows = (await db.execute(
                    select(EventObservation.wallet_address)
                    .where(EventObservation.signature == sig)
                )).scalars().all()
            assert set(rows) == {ns.wallet_address, wallet_b}, (
                f"one transaction seen by two tracked wallets produced "
                f"{len(rows)} observation(s); the inbox would drop one"
            )
        finally:
            await destroy_namespace(ns)

    async def test_the_inbox_identity_matches_the_evidence_identity(self):
        """Both tables must agree on what 'the same event' means.

        If they disagreed, the inbox could accept an observation the
        evidence table rejects, or vice versa.
        """
        async with db_module.async_session_factory() as db:
            cols = (await db.execute(text("""
                SELECT con.conname,
                       (SELECT array_agg(a.attname::text ORDER BY a.attname)
                          FROM unnest(con.conkey) k
                          JOIN pg_attribute a
                            ON a.attrelid = con.conrelid AND a.attnum = k)
                  FROM pg_constraint con
                  JOIN pg_class rel ON rel.oid = con.conrelid
                 WHERE con.contype = 'u'
                   AND rel.relname IN
                       ('event_observations','wallet_transactions')
            """))).all()
        by_table = {name: set(cols_) for name, cols_ in cols}
        assert by_table.get("uq_event_obs_wallet_signature") == {
            "wallet_id", "signature"
        }, by_table
        assert by_table.get("uq_wallet_tx_wallet_signature") == {
            "wallet_id", "signature"
        }, by_table


class TestEvidenceIsNotCompletion:
    """The invariant that makes P0-3 fixable at all."""

    async def test_evidence_can_exist_while_processing_is_unfinished(self):
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        sig = ns.signature("split")
        try:
            await _observe(wid, ns.wallet_address, sig)
            async with db_module.async_session_factory() as db:
                db.add(WalletTransaction(
                    wallet_id=wid, wallet_address=ns.wallet_address,
                    signature=sig, slot=1,
                    block_time=datetime.now(timezone.utc) - timedelta(seconds=5),
                    transaction_type=TransactionType.SWAP, is_swap=True,
                    value_sol=1.0, success=True, fee_sol=0.000005,
                ))
                await db.commit()

            async with db_module.async_session_factory() as db:
                state = (await db.execute(
                    select(EventObservation.state).where(
                        EventObservation.wallet_id == wid,
                        EventObservation.signature == sig,
                    )
                )).scalar_one()
                evidence = (await db.execute(
                    select(func.count()).select_from(WalletTransaction).where(
                        WalletTransaction.wallet_id == wid,
                        WalletTransaction.signature == sig,
                    )
                )).scalar()

            assert evidence == 1, "raw evidence missing"
            assert state == ObservationState.RECEIVED.value, (
                f"observation is {state!r} merely because evidence exists; "
                f"raw persistence must not imply completed processing"
            )
        finally:
            await destroy_namespace(ns)

    async def test_completed_is_the_only_state_meaning_done(self):
        assert ObservationState.COMPLETED in TERMINAL_STATES
        assert ObservationState.RECEIVED not in TERMINAL_STATES
        assert ObservationState.PROCESSING not in TERMINAL_STATES
        # A terminal state is never claimable, or a finished event could
        # be picked up again.
        assert not (TERMINAL_STATES & CLAIMABLE_STATES)


class TestAttemptHistoryIsAppendOnly:
    async def test_attempts_are_numbered_uniquely_per_observation(self):
        """Two workers must not both record 'attempt 1'."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("att"))
        try:
            async with db_module.async_session_factory() as db:
                db.add(ProcessingAttempt(
                    observation_id=obs_id, attempt_number=1,
                    claim_generation=1, worker_id="w1",
                    started_at=datetime.now(timezone.utc),
                ))
                await db.commit()

            with pytest.raises(IntegrityError):
                async with db_module.async_session_factory() as db:
                    db.add(ProcessingAttempt(
                        observation_id=obs_id, attempt_number=1,
                        claim_generation=2, worker_id="w2",
                        started_at=datetime.now(timezone.utc),
                    ))
                    await db.commit()
        finally:
            await destroy_namespace(ns)

    async def test_earlier_attempts_survive_later_ones(self):
        """A retry must not erase why the previous attempt failed."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("hist"))
        try:
            async with db_module.async_session_factory() as db:
                for n, (corr, outcome) in enumerate(
                    [("corr-a", "RETRYABLE"), ("corr-b", "SUCCEEDED")], start=1
                ):
                    db.add(ProcessingAttempt(
                        observation_id=obs_id, attempt_number=n,
                        claim_generation=n, worker_id=f"w{n}",
                        correlation_id=corr, outcome=outcome,
                        error_detail="provider timeout" if n == 1 else None,
                        started_at=datetime.now(timezone.utc),
                    ))
                await db.commit()

            async with db_module.async_session_factory() as db:
                rows = (await db.execute(
                    select(
                        ProcessingAttempt.attempt_number,
                        ProcessingAttempt.correlation_id,
                        ProcessingAttempt.outcome,
                    ).where(ProcessingAttempt.observation_id == obs_id)
                    .order_by(ProcessingAttempt.attempt_number)
                )).all()

            assert len(rows) == 2, (
                "a retry destroyed the earlier attempt's record; the "
                "forensic history is exactly what a poisoned event needs"
            )
            assert [r[1] for r in rows] == ["corr-a", "corr-b"], (
                "earlier correlation id was lost, orphaning its trace"
            )
        finally:
            await destroy_namespace(ns)

    async def test_attempts_cascade_with_their_observation(self):
        """No orphan history rows when a wallet is purged."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("casc"))
        async with db_module.async_session_factory() as db:
            db.add(ProcessingAttempt(
                observation_id=obs_id, attempt_number=1, claim_generation=1,
                started_at=datetime.now(timezone.utc),
            ))
            await db.commit()

        await destroy_namespace(ns)

        async with db_module.async_session_factory() as db:
            left = (await db.execute(
                select(func.count()).select_from(ProcessingAttempt)
                .where(ProcessingAttempt.observation_id == obs_id)
            )).scalar()
        assert left == 0, f"{left} orphaned attempt row(s) survived"


class TestFencingColumnExists:
    """Milestone 2 depends on this column; prove it is real now."""

    async def test_claim_generation_defaults_to_zero_and_is_not_null(self):
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("fence"))
        try:
            async with db_module.async_session_factory() as db:
                gen = (await db.execute(
                    select(EventObservation.claim_generation)
                    .where(EventObservation.id == obs_id)
                )).scalar_one()
            assert gen == 0
        finally:
            await destroy_namespace(ns)
