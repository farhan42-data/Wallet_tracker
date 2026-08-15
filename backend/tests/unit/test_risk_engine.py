"""Tests for the Risk Engine — deterministic veto layer."""

import pytest

from app.services.risk.engine import RiskEngine, RiskContext


class TestRiskEngine:
    def setup_method(self):
        self.engine = RiskEngine()

    def _make_context(self, **overrides) -> RiskContext:
        defaults = {
            "proposed_position_usd": 20.0,
            "token_address": "TokenA111111111111111111111111111111111111",
            "token_risk_level": "MEDIUM",
            "estimated_slippage_bps": 100.0,
            "liquidity_usd": 10000.0,
            "total_equity_usd": 1000.0,
            "total_exposure_usd": 100.0,
            "token_exposure_usd": 0.0,
            "daily_realized_pnl_usd": 0.0,
            "trading_enabled": True,
            "data_is_fresh": True,
            "execution_service_healthy": True,
        }
        defaults.update(overrides)
        return RiskContext(**defaults)

    def test_normal_trade_approved(self):
        """Normal trade within all limits → APPROVE."""
        ctx = self._make_context()
        result = self.engine.evaluate(ctx)
        assert result.approved is True

    def test_trading_disabled_rejected(self):
        """Trading disabled → REJECT."""
        ctx = self._make_context(trading_enabled=False)
        result = self.engine.evaluate(ctx)
        assert result.approved is False
        assert any("disabled" in v.lower() for v in result.vetoes)

    def test_stale_data_rejected(self):
        """Stale market data → REJECT (§5: fail closed)."""
        ctx = self._make_context(data_is_fresh=False)
        result = self.engine.evaluate(ctx)
        assert result.approved is False
        assert any("stale" in v.lower() for v in result.vetoes)

    def test_position_too_large_rejected(self):
        """Position > max_position_pct → REJECT."""
        ctx = self._make_context(proposed_position_usd=30.0, total_equity_usd=1000.0)
        # 30/1000 = 3% > default 2%
        result = self.engine.evaluate(ctx)
        assert result.approved is False
        assert any("position size" in v.lower() for v in result.vetoes)

    def test_total_exposure_exceeded(self):
        """Total exposure > max → REJECT."""
        ctx = self._make_context(
            total_exposure_usd=240.0,  # Already at 24%
            proposed_position_usd=20.0,  # Would take to 26% > 25%
        )
        result = self.engine.evaluate(ctx)
        assert result.approved is False
        assert any("total exposure" in v.lower() for v in result.vetoes)

    def test_daily_loss_limit(self):
        """Daily loss at limit → REJECT."""
        ctx = self._make_context(daily_realized_pnl_usd=-50.0)  # -5% of 1000
        result = self.engine.evaluate(ctx)
        assert result.approved is False
        assert any("daily loss" in v.lower() for v in result.vetoes)

    def test_high_slippage_rejected(self):
        """Slippage > max → REJECT."""
        ctx = self._make_context(estimated_slippage_bps=600.0)  # > 500
        result = self.engine.evaluate(ctx)
        assert result.approved is False
        assert any("slippage" in v.lower() for v in result.vetoes)

    def test_no_liquidity_rejected(self):
        """No liquidity data → REJECT."""
        ctx = self._make_context(liquidity_usd=None)
        result = self.engine.evaluate(ctx)
        assert result.approved is False
        assert any("liquidity" in v.lower() for v in result.vetoes)

    def test_zero_equity_rejected(self):
        """Zero portfolio equity → REJECT."""
        ctx = self._make_context(total_equity_usd=0.0)
        result = self.engine.evaluate(ctx)
        assert result.approved is False

    def test_execution_unhealthy(self):
        """Execution service down → REJECT."""
        ctx = self._make_context(execution_service_healthy=False)
        result = self.engine.evaluate(ctx)
        assert result.approved is False
