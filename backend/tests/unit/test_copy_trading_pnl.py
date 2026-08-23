"""P&L arithmetic, and the two things it must never do.

    1. It must never add simulated money to real money.
    2. It must never report an unknown value as zero.

Both are easy to get wrong in the direction that looks better. A total
that quietly counts unpriceable positions as worthless understates a
portfolio exactly when its tokens are illiquid — which is when the
number matters most — and a combined paper+live figure flatters a system
that has never actually traded.

Plain objects rather than database rows: the arithmetic is what is under
test, and `_ledger_from_rows` takes any object with the right
attributes.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Optional

import pytest

from app.services.portfolio.pnl import LedgerPnL, _ledger_from_rows


@dataclass
class FakePosition:
    """The attribute surface `_ledger_from_rows` reads."""

    is_open: bool = True
    notional_sol: Optional[float] = 0.1
    quantity: Optional[float] = 1000.0
    realized_pnl_sol: Optional[float] = None
    unrealized_pnl_sol: Optional[float] = None
    mark_price_sol: Optional[float] = None


def ledger(rows, name="PAPER") -> LedgerPnL:
    return asyncio.get_event_loop().run_until_complete(
        _ledger_from_rows(rows, name)
    )


def closed(pnl: float, notional: float = 0.1) -> FakePosition:
    return FakePosition(
        is_open=False, notional_sol=notional, realized_pnl_sol=pnl
    )


def open_marked(
    unrealized: float, mark: float = 0.0002, notional: float = 0.1,
) -> FakePosition:
    return FakePosition(
        is_open=True, notional_sol=notional,
        unrealized_pnl_sol=unrealized, mark_price_sol=mark,
    )


def open_unmarked(notional: float = 0.1) -> FakePosition:
    """An open position the router could not price."""
    return FakePosition(
        is_open=True, notional_sol=notional,
        unrealized_pnl_sol=None, mark_price_sol=None,
    )


class TestRealisedPnL:
    """Settled arithmetic — always available."""

    def test_an_empty_ledger_is_zero_not_null(self):
        """Nothing traded IS a known result: zero."""
        out = ledger([])
        assert out.realized_pnl_sol == 0.0
        assert out.unrealized_pnl_sol == 0.0
        assert out.total_pnl_sol == 0.0

    def test_wins_and_losses_sum(self):
        out = ledger([closed(0.05), closed(-0.02), closed(0.01)])
        assert out.realized_pnl_sol == pytest.approx(0.04)
        assert out.closed_positions == 3
        assert out.wins == 2
        assert out.losses == 1

    def test_win_rate_counts_only_settled_trades(self):
        out = ledger([closed(0.05), closed(-0.02), open_marked(0.01)])
        # 1 win / 2 settled. The open position is not a settled outcome.
        assert out.win_rate == pytest.approx(50.0)

    def test_best_and_worst_are_reported(self):
        out = ledger([closed(0.05), closed(-0.09), closed(0.01)])
        assert out.best_trade_sol == pytest.approx(0.05)
        assert out.worst_trade_sol == pytest.approx(-0.09)

    def test_a_breakeven_trade_is_neither_a_win_nor_a_loss(self):
        out = ledger([closed(0.0)])
        assert out.wins == 0 and out.losses == 0
        assert out.win_rate is None

    def test_invested_counts_open_positions_only(self):
        """Closed positions returned their capital; it is not deployed."""
        out = ledger([closed(0.05, notional=1.0), open_marked(0.0, notional=0.2)])
        assert out.invested_sol == pytest.approx(0.2)


class TestUnrealisedIsNeverFabricated:
    """Rule 2: an unknown value is null with a reason, never zero."""

    def test_an_unpriceable_position_makes_unrealised_unavailable(self):
        out = ledger([open_unmarked()])
        assert out.unrealized_pnl_sol is None, (
            "an open position with no mark was counted as worth zero"
        )
        assert out.total_pnl_sol is None, (
            "total P&L was reported despite unrealised being unknown"
        )
        assert out.unmarked_positions == 1
        assert any("unavailable rather than zero" in n for n in out.notes)

    def test_realised_is_still_reported_when_unrealised_is_not(self):
        """A partial answer beats no answer, as long as it says so."""
        out = ledger([closed(0.05), open_unmarked()])
        assert out.realized_pnl_sol == pytest.approx(0.05)
        assert out.unrealized_pnl_sol is None
        assert out.total_pnl_sol is None

    def test_unrealised_covers_only_the_marked_positions(self):
        out = ledger([open_marked(0.03), open_marked(-0.01), open_unmarked()])
        assert out.unrealized_pnl_sol == pytest.approx(0.02)
        assert out.marked_positions == 2
        assert out.unmarked_positions == 1

    def test_a_partial_sum_says_it_is_partial(self):
        out = ledger([open_marked(0.03), open_unmarked()])
        assert any(
            "excluded rather than counted as zero" in n for n in out.notes
        ), f"a partial unrealised total was not labelled: {out.notes}"

    def test_no_open_positions_means_zero_not_unknown(self):
        """The distinction that makes the rule usable.

        Nothing open → unrealised is genuinely 0. Something open but
        unpriceable → unknown. Collapsing these would make every
        flat portfolio indistinguishable from an unpriceable one.
        """
        out = ledger([closed(0.02)])
        assert out.unrealized_pnl_sol == 0.0
        assert out.total_pnl_sol == pytest.approx(0.02)

    def test_total_is_realised_plus_unrealised_when_both_are_known(self):
        out = ledger([closed(0.05), closed(-0.01), open_marked(0.03)])
        assert out.realized_pnl_sol == pytest.approx(0.04)
        assert out.unrealized_pnl_sol == pytest.approx(0.03)
        assert out.total_pnl_sol == pytest.approx(0.07)

    def test_marked_value_uses_mark_price_times_quantity(self):
        p = open_marked(0.05, mark=0.0002)
        p.quantity = 1000.0
        out = ledger([p])
        assert out.marked_value_sol == pytest.approx(0.2)


class TestLedgersAreNeverBlended:
    """Rule 1: simulated money and real money stay apart."""

    def test_the_ledger_name_travels_with_the_figures(self):
        assert ledger([], "PAPER").ledger == "PAPER"
        assert ledger([], "LIVE").ledger == "LIVE"

    def test_the_summary_exposes_a_pair_and_no_total(self):
        """The combined block must offer nothing addable by accident."""
        import inspect

        from app.services.portfolio import pnl as module

        source = inspect.getsource(module.copy_trading_summary)
        # A combined total would have to add the two together
        # somewhere. There is no such expression, deliberately.
        for forbidden in (
            "paper.total_pnl_sol +",
            "+ live.total_pnl_sol",
            "paper.realized_pnl_sol +",
        ):
            assert forbidden not in source, (
                f"paper and live P&L are summed: {forbidden!r}"
            )

    def test_the_combined_block_names_both_sides_explicitly(self):
        import inspect

        from app.services.portfolio import pnl as module

        source = inspect.getsource(module.copy_trading_summary)
        assert '"paper_total_pnl_sol"' in source
        assert '"live_total_pnl_sol"' in source


class TestExecutionCountsKeepUnknownSeparate:
    """UNKNOWN is not a failure, and folding it into one would hide it."""

    def test_unknown_has_its_own_field(self):
        from app.services.portfolio.pnl import ExecutionCounts

        counts = ExecutionCounts(
            attempted=4, confirmed=1, failed=1, refused=1, unknown=1
        )
        payload = counts.as_dict()
        assert payload["unknown"] == 1
        assert payload["failed"] == 1, (
            "an UNKNOWN outcome was counted as a failure — they need "
            "different responses: a failure is done, an unknown may "
            "still be an unrecorded position"
        )
