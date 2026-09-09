"""The source's own conviction, and the limits on how far it may move us.

Sizing scaled a copy purely by OUR opinion of the wallet — its skill
score. Nothing about the trade in front of us reached sizing except as a
ceiling, so a wallet's routine buy and the largest buy of its life were
sized identically.

Measured on this deployment's stored history, that discarded a lot:

    Du737UPJ…   median 0.4835 SOL, largest 78.4922 SOL   —  162x
    4bSUHKxB…   median 1.0141 SOL, largest 53.7681 SOL   —   53x

The tests below fix the two properties that make this safe to act on:
the response is heavily damped, and it can never move a position past
the risk limits that were already there.
"""

from __future__ import annotations

import pytest

from app.services.strategy import source_conviction as sc
from app.services.strategy.sizing import PositionSizer, SizingInputs


class TestNeutralWhenItCannotMeasure:
    """A missing signal must leave sizing exactly where it was.

    This is the property that made the change safe to land: every
    existing caller supplies nothing and therefore gets 1.0.
    """

    def test_insufficient_history_is_neutral(self):
        out = sc.assess(5.0, 0.5, sample_size=sc.MIN_TRADES - 1)
        assert out.multiplier == 1.0
        assert out.basis == sc.BASIS_INSUFFICIENT_HISTORY

    def test_unknown_trade_size_is_neutral(self):
        out = sc.assess(None, 0.5, sample_size=500)
        assert out.multiplier == 1.0
        assert out.basis == sc.BASIS_NO_TRADE_SIZE

    @pytest.mark.parametrize("median", [None, 0.0, -1.0])
    def test_unusable_median_is_neutral(self, median):
        out = sc.assess(5.0, median, sample_size=500)
        assert out.multiplier == 1.0
        assert out.basis == sc.BASIS_NO_MEDIAN

    def test_a_new_wallet_is_never_sized_on_a_guess(self):
        """Three trades do not establish a normal.

        Without this, the first copies of every newly tracked wallet
        would be scaled by whatever its opening trades happened to be.
        """
        for n in range(0, sc.MIN_TRADES):
            assert sc.assess(50.0, 0.5, sample_size=n).multiplier == 1.0


class TestTheResponseIsDamped:
    """162x their normal size is not 162x the conviction."""

    MEDIAN = 0.4835          # Du737UPJ's real median
    N = 146                  # and its real sample size

    def _mult(self, source_sol):
        return sc.assess(source_sol, self.MEDIAN, self.N).multiplier

    def test_a_typical_trade_is_neutral(self):
        assert self._mult(self.MEDIAN) == pytest.approx(1.0, abs=0.01)

    def test_bigger_is_bigger_but_sublinear(self):
        four_x = self._mult(self.MEDIAN * 4)
        assert 1.0 < four_x < 2.0, (
            f"4x their normal size produced x{four_x}. Sub-linear is the "
            f"point: trade size is a noisy proxy for belief, and a linear "
            f"response would hand one observation control of the book."
        )

    def test_their_largest_ever_is_clamped(self):
        """The real 162x case, which is why the ceiling exists."""
        out = sc.assess(78.4922, self.MEDIAN, self.N)
        assert out.ratio > 160
        assert out.multiplier == sc.CEILING
        assert out.clamped is True

    def test_a_tiny_trade_is_floored(self):
        out = sc.assess(0.03, self.MEDIAN, self.N)
        assert out.multiplier == sc.FLOOR
        assert out.clamped is True

    def test_monotonic(self):
        """Bigger trades never produce a smaller multiplier."""
        sizes = [0.01, 0.1, 0.48, 1.0, 5.0, 20.0, 100.0]
        mults = [self._mult(s) for s in sizes]
        assert mults == sorted(mults)

    @pytest.mark.parametrize("source_sol", [0.001, 0.5, 10.0, 1000.0, 1e6])
    def test_never_escapes_the_bounds(self, source_sol):
        m = self._mult(source_sol)
        assert sc.FLOOR <= m <= sc.CEILING


class TestItCannotOverrideRiskLimits:
    """THE SAFETY PROPERTY. It modulates the request, never a cap.

    `PositionSizer` reduces a request by caps and takes the minimum, so
    every cap can only make a position smaller — that invariant is what
    makes the ladder auditable. A signal able to grow a position past
    those caps would break it.
    """

    def _size(self, source_mult):
        return PositionSizer().size(SizingInputs(
            equity_sol=0.5, cash_sol=0.5, source_value_sol=50.0,
            conviction_multiplier=1.0,
            liquidity_sol=500.0, liquidity_prints=25,
            source_conviction_multiplier=source_mult,
        ))

    def test_maximum_enthusiasm_still_respects_per_position(self):
        boosted = self._size(sc.CEILING)
        sizer = PositionSizer()
        ceiling_sol = 0.5 * (sizer.max_position_pct / 100.0)

        assert boosted.approved_notional_sol <= ceiling_sol + 1e-9, (
            f"A high-conviction source produced "
            f"{boosted.approved_notional_sol} SOL against a per-position "
            f"limit of {ceiling_sol} SOL. Source conviction must scale the "
            f"REQUEST, which caps then bound — it must never be able to "
            f"push a position past a configured risk limit."
        )

    def test_it_does_increase_the_request(self):
        """Guards the guard: a multiplier that did nothing would also
        pass the limit test above, vacuously."""
        assert (
            self._size(sc.CEILING).requested_notional_sol
            > self._size(1.0).requested_notional_sol
        )

    def test_omitting_it_changes_nothing(self):
        """The default must be exactly the old behaviour."""
        without = PositionSizer().size(SizingInputs(
            equity_sol=0.5, cash_sol=0.5, source_value_sol=50.0,
            conviction_multiplier=1.0,
            liquidity_sol=500.0, liquidity_prints=25,
        ))
        assert without.source_conviction_multiplier == 1.0
        assert (
            without.approved_notional_sol
            == self._size(1.0).approved_notional_sol
        )

    @pytest.mark.parametrize("bad", [0.0, -1.0, None])
    def test_a_broken_multiplier_falls_back_to_neutral(self, bad):
        """Zero would silently size every copy to nothing."""
        out = self._size(bad)
        assert out.source_conviction_multiplier == 1.0
        assert not out.rejected


class TestTheReasonIsRecorded:
    """A size must be explainable months later without recomputing it."""

    def test_detail_names_the_comparison(self):
        out = sc.assess(7.74, 0.4835, 146)
        assert "median" in out.detail.lower()
        assert out.sample_size == 146
        assert out.as_dict()["basis"] == sc.BASIS_MEASURED

    def test_detail_reaches_the_sizing_outcome(self):
        conv = sc.assess(7.74, 0.4835, 146)
        out = PositionSizer().size(SizingInputs(
            equity_sol=0.5, cash_sol=0.5, source_value_sol=7.74,
            conviction_multiplier=1.0,
            liquidity_sol=500.0, liquidity_prints=25,
            source_conviction_multiplier=conv.multiplier,
            source_conviction_detail=conv.detail,
        ))
        assert out.source_conviction_detail == conv.detail
        assert any("median" in r.lower() for r in out.reasons)
