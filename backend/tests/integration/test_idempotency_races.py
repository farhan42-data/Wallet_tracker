"""Downstream identity must be decided by the database (BLOCKER 5).

`create_signal`, `persist_decision` and `persist_trade_intent` all use

    SELECT existing
    if none:
        INSERT

Two concurrent runs both observe "none". What happens next depends on
whether a unique constraint exists to catch the loser:

  - `signals.idempotency_key` is UNIQUE, so the loser raises
    IntegrityError out of the pipeline instead of returning the existing
    row. An exception is not an idempotent outcome.
  - `trade_intents.idempotency_key` is UNIQUE — same.
  - `decisions` has NO idempotency column at all, and `signal_id` carries
    no unique constraint, so the loser simply inserts a SECOND decision
    for the same signal and nothing objects.

Separately, all three keys were derived from `(signature, side)` with no
wallet component. One chain transaction involving two tracked wallets
therefore collided on a single key, so the second wallet's signal was
returned as "already existing" — the same attribution loss as BLOCKER 3,
one layer further down.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

import app.core.database as db_module
from app.models.decision import Decision, Signal
from app.models.wallet import TrackedWallet
from app.services.signal.service import create_signal, signal_idempotency_key
from tests.integration.namespace import (
    create_namespace, destroy_namespace, unique_solana_address,
)
from tests.integration.test_execution_gate import StubParsed
from tests.integration.test_transaction_identity import _add_wallet

pytestmark = pytest.mark.asyncio


async def _load_wallet(address: str) -> TrackedWallet:
    async with db_module.async_session_factory() as db:
        return (await db.execute(
            select(TrackedWallet).where(TrackedWallet.address == address)
        )).scalar_one()


async def _create_in_own_session(ns, address, parsed, detected_at):
    """One caller, one session — a real concurrent writer."""
    async with db_module.async_session_factory() as db:
        wallet = (await db.execute(
            select(TrackedWallet).where(TrackedWallet.address == address)
        )).scalar_one()
        signal, created = await create_signal(
            db, wallet=wallet, parsed=parsed, side="BUY",
            token_address=ns.token_address, detected_at=detected_at,
        )
        await db.commit()
        return (signal.id if signal else None), created


class TestSignalIdentityIsWalletScoped:
    async def test_key_includes_the_wallet(self):
        """Two wallets in one transaction must not share a signal key."""
        a, b = unique_solana_address(), unique_solana_address()
        key_a = signal_idempotency_key("SIG", "BUY", wallet_address=a)
        key_b = signal_idempotency_key("SIG", "BUY", wallet_address=b)
        assert key_a != key_b, (
            "one signature observed by two tracked wallets produced a single "
            "signal identity; the second wallet's signal is discarded"
        )

    async def test_two_wallets_each_get_a_signal(self):
        ns = await create_namespace()
        wallet_a = ns.wallet_address
        wallet_b = unique_solana_address()
        await _add_wallet(ns, wallet_a)
        await _add_wallet(ns, wallet_b)
        shared = ns.signature("shared-signal")
        detected = datetime.now(timezone.utc)
        parsed = StubParsed(
            shared, detected - timedelta(seconds=1), ns.token_address, buy=True
        )
        try:
            for address in (wallet_a, wallet_b):
                await _create_in_own_session(ns, address, parsed, detected)

            async with db_module.async_session_factory() as db:
                addresses = (await db.execute(
                    select(Signal.wallet_address).where(
                        Signal.transaction_signature == shared
                    )
                )).scalars().all()

            assert set(addresses) == {wallet_a, wallet_b}, (
                f"expected a signal for each wallet, got {addresses}"
            )
        finally:
            await destroy_namespace(ns)


class TestConcurrentWritersGetOneCanonicalRow:
    async def test_concurrent_create_signal_does_not_raise(self):
        """The loser must receive the existing row, not an IntegrityError."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        sig = ns.signature("race-signal")
        detected = datetime.now(timezone.utc)
        parsed = StubParsed(
            sig, detected - timedelta(seconds=1), ns.token_address, buy=True
        )
        try:
            results = await asyncio.gather(
                _create_in_own_session(ns, ns.wallet_address, parsed, detected),
                _create_in_own_session(ns, ns.wallet_address, parsed, detected),
                return_exceptions=True,
            )
            raised = [r for r in results if isinstance(r, BaseException)]
            assert not raised, (
                f"concurrent create_signal raised instead of returning the "
                f"canonical row: {raised!r}"
            )

            async with db_module.async_session_factory() as db:
                n = (await db.execute(
                    select(func.count()).select_from(Signal).where(
                        Signal.transaction_signature == sig
                    )
                )).scalar()
            assert n == 1, f"{n} signals created for one observation"

            ids = {r[0] for r in results}
            assert len(ids) == 1, (
                f"callers received different signal identities: {ids}"
            )
        finally:
            await destroy_namespace(ns)
