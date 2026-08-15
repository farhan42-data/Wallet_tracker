"""Portfolio simulator tests (ISSUE-08, ISSUE-09, §16 acceptance).

The headline requirement: after deploying capital, the simulator must know
that capital is gone. The old engine sized every trade from the initial
capital and could spend money that did not exist.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.services.replay.portfolio_simulator import (
    PortfolioSimulator,
    PortfolioLimits,
    POLICY_RESIZE,
    POLICY_SKIP,
    REASON_OK,
    REASON_RESIZED,
    REASON_NO_CASH,
    REASON_MAX_POSITION,
    REASON_MAX_TOKEN_EXPOSURE,
    REASON_MAX_TOTAL_EXPOSURE,
)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def at(seconds: int) -> datetime:
    return T0 + timedelta(seconds=seconds)


def loose_limits(**kw) -> PortfolioLimits:
    """Permissive limits so a test can isolate one constraint."""
    base = dict(
        max_position_pct=100.0,
        max_token_exposure_pct=100.0,
        max_total_exposure_pct=100.0,
    )
    base.update(kw)
    return PortfolioLimits(**base)


class TestAcceptanceCriterion:
    """§16: 10 SOL, three 2 SOL positions → cash must be 4 SOL."""

    def test_cash_depletes_as_positions_open(self):
        p = PortfolioSimulator(10.0, loose_limits())

        for i, token in enumerate(["A", "B", "C"]):
            r = p.open_position(
                token_address=token, entry_price_sol=0.001,
                notional_sol=2.0, timestamp=at(i),
            )
            assert r.accepted

        assert p.cash_sol == pytest.approx(4.0)
        assert p.reserved_sol == pytest.approx(6.0)
        assert p.equity_sol == pytest.approx(10.0)
        assert len(p.open_positions) == 3

    def test_does_not_behave_as_if_initial_capital_remains(self):
        """The exact bug this class replaces."""
        p = PortfolioSimulator(10.0, loose_limits())
        for i in range(3):
            p.open_position(
                token_address=f"T{i}", entry_price_sol=0.001,
                notional_sol=2.0, timestamp=at(i),
            )
        # A 4th request for 5 SOL exceeds the 4 SOL that remains.
        r = p.open_position(
            token_address="T4", entry_price_sol=0.001,
            notional_sol=5.0, timestamp=at(10),
        )
        assert r.allocated_sol <= 4.0 + 1e-9
        assert p.cash_sol >= -1e-9, "portfolio spent money it did not have"


class TestCapitalConstraints:
    def test_resizes_to_available_cash(self):
        p = PortfolioSimulator(10.0, loose_limits(undersize_policy=POLICY_RESIZE))
        p.open_position(token_address="A", entry_price_sol=0.001,
                        notional_sol=8.0, timestamp=at(0))

        r = p.open_position(token_address="B", entry_price_sol=0.001,
                            notional_sol=5.0, timestamp=at(1))
        assert r.accepted
        assert r.was_resized
        assert r.allocated_sol == pytest.approx(2.0)
        assert p.cash_sol == pytest.approx(0.0)

    def test_skip_policy_rejects_instead_of_resizing(self):
        p = PortfolioSimulator(10.0, loose_limits(undersize_policy=POLICY_SKIP))
        p.open_position(token_address="A", entry_price_sol=0.001,
                        notional_sol=8.0, timestamp=at(0))

        r = p.open_position(token_address="B", entry_price_sol=0.001,
                            notional_sol=5.0, timestamp=at(1))
        assert r.accepted is False
        assert r.reason == REASON_NO_CASH
        assert p.cash_sol == pytest.approx(2.0)

    def test_rejection_is_recorded_with_reason(self):
        p = PortfolioSimulator(1.0, loose_limits(undersize_policy=POLICY_SKIP))
        p.open_position(token_address="A", entry_price_sol=0.001,
                        notional_sol=1.0, timestamp=at(0))
        p.open_position(token_address="B", entry_price_sol=0.001,
                        notional_sol=1.0, timestamp=at(1))

        assert len(p.rejections) == 1
        assert p.rejections[0]["reason"] == REASON_NO_CASH
        assert p.rejections[0]["requested_sol"] == 1.0

    def test_max_position_pct_caps_size(self):
        p = PortfolioSimulator(10.0, PortfolioLimits(
            max_position_pct=5.0, max_token_exposure_pct=100.0,
            max_total_exposure_pct=100.0,
        ))
        r = p.open_position(token_address="A", entry_price_sol=0.001,
                            notional_sol=3.0, timestamp=at(0))
        assert r.allocated_sol == pytest.approx(0.5)  # 5% of 10

    def test_token_exposure_accumulates_across_positions(self):
        p = PortfolioSimulator(10.0, PortfolioLimits(
            max_position_pct=100.0, max_token_exposure_pct=30.0,
            max_total_exposure_pct=100.0,
        ))
        p.open_position(token_address="A", entry_price_sol=0.001,
                        notional_sol=2.0, timestamp=at(0))
        r = p.open_position(token_address="A", entry_price_sol=0.001,
                            notional_sol=2.0, timestamp=at(1))
        # 30% of 10 = 3.0 cap; 2.0 already used.
        assert r.allocated_sol == pytest.approx(1.0)
        assert p.token_exposure_sol("A") == pytest.approx(3.0)

    def test_total_exposure_limit(self):
        p = PortfolioSimulator(10.0, PortfolioLimits(
            max_position_pct=100.0, max_token_exposure_pct=100.0,
            max_total_exposure_pct=50.0,
        ))
        p.open_position(token_address="A", entry_price_sol=0.001,
                        notional_sol=4.0, timestamp=at(0))
        r = p.open_position(token_address="B", entry_price_sol=0.001,
                            notional_sol=4.0, timestamp=at(1))
        assert r.allocated_sol == pytest.approx(1.0)
        assert p.reserved_sol == pytest.approx(5.0)


class TestOverlappingPositions:
    """ISSUE-09: independent tracking of concurrent positions."""

    def test_three_overlapping_tracked_independently(self):
        p = PortfolioSimulator(10.0, loose_limits())
        for i, tok in enumerate(["A", "B", "C"]):
            p.open_position(token_address=tok, entry_price_sol=0.001 * (i + 1),
                            notional_sol=2.0, timestamp=at(i))

        assert len(p.open_positions) == 3
        assert len({x.token_address for x in p.open_positions}) == 3
        assert all(x.quantity > 0 for x in p.open_positions)

    def test_closing_one_leaves_others_open(self):
        p = PortfolioSimulator(10.0, loose_limits())
        a = p.open_position(token_address="A", entry_price_sol=0.001,
                            notional_sol=2.0, timestamp=at(0)).position
        p.open_position(token_address="B", entry_price_sol=0.001,
                        notional_sol=2.0, timestamp=at(1))

        p.close_position(a.position_id, exit_price_sol=0.002, timestamp=at(10))

        assert len(p.open_positions) == 1
        assert p.open_positions[0].token_address == "B"
        assert p.reserved_sol == pytest.approx(2.0)

    def test_close_by_token_closes_all_in_that_token(self):
        p = PortfolioSimulator(10.0, loose_limits())
        p.open_position(token_address="A", entry_price_sol=0.001,
                        notional_sol=1.0, timestamp=at(0))
        p.open_position(token_address="A", entry_price_sol=0.0011,
                        notional_sol=1.0, timestamp=at(1))
        p.open_position(token_address="B", entry_price_sol=0.001,
                        notional_sol=1.0, timestamp=at(2))

        closed = p.close_positions_for_token("A", exit_price_sol=0.002, timestamp=at(10))
        assert len(closed) == 2
        assert len(p.open_positions) == 1


class TestLedgerIntegrity:
    def test_ledger_balances_after_round_trip(self):
        p = PortfolioSimulator(10.0, loose_limits())
        r = p.open_position(token_address="A", entry_price_sol=0.001,
                            notional_sol=2.0, timestamp=at(0))
        p.close_position(r.position.position_id, exit_price_sol=0.002, timestamp=at(10))

        assert p.reserved_sol == pytest.approx(0.0)
        assert p.cash_sol == pytest.approx(p.equity_sol)
        assert p.equity_sol == pytest.approx(10.0 + p.realized_pnl_sol)

    def test_profit_increases_capacity_for_later_trades(self):
        """Compounding: the old engine could never do this."""
        p = PortfolioSimulator(10.0, loose_limits())
        r = p.open_position(token_address="A", entry_price_sol=0.001,
                            notional_sol=5.0, timestamp=at(0))
        p.close_position(r.position.position_id, exit_price_sol=0.003, timestamp=at(10))

        assert p.cash_sol > 10.0
        assert p.equity_sol > 10.0

    def test_loss_reduces_capacity(self):
        p = PortfolioSimulator(10.0, loose_limits())
        r = p.open_position(token_address="A", entry_price_sol=0.001,
                            notional_sol=5.0, timestamp=at(0))
        p.close_position(r.position.position_id, exit_price_sol=0.0002, timestamp=at(10))

        assert p.cash_sol < 10.0
        assert p.realized_pnl_sol < 0

    def test_fees_are_deducted_and_tracked(self):
        p = PortfolioSimulator(10.0, loose_limits())
        r = p.open_position(token_address="A", entry_price_sol=0.001,
                            notional_sol=2.0, timestamp=at(0), fee_bps=100)
        assert p.fees_sol > 0
        p.close_position(r.position.position_id, exit_price_sol=0.001,
                         timestamp=at(10), fee_bps=100)
        # Flat price with fees on both sides must lose money.
        assert p.realized_pnl_sol < 0


class TestMarkToMarket:
    def test_unmarked_position_reports_unknown_not_zero(self):
        """Rule 4."""
        p = PortfolioSimulator(10.0, loose_limits())
        p.open_position(token_address="A", entry_price_sol=0.001,
                        notional_sol=2.0, timestamp=at(0))

        pos = p.open_positions[0]
        assert pos.unrealized_pnl_sol is None
        assert p.equity_marked_sol is None
        assert p.metrics()["unmarked_open_positions"] == 1
        assert p.metrics()["unrealized_note"] is not None

    def test_marking_enables_unrealized_pnl(self):
        p = PortfolioSimulator(10.0, loose_limits())
        p.open_position(token_address="A", entry_price_sol=0.001,
                        notional_sol=2.0, timestamp=at(0))
        p.mark("A", 0.002)

        pos = p.open_positions[0]
        assert pos.unrealized_pnl_sol is not None
        assert pos.unrealized_pnl_sol > 0
        assert p.equity_marked_sol is not None

    def test_equity_excludes_unrealized_by_default(self):
        """Cost-basis equity must not move when a mark moves."""
        p = PortfolioSimulator(10.0, loose_limits())
        p.open_position(token_address="A", entry_price_sol=0.001,
                        notional_sol=2.0, timestamp=at(0))
        before = p.equity_sol
        p.mark("A", 0.010)
        assert p.equity_sol == pytest.approx(before)


class TestMetricsAndCurve:
    def test_drawdown_measured_from_peak(self):
        p = PortfolioSimulator(10.0, loose_limits())
        a = p.open_position(token_address="A", entry_price_sol=0.001,
                            notional_sol=5.0, timestamp=at(0)).position
        p.close_position(a.position_id, exit_price_sol=0.003, timestamp=at(1))
        b = p.open_position(token_address="B", entry_price_sol=0.001,
                            notional_sol=5.0, timestamp=at(2)).position
        p.close_position(b.position_id, exit_price_sol=0.0001, timestamp=at(3))

        assert p.max_drawdown_pct > 0
        assert p.peak_equity_sol > 10.0

    def test_equity_curve_records_each_event(self):
        p = PortfolioSimulator(10.0, loose_limits())
        r = p.open_position(token_address="A", entry_price_sol=0.001,
                            notional_sol=2.0, timestamp=at(0))
        p.close_position(r.position.position_id, exit_price_sol=0.002, timestamp=at(5))

        assert len(p.equity_curve) == 2
        assert p.equity_curve[0]["reserved_sol"] == pytest.approx(2.0)
        assert p.equity_curve[-1]["reserved_sol"] == pytest.approx(0.0)

    def test_metrics_shape(self):
        p = PortfolioSimulator(10.0, loose_limits())
        r = p.open_position(token_address="A", entry_price_sol=0.001,
                            notional_sol=2.0, timestamp=at(0))
        p.close_position(r.position.position_id, exit_price_sol=0.002, timestamp=at(5))

        m = p.metrics()
        assert m["closed_positions"] == 1
        assert m["wins"] == 1
        assert m["win_rate"] == 100.0
        assert m["total_return_pct"] > 0
        assert m["equity_sol"] == pytest.approx(p.equity_sol)

    def test_no_trades_yields_flat_metrics_not_errors(self):
        m = PortfolioSimulator(10.0).metrics()
        assert m["closed_positions"] == 0
        assert m["win_rate"] is None       # not 0
        assert m["expectancy_pct"] is None
        assert m["total_return_pct"] == 0.0


class TestGuards:
    def test_rejects_non_positive_capital(self):
        with pytest.raises(ValueError):
            PortfolioSimulator(0.0)

    def test_rejects_non_positive_price(self):
        p = PortfolioSimulator(10.0)
        r = p.open_position(token_address="A", entry_price_sol=0.0,
                            notional_sol=1.0, timestamp=at(0))
        assert r.accepted is False

    def test_closing_unknown_position_returns_none(self):
        p = PortfolioSimulator(10.0)
        assert p.close_position("nope", exit_price_sol=0.001, timestamp=at(0)) is None

    def test_determinism(self):
        """Same inputs must give the same ledger."""
        def run():
            p = PortfolioSimulator(10.0, loose_limits())
            r = p.open_position(token_address="A", entry_price_sol=0.001,
                                notional_sol=2.0, timestamp=at(0), fee_bps=30)
            p.close_position(r.position.position_id, exit_price_sol=0.0017,
                             timestamp=at(5), fee_bps=30)
            return p.metrics()
        assert run() == run()
