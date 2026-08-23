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
        """Position > max_position_pct → REJECT.

        Derived from the configured limit rather than hardcoded. The
        earlier version asserted "30 USD of 1000 is 3%, above the 2%
        default" — true only while the default was 2%, so retuning the
        limits for a ~1 SOL book broke a test that was describing a
        constant instead of the rule.
        """
        equity = 1000.0
        base = self._make_context(total_equity_usd=equity)
        over = equity * (base.max_position_pct / 100.0) * 1.5

        ctx = self._make_context(
            proposed_position_usd=over, total_equity_usd=equity
        )
        result = self.engine.evaluate(ctx)
        assert result.approved is False
        assert any("position size" in v.lower() for v in result.vetoes)

    def test_position_at_the_limit_is_allowed(self):
        """The boundary belongs to APPROVE, and sizing relies on it.

        The sizer aims strictly below this ceiling; if the boundary
        itself vetoed, a correctly-sized full-conviction position would
        be rejected by the stage that is supposed to be a backstop.
        """
        equity = 1000.0
        base = self._make_context(total_equity_usd=equity)
        at_limit = equity * (base.max_position_pct / 100.0)

        ctx = self._make_context(
            proposed_position_usd=at_limit,
            total_equity_usd=equity,
            # Keep every other limit clear so only position size is tested.
            total_exposure_usd=0.0,
            liquidity_usd=at_limit * 1000,
        )
        result = self.engine.evaluate(ctx)
        assert result.approved is True, result.vetoes

    def test_total_exposure_exceeded(self):
        """Total exposure > max → REJECT. Derived from the limit."""
        equity = 1000.0
        base = self._make_context(total_equity_usd=equity)
        limit = equity * (base.max_total_exposure_pct / 100.0)

        ctx = self._make_context(
            total_equity_usd=equity,
            total_exposure_usd=limit,          # already at the ceiling
            proposed_position_usd=equity * 0.01,  # anything more breaches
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

    def test_absent_liquidity_does_not_veto_but_is_never_silent(self):
        """No depth data → size down elsewhere, but SAY so here.

        This reverses the previous behaviour deliberately, and the
        reversal is the point of the change.

        `liquidity_usd` derives from `liquidity_proxy_sol`: the SOL
        volume of prints WE have stored for the token in the preceding 30
        minutes. For a token a source wallet has just discovered, that is
        the source's own buy and nothing else. Vetoing on its absence
        rejected the product's core case — reproduced across the range,
        every source buy under 5 SOL was refused as illiquid.

        The conservative response now lives in the sizer, which caps the
        position and labels it UNKNOWN_NO_DEPTH_DATA. What must NOT
        happen is this stage approving silently, leaving a reader to
        assume depth was checked. So: no veto, but a recorded reason.
        """
        ctx = self._make_context(liquidity_usd=None)
        result = self.engine.evaluate(ctx)

        assert result.approved is True, result.vetoes
        assert any(
            "no depth data" in r.lower() for r in result.reasons
        ), (
            "Missing liquidity was approved without recording that it was "
            "missing — the exact silent-pretence this policy forbids."
        )

    def test_position_large_relative_to_known_liquidity_is_vetoed(self):
        """The veto now scales with our size, instead of a flat floor."""
        base = self._make_context()
        liquidity = 1000.0
        too_big = liquidity * (base.max_liquidity_share_pct / 100.0) * 2

        ctx = self._make_context(
            liquidity_usd=liquidity,
            proposed_position_usd=too_big,
            total_equity_usd=too_big * 100,   # keep position-size limit clear
        )
        result = self.engine.evaluate(ctx)
        assert result.approved is False
        assert any("observed liquidity" in v.lower() for v in result.vetoes)

    def test_small_source_trade_is_no_longer_refused_as_illiquid(self):
        """The regression that motivated the change, stated concretely.

        A 0.5 SOL source buy at the configured reference rate produces
        $100 of proxy liquidity. Under the flat $1,000 floor that was a
        veto. It must not be one now: a small position against small
        observed volume is a sizing question, not a refusal.
        """
        ctx = self._make_context(
            liquidity_usd=100.0,          # 0.5 SOL at the reference rate
            proposed_position_usd=1.0,    # 1% of observed volume
            total_equity_usd=200.0,
            total_exposure_usd=0.0,
        )
        result = self.engine.evaluate(ctx)
        assert result.approved is True, result.vetoes

    def test_zero_observed_liquidity_is_still_vetoed(self):
        """Zero is a measurement, and it measures "nothing traded"."""
        ctx = self._make_context(liquidity_usd=0.0)
        result = self.engine.evaluate(ctx)
        assert result.approved is False
        assert any("zero" in v.lower() for v in result.vetoes)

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
