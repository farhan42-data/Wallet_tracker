"""Position sizing — the ladder, its caps, and its refusals.

The defect these close: sizing was

    notional = cash * (base_position_pct / 100) * size_multiplier

which on a ~1 SOL account produced 0.005-0.02 SOL positions, never
consulted the size of the trade being copied, and held nothing back for
fees. Every number asserted below was chosen to make a specific failure
mode visible, not to lock in a configuration — the sizer is constructed
with explicit parameters so retuning production config cannot silently
turn these into tautologies.
"""

from __future__ import annotations

import pytest

from app.services.strategy.sizing import (
    CAP_CASH,
    CAP_LIQUIDITY,
    CAP_LIQUIDITY_UNKNOWN,
    CAP_PER_POSITION,
    CAP_REQUESTED,
    CAP_SOURCE_SIZE,
    CAP_TOKEN_EXPOSURE,
    CAP_TOTAL_EXPOSURE,
    LIQ_OBSERVED_PROXY,
    LIQ_UNKNOWN,
    REJECT_BELOW_MIN_VIABLE,
    REJECT_COST_DOMINATES,
    REJECT_NO_CAPITAL,
    REJECT_NO_CONVICTION,
    PositionSizer,
    SizingInputs,
)


def _sizer(**over) -> PositionSizer:
    """A sizer with EXPLICIT policy, independent of deployed settings."""
    params = dict(
        base_position_pct=8.0,
        max_position_pct=10.0,
        max_token_exposure_pct=12.0,
        max_total_exposure_pct=60.0,
        max_source_fraction=1.0,
        max_liquidity_share_pct=2.0,
        unknown_liquidity_cap_pct=3.0,
        fee_reserve_sol=0.05,
        min_viable_notional_sol=0.015,
        max_fixed_cost_ratio=0.10,
        est_sunk_fee_sol=0.0012,
        min_liquidity_prints=3,
    )
    params.update(over)
    return PositionSizer(**params)


def _inputs(**over) -> SizingInputs:
    """A 1 SOL account copying a well-traded token, unless overridden."""
    params = dict(
        conviction_multiplier=1.0,
        equity_sol=1.0,
        cash_sol=1.0,
        total_exposure_sol=0.0,
        token_exposure_sol=0.0,
        source_value_sol=3.0,
        liquidity_sol=50.0,
        liquidity_prints=10,
    )
    params.update(over)
    return SizingInputs(**params)


class TestTheSizeIsEconomic:
    """A 1 SOL account must produce positions worth opening."""

    def test_full_conviction_on_one_sol_is_tradeable(self):
        out = _sizer().size(_inputs())
        assert not out.rejected
        assert out.approved_notional_sol == pytest.approx(0.08)

    def test_fees_are_a_small_share_of_the_position(self):
        """The failure the old formula produced: costs dominating.

        At the previous 2% base a COPY_SMALL on 1 SOL was 0.005 SOL
        against ~0.0012 SOL of unavoidable fees — 24% of the position
        gone before any slippage.
        """
        sz = _sizer()
        out = sz.size(_inputs(conviction_multiplier=0.25))
        assert not out.rejected
        cost_ratio = sz.est_sunk_fee_sol / out.approved_notional_sol
        assert cost_ratio <= sz.max_fixed_cost_ratio

    def test_a_position_too_small_to_be_economic_is_refused(self):
        """Not sized tiny — REFUSED, with the reason recorded."""
        out = _sizer().size(_inputs(equity_sol=0.1, cash_sol=0.1))
        assert out.rejected
        assert out.rejection_reason in (
            REJECT_BELOW_MIN_VIABLE, REJECT_COST_DOMINATES, REJECT_NO_CAPITAL
        )

    def test_min_viable_floor_rejects_independently_of_the_cost_ratio(self):
        """Isolates the floor from the cost check.

        These two guards overlap almost everywhere, which hid a mutation:
        deleting the min-viable check entirely left the suite green
        because the cost-ratio check rejected the same cases. The window
        between them is narrow and deliberate — with a 0.0012 SOL fee and
        a 10% ratio, anything above 0.012 SOL passes on cost while the
        floor sits at 0.015 SOL. A position in that gap must still be
        refused: it clears the fee test and is still too small to be
        worth an entry and an exit.
        """
        sz = _sizer(min_viable_notional_sol=0.015, max_fixed_cost_ratio=0.10,
                    est_sunk_fee_sol=0.0012)
        target = 0.013                       # cost ratio 9.2%, under the floor
        assert sz.est_sunk_fee_sol / target <= sz.max_fixed_cost_ratio

        out = sz.size(_inputs(source_value_sol=target))

        assert out.approved_notional_sol == 0.0 or out.rejected
        assert out.rejection_reason == REJECT_BELOW_MIN_VIABLE, (
            "A position that clears the fee-ratio test but sits below the "
            "minimum viable size was not refused by the floor."
        )

    def test_just_above_the_floor_is_accepted(self):
        """The floor must be a floor, not a blanket refusal."""
        sz = _sizer(min_viable_notional_sol=0.015, max_fixed_cost_ratio=0.10,
                    est_sunk_fee_sol=0.0012)
        out = sz.size(_inputs(source_value_sol=0.016))
        assert not out.rejected
        assert out.approved_notional_sol == pytest.approx(0.016)

    def test_cost_ratio_rejection_is_distinguishable(self):
        """"Too small to bother" is its own reason, not a generic skip."""
        sz = _sizer(min_viable_notional_sol=0.0001, max_fixed_cost_ratio=0.10)
        out = sz.size(_inputs(
            equity_sol=1.0, cash_sol=1.0, conviction_multiplier=1.0,
            source_value_sol=0.005,       # source cap forces a tiny position
            liquidity_sol=None, liquidity_prints=0,
        ))
        assert out.rejected
        assert out.rejection_reason == REJECT_COST_DOMINATES
        assert "fees" in " ".join(out.reasons).lower()


