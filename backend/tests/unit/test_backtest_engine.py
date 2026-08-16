"""Tests for the delayed-copy backtest engine (§49-§53, §101, §102).

Core properties under test:
  - our entry is a real later print, degraded by slippage/fees
  - we never inherit the source's P&L
  - missing price data produces a SKIP, never an invented fill
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.models.transaction import DataQuality
from app.services.intelligence.price_series import PricePoint, TokenPriceSeries
from app.services.replay.backtest_engine import (
    BacktestConfig,
    _run_portfolio,
    simulate_trade,
    MODE_PERFECT,
    MODE_NAIVE,
    MODE_INTELLIGENT,
    MODE_CONSERVATIVE,
    MODE_ADVERSARIAL,
)

T0 = datetime(2025, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
TOKEN = "TokenA111111111111111111111111111111111111"


class FakeTrade:
    """Stand-in for a persisted WalletTrade."""

    def __init__(
        self,
        entry_price=0.001,
        exit_price=0.002,
        entry_offset=0,
        exit_offset=3600,
        return_pct=100.0,
        entry_value_sol=1.0,
        is_open=False,
    ):
        self.token_address = TOKEN
        self.entry_time = T0 + timedelta(seconds=entry_offset)
        self.entry_price_sol = entry_price
        self.entry_value_sol = entry_value_sol
        self.exit_time = (
            None if is_open else T0 + timedelta(seconds=exit_offset)
        )
        self.exit_price_sol = None if is_open else exit_price
        self.return_pct = None if is_open else return_pct
        self.hold_duration_seconds = None if is_open else exit_offset - entry_offset


class FakeSnapshot:
    """Stand-in for a WalletIntelligenceSnapshot computed as-of a trade."""

    def __init__(self, score=80.0, trend="STABLE", completed=40):
        self.overall_score = score
        self.trend = trend
        self.completed_trades = completed
        self.is_scorable = score is not None
        self.as_of = T0


def series(points):
    return TokenPriceSeries(
        TOKEN,
        [
            PricePoint(T0 + timedelta(seconds=o), p, v, f"s{o}")
            for o, p, v in points
        ],
    )


def dense_series():
    """A print every 5s for an hour, rising 0.001 -> 0.002.

    Extended past the 3600s exit so a delayed exit still has a real print
    at-or-after its execution time. Executable prices are now strictly
    causal (G2 §2): a series that stops at the exit makes a latency-
    delayed exit genuinely unsettleable rather than filling it from a
    carried-forward stale print.
    """
    pts = []
    for i in range(0, 4000, 5):
        price = 0.001 + (0.001 * min(i, 3600) / 3600)
        pts.append((i, price, 5.0))
    return series(pts)


class TestEntryExecution:
    def test_entry_uses_later_print_and_pays_slippage(self):
        cfg = BacktestConfig(copy_mode=MODE_NAIVE, latency_seconds=60, slippage_bps=100)
        sim = simulate_trade(FakeTrade(), dense_series(), cfg, snapshot=FakeSnapshot(80))

        assert sim.decision == "COPY"
        # Price rose during the delay, so our entry must be worse than source.
        assert sim.replica_entry_price > sim.source_entry_price
        assert sim.entry_deviation_pct > 0

    def test_perfect_mode_has_zero_latency(self):
        cfg = BacktestConfig(copy_mode=MODE_PERFECT, latency_seconds=60)
        assert cfg.effective_latency() == 0.0

    def test_adversarial_costs_exceed_conservative(self):
        base = dict(latency_seconds=2, slippage_bps=100, fee_bps=30)
        cons = BacktestConfig(copy_mode=MODE_CONSERVATIVE, **base)
        adv = BacktestConfig(copy_mode=MODE_ADVERSARIAL, **base)
        assert adv.multipliers()[0] > cons.multipliers()[0]
        assert adv.effective_latency() > cons.effective_latency()

    def test_higher_latency_worsens_entry(self):
        fast = BacktestConfig(copy_mode=MODE_NAIVE, latency_seconds=5)
        slow = BacktestConfig(copy_mode=MODE_NAIVE, latency_seconds=600)
        s = dense_series()
        a = simulate_trade(FakeTrade(), s, fast, FakeSnapshot(80))
        b = simulate_trade(FakeTrade(), s, slow, FakeSnapshot(80))
        assert b.entry_deviation_pct > a.entry_deviation_pct


class TestPnLIsOurOwn:
    """P&L now comes from the portfolio ledger, not from simulate_trade.

    `simulate_trade` performs price discovery only; sizing, fees and P&L
    are computed exactly once in `_run_portfolio` and back-filled onto the
    sim (ISSUE-10 fee ownership). These tests therefore run the ledger.
    """

    def test_replica_pnl_differs_from_source(self):
        """§49: never copy the source's reported P&L."""
        cfg = BacktestConfig(copy_mode=MODE_NAIVE, latency_seconds=60, slippage_bps=200)
        sim = simulate_trade(FakeTrade(return_pct=100.0), dense_series(), cfg, FakeSnapshot(80))
        _run_portfolio([sim], cfg)
        assert sim.replica_return_pct is not None
        assert sim.replica_return_pct != sim.source_return_pct

    def test_execution_drag_is_negative_when_delayed(self):
        cfg = BacktestConfig(copy_mode=MODE_NAIVE, latency_seconds=120, slippage_bps=100)
        sim = simulate_trade(FakeTrade(), dense_series(), cfg, FakeSnapshot(80))
        _run_portfolio([sim], cfg)
        assert sim.execution_drag_pct < 0

    def test_fees_are_charged_on_both_sides(self):
        cfg = BacktestConfig(copy_mode=MODE_NAIVE, fee_bps=100, slippage_bps=0)
        sim = simulate_trade(FakeTrade(), dense_series(), cfg, FakeSnapshot(80))
        p = _run_portfolio([sim], cfg)
        assert p.fees_sol > 0
        assert sim.replica_fees_sol == pytest.approx(p.fees_sol, rel=1e-9)

    def test_simulate_trade_alone_produces_no_pnl(self):
        """Guards the ownership boundary: price discovery must not price."""
        cfg = BacktestConfig(copy_mode=MODE_NAIVE, fee_bps=100, slippage_bps=100)
        sim = simulate_trade(FakeTrade(), dense_series(), cfg, FakeSnapshot(80))
        assert sim.replica_entry_price is not None   # price discovery ran
        assert sim.replica_exit_price is not None
        assert sim.replica_pnl_sol is None           # economics did not
        assert sim.replica_fees_sol is None


