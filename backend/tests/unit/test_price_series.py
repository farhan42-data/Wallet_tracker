"""Tests for historical price reconstruction (§50, §57, §102).

The critical property: never fabricate a price, and never look backwards
in a way that flatters the backtest.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.models.transaction import DataQuality
from app.services.intelligence.price_series import PricePoint, TokenPriceSeries

T0 = datetime(2025, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
TOKEN = "TokenA111111111111111111111111111111111111"


def pt(offset_seconds: float, price: float, volume: float = 1.0) -> PricePoint:
    return PricePoint(
        timestamp=T0 + timedelta(seconds=offset_seconds),
        price_sol=price,
        volume_sol=volume,
        signature=f"sig{offset_seconds}",
    )


class TestEmptySeries:
    def test_no_points_is_missing(self):
        s = TokenPriceSeries(TOKEN, [])
        r = s.price_at(T0)
        assert r.price_sol is None
        assert r.quality == DataQuality.MISSING

    def test_len_and_first_seen(self):
        s = TokenPriceSeries(TOKEN, [])
        assert len(s) == 0
        assert s.first_seen is None


class TestExactLookup:
    def test_print_at_exact_time(self):
        s = TokenPriceSeries(TOKEN, [pt(0, 0.001)])
        r = s.price_at(T0)
        assert r.quality == DataQuality.EXACT
        assert r.price_sol == 0.001

    def test_print_shortly_after_is_exact(self):
        """A copier executes against a later print — that is the real fill."""
        s = TokenPriceSeries(TOKEN, [pt(0, 0.001), pt(30, 0.0012)])
        r = s.price_at(T0 + timedelta(seconds=2))
        assert r.quality == DataQuality.EXACT
        assert r.price_sol == 0.0012
        assert r.seconds_from_request == pytest.approx(28)

    def test_prefers_forward_print_not_backward(self):
        """Using the earlier, cheaper print would understate our entry cost."""
        s = TokenPriceSeries(TOKEN, [pt(0, 0.001), pt(10, 0.002)])
        r = s.price_at(T0 + timedelta(seconds=5))
        assert r.price_sol == 0.002  # the later, worse fill


class TestEstimated:
    """Interpolation and carry-forward are diagnostics, not fills (G2 §2).

    These two tests previously asserted that the EXECUTABLE price could be
    interpolated between a print before and a print after, or carried
    forward from a stale print. Both use information that does not
    represent a fill we could have obtained — interpolation additionally
    uses a future print. They now assert the corrected split: the
    executable path refuses, the diagnostic path still computes.
    """

    def test_executable_price_never_interpolates(self):
        s = TokenPriceSeries(TOKEN, [pt(0, 0.001), pt(600, 0.002)])
        r = s.executable_price_at(T0 + timedelta(seconds=300))
        # 300s ahead is beyond the 300s wait window boundary? No — it is
        # exactly at it, so the real later print is used, never 0.0015.
        assert r.price_sol != pytest.approx(0.0015, rel=1e-6)
        assert r.price_sol in (None, 0.002)

    def test_diagnostic_price_still_interpolates_but_is_labelled(self):
        s = TokenPriceSeries(TOKEN, [pt(0, 0.001), pt(600, 0.002)])
        r = s.diagnostic_price_at(T0 + timedelta(seconds=300))
        assert r.quality == DataQuality.ESTIMATED
        assert r.price_sol == pytest.approx(0.0015, rel=1e-6)
        assert "Not executable" in r.note

    def test_executable_price_never_carries_a_stale_print_forward(self):
        s = TokenPriceSeries(TOKEN, [pt(0, 0.001)])
        r = s.executable_price_at(T0 + timedelta(seconds=600))
        assert r.price_sol is None
        assert r.quality == DataQuality.MISSING

    def test_diagnostic_price_carries_forward_but_is_labelled(self):
        s = TokenPriceSeries(TOKEN, [pt(0, 0.001)])
        r = s.diagnostic_price_at(T0 + timedelta(seconds=600))
        assert r.quality == DataQuality.ESTIMATED
        assert r.price_sol == 0.001
        assert "Not executable" in r.note

    def test_refuses_beyond_max_window(self):
        """Too far from any real print — must be MISSING, never invented."""
        s = TokenPriceSeries(TOKEN, [pt(0, 0.001)])
        r = s.price_at(T0 + timedelta(seconds=7200))
        assert r.quality == DataQuality.MISSING
        assert r.price_sol is None

    def test_no_interpolation_across_huge_gap(self):
        s = TokenPriceSeries(TOKEN, [pt(0, 0.001), pt(100_000, 0.5)])
        r = s.price_at(T0 + timedelta(seconds=50_000))
        assert r.quality == DataQuality.MISSING


class TestPricePath:
    def test_path_after_is_strictly_forward(self):
        s = TokenPriceSeries(TOKEN, [pt(0, 1.0), pt(10, 2.0), pt(20, 3.0)])
        path = s.path_after(T0 + timedelta(seconds=10))
        assert [p.price_sol for p in path] == [3.0]

    def test_path_bounded_by_until(self):
        s = TokenPriceSeries(TOKEN, [pt(0, 1.0), pt(10, 2.0), pt(20, 3.0)])
        path = s.path_after(T0, until=T0 + timedelta(seconds=10))
        assert [p.price_sol for p in path] == [2.0]


class TestLiquidityProxy:
    def test_sums_volume_in_the_window_before_the_moment(self):
        """Backward-looking only (G2 §3).

        This previously summed a ±30 minute window, so volume from AFTER
        the decision moment counted toward the decision. The print at +60s
        is now correctly excluded.
        """
        s = TokenPriceSeries(TOKEN, [pt(-60, 1.0, 2.5), pt(0, 1.0, 1.5)])
        assert s.liquidity_proxy_sol(T0, window_minutes=30) == pytest.approx(4.0)

    def test_future_volume_is_excluded(self):
        s = TokenPriceSeries(TOKEN, [pt(0, 1.0, 2.5), pt(60, 1.0, 1.5)])
        assert s.liquidity_proxy_sol(T0, window_minutes=30) == pytest.approx(2.5)

    def test_excludes_far_volume(self):
        s = TokenPriceSeries(TOKEN, [pt(0, 1.0, 2.5), pt(100_000, 1.0, 99.0)])
        assert s.liquidity_proxy_sol(T0, window_minutes=30) == pytest.approx(2.5)

    def test_returns_none_when_no_volume(self):
        s = TokenPriceSeries(TOKEN, [])
        assert s.liquidity_proxy_sol(T0) is None


class TestOrdering:
    def test_unsorted_input_is_sorted(self):
        s = TokenPriceSeries(TOKEN, [pt(20, 3.0), pt(0, 1.0), pt(10, 2.0)])
        assert [p.price_sol for p in s.points] == [1.0, 2.0, 3.0]
        assert s.first_seen == T0