class TestSourceTradeSizeActuallyMatters:
    """The requirement the old formula ignored entirely."""

    def test_a_whale_trade_is_not_copied_at_whale_size(self):
        """500 SOL in, a fraction of 1 SOL out."""
        out = _sizer().size(_inputs(source_value_sol=500.0, liquidity_sol=5000.0))
        assert not out.rejected
        assert out.approved_notional_sol <= 0.08
        assert out.approved_notional_sol < 500.0

    def test_we_never_stake_more_than_the_source_did(self):
        """Copying more than the source is not copying."""
        out = _sizer().size(_inputs(
            source_value_sol=0.04, liquidity_sol=50.0, liquidity_prints=10,
        ))
        assert out.approved_notional_sol <= 0.04
        assert out.binding_constraint == CAP_SOURCE_SIZE

    def test_source_size_changes_the_answer(self):
        """The regression guard: source size must not be inert.

        Under the old formula these two calls returned an identical
        notional, because `source_value_sol` was carried in the context
        and never read.
        """
        sz = _sizer()
        small = sz.size(_inputs(source_value_sol=0.03))
        large = sz.size(_inputs(source_value_sol=500.0, liquidity_sol=5000.0))
        assert small.approved_notional_sol != large.approved_notional_sol

    def test_unknown_source_size_does_not_silently_allow_everything(self):
        """An unmeasured cap is recorded as unmeasured, not as infinite."""
        out = _sizer().size(_inputs(source_value_sol=None))
        cap = next(c for c in out.constraints if c.name == CAP_SOURCE_SIZE)
        assert cap.applied is False
        assert cap.cap_sol is None
        assert not out.rejected


class TestLiquidityNeverPretends:
    """The approved policy: size down on uncertainty, never fake it."""

    def test_absent_depth_data_sizes_down_instead_of_refusing(self):
        out = _sizer().size(_inputs(liquidity_sol=None, liquidity_prints=0))
        assert not out.rejected
        assert out.liquidity_quality == LIQ_UNKNOWN
        assert out.binding_constraint == CAP_LIQUIDITY_UNKNOWN
        assert out.approved_notional_sol == pytest.approx(0.03)

    def test_a_single_print_is_not_depth_evidence(self):
        """The subtle repeat of the same bug.

        For a token first seen moments ago the only stored print is the
        source's own buy, so `liquidity_sol` IS the source trade size.
        Treating it as depth caps every copy at ~2% of what the source
        staked: a 0.5 SOL source buy sizes to 0.01 SOL and is then
        refused as uneconomic — the flat-floor veto in a new costume.
        """
        out = _sizer().size(_inputs(
            source_value_sol=0.5, liquidity_sol=0.5, liquidity_prints=1,
        ))
        assert not out.rejected, (
            "A source buy with only its own print was refused — the old "
            "liquidity veto reached by a different route."
        )
        assert out.liquidity_quality == LIQ_UNKNOWN
        assert out.approved_notional_sol == pytest.approx(0.03)

    def test_enough_prints_are_treated_as_a_real_signal(self):
        out = _sizer().size(_inputs(liquidity_sol=1.0, liquidity_prints=5))
        assert out.liquidity_quality == LIQ_OBSERVED_PROXY
        assert out.binding_constraint == CAP_LIQUIDITY
        assert out.approved_notional_sol == pytest.approx(0.02)

    def test_the_uncertainty_label_survives_into_the_outcome(self):
        """Downstream must never have to guess whether depth was real."""
        unknown = _sizer().size(_inputs(liquidity_sol=None, liquidity_prints=0))
        known = _sizer().size(_inputs(liquidity_sol=50.0, liquidity_prints=10))
        assert unknown.as_dict()["liquidity_quality"] == LIQ_UNKNOWN
        assert known.as_dict()["liquidity_quality"] == LIQ_OBSERVED_PROXY

    @pytest.mark.parametrize("source_sol", [0.05, 0.5, 1.0, 2.0, 4.9])
    def test_every_sub_five_sol_source_buy_is_now_sizeable(self, source_sol):
        """The exact range the old $1000 floor rejected wholesale."""
        out = _sizer().size(_inputs(
            source_value_sol=source_sol,
            liquidity_sol=source_sol,
            liquidity_prints=1,
        ))
        assert not out.rejected, (
            f"source buy of {source_sol} SOL was refused; this is the range "
            f"the flat liquidity floor used to veto entirely"
        )
        assert out.approved_notional_sol > 0


