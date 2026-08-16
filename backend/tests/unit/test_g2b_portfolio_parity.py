"""Evolving portfolio state in historical evaluation (G2-B §1, §2, §3, §5).

The backtest called the shared strategy correctly but handed it
`initial_capital` for every trade, so trade #400 was evaluated as though
the portfolio had never traded. Live evaluates against evolving state.

These tests prove three things: the state actually evolves, it contains
nothing from the future, and a decision is not confused with a fill.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.services.replay.backtest_engine import (
    BacktestConfig, MODE_INTELLIGENT, MODE_NAIVE, _run_portfolio,
    simulate_trade,
)
from app.services.replay.portfolio_simulator import PortfolioSimulator
from app.services.intelligence.price_series import PricePoint, TokenPriceSeries

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
SOL_TOKEN = "TOK"


class FakeSnapshot:
    def __init__(self, score=95.0, trades=200, trend="IMPROVING"):
        self.is_scorable = True
        self.overall_score = score
        self.completed_trades = trades
        self.trend = trend
        self.long_term_confidence = 0.95
        self.recent_form = score
        self.as_of = T0


class FakeTrade:
    def __init__(self, token=SOL_TOKEN, entry_offset=0, exit_offset=3600,
                 entry_price=0.001, exit_price=0.002, value=1.0):
        self.token_address = token
        self.wallet_address = "Du737UPJbLGRHKd21HVsfbffUwq3rVH83BGesd9zanwn"
        self.entry_time = T0 + timedelta(seconds=entry_offset)
        self.exit_time = T0 + timedelta(seconds=exit_offset)
        self.entry_price_sol = entry_price
        self.exit_price_sol = exit_price
        self.entry_value_sol = value
        self.entry_amount = value / entry_price
        self.return_pct = (exit_price / entry_price - 1) * 100
        self.hold_duration_seconds = exit_offset - entry_offset
        self.is_open = False
        self.liquidity_at_entry = 100.0


def series_for(token, span=60000):
    pts = [
        PricePoint(
            timestamp=T0 + timedelta(seconds=i),
            price_sol=0.001 + 0.001 * min(i, 3600) / 3600,
            volume_sol=50.0,
            signature=f"{token}-{i}",
        )
        for i in range(-3600, span, 5)
    ]
    return TokenPriceSeries(token, pts)


def cfg(**kw):
    base = dict(
        copy_mode=MODE_INTELLIGENT, latency_seconds=0, slippage_bps=100,
        fee_bps=30, initial_capital_sol=10.0, position_pct=20.0,
        min_liquidity_proxy_sol=0.1,
        # Generous position limits so these tests exercise the DECISION
        # path rather than the ledger's resize policy, which has its own
        # dedicated suite.
        max_position_pct=100.0, max_token_exposure_pct=100.0,
        max_total_exposure_pct=100.0,
    )
    base.update(kw)
    return BacktestConfig(**base)


def run(trades, config=None, snapshot=None):
    config = config or cfg()
    snap = snapshot or FakeSnapshot()
    sims = [
        simulate_trade(t, series_for(t.token_address), config, snap)
        for t in trades
    ]
    return sims, _run_portfolio(sims, config)


# ── §1 The state actually evolves ────────────────────────────────────
class TestPortfolioStateEvolves:
    def test_state_snapshot_reflects_cash_after_a_position_opens(self):
        p = PortfolioSimulator(10.0)
        before = p.portfolio_state("TOK")
        assert before.cash_sol == pytest.approx(10.0)
        assert before.open_positions == 0

        p.open_position(
            token_address="TOK", entry_price_sol=0.001, notional_sol=2.0,
            timestamp=T0, fee_bps=0,
        )
        after = p.portfolio_state("TOK")
        assert after.cash_sol < before.cash_sol
        assert after.total_exposure_sol > 0
        assert after.open_positions == 1
        assert after.token_exposure_sol > 0

    def test_later_trades_see_reduced_cash(self):
        """The defect: every trade used to see initial capital."""
        trades = [
            FakeTrade(token=f"TOK{i}", entry_offset=i * 60,
                      exit_offset=40000 + i * 60)
            for i in range(4)
        ]
        sims, _ = run(trades)
        states = [
            s.portfolio_state_at_decision for s in sims
            if s.portfolio_state_at_decision
        ]
        assert len(states) >= 2
        cash = [st["cash_sol"] for st in states]
        assert cash[0] > cash[-1], (
            "cash never decreased across sequential entries — the strategy "
            "is still being handed initial capital"
        )

    def test_decision_records_the_state_it_saw(self):
        sims, _ = run([FakeTrade()])
        st = sims[0].portfolio_state_at_decision
        assert st is not None
        for key in ("cash_sol", "equity_sol", "total_exposure_sol",
                    "token_exposure_sol", "open_positions",
                    "daily_realized_pnl_sol"):
            assert key in st

    def test_versions_recorded_on_every_evaluated_opportunity(self):
        sims, _ = run([FakeTrade()])
        s = sims[0]
        assert s.strategy_version
        assert s.scoring_version
        assert s.risk_version


# ── §2 No look-ahead through portfolio state ─────────────────────────
class TestNoFutureLeakageThroughPortfolio:
    def test_appending_future_trades_does_not_change_an_earlier_decision(self):
        """The required regression: spectacular future trades change nothing."""
        base = [FakeTrade(token="TOK0", entry_offset=0, exit_offset=3600)]
        sims_a, _ = run(base)
        first_a = sims_a[0]

        future = base + [
            FakeTrade(token=f"F{i}", entry_offset=10_000 + i * 60,
                      exit_offset=30_000 + i * 60,
                      entry_price=0.001, exit_price=1.0)
            for i in range(100)
        ]
        sims_b, _ = run(future)
        first_b = sims_b[0]

        assert first_a.decision == first_b.decision
        assert first_a.decision_reasons == first_b.decision_reasons
        assert (
            first_a.portfolio_state_at_decision
            == first_b.portfolio_state_at_decision
        ), "a later trade altered the portfolio state seen by an earlier one"

    def test_first_trade_always_sees_an_empty_portfolio(self):
        trades = [
            FakeTrade(token=f"TOK{i}", entry_offset=i * 60,
                      exit_offset=40000 + i * 60)
            for i in range(5)
        ]
        sims, _ = run(trades)
        first = next(s for s in sims if s.portfolio_state_at_decision)
        assert first.portfolio_state_at_decision["open_positions"] == 0
        assert first.portfolio_state_at_decision["total_exposure_sol"] == 0

    def test_realised_pnl_in_context_only_reflects_closed_trades(self):
        p = PortfolioSimulator(10.0)
        assert p.portfolio_state().daily_realized_pnl_sol == 0.0
        r = p.open_position(
            token_address="TOK", entry_price_sol=0.001, notional_sol=2.0,
            timestamp=T0, fee_bps=0,
        )
        # Still open — nothing realised yet.
        assert p.portfolio_state().daily_realized_pnl_sol == 0.0
        p.close_position(
            r.position.position_id, exit_price_sol=0.002,
            timestamp=T0 + timedelta(hours=1), fee_bps=0,
        )
        assert p.portfolio_state().daily_realized_pnl_sol > 0


# ── §3 Decision, risk, funding and execution are distinct ────────────
class TestStageSeparation:
    def test_funded_fill_reports_every_stage(self):
        sims, _ = run([FakeTrade()])
        s = sims[0]
        if s.decision == "COPY":
            assert s.risk_stage in ("APPROVED", "REJECTED")
            assert s.funding_stage in ("FUNDED", "FUNDING_REJECTED")
            assert s.execution_stage in ("FILLED", "NO_FILL")

    def test_unfundable_copy_is_not_reported_as_filled(self):
        """COPY + approved + no capital must never read as a fill."""
        trades = [
            FakeTrade(token=f"TOK{i}", entry_offset=i * 10,
                      exit_offset=40000 + i * 10)
            for i in range(40)
        ]
        sims, portfolio = run(
            trades, cfg(position_pct=50.0, max_total_exposure_pct=100.0)
        )
        unfunded = [s for s in sims if s.funding_stage == "FUNDING_REJECTED"]
        for s in unfunded:
            assert s.execution_stage == "NO_FILL"
            assert s.replica_pnl_sol is None, (
                "an unfunded opportunity was given a P&L"
            )

    def test_skipped_decision_never_attempts_funding(self):
        sims, _ = run([FakeTrade()], snapshot=FakeSnapshot(score=1.0))
        for s in sims:
            if s.decision != "COPY":
                assert s.funding_stage in (None, "NOT_ATTEMPTED")
                assert s.replica_pnl_sol is None

    def test_no_position_is_created_without_a_funded_order(self):
        sims, portfolio = run([FakeTrade()])
        filled = [s for s in sims if s.execution_stage == "FILLED"]
        assert len(portfolio.closed_positions) + len(portfolio.open_positions) \
            == len(filled)


# ── §5 Position state affects sizing and risk ────────────────────────
class TestPositionStateInContext:
    def test_empty_portfolio_has_full_cash(self):
        p = PortfolioSimulator(10.0)
        assert p.portfolio_state().cash_sol == pytest.approx(10.0)

    def test_partially_invested_portfolio_reports_exposure(self):
        from app.services.replay.portfolio_simulator import PortfolioLimits

        p = PortfolioSimulator(10.0, PortfolioLimits(
            max_position_pct=100.0, max_token_exposure_pct=100.0,
            max_total_exposure_pct=100.0,
        ))
        p.open_position(
            token_address="A", entry_price_sol=0.001, notional_sol=3.0,
            timestamp=T0, fee_bps=0,
        )
        st = p.portfolio_state("A")
        assert st.total_exposure_sol == pytest.approx(3.0, rel=1e-6)
        assert st.cash_sol == pytest.approx(7.0, rel=1e-6)

    def test_token_exposure_is_per_token(self):
        p = PortfolioSimulator(10.0)
        p.open_position(
            token_address="A", entry_price_sol=0.001, notional_sol=2.0,
            timestamp=T0, fee_bps=0,
        )
        assert p.portfolio_state("A").token_exposure_sol > 0
        assert p.portfolio_state("B").token_exposure_sol == 0

    def test_fully_invested_portfolio_cannot_fund_more(self):
        from app.services.replay.portfolio_simulator import PortfolioLimits

        p = PortfolioSimulator(1.0, PortfolioLimits(
            max_position_pct=100.0, max_token_exposure_pct=100.0,
            max_total_exposure_pct=100.0,
        ))
        p.open_position(
            token_address="A", entry_price_sol=0.001, notional_sol=1.0,
            timestamp=T0, fee_bps=0,
        )
        assert p.portfolio_state().cash_sol == pytest.approx(0.0, abs=1e-9)
        r = p.open_position(
            token_address="B", entry_price_sol=0.001, notional_sol=1.0,
            timestamp=T0, fee_bps=0,
        )
        assert not r.accepted

    def test_cash_plus_reserved_equals_equity_throughout(self):
        """The ledger invariant must hold at every state snapshot."""
        from app.services.replay.portfolio_simulator import PortfolioLimits

        p = PortfolioSimulator(10.0, PortfolioLimits(
            max_position_pct=100.0, max_token_exposure_pct=100.0,
            max_total_exposure_pct=100.0,
        ))
        for i in range(3):
            p.open_position(
                token_address=f"T{i}", entry_price_sol=0.001,
                notional_sol=1.0, timestamp=T0, fee_bps=0,
            )
            st = p.portfolio_state()
            assert st.cash_sol + st.total_exposure_sol == pytest.approx(
                st.equity_sol, rel=1e-9
            )


# ── Non-intelligent scenarios are unaffected ─────────────────────────
class TestBaselineScenariosUnchanged:
    def test_naive_still_copies_everything(self):
        sims, _ = run([FakeTrade()], cfg(copy_mode=MODE_NAIVE))
        assert sims[0].decision == "COPY"

    def test_there_is_no_flag_to_bypass_the_shared_evaluator(self):
        """Gate B: a bypass flag is how two implementations drift apart.

        The legacy gates were removed outright rather than left behind a
        config switch, so this asserts the switch cannot be reintroduced
        by accident.
        """
        import dataclasses

        fields = {f.name for f in dataclasses.fields(BacktestConfig)}
        assert "use_shared_strategy" not in fields
        assert "evaluate_in_replay" not in fields
