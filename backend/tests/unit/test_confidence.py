"""Tests for statistical confidence (§6).

The headline requirement: 9/10 must not outrank 70/100.
"""

from __future__ import annotations

import pytest

from app.services.intelligence.confidence import (
    wilson_interval,
    beta_binomial_mean,
    bootstrap_mean_interval,
    sample_size_confidence,
    assess_confidence,
)


class TestWilsonInterval:
    def test_zero_samples_is_uninformative(self):
        lo, mid, hi = wilson_interval(0, 0)
        assert (lo, mid, hi) == (0.0, 0.5, 1.0)

    def test_interval_stays_in_unit_range(self):
        for wins, n in [(0, 5), (5, 5), (1, 3), (99, 100), (0, 1)]:
            lo, _, hi = wilson_interval(wins, n)
            assert 0.0 <= lo <= hi <= 1.0

    def test_perfect_record_does_not_claim_certainty(self):
        """10/10 must not imply a 100% win rate."""
        lo, _, hi = wilson_interval(10, 10)
        assert lo < 1.0
        assert lo < 0.8  # ten wins is simply not that much evidence

    def test_interval_narrows_with_more_data(self):
        w_small = wilson_interval(9, 10)
        w_large = wilson_interval(90, 100)
        assert (w_large[2] - w_large[0]) < (w_small[2] - w_small[0])

    def test_headline_requirement_9_of_10_vs_70_of_100(self):
        """§6: the small sample must not look more reliable."""
        small = assess_confidence(9, 10)
        large = assess_confidence(70, 100)
        assert large.confidence_score > small.confidence_score
        # And the defensible (lower-bound) win rate favours the larger sample.
        assert large.win_rate_lower > small.win_rate_lower


class TestBetaBinomial:
    def test_shrinks_perfect_record(self):
        assert beta_binomial_mean(10, 10) < 1.0
        assert beta_binomial_mean(10, 10) > 0.9

    def test_shrinks_zero_record_above_zero(self):
        assert beta_binomial_mean(0, 10) > 0.0

    def test_converges_to_observed_with_large_n(self):
        assert beta_binomial_mean(700, 1000) == pytest.approx(0.7, abs=0.01)

    def test_no_data_returns_prior_mean(self):
        assert beta_binomial_mean(0, 0) == pytest.approx(0.5)


class TestBootstrap:
    def test_empty_returns_none(self):
        assert bootstrap_mean_interval([]) == (None, None, None)

    def test_tiny_sample_gives_point_without_interval(self):
        lo, point, hi = bootstrap_mean_interval([5.0, 10.0])
        assert point == pytest.approx(7.5)
        assert lo is None and hi is None

    def test_interval_brackets_the_mean(self):
        data = [10.0, -5.0, 20.0, 3.0, -8.0, 15.0, 2.0, 7.0]
        lo, point, hi = bootstrap_mean_interval(data)
        assert lo <= point <= hi

    def test_is_deterministic(self):
        """§58: reproducible runs require a fixed seed."""
        data = [1.0, -2.0, 30.0, 4.0, -5.0, 6.0]
        assert bootstrap_mean_interval(data) == bootstrap_mean_interval(data)

    def test_skewed_data_produces_asymmetric_interval(self):
        data = [1.0] * 20 + [900.0]
        lo, point, hi = bootstrap_mean_interval(data)
        assert (hi - point) > (point - lo)


class TestSampleSizeConfidence:
    def test_zero_is_zero(self):
        assert sample_size_confidence(0) == 0.0

    def test_monotonic_increasing(self):
        vals = [sample_size_confidence(n) for n in (1, 5, 10, 50, 100, 500)]
        assert vals == sorted(vals)

    def test_never_reaches_100(self):
        assert sample_size_confidence(10_000) < 100.0


class TestAssessConfidence:
    def test_no_trades(self):
        a = assess_confidence(0, 0)
        assert a.confidence_score == 0.0
        assert a.is_reliable is False

    def test_small_sample_flagged_unreliable(self):
        a = assess_confidence(4, 5)
        assert a.is_reliable is False
        assert a.note is not None

    def test_large_sample_reliable(self):
        a = assess_confidence(70, 100)
        assert a.is_reliable is True

    def test_shrunk_win_rate_below_observed_for_perfect_record(self):
        a = assess_confidence(10, 10)
        assert a.win_rate_shrunk < a.win_rate_point

    def test_confidence_increases_with_sample(self):
        scores = [assess_confidence(int(n * 0.7), n).confidence_score
                  for n in (10, 30, 100, 300)]
        assert scores == sorted(scores)
