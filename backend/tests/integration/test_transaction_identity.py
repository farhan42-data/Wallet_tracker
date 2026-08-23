"""One chain transaction can involve several tracked wallets (BLOCKER 3/4).

`wallet_transactions.signature` is globally UNIQUE, and the live
pipeline's idempotency check is `WHERE signature = :sig` with no wallet
predicate. So when one Solana transaction touches two tracked wallets —
routine on pump.fun, where the same swap can appear for a buyer and a
seller we both follow — the first wallet persists it and the second is
classified a duplicate. Wallet B's attribution is lost silently, and
nothing in the health counters records that it happened.

The second defect is in the same code path. After

    .on_conflict_do_nothing(index_elements=["signature"])

the pipeline sets `persisted = False`, `is_duplicate = True` and then
CONTINUES into the decision/risk/execution branch. Database idempotency
of the raw evidence therefore does not imply idempotency of the
pipeline. The pre-check hides this sequentially, but two concurrent
deliveries both pass the pre-check and only one wins the insert — the
loser proceeds to execute.

These tests assert DATABASE SIDE EFFECTS.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

import app.core.database as db_module
from app.core.config import settings
from app.models.decision import Decision, Signal
from app.models.position import PaperOrder
from app.models.transaction import WalletTransaction
from app.models.wallet import TrackedWallet, WalletMetrics, WalletStatus
from app.services.pipeline import live as live_mod
from app.services.runtime import state as runtime_state
from tests.integration.namespace import (
    create_namespace, destroy_namespace, unique_solana_address,
)
from tests.integration.test_execution_gate import StubParsed, StubProvider

pytestmark = pytest.mark.asyncio

SOL_MINT = "So11111111111111111111111111111111111111112"


async def _add_wallet(ns, address: str) -> None:
    """A tracked, scorable wallet owned by this namespace."""
    async with db_module.async_session_factory() as db:
        wallet = TrackedWallet(
            user_id=ns.user_id, address=address, label="identity-fixture",
            status=WalletStatus.MONITORING, wallet_type="FIXTURE",
            is_active=True, history_ingested=True, total_transactions=40,
        )
        db.add(wallet)
        await db.flush()
        db.add(WalletMetrics(wallet_id=wallet.id, skill_score=88.0,
                             total_trades=60, win_rate=66.0))
        await db.commit()


async def _drive_for(ns, monkeypatch, address, signature, *, buy=True):
    parsed = StubParsed(
        signature, datetime.now(timezone.utc) - timedelta(seconds=1),
        ns.token_address, buy=buy,
    )
    monkeypatch.setattr(live_mod, "_get_provider", lambda: StubProvider(parsed))
    result = await live_mod.handle_wallet_event({
        "signature": signature,
        "wallet_address": address,
        "event_source": "FIXTURE",
    })
    ns.remember(result.get("correlation_id"))
    return result


class TestOneSignatureManyWallets:
    """BLOCKER 3 — a shared transaction must not erase an attribution."""

    async def test_both_wallets_retain_their_observation(self, monkeypatch):
        ns = await create_namespace()
        wallet_a = ns.wallet_address
        wallet_b = unique_solana_address()
        await _add_wallet(ns, wallet_a)
        await _add_wallet(ns, wallet_b)
        shared = ns.signature("shared")
        try:
            res_a = await _drive_for(ns, monkeypatch, wallet_a, shared)
            res_b = await _drive_for(ns, monkeypatch, wallet_b, shared)

            async with db_module.async_session_factory() as db:
                rows = (await db.execute(
                    select(WalletTransaction.wallet_address).where(
                        WalletTransaction.signature == shared
                    )
                )).scalars().all()

            assert set(rows) == {wallet_a, wallet_b}, (
                f"one chain transaction involving two tracked wallets stored "
                f"{len(rows)} observation(s): {rows}. Wallet attribution was "
                f"lost. stages: A={res_a.get('stage')} B={res_b.get('stage')}"
            )
        finally:
            await destroy_namespace(ns)

    async def test_neither_observation_is_attributed_to_the_wrong_wallet(
        self, monkeypatch
    ):
        ns = await create_namespace()
        wallet_a = ns.wallet_address
        wallet_b = unique_solana_address()
        await _add_wallet(ns, wallet_a)
        await _add_wallet(ns, wallet_b)
        shared = ns.signature("attr")
        try:
            await _drive_for(ns, monkeypatch, wallet_a, shared)
            await _drive_for(ns, monkeypatch, wallet_b, shared)

            async with db_module.async_session_factory() as db:
                pairs = (await db.execute(
                    select(
                        WalletTransaction.wallet_address, TrackedWallet.address
                    ).join(
                        TrackedWallet,
                        TrackedWallet.id == WalletTransaction.wallet_id,
                    ).where(WalletTransaction.signature == shared)
                )).all()

            for stored_address, owner_address in pairs:
                assert stored_address == owner_address, (
                    f"observation records wallet_address={stored_address} but "
                    f"hangs off wallet_id belonging to {owner_address}"
                )
        finally:
            await destroy_namespace(ns)

    async def test_replaying_wallet_a_does_not_reprocess(self, monkeypatch):
        """Wallet-scoped identity must still deduplicate within a wallet."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        sig = ns.signature("replay")
        try:
            await _drive_for(ns, monkeypatch, ns.wallet_address, sig)
            second = await _drive_for(ns, monkeypatch, ns.wallet_address, sig)

            async with db_module.async_session_factory() as db:
                n = (await db.execute(
                    select(func.count()).select_from(WalletTransaction).where(
                        WalletTransaction.signature == sig,
                        WalletTransaction.wallet_address == ns.wallet_address,
                    )
                )).scalar()
            assert n == 1, f"replay stored {n} rows for one wallet observation"
            assert second.get("is_duplicate") is True
        finally:
            await destroy_namespace(ns)