class TestCapitalAndReserve:
    def test_the_fee_reserve_is_held_back(self):
        sz = _sizer(fee_reserve_sol=0.05)
        out = sz.size(_inputs(cash_sol=1.0))
        cash_cap = next(c for c in out.constraints if c.name == CAP_CASH)
        assert cash_cap.cap_sol == pytest.approx(0.95)

    def test_cash_at_or_below_the_reserve_refuses(self):
        out = _sizer().size(_inputs(cash_sol=0.05))
        assert out.rejected
        assert out.rejection_reason == REJECT_NO_CAPITAL

    def test_cash_can_bind_before_any_percentage_limit(self):
        out = _sizer().size(_inputs(equity_sol=1.0, cash_sol=0.06))
        assert out.binding_constraint == CAP_CASH


class TestExposureLimits:
    def test_total_exposure_headroom_binds(self):
        out = _sizer().size(_inputs(total_exposure_sol=0.58))
        assert out.binding_constraint == CAP_TOTAL_EXPOSURE
        assert out.approved_notional_sol == pytest.approx(0.02)

    def test_token_exposure_headroom_binds(self):
        out = _sizer().size(_inputs(token_exposure_sol=0.10))
        assert out.binding_constraint == CAP_TOKEN_EXPOSURE
        assert out.approved_notional_sol == pytest.approx(0.02)

    def test_an_exhausted_limit_refuses_rather_than_sizing_to_dust(self):
        out = _sizer().size(_inputs(total_exposure_sol=0.60))
        assert out.rejected

    def test_the_per_position_ceiling_is_below_the_risk_veto(self):
        """Sizing must not land on the risk engine's boundary.

        If a full-conviction position equalled MAX_POSITION_PCT, the
        backstop would be deciding routine trades.
        """
        sz = _sizer()
        out = sz.size(_inputs())
        ceiling = 1.0 * (sz.max_position_pct / 100.0)
        assert out.approved_notional_sol < ceiling


class TestDeterminismAndExplainability:
    def test_identical_inputs_give_identical_output(self):
        sz = _sizer()
        a = sz.size(_inputs())
        b = sz.size(_inputs())
        assert a.approved_notional_sol == b.approved_notional_sol
        assert a.binding_constraint == b.binding_constraint
        assert [c.name for c in a.constraints] == [c.name for c in b.constraints]

    def test_exactly_one_constraint_is_marked_binding(self):
        out = _sizer().size(_inputs())
        binding = [c for c in out.constraints if c.binding]
        assert len(binding) == 1
        assert binding[0].name == out.binding_constraint

    def test_every_cap_is_recorded_even_when_it_did_not_bind(self):
        """An audit needs the constraint that did NOT apply too."""
        out = _sizer().size(_inputs())
        names = {c.name for c in out.constraints}
        assert {
            CAP_REQUESTED, CAP_CASH, CAP_PER_POSITION, CAP_TOKEN_EXPOSURE,
            CAP_TOTAL_EXPOSURE, CAP_SOURCE_SIZE,
        }.issubset(names)

    def test_zero_conviction_is_a_strategy_decision_not_a_sizing_failure(self):
        out = _sizer().size(_inputs(conviction_multiplier=0.0))
        assert out.rejected
        assert out.rejection_reason == REJECT_NO_CONVICTION

    def test_the_outcome_serialises_whole(self):
        d = _sizer().size(_inputs()).as_dict()
        for key in (
            "approved_notional_sol", "requested_notional_sol", "method",
            "binding_constraint", "liquidity_quality", "constraints",
            "available_capital_sol", "fee_reserve_sol",
        ):
            assert key in d

    def test_conviction_ordering_is_monotonic(self):
        """Higher conviction never sizes smaller."""
        sz = _sizer()
        sizes = [
            sz.size(_inputs(conviction_multiplier=m)).approved_notional_sol
            for m in (0.25, 0.5, 1.0)
        ]
        assert sizes == sorted(sizes)
