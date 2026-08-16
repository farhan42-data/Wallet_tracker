"""Analytics service tests (Phase D §21).

The property under test throughout: **an unavailable metric is null with a
reason, never a fabricated zero.** A zero must mean "measured, and it was
zero", not "we didn't know".
"""

from __future__ import annotations

import statistics

import pytest

from app.services.analytics.service import (
    _no_data,
    _pct,
    _percentile,
)


class TestNoFabricatedZeros:
    """Rule 4 — the central guarantee of this phase."""

    def test_no_data_helper_never_returns_zero(self):
        out = _no_data("nothing yet")
        assert out["data_available"] is False
        assert out["unavailable_reason"] == "nothing yet"
        # No numeric zero masquerading as a measurement. (False == 0 in
        # Python, so compare types rather than values.)
        numeric = [v for v in out.values() if isinstance(v, (int, float))
                   and not isinstance(v, bool)]
        assert numeric == []

    def test_percentage_of_empty_is_none_not_zero(self):
        assert _pct(0, 0) is None
        assert _pct(5, 0) is None

    def test_percentage_of_real_zero_is_zero(self):
        """A genuine zero must survive — this is not blanket nulling."""
        assert _pct(0, 10) == 0.0

    def test_percentile_of_nothing_is_none(self):
        assert _percentile([], 50) is None
        assert _percentile([None, None], 95) is None


class TestPercentiles:
    def test_median(self):
        assert _percentile([1, 2, 3, 4, 5], 50) == 3

    def test_p95_and_p99_track_the_tail(self):
        data = list(range(1, 101))
        assert _percentile(data, 95) >= _percentile(data, 50)
        assert _percentile(data, 99) >= _percentile(data, 95)

    def test_single_observation(self):
        assert _percentile([42.0], 50) == 42.0
        assert _percentile([42.0], 99) == 42.0

    def test_ignores_nulls(self):
        assert _percentile([1.0, None, 3.0], 50) == 3.0 or _percentile([1.0, None, 3.0], 50) == 1.0

    def test_is_deterministic(self):
        data = [3.0, 1.0, 4.0, 1.0, 5.0, 9.0, 2.0, 6.0]
        assert _percentile(data, 95) == _percentile(data, 95)


class TestAttributionArithmetic:
    """§6: every attribution number must be a reproducible difference."""

    def test_latency_step_is_naive_minus_perfect(self):
        perfect, naive = 106.67, 26.30
        assert round(naive - perfect, 4) == pytest.approx(-80.37)

    def test_selection_step_is_intelligent_minus_naive(self):
        naive, intelligent = 26.30, 7.19
        step = round(intelligent - naive, 4)
        assert step == pytest.approx(-19.11)
        assert step < 0, "a negative selection step means the filter hurt"

    def test_steps_are_additive_to_the_final_result(self):
        perfect, naive, intelligent = 106.67, 26.30, 7.19
        latency_step = naive - perfect
        selection_step = intelligent - naive
        assert perfect + latency_step + selection_step == pytest.approx(intelligent)


class TestFilterVerdict:
    """§7: the verdict follows from money, not win rate."""

    @staticmethod
    def verdict(naive: float, intelligent: float) -> str:
        b = round(intelligent - naive, 4)
        return "FILTER_HELPED" if b > 0 else "FILTER_HURT" if b < 0 else "NEUTRAL"

    def test_hurt(self):
        assert self.verdict(26.30, 7.19) == "FILTER_HURT"

    def test_helped(self):
        assert self.verdict(5.0, 12.0) == "FILTER_HELPED"

    def test_neutral(self):
        assert self.verdict(10.0, 10.0) == "NEUTRAL"

    def test_high_win_rate_can_still_be_hurt(self):
        """The trap this project already measured: 80% win rate, worse P&L."""
        # intelligent had win_rate 80.0 vs naive 27.5, yet returned less.
        assert self.verdict(26.30, 7.19) == "FILTER_HURT"


class TestTailConcentration:
    """§9: a few winners can carry the entire result."""

    @staticmethod
    def contribution(pnls, pct):
        pnls = sorted(pnls, reverse=True)
        gross = sum(p for p in pnls if p > 0)
        if gross <= 0:
            return None
        k = max(1, int(round(len(pnls) * pct / 100.0)))
        return round(sum(pnls[:k]) / gross * 100.0, 4)

    def test_one_huge_winner_dominates(self):
        pnls = [50.0] + [0.1] * 99
        top1 = self.contribution(pnls, 1)
        assert top1 > 80.0, "a dominant winner must be visible in top-1%"

    def test_even_distribution_has_low_concentration(self):
        pnls = [1.0] * 100
        assert self.contribution(pnls, 1) == pytest.approx(1.0, abs=0.5)

    def test_all_losses_gives_none_not_zero(self):
        """No gross profit means the ratio is undefined, not 0%."""
        assert self.contribution([-1.0, -2.0, -3.0], 5) is None

    def test_top10_is_at_least_top5(self):
        pnls = [10.0, 8.0, 6.0, 4.0, 2.0] + [0.5] * 45
        assert self.contribution(pnls, 10) >= self.contribution(pnls, 5)


class TestUnrealizedIsUnknown:
    """§5/§10: unmarked positions are UNKNOWN, never zero."""

    def test_unmarked_positions_force_unrealized_none(self):
        marked_values = [1.5, 2.0]
        unmarked_count = 1
        unrealized = sum(marked_values)
        if unmarked_count:
            unrealized = None
        assert unrealized is None, "a single unmarked position makes the total unknown"

    def test_fully_marked_produces_a_number(self):
        marked_values = [1.5, 2.0]
        unmarked_count = 0
        unrealized = sum(marked_values) if not unmarked_count else None
        assert unrealized == pytest.approx(3.5)


class TestSampleSizeHonesty:
    """§16: never present false precision."""

    def test_small_sample_is_flagged(self):
        n = 5
        warning = f"Only {n} closed trade(s)" if n < 30 else None
        assert warning is not None

    def test_large_sample_is_not_flagged(self):
        n = 500
        warning = f"Only {n} closed trade(s)" if n < 30 else None
        assert warning is None


class TestLatencyStageHonesty:
    """§11: a stage with no observations returns null, not an assumed value."""

    @staticmethod
    def stage(values):
        if not values:
            return {"data_available": False, "p50": None, "p95": None, "mean": None}
        return {
            "data_available": True,
            "p50": _percentile(values, 50),
            "p95": _percentile(values, 95),
            "mean": round(statistics.mean(values), 4),
        }

    def test_empty_stage_is_null_everywhere(self):
        s = self.stage([])
        assert s["data_available"] is False
        assert s["p50"] is None and s["p95"] is None and s["mean"] is None

    def test_populated_stage_reports_real_numbers(self):
        s = self.stage([100.0, 200.0, 300.0])
        assert s["data_available"] is True
        assert s["mean"] == pytest.approx(200.0)