class TestDuplicateCannotReachDownstream:
    """BLOCKER 4 — losing the insert race must stop the pipeline."""

    @pytest.fixture(autouse=True)
    def _kill_switch_open(self, monkeypatch):
        # Execution must be REACHABLE, or this test proves nothing.
        monkeypatch.setattr(settings, "TRADING_ENABLED", True)

    async def _seed_paper(self, ns):
        async with db_module.async_session_factory() as db:
            st = await runtime_state.get_state(db, ns.user_id)
            st.trading_mode = "PAPER"
            st.is_paused = False
            st.emergency_stop_active = False
            await db.commit()

    async def test_concurrent_delivery_executes_once(self, monkeypatch):
        """Both deliveries pass the pre-check; only one may execute."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        await self._seed_paper(ns)
        sig = ns.signature("race")
        parsed = StubParsed(
            sig, datetime.now(timezone.utc) - timedelta(seconds=1),
            ns.token_address, buy=True,
        )
        monkeypatch.setattr(
            live_mod, "_get_provider", lambda: StubProvider(parsed)
        )
        event = {
            "signature": sig,
            "wallet_address": ns.wallet_address,
            "event_source": "FIXTURE",
        }
        try:
            results = await asyncio.gather(
                live_mod.handle_wallet_event(dict(event)),
                live_mod.handle_wallet_event(dict(event)),
            )
            for r in results:
                ns.remember(r.get("correlation_id"))

            async with db_module.async_session_factory() as db:
                txs = (await db.execute(
                    select(func.count()).select_from(WalletTransaction)
                    .where(WalletTransaction.signature == sig)
                )).scalar()
                signals = (await db.execute(
                    select(func.count()).select_from(Signal)
                    .where(Signal.wallet_address == ns.wallet_address)
                )).scalar()
                decisions = (await db.execute(
                    select(func.count()).select_from(Decision)
                    .where(Decision.user_id == ns.user_id)
                )).scalar()
                orders = (await db.execute(
                    select(func.count()).select_from(PaperOrder)
                    .where(PaperOrder.user_id == ns.user_id)
                )).scalar()

            assert txs == 1, f"{txs} raw rows for one observation"
            assert signals <= 1, f"{signals} signals from one observation"
            assert decisions <= 1, f"{decisions} decisions from one observation"
            assert orders <= 1, f"{orders} paper orders from one observation"
        finally:
            await destroy_namespace(ns)

    async def test_a_losing_insert_reports_duplicate_and_stops(
        self, monkeypatch
    ):
        """Directly: pre-check bypassed, so the conflict path is taken."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        await self._seed_paper(ns)
        sig = ns.signature("bypass")
        try:
            first = await _drive_for(ns, monkeypatch, ns.wallet_address, sig)
            assert first.get("persisted") is True, first

            before = await _execution_counts(ns)

            # Make the pre-check blind, so the ON CONFLICT path runs.
            monkeypatch.setattr(
                live_mod, "_already_stored",
                lambda db, signature, wallet_id=None: _false(),
            )
            second = await _drive_for(ns, monkeypatch, ns.wallet_address, sig)
            after = await _execution_counts(ns)

            assert second.get("is_duplicate") is True, second
            changed = {
                t: (before[t], after[t]) for t in before if before[t] != after[t]
            }
            assert not changed, (
                f"a duplicate that lost the insert race still mutated "
                f"execution state: {changed}, stage={second.get('stage')}"
            )
        finally:
            await destroy_namespace(ns)


async def _false() -> bool:
    return False


async def _execution_counts(ns) -> dict:
    """Every table a duplicate must not be able to touch a second time."""
    from app.models.decision import RiskEvent
    from app.models.position import PaperPosition, TradeIntent

    async with db_module.async_session_factory() as db:
        out = {}
        for name, model, col in (
            ("signals", Signal, Signal.wallet_address),
            ("decisions", Decision, Decision.user_id),
            ("risk_events", RiskEvent, RiskEvent.user_id),
            ("trade_intents", TradeIntent, TradeIntent.user_id),
            ("paper_orders", PaperOrder, PaperOrder.user_id),
            ("paper_positions", PaperPosition, PaperPosition.user_id),
        ):
            value = ns.wallet_address if name == "signals" else ns.user_id
            out[name] = (await db.execute(
                select(func.count()).select_from(model).where(col == value)
            )).scalar() or 0
        return out