class TestMissingData:
    def test_no_series_skips(self):
        cfg = BacktestConfig(copy_mode=MODE_NAIVE)
        sim = simulate_trade(FakeTrade(), None, cfg, FakeSnapshot(80))
        assert sim.decision == "SKIP"
        assert sim.replica_entry_price is None

    def test_no_print_after_delay_skips(self):
        """§50: never fabricate a fill."""
        cfg = BacktestConfig(copy_mode=MODE_NAIVE, latency_seconds=2)
        sparse = series([(0, 0.001, 1.0)])  # nothing for hours afterwards
        far = FakeTrade(entry_offset=100_000)
        sim = simulate_trade(far, sparse, cfg, FakeSnapshot(80))
        assert sim.decision == "SKIP"
        assert sim.replica_entry_price is None
        assert sim.entry_quality == DataQuality.MISSING

    def test_open_source_position_has_no_exit(self):
        cfg = BacktestConfig(copy_mode=MODE_NAIVE)
        sim = simulate_trade(FakeTrade(is_open=True), dense_series(), cfg, FakeSnapshot(80))
        assert sim.replica_pnl_sol is None
        assert sim.exit_quality == DataQuality.MISSING


class TestIntelligentFiltering:
    """The intelligent scenario is evaluated by the SHARED live evaluator.

    These tests previously exercised a second strategy implementation that
    lived in `backtest_engine._decide`. That implementation is gone (G2-B
    Gate B) because a config flag was the only thing keeping production
    off it, so the two semantics could drift apart silently.

    The scenarios are preserved. What changed is the authority: the
    assertions below now describe what the DEPLOYED strategy does, which
    is the only behaviour worth asserting. Full field-by-field parity with
    the live path is covered in test_g2_strategy_parity.py.
    """

    def test_reaching_the_legacy_gate_raises(self):
        """A reintroduced bypass must fail loudly, not silently diverge."""
        from app.services.replay.backtest_engine import _decide

        cfg = BacktestConfig(copy_mode=MODE_INTELLIGENT)
        with pytest.raises(RuntimeError, match="second strategy implementation"):
            _decide(FakeTrade(), 0.0, 10.0, FakeSnapshot(80), cfg)

    def test_skips_when_price_ran_away(self):
        """A chased entry must not be copied."""
        cfg = BacktestConfig(
            copy_mode=MODE_INTELLIGENT,
            latency_seconds=1800,
            max_entry_deviation_pct=5.0,
        )
        sim = simulate_trade(FakeTrade(), dense_series(), cfg, FakeSnapshot(80))
        _run_portfolio([sim], cfg)
        assert sim.decision == "SKIP"

    def test_skips_low_skill_wallet(self):
        cfg = BacktestConfig(
            copy_mode=MODE_INTELLIGENT, latency_seconds=5,
            min_liquidity_proxy_sol=0.1,
        )
        sim = simulate_trade(
            FakeTrade(), dense_series(), cfg, snapshot=FakeSnapshot(20)
        )
        _run_portfolio([sim], cfg)
        assert sim.decision == "SKIP"

    def test_missing_liquidity_is_refused_not_guessed(self):
        """The live risk engine refuses without liquidity evidence."""
        cfg = BacktestConfig(
            copy_mode=MODE_INTELLIGENT, latency_seconds=5,
            min_liquidity_proxy_sol=0.1,
        )
        thin = series([(0, 0.001, 0.0), (3600, 0.002, 0.0)])
        sim = simulate_trade(FakeTrade(), thin, cfg, FakeSnapshot(80))
        _run_portfolio([sim], cfg)
        assert sim.decision == "SKIP"

    def test_other_modes_do_not_filter(self):
        cfg = BacktestConfig(copy_mode=MODE_NAIVE, latency_seconds=5)
        sim = simulate_trade(FakeTrade(), dense_series(), cfg, FakeSnapshot(10))
        assert sim.decision == "COPY"

    def test_intelligent_decision_is_made_during_replay(self):
        """Structural: the decision must carry replay-time portfolio state."""
        cfg = BacktestConfig(
            copy_mode=MODE_INTELLIGENT, latency_seconds=5,
            min_liquidity_proxy_sol=0.1,
        )
        sim = simulate_trade(FakeTrade(), dense_series(), cfg, FakeSnapshot(80))
        _run_portfolio([sim], cfg)
        assert sim.portfolio_state_at_decision is not None
        assert sim.strategy_version


class TestDeterminism:
    def test_same_input_same_result(self):
        """§58: identical configuration must reproduce identical results."""
        cfg = BacktestConfig(copy_mode=MODE_NAIVE, latency_seconds=30)
        s = dense_series()
        a = simulate_trade(FakeTrade(), s, cfg, FakeSnapshot(80))
        b = simulate_trade(FakeTrade(), s, cfg, FakeSnapshot(80))
        assert a.replica_entry_price == b.replica_entry_price
        assert a.replica_pnl_sol == b.replica_pnl_sol
