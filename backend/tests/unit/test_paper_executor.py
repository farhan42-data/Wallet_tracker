"""Paper execution tests (§7, §34, §62, §67G).

Covers the fill model, position lifecycle, P&L, and the idempotency
guarantee that a replayed blockchain event cannot create a second fill.
Database-backed behaviour is exercised in the integration test; these
cover the deterministic logic.
"""

from __future__ import annotations

import pytest

from app.services.execution.paper import (
    FillModel,
    PaperExecutor,
    LiveExecutor,
    ExecutionResult,
    STRATEGY_VERSION,
)


class TestFillModel:
    def test_buy_fill_is_worse_than_observed(self):
        """Buying crosses the spread upward."""
        m = FillModel(slippage_bps=100)
        assert m.buy_fill(1.0) == pytest.approx(1.01)

    def test_sell_fill_is_worse_than_observed(self):
        """Selling crosses the spread downward."""
        m = FillModel(slippage_bps=100)
        assert m.sell_fill(1.0) == pytest.approx(0.99)

    def test_slippage_always_costs_the_trader(self):
        m = FillModel(slippage_bps=250)
        assert m.buy_fill(0.5) > 0.5
        assert m.sell_fill(0.5) < 0.5

    def test_zero_slippage_fills_at_observed(self):
        m = FillModel(slippage_bps=0)
        assert m.buy_fill(0.001) == pytest.approx(0.001)
        assert m.sell_fill(0.001) == pytest.approx(0.001)

    def test_fee_scales_with_notional(self):
        m = FillModel(fee_bps=30)
        assert m.fee_sol(10.0) == pytest.approx(0.03)
        assert m.fee_sol(100.0) == pytest.approx(0.3)

    def test_is_deterministic(self):
        """§7: same input must always give the same simulated result."""
        m = FillModel(slippage_bps=137, fee_bps=42)
        assert m.buy_fill(0.00123) == m.buy_fill(0.00123)
        assert m.fee_sol(7.77) == m.fee_sol(7.77)


class TestRoundTripEconomics:
    def test_flat_price_round_trip_loses_costs(self):
        """With no price move, a round trip must lose slippage + fees."""
        m = FillModel(slippage_bps=100, fee_bps=30)
        price = 1.0
        notional = 10.0

        buy_price = m.buy_fill(price)
        entry_fee = m.fee_sol(notional)
        qty = (notional - entry_fee) / buy_price

        sell_price = m.sell_fill(price)
        gross = qty * sell_price
        exit_fee = m.fee_sol(gross)
        net = gross - exit_fee

        assert net < notional  # cannot profit from a flat market

    def test_price_must_rise_enough_to_break_even(self):
        m = FillModel(slippage_bps=100, fee_bps=30)
        notional = 10.0

        def round_trip(exit_price: float) -> float:
            buy = m.buy_fill(1.0)
            fee_in = m.fee_sol(notional)
            qty = (notional - fee_in) / buy
            gross = qty * m.sell_fill(exit_price)
            return gross - m.fee_sol(gross) - notional

        assert round_trip(1.00) < 0     # flat loses
        assert round_trip(1.01) < 0     # small rise still loses
        assert round_trip(1.10) > 0     # a real move wins


class TestLiveExecutorIsDisabled:
    @pytest.mark.asyncio
    async def test_entry_is_refused(self):
        """§62/§63: live must fail closed, never silently no-op."""
        r = await LiveExecutor().submit_entry(None)
        assert r.accepted is False
        assert "disabled" in r.reason.lower()

    @pytest.mark.asyncio
    async def test_exit_is_refused(self):
        r = await LiveExecutor().submit_exit(None)
        assert r.accepted is False


class TestEntryGuards:
    @pytest.mark.asyncio
    async def test_rejects_missing_price(self):
        """§57: never invent a fill price."""
        r = await PaperExecutor().submit_entry(
            None,
            user_id=None,
            token_address="T",
            observed_price_sol=None,
            notional_sol=1.0,
            source_signature="sig",
        )
        assert r.accepted is False
        assert "price" in r.reason.lower()

    @pytest.mark.asyncio
    async def test_rejects_zero_price(self):
        r = await PaperExecutor().submit_entry(
            None,
            user_id=None,
            token_address="T",
            observed_price_sol=0.0,
            notional_sol=1.0,
            source_signature="sig",
        )
        assert r.accepted is False

    @pytest.mark.asyncio
    async def test_rejects_zero_size(self):
        r = await PaperExecutor().submit_entry(
            None,
            user_id=None,
            token_address="T",
            observed_price_sol=0.001,
            notional_sol=0.0,
            source_signature="sig",
        )
        assert r.accepted is False
        assert "zero" in r.reason.lower()


class TestExecutionResult:
    def test_serialises(self):
        r = ExecutionResult(accepted=True, fill_price_sol=0.5, quantity=2.0)
        d = r.as_dict()
        assert d["accepted"] is True
        assert d["fill_price_sol"] == 0.5

    def test_strategy_version_is_pinned(self):
        """§74: every paper trade records the strategy that produced it."""
        assert STRATEGY_VERSION
