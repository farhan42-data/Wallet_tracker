"""Spot-only trading semantics and the no-short guarantee (gate §1-§4).

This system copies a wallet's *spot* trades. It can only ever hold a long
position it paid for. A source SELL is an exit signal for inventory we
already hold — never a signal to open a short.

MULTI-POSITION RULE under test: rule (A), close-all. A source SELL closes
every open mirrored position in that token, deterministically, and the
same rule applies in live paper execution and in backtesting.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.services.execution.paper import (
    ACTION_COPY_ENTRY,
    ACTION_MIRROR_EXIT,
    ACTION_NONE,
    EXIT_MIRROR_SOURCE,
    EXIT_REASON_SOURCE_SOLD,
    SOURCE_BUY,
    SOURCE_SELL,
    FillModel,
    ShortPositionError,
)
from app.services.replay.portfolio_simulator import (
    PortfolioLimits,
    PortfolioSimulator,
)

T0 = datetime(2026, 4, 1, tzinfo=timezone.utc)


def at(sec: int) -> datetime:
    return T0 + timedelta(seconds=sec)


def sim(capital=10.0) -> PortfolioSimulator:
    return PortfolioSimulator(capital, PortfolioLimits(
        max_position_pct=100.0, max_token_exposure_pct=100.0,
        max_total_exposure_pct=100.0,
    ))


class TestNoShortingInvariant:
    """§4: token quantity must never go negative."""

    def test_sell_with_no_position_does_nothing(self):
        p = sim()
        closed = p.close_positions_for_token("TOK", exit_price_sol=0.002, timestamp=at(1))
        assert closed == []
        assert p.token_quantity("TOK") == 0.0
        assert len(p.open_positions) == 0
        assert p.cash_sol == pytest.approx(10.0)
        p.assert_no_shorts()

    def test_token_quantity_never_negative_after_sells(self):
        p = sim()
        p.open_position(token_address="TOK", entry_price_sol=0.001,
                        notional_sol=2.0, timestamp=at(0))
        p.close_positions_for_token("TOK", exit_price_sol=0.002, timestamp=at(10))
        # Repeated sells on empty inventory.
        for i in range(3):
            p.close_positions_for_token("TOK", exit_price_sol=0.002, timestamp=at(20 + i))
        assert p.token_quantity("TOK") == 0.0
        p.assert_no_shorts()

    def test_closing_an_already_closed_position_is_a_noop(self):
        p = sim()
        r = p.open_position(token_address="TOK", entry_price_sol=0.001,
                            notional_sol=2.0, timestamp=at(0))
        pid = r.position.position_id
        first = p.close_position(pid, exit_price_sol=0.002, timestamp=at(10))
        second = p.close_position(pid, exit_price_sol=0.002, timestamp=at(11))
        assert first is not None
        assert second is None, "a closed position was closed twice"
        assert len(p.closed_positions) == 1

    def test_entry_that_would_yield_zero_quantity_is_rejected(self):
        p = sim()
        # Fees consume the entire notional.
        r = p.open_position(token_address="TOK", entry_price_sol=0.001,
                            notional_sol=1.0, timestamp=at(0), fee_bps=10_000)
        assert r.accepted is False
        p.assert_no_shorts()

    def test_ledger_refuses_to_sell_unheld_inventory(self):
        """A position with non-positive quantity must raise, not short."""
        p = sim()
        r = p.open_position(token_address="TOK", entry_price_sol=0.001,
                            notional_sol=2.0, timestamp=at(0))
        r.position.quantity = 0.0   # corrupt it deliberately
        with pytest.raises(ValueError, match="cannot sell what it does not own"):
            p.close_position(r.position.position_id,
                             exit_price_sol=0.002, timestamp=at(10))


class TestMultiPositionExitRule:
    """§3: documented rule (A) — a source SELL closes ALL positions."""

    def test_one_buy_one_sell(self):
        p = sim()
        p.open_position(token_address="TOK", entry_price_sol=0.001,
                        notional_sol=2.0, timestamp=at(0))
        closed = p.close_positions_for_token("TOK", exit_price_sol=0.002, timestamp=at(10))
        assert len(closed) == 1
        assert p.token_quantity("TOK") == 0.0

    def test_multiple_buys_one_sell_closes_all(self):
        p = sim()
        for i in range(3):
            p.open_position(token_address="TOK", entry_price_sol=0.001 * (i + 1),
                            notional_sol=2.0, timestamp=at(i))
        assert len(p.open_positions) == 3

        closed = p.close_positions_for_token("TOK", exit_price_sol=0.003, timestamp=at(10))
        assert len(closed) == 3, "rule (A) requires every position to close"
        assert p.token_quantity("TOK") == 0.0
        assert p.reserved_sol == pytest.approx(0.0)

    def test_multiple_buys_multiple_sells(self):
        p = sim()
        p.open_position(token_address="TOK", entry_price_sol=0.001,
                        notional_sol=2.0, timestamp=at(0))
        first = p.close_positions_for_token("TOK", exit_price_sol=0.002, timestamp=at(5))
        p.open_position(token_address="TOK", entry_price_sol=0.0015,
                        notional_sol=2.0, timestamp=at(6))
        second = p.close_positions_for_token("TOK", exit_price_sol=0.003, timestamp=at(10))

        assert len(first) == 1 and len(second) == 1
        assert len(p.closed_positions) == 2
        assert p.token_quantity("TOK") == 0.0

    def test_sell_only_affects_its_own_token(self):
        p = sim()
        p.open_position(token_address="A", entry_price_sol=0.001,
                        notional_sol=2.0, timestamp=at(0))
        p.open_position(token_address="B", entry_price_sol=0.001,
                        notional_sol=2.0, timestamp=at(1))

        closed = p.close_positions_for_token("A", exit_price_sol=0.002, timestamp=at(10))
        assert len(closed) == 1
        assert p.token_quantity("A") == 0.0
        assert p.token_quantity("B") > 0.0

    def test_duplicate_sell_does_not_double_close(self):
        p = sim()
        p.open_position(token_address="TOK", entry_price_sol=0.001,
                        notional_sol=2.0, timestamp=at(0))
        first = p.close_positions_for_token("TOK", exit_price_sol=0.002, timestamp=at(10))
        dup = p.close_positions_for_token("TOK", exit_price_sol=0.002, timestamp=at(10))

        assert len(first) == 1
        assert dup == [], "duplicate SELL closed a position twice"
        assert len(p.closed_positions) == 1

    def test_rule_is_deterministic(self):
        def run():
            p = sim()
            for i in range(3):
                p.open_position(token_address="TOK", entry_price_sol=0.001,
                                notional_sol=2.0, timestamp=at(i))
            p.close_positions_for_token("TOK", exit_price_sol=0.0025, timestamp=at(10))
            return p.metrics()
        assert run() == run()


class TestSpotDomainConstants:
    """§2: BUY/SELL semantics must be explicit, not implicit."""

    def test_source_event_constants_exist(self):
        assert SOURCE_BUY == "SOURCE_BUY"
        assert SOURCE_SELL == "SOURCE_SELL"

    def test_action_constants_distinguish_entry_from_exit(self):
        assert ACTION_COPY_ENTRY == "COPY_ENTRY"
        assert ACTION_MIRROR_EXIT == "MIRROR_EXIT"
        assert ACTION_NONE == "NO_ACTION"
        assert ACTION_COPY_ENTRY != ACTION_MIRROR_EXIT

    def test_exit_reason_names_the_cause(self):
        assert EXIT_REASON_SOURCE_SOLD == "SOURCE_SOLD"
        assert EXIT_MIRROR_SOURCE == "MIRROR_SOURCE"


class TestActivitySemantics:
    """§13: a SELL row must read as a mirror exit, never as a short."""

    def _signal(self, side):
        class S:
            pass
        s = S()
        s.side = side
        return s

    def _position(self, is_open, exit_reason="MIRROR_SOURCE"):
        class P:
            pass
        p = P()
        p.is_open = is_open
        p.exit_reason = exit_reason
        return p

    def test_buy_with_order_is_a_copy_entry(self):
        from app.services.activity.service import _semantics_for
        out = _semantics_for(self._signal("BUY"), None, object(), None)
        assert out["source_event"] == "SOURCE_BUY"
        assert out["action"] == "COPY_ENTRY"
        assert out["action_label"] == "PAPER BUY"
        assert out["is_short"] is False

    def test_sell_with_order_is_a_mirror_exit(self):
        from app.services.activity.service import _semantics_for
        out = _semantics_for(
            self._signal("SELL"), None, object(), self._position(False)
        )
        assert out["source_event"] == "SOURCE_SELL"
        assert out["action"] == "MIRROR_EXIT"
        assert out["action_label"] == "MIRROR EXIT"
        assert out["exit_reason"] in ("SOURCE_SOLD", "MIRROR_SOURCE")
        assert out["position_closed"] is True
        assert out["is_short"] is False

    def test_sell_without_position_takes_no_action(self):
        from app.services.activity.service import _semantics_for
        out = _semantics_for(self._signal("SELL"), None, None, None)
        assert out["action"] == "NO_ACTION"
        assert out["action_label"] == "NO POSITION HELD"
        assert out["position_closed"] is False
        assert out["is_short"] is False

    def test_sell_status_is_never_an_entry_status(self):
        from app.services.activity.service import _status_for
        filled = _status_for(self._signal("SELL"), None, object())
        none_held = _status_for(self._signal("SELL"), None, None)
        assert filled == "MIRROR_EXIT_FILLED"
        assert none_held == "NO_POSITION_HELD"
        assert "PAPER_FILLED" != filled, "SELL must not share the entry status"


class TestOpenPositionValuation:
    """§10: open positions are never silently valued at zero."""

    def test_unmarked_open_position_is_unknown_not_zero(self):
        p = sim()
        p.open_position(token_address="TOK", entry_price_sol=0.001,
                        notional_sol=2.0, timestamp=at(0))
        pos = p.open_positions[0]
        assert pos.unrealized_pnl_sol is None
        assert p.equity_marked_sol is None
        m = p.metrics()
        assert m["unmarked_open_positions"] == 1
        assert m["unrealized_note"] is not None

    def test_realized_and_unrealized_are_distinct(self):
        p = sim()
        a = p.open_position(token_address="A", entry_price_sol=0.001,
                            notional_sol=2.0, timestamp=at(0)).position
        p.close_position(a.position_id, exit_price_sol=0.002, timestamp=at(5))
        p.open_position(token_address="B", entry_price_sol=0.001,
                        notional_sol=2.0, timestamp=at(6))
        p.mark("B", 0.0015)

        m = p.metrics()
        assert m["realized_pnl_sol"] > 0          # from A
        assert p.open_positions[0].unrealized_pnl_sol > 0   # from B
        assert m["equity_sol"] != m["equity_marked_sol"]
