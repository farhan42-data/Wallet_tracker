"""E2E: BUY → DECISION → PAPER POSITION → EXIT → P&L (§50, §51).

This is the loop the whole system exists to perform. It runs against the
real database and asserts that every stage left a row behind — a stage that
does not persist is a stage that did not happen.

Run with:
    pytest tests/integration/ -v
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, delete, func

import app.core.database as db_module
from app.models.user import User
from app.models.wallet import TrackedWallet, WalletStatus
from app.models.transaction import WalletTrade, TradeSide, DataQuality
from app.models.decision import Signal, Decision, RiskEvent
from app.models.position import TradeIntent, PaperOrder, PaperPosition
from app.services.blockchain.helius_provider import SOL_MINT
from app.services.blockchain.providers import ParsedTransaction
from app.services.pipeline.live import _handle_source_buy, _handle_source_sell, LiveEventResult
from app.services.runtime import state as runtime_state

TOKEN = "E2ETestTok111111111111111111111111111111"


def make_swap(signature, block_time, *, buy: bool, price: float, sol: float):
    """A deterministic swap fixture (§72)."""
    qty = sol / price
    if buy:
        return ParsedTransaction(
            signature=signature, slot=1, block_time=block_time, success=True,
            fee_sol=0.000005, transaction_type="SWAP", is_swap=True,
            token_in_address=SOL_MINT, token_in_amount=sol,
            token_out_address=TOKEN, token_out_amount=qty,
            value_sol=sol, dex="pump_fun", program_id=None, raw_data=None,
        )
    return ParsedTransaction(
        signature=signature, slot=2, block_time=block_time, success=True,
        fee_sol=0.000005, transaction_type="SWAP", is_swap=True,
        token_in_address=TOKEN, token_in_amount=qty,
        token_out_address=SOL_MINT, token_out_amount=sol,
        value_sol=sol, dex="pump_fun", program_id=None, raw_data=None,
    )


@pytest.fixture
async def wallet_with_history():
    """A tracked wallet with enough completed trades to be scorable."""
    uid = uuid.UUID("00000000-0000-0000-0000-0000000000e2")
    # See note in test_activity_e2e.py: must be valid base58/32 bytes
    # so provenance classifies it REAL and its prints are admissible.
    addr = "HcU7y71QVaiJzNxysfUH8LLHrrMAhHBHBiUwei1crNFt"

    async with db_module.async_session_factory() as db:
        # Clean any prior run.
        w = (await db.execute(
            select(TrackedWallet).where(TrackedWallet.address == addr)
        )).scalar_one_or_none()
        # Delete children before parents — FK constraints are real, and
        # working around them with CASCADE would hide ordering bugs.
        await db.execute(delete(PaperOrder).where(PaperOrder.user_id == uid))
        await db.execute(delete(PaperPosition).where(PaperPosition.user_id == uid))
        await db.execute(delete(RiskEvent).where(RiskEvent.user_id == uid))
        await db.execute(delete(TradeIntent).where(TradeIntent.user_id == uid))
        await db.execute(delete(Decision).where(Decision.user_id == uid))
        if w:
            from app.models.transaction import WalletTransaction
            await db.execute(delete(Signal).where(Signal.wallet_id == w.id))
            await db.execute(delete(WalletTrade).where(WalletTrade.wallet_id == w.id))
            await db.execute(
                delete(WalletTransaction).where(WalletTransaction.wallet_id == w.id)
            )
            await db.delete(w)
        await db.commit()

    async with db_module.async_session_factory() as db:
        if not (await db.execute(select(User).where(User.id == uid))).scalar_one_or_none():
            db.add(User(id=uid, email="e2e@test.local", is_active=True))
            await db.flush()

        wallet = TrackedWallet(
            user_id=uid, address=addr, label="E2E",
            status=WalletStatus.MONITORING,
            # Explicitly a fixture: the address is valid base58 so the
            # pipeline accepts it, but its trades are seeded and must
            # never enter the research cohort (G2-B Gate D).
            wallet_type="FIXTURE",
            is_active=True,
            history_ingested=True, total_transactions=50,
        )
        db.add(wallet)
        await db.flush()

        # 30 profitable completed trades, all closed well before the event,
        # so the wallet is scorable at the decision instant.
        base = datetime.now(timezone.utc) - timedelta(days=30)
        for i in range(30):
            db.add(WalletTrade(
                wallet_id=wallet.id, wallet_address=addr,
                token_address=f"Hist{i:038d}", side=TradeSide.BUY,
                entry_signature=f"hist{i}",
                entry_time=base + timedelta(hours=i),
                entry_price_sol=0.001, entry_amount=1000.0,
                entry_value_sol=1.0,
                exit_time=base + timedelta(hours=i, minutes=30),
                exit_price_sol=0.0015, exit_value_sol=1.5,
                realized_pnl_sol=0.5, return_pct=50.0,
                hold_duration_seconds=1800, is_open=False,
                price_data_quality=DataQuality.EXACT,
            ))
        await db.flush()

        # Seed real swap prints for the traded token so the liquidity proxy
        # has actual observations. Without these the risk engine correctly
        # fails closed on missing data.
        from app.models.transaction import WalletTransaction, TransactionType
        now = datetime.now(timezone.utc)
        for i in range(12):
            db.add(WalletTransaction(
                wallet_id=wallet.id, wallet_address=addr,
                signature=f"seed_{uuid.uuid4().hex[:16]}",
                slot=100 + i, block_time=now - timedelta(minutes=15 - i),
                transaction_type=TransactionType.SWAP, is_swap=True,
                token_in_address=SOL_MINT, token_in_amount=1.0,
                token_out_address=TOKEN, token_out_amount=1000.0,
                value_sol=1.0, success=True, fee_sol=0.000005,
            ))
        await db.flush()

        st = await runtime_state.get_state(db, uid)
        st.trading_mode = "PAPER"
        st.is_paused = False
        st.emergency_stop_active = False
        await db.commit()
        wid = wallet.id

    yield {"user_id": uid, "wallet_id": wid, "address": addr}

    async with db_module.async_session_factory() as db:
        await db.execute(delete(PaperOrder).where(PaperOrder.user_id == uid))
        await db.execute(delete(PaperPosition).where(PaperPosition.user_id == uid))
        await db.commit()



async def _run_buy(ctx, signature, price=0.001, sol=2.0):
    now = datetime.now(timezone.utc)
    parsed = make_swap(signature, now - timedelta(seconds=2), buy=True, price=price, sol=sol)
    result = LiveEventResult(
        signature=signature, wallet_address=ctx["address"],
        detected_at=now, token_address=TOKEN, classification="BUY",
        detection_latency_ms=2000.0,
    )
    async with db_module.async_session_factory() as db:
        wallet = (await db.execute(
            select(TrackedWallet).where(TrackedWallet.id == ctx["wallet_id"])
        )).scalar_one()
        st = await runtime_state.get_state(db, ctx["user_id"])
        await _handle_source_buy(db, wallet, parsed, result, st)
        await db.commit()
    return result


class TestBuyToPaperPosition:
    """§50: every stage must leave a persisted row."""

    async def test_full_chain_persists_every_stage(self, wallet_with_history):
        ctx = wallet_with_history
        sig = "e2e_buy_" + uuid.uuid4().hex[:12]

        result = await _run_buy(ctx, sig)

        assert result.stage == "paper_filled", (
            f"expected a paper fill, got stage={result.stage} "
            f"reason={result.skipped_reason}"
        )

        async with db_module.async_session_factory() as db:
            signal = (await db.execute(
                select(Signal).where(Signal.transaction_signature == sig)
            )).scalar_one_or_none()
            assert signal is not None, "Signal row missing"
            assert signal.side == "BUY"

            decision = (await db.execute(
                select(Decision).where(Decision.signal_id == signal.id)
            )).scalar_one_or_none()
            assert decision is not None, "Decision row missing"
            assert decision.copy_score is not None

            risk = (await db.execute(
                select(RiskEvent).where(RiskEvent.decision_id == decision.id)
            )).scalar_one_or_none()
            assert risk is not None, "RiskEvent row missing"

            intent = (await db.execute(
                select(TradeIntent).where(TradeIntent.decision_id == decision.id)
            )).scalar_one_or_none()
            assert intent is not None, "TradeIntent row missing"

            order = (await db.execute(
                select(PaperOrder).where(
                    PaperOrder.source_signature == sig,
                    PaperOrder.side == "BUY",
                )
            )).scalar_one_or_none()
            assert order is not None, "PaperOrder row missing"
            assert order.fill_price_sol > 0

            position = (await db.execute(
                select(PaperPosition).where(PaperPosition.id == order.position_id)
            )).scalar_one_or_none()
            assert position is not None, "PaperPosition row missing"
            assert position.is_open is True
            assert position.quantity > 0

    async def test_fill_is_worse_than_source_price(self, wallet_with_history):
        """Slippage must cost us — a fill at the source price is fantasy."""
        ctx = wallet_with_history
        sig = "e2e_slip_" + uuid.uuid4().hex[:12]
        await _run_buy(ctx, sig, price=0.001)

        async with db_module.async_session_factory() as db:
            order = (await db.execute(
                select(PaperOrder).where(PaperOrder.source_signature == sig)
            )).scalar_one()
            assert order.fill_price_sol > order.observed_price_sol


class TestExitAndPnL:
    """§50: source SELL must close the position and realise P&L."""

    async def test_source_sell_closes_position_with_pnl(self, wallet_with_history):
        ctx = wallet_with_history
        buy_sig = "e2e_buy_" + uuid.uuid4().hex[:12]
        await _run_buy(ctx, buy_sig)

        sell_sig = "e2e_sell_" + uuid.uuid4().hex[:12]
        now = datetime.now(timezone.utc)
        parsed = make_swap(sell_sig, now, buy=False, price=0.0015, sol=3.0)
        result = LiveEventResult(
            signature=sell_sig, wallet_address=ctx["address"],
            detected_at=now, token_address=TOKEN, classification="SELL",
        )

        async with db_module.async_session_factory() as db:
            wallet = (await db.execute(
                select(TrackedWallet).where(TrackedWallet.id == ctx["wallet_id"])
            )).scalar_one()
            await _handle_source_sell(db, wallet, parsed, result)
            await db.commit()

        assert result.stage == "paper_closed", f"got {result.stage}"

        async with db_module.async_session_factory() as db:
            position = (await db.execute(
                select(PaperPosition).where(
                    PaperPosition.user_id == ctx["user_id"],
                    PaperPosition.is_open == False,
                )
            )).scalars().first()
            assert position is not None, "no closed position"
            assert position.realized_pnl_sol is not None, "realized P&L is NULL"
            assert position.exit_price_sol is not None
            assert position.exit_reason == "MIRROR_SOURCE"
            # Entered ~0.001, exited ~0.0015 → must be profitable after costs.
            assert position.realized_pnl_sol > 0

            sell_order = (await db.execute(
                select(PaperOrder).where(
                    PaperOrder.source_signature == sell_sig,
                    PaperOrder.side == "SELL",
                )
            )).scalar_one_or_none()
            assert sell_order is not None, "PaperOrder SELL missing"


class TestIdempotency:
    """§51: the same BUY twice must not duplicate anything."""

    async def test_replay_creates_no_duplicates(self, wallet_with_history):
        ctx = wallet_with_history
        sig = "e2e_dup_" + uuid.uuid4().hex[:12]

        await _run_buy(ctx, sig)
        await _run_buy(ctx, sig)  # replay

        async with db_module.async_session_factory() as db:
            signals = (await db.execute(
                select(func.count()).select_from(Signal)
                .where(Signal.transaction_signature == sig)
            )).scalar()
            assert signals == 1, f"{signals} signals — expected 1"

            orders = (await db.execute(
                select(func.count()).select_from(PaperOrder)
                .where(PaperOrder.source_signature == sig)
            )).scalar()
            assert orders == 1, f"{orders} paper orders — expected 1"

            positions = (await db.execute(
                select(func.count()).select_from(PaperPosition)
                .where(PaperPosition.user_id == ctx["user_id"])
            )).scalar()
            assert positions == 1, f"{positions} positions — expected 1"

            intents = (await db.execute(
                select(func.count()).select_from(TradeIntent)
                .where(TradeIntent.user_id == ctx["user_id"])
            )).scalar()
            assert intents == 1, f"{intents} intents — expected 1"


class TestInsufficientEvidence:
    """§40: a young wallet is not a bad wallet."""

    async def test_new_wallet_watches_rather_than_condemns(self):
        from app.services.strategy.runtime import (
            strategy_runtime, StrategyContext, MarketSnapshot, PortfolioState,
        )

        ctx = StrategyContext(
            timestamp=datetime.now(timezone.utc),
            wallet_address="New", token_address=TOKEN, side="BUY",
            source_price_sol=0.001, source_quantity=1000.0,
            source_value_sol=1.0, executable_price_sol=0.001,
            detection_latency_ms=500,
            intelligence=None,
            market=MarketSnapshot(TOKEN, datetime.now(timezone.utc)),
            portfolio=PortfolioState(equity_sol=10.0, cash_sol=10.0),
        )
        d = strategy_runtime.evaluate(ctx)

        assert d.action == "WATCH"
        assert d.insufficient_evidence is True
        assert any("INSUFFICIENT_EVIDENCE" in r for r in d.reasons)
        assert not any("bad" in r.lower() and "wallet" in r.lower()
                       for r in d.reasons if "not a judgement" not in r)
