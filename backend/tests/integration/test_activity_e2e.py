"""Phase 1 acceptance: event → pipeline → /api/activity (§35).

Proves that a detected event travels the canonical path and then appears in
the Activity API with every stage traced.

Also covers the required negative cases:
  - duplicate notification → no duplicate signal/order
  - risk veto → no paper order, but the decision is still recorded
  - missing price → explicit state, never an invented fill

TEST FIXTURE: the swaps here are synthetic. This proves the internal
pipeline; it is NOT evidence that a real Helius WebSocket event was
received (§35 "REAL HELIUS EVENT").
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select, delete, func

import app.core.database as db_module
from app.models.user import User
from app.models.wallet import TrackedWallet, WalletStatus
from app.models.transaction import (
    WalletTrade, WalletTransaction, TransactionType, TradeSide, DataQuality,
)
from app.models.decision import Signal, Decision, RiskEvent
from app.models.position import TradeIntent, PaperOrder, PaperPosition
from app.services.blockchain.helius_provider import SOL_MINT
from app.services.blockchain.providers import ParsedTransaction
from app.services.pipeline.live import _handle_source_buy, LiveEventResult
from app.services.runtime import state as runtime_state
from app.services.activity.service import fetch_activity, fetch_summary

TOKEN = "ActivityTok11111111111111111111111111111"
UID = uuid.UUID("00000000-0000-0000-0000-0000000000ac")
# Deterministic, structurally VALID Solana address (base58, 32 bytes).
# The old literal was not decodable base58, so provenance classified it
# SYNTHETIC and G2 correctly excluded its transactions from the price
# series — leaving the pipeline with no market data and no fill. An E2E
# test must exercise the pipeline on data the pipeline will accept.
ADDR = "F3EQSTKJbZpvSujQCp6rmYuKhm93C6BJEAm5xQSPhkv6"


def make_buy(signature: str, block_time: datetime, price=0.001, sol=2.0):
    """TEST FIXTURE — a synthetic BUY swap."""
    return ParsedTransaction(
        signature=signature, slot=1, block_time=block_time, success=True,
        fee_sol=0.000005, transaction_type="SWAP", is_swap=True,
        token_in_address=SOL_MINT, token_in_amount=sol,
        token_out_address=TOKEN, token_out_amount=sol / price,
        value_sol=sol, dex="pump_fun", program_id=None, raw_data=None,
    )


@pytest.fixture
async def monitored_wallet():
    async with db_module.async_session_factory() as db:
        # The unique key is (user_id, address), so a stale row belonging to
        # this fixture's user must be matched on BOTH. Selecting by address
        # alone missed it and the subsequent insert hit a duplicate.
        stale = (await db.execute(
            select(TrackedWallet).where(TrackedWallet.address == ADDR)
        )).scalars().all()
        w = next((x for x in stale if x.user_id == UID), None)

        await db.execute(delete(PaperOrder).where(PaperOrder.user_id == UID))
        await db.execute(delete(PaperPosition).where(PaperPosition.user_id == UID))
        await db.execute(delete(RiskEvent).where(RiskEvent.user_id == UID))
        await db.execute(delete(TradeIntent).where(TradeIntent.user_id == UID))
        await db.execute(delete(Decision).where(Decision.user_id == UID))
        # Remove every row carrying this address, whichever user owns it —
        # leftovers from an interrupted run are otherwise invisible here.
        for x in stale:
            await db.execute(delete(Signal).where(Signal.wallet_id == x.id))
            await db.execute(delete(WalletTrade).where(WalletTrade.wallet_id == x.id))
            await db.execute(
                delete(WalletTransaction).where(WalletTransaction.wallet_id == x.id)
            )
            await db.delete(x)
        await db.commit()

    async with db_module.async_session_factory() as db:
        if not (await db.execute(select(User).where(User.id == UID))).scalar_one_or_none():
            db.add(User(id=UID, email="activity@test.local", is_active=True))
            await db.flush()

        wallet = TrackedWallet(
            user_id=UID, address=ADDR, label="Activity E2E",
            status=WalletStatus.MONITORING,
            # Explicitly a fixture: the address is valid base58 so the
            # pipeline accepts it, but its trades are seeded and must
            # never enter the research cohort (G2-B Gate D).
            wallet_type="FIXTURE",
            is_active=True,
            history_ingested=True, total_transactions=40,
        )
        db.add(wallet)
        await db.flush()

        base = datetime.now(timezone.utc) - timedelta(days=20)
        for i in range(30):
            db.add(WalletTrade(
                wallet_id=wallet.id, wallet_address=ADDR,
                token_address=f"Hist{i:037d}", side=TradeSide.BUY,
                entry_signature=f"acthist{i}",
                entry_time=base + timedelta(hours=i),
                entry_price_sol=0.001, entry_amount=1000.0, entry_value_sol=1.0,
                exit_time=base + timedelta(hours=i, minutes=20),
                exit_price_sol=0.0015, exit_value_sol=1.5,
                realized_pnl_sol=0.5, return_pct=50.0,
                hold_duration_seconds=1200, is_open=False,
                price_data_quality=DataQuality.EXACT,
            ))

        now = datetime.now(timezone.utc)
        for i in range(12):
            db.add(WalletTransaction(
                wallet_id=wallet.id, wallet_address=ADDR,
                signature=f"actseed_{uuid.uuid4().hex[:14]}",
                slot=200 + i, block_time=now - timedelta(minutes=12 - i),
                transaction_type=TransactionType.SWAP, is_swap=True,
                token_in_address=SOL_MINT, token_in_amount=1.0,
                token_out_address=TOKEN, token_out_amount=1000.0,
                value_sol=1.0, success=True, fee_sol=0.000005,
            ))
        await db.flush()

        st = await runtime_state.get_state(db, UID)
        st.trading_mode = "PAPER"
        st.is_paused = False
        st.emergency_stop_active = False
        await db.commit()
        wid = wallet.id

    yield {"wallet_id": wid, "user_id": UID, "address": ADDR}

    async with db_module.async_session_factory() as db:
        await db.execute(delete(PaperOrder).where(PaperOrder.user_id == UID))
        await db.execute(delete(PaperPosition).where(PaperPosition.user_id == UID))
        await db.commit()


async def run_buy(ctx, signature, *, price=0.001, sol=2.0, emergency=False):
    now = datetime.now(timezone.utc)
    parsed = make_buy(signature, now - timedelta(seconds=2), price=price, sol=sol)
    result = LiveEventResult(
        signature=signature, wallet_address=ctx["address"], detected_at=now,
        token_address=TOKEN, classification="BUY", detection_latency_ms=2000.0,
    )
    async with db_module.async_session_factory() as db:
        wallet = (await db.execute(
            select(TrackedWallet).where(TrackedWallet.id == ctx["wallet_id"])
        )).scalar_one()
        st = await runtime_state.get_state(db, ctx["user_id"])
        if emergency:
            st.emergency_stop_active = True
        await _handle_source_buy(db, wallet, parsed, result, st)
        await db.commit()
    return result


class TestActivityApi:
    async def test_event_appears_with_full_trace(self, monitored_wallet):
        """§35 PASS condition: event → pipeline → persisted → /api/activity."""
        sig = "act_buy_" + uuid.uuid4().hex[:12]
        r = await run_buy(monitored_wallet, sig)
        assert r.stage == "paper_filled", f"got {r.stage}: {r.skipped_reason}"

        async with db_module.async_session_factory() as db:
            resp = await fetch_activity(db, limit=50, wallet=monitored_wallet["address"])

        assert resp["status"] == "OK"
        ev = next((e for e in resp["events"] if e["signature"] == sig), None)
        assert ev is not None, "event missing from /api/activity"

        # Every stage traced.
        assert ev["side"] == "BUY"
        assert ev["decision"] is not None
        assert ev["copy_score"] is not None
        assert ev["risk_verdict"] == "APPROVE"
        assert ev["trade_intent"] is not None
        assert ev["paper_execution"] is not None
        assert ev["position"] is not None
        assert ev["status"] == "PAPER_FILLED"
        assert ev["event_id"]  # correlation id (ISSUE-21)

    async def test_latency_is_measured_not_configured(self, monitored_wallet):
        sig = "act_lat_" + uuid.uuid4().hex[:12]
        await run_buy(monitored_wallet, sig)

        async with db_module.async_session_factory() as db:
            resp = await fetch_activity(db, limit=50, wallet=monitored_wallet["address"])
        ev = next(e for e in resp["events"] if e["signature"] == sig)
        assert ev["detection_latency_ms"] is not None
        assert ev["detection_latency_ms"] > 0

    async def test_summary_counts_are_real(self, monitored_wallet):
        await run_buy(monitored_wallet, "act_sum_" + uuid.uuid4().hex[:12])
        async with db_module.async_session_factory() as db:
            s = await fetch_summary(db)
        assert s["status"] == "OK"
        assert s["signals_total"] >= 1
        assert s["paper_orders_total"] >= 1


class TestNegativeCases:
    """§35 required verifications."""

    async def test_duplicate_creates_no_duplicate_rows(self, monitored_wallet):
        sig = "act_dup_" + uuid.uuid4().hex[:12]
        await run_buy(monitored_wallet, sig)
        await run_buy(monitored_wallet, sig)  # replayed notification

        async with db_module.async_session_factory() as db:
            signals = (await db.execute(
                select(func.count()).select_from(Signal)
                .where(Signal.transaction_signature == sig)
            )).scalar()
            orders = (await db.execute(
                select(func.count()).select_from(PaperOrder)
                .where(PaperOrder.source_signature == sig)
            )).scalar()
            resp = await fetch_activity(db, limit=100, wallet=monitored_wallet["address"])

        assert signals == 1, f"{signals} signals for one signature"
        assert orders == 1, f"{orders} paper orders for one signature"
        matching = [e for e in resp["events"] if e["signature"] == sig]
        assert len(matching) == 1, "duplicate row in activity feed"

    async def test_risk_veto_records_decision_but_no_paper_order(self, monitored_wallet):
        """A vetoed trade must still be visible — silence is not acceptable."""
        sig = "act_veto_" + uuid.uuid4().hex[:12]
        r = await run_buy(monitored_wallet, sig, emergency=True)

        assert r.stage != "paper_filled"

        async with db_module.async_session_factory() as db:
            signal = (await db.execute(
                select(Signal).where(Signal.transaction_signature == sig)
            )).scalar_one_or_none()
            assert signal is not None, "signal must exist even when vetoed"

            orders = (await db.execute(
                select(func.count()).select_from(PaperOrder)
                .where(PaperOrder.source_signature == sig)
            )).scalar()
            assert orders == 0, "a vetoed trade must not produce a paper order"

            resp = await fetch_activity(db, limit=100, wallet=monitored_wallet["address"])

        ev = next((e for e in resp["events"] if e["signature"] == sig), None)
        assert ev is not None, "vetoed event missing from activity"
        assert ev["paper_execution"] is None
        assert ev["status"] in ("RISK_REJECTED", "SKIPPED", "WATCHING", "COPY_NOT_FILLED")

    async def test_missing_price_yields_no_signal_not_a_fabricated_fill(
        self, monitored_wallet
    ):
        """§35: missing price → explicit state, never an invented entry."""
        sig = "act_nop_" + uuid.uuid4().hex[:12]
        now = datetime.now(timezone.utc)
        # value_sol None → no derivable price.
        parsed = ParsedTransaction(
            signature=sig, slot=1, block_time=now, success=True, fee_sol=0.0,
            transaction_type="SWAP", is_swap=True,
            token_in_address=SOL_MINT, token_in_amount=None,
            token_out_address=TOKEN, token_out_amount=None,
            value_sol=None, dex="pump_fun", program_id=None, raw_data=None,
        )
        result = LiveEventResult(
            signature=sig, wallet_address=monitored_wallet["address"],
            detected_at=now, token_address=TOKEN, classification="BUY",
        )
        async with db_module.async_session_factory() as db:
            wallet = (await db.execute(
                select(TrackedWallet).where(TrackedWallet.id == monitored_wallet["wallet_id"])
            )).scalar_one()
            st = await runtime_state.get_state(db, monitored_wallet["user_id"])
            await _handle_source_buy(db, wallet, parsed, result, st)
            await db.commit()

        assert result.stage == "no_signal"
        assert "price" in (result.skipped_reason or "").lower()

        async with db_module.async_session_factory() as db:
            orders = (await db.execute(
                select(func.count()).select_from(PaperOrder)
                .where(PaperOrder.source_signature == sig)
            )).scalar()
        assert orders == 0, "a fill was invented despite no price"


class TestEmptyFeedIsNotAnError:
    async def test_no_data_status_when_nothing_matches(self):
        """Rule 4: an empty feed reports NO_DATA, not a fabricated success."""
        async with db_module.async_session_factory() as db:
            resp = await fetch_activity(
                db, limit=10, wallet="NoSuchWallet1111111111111111111111111111"
            )
        assert resp["status"] == "NO_DATA"
        assert resp["events"] == []
        assert resp["message"]
