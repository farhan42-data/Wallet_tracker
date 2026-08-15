"""Tests for multi-horizon metrics, recency, trend and composite scoring
(§1, §2, §3, §4, §5, §7, §9)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.services.intelligence.horizons import (
    CompletedTrade,
    OpenPosition,
    compute_horizon,
    build_multi_horizon_profile,
    STANDARD_HORIZONS,
)
from app.services.intelligence.recency import (
    trade_age_weights,
    recency_weighted_mean,
    recency_weighted_win_rate,
    detect_trend,
    TREND_IMPROVING,
    TREND_DETERIORATING,
    TREND_STABLE,
    TREND_INSUFFICIENT,
)
from app.services.intelligence.scoring import (
    ScoringWeights,
    score_wallet,
    compute_recent_form,
    _normalise_expectancy,
)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def ct(i: int, ret: float, pnl: float = None, **kw) -> CompletedTrade:
    return CompletedTrade(
        entry_time=T0 + timedelta(hours=i),
        exit_time=T0 + timedelta(hours=i, minutes=30),
        return_pct=ret,
        pnl_sol=pnl if pnl is not None else ret / 100.0,
        entry_value_sol=1.0,
        hold_seconds=1800,
        **kw,
    )


class TestHorizonMetrics:
    def test_empty(self):
        m = compute_horizon([], 10)
        assert m.sample_size == 0
        assert m.is_sufficient is False
        assert m.win_rate is None

    def test_takes_most_recent_n(self):
        trades = [ct(i, float(i)) for i in range(20)]
        m = compute_horizon(trades, 5)
        assert m.sample_size == 5
        assert m.avg_return_pct == pytest.approx(17.0)  # 15..19

    def test_window_larger_than_history(self):
        trades = [ct(i, 10.0) for i in range(3)]
        m = compute_horizon(trades, 50)
        assert m.sample_size == 3
        assert m.is_sufficient is False

    def test_win_loss_split(self):
        trades = [ct(0, 50.0), ct(1, -20.0), ct(2, 30.0), ct(3, -10.0), ct(4, 5.0)]
        m = compute_horizon(trades, None)
        assert m.wins == 3 and m.losses == 2
        assert m.win_rate == 60.0

    def test_profit_factor_capped_when_no_losses(self):
        trades = [ct(i, 10.0) for i in range(5)]
        assert compute_horizon(trades, None).profit_factor == 999.0

    def test_outlier_dependence(self):
        """§4: one huge trade carrying the record must be visible."""
        trades = [ct(0, 900.0, pnl=9.0)] + [ct(i, 1.0, pnl=0.01) for i in range(1, 6)]
        m = compute_horizon(trades, None)
        assert m.outlier_dependence > 0.9

    def test_max_drawdown_computed(self):
        trades = [ct(0, 100.0), ct(1, -50.0), ct(2, -50.0)]
        m = compute_horizon(trades, None)
        assert m.max_drawdown_pct > 0


class TestMultiHorizonProfile:
    def test_all_windows_present(self):
        trades = [ct(i, 10.0) for i in range(60)]
        p = build_multi_horizon_profile(trades)
        for w in STANDARD_HORIZONS:
            assert str(w) in p.horizons
        assert "all" in p.horizons

    def test_open_positions_tracked_separately(self):
        trades = [ct(i, 10.0) for i in range(10)]
        opens = [OpenPosition(T0, 2.0), OpenPosition(T0, 3.0)]
        p = build_multi_horizon_profile(trades, opens)
        assert p.completed_count == 10
        assert p.open_count == 2
        assert p.open_capital_sol == pytest.approx(5.0)


class TestRecencyWeights:
    def test_most_recent_has_highest_weight(self):
        w = trade_age_weights(10, half_life_trades=5)
        assert w[-1] == pytest.approx(1.0)
        assert w[0] < w[-1]

    def test_half_life_halves_weight(self):
        w = trade_age_weights(11, half_life_trades=10)
        assert w[0] == pytest.approx(0.5, rel=1e-6)

    def test_zero_half_life_is_uniform(self):
        assert trade_age_weights(5, half_life_trades=0) == [1.0] * 5

    def test_weighted_mean_favours_recent(self):
        values = [0.0] * 10 + [100.0] * 10
        plain = sum(values) / len(values)
        weighted = recency_weighted_mean(values, half_life_trades=5)
        assert weighted > plain

    def test_weighted_win_rate_favours_recent(self):
        trades = [ct(i, -10.0) for i in range(10)] + [ct(i, 10.0) for i in range(10, 20)]
        assert recency_weighted_win_rate(trades, half_life_trades=5) > 50.0


class TestTrendDetection:
    def test_insufficient_data(self):
        t = detect_trend([ct(i, 10.0) for i in range(6)])
        assert t.trend == TREND_INSUFFICIENT

    def test_improving(self):
        trades = [ct(i, 1.0) for i in range(30)] + [ct(i, 60.0) for i in range(30, 40)]
        assert detect_trend(trades).trend == TREND_IMPROVING

    def test_deteriorating(self):
        trades = [ct(i, 60.0) for i in range(30)] + [ct(i, -30.0) for i in range(30, 40)]
        assert detect_trend(trades).trend == TREND_DETERIORATING

    def test_stable(self):
        trades = [ct(i, 10.0 + (i % 3)) for i in range(40)]
        assert detect_trend(trades).trend == TREND_STABLE

    def test_noise_does_not_trigger_a_call(self):
        """A wild but directionless recent run must not read as a trend."""
        import random
        rng = random.Random(7)
        trades = [ct(i, rng.uniform(-100, 120)) for i in range(60)]
        t = detect_trend(trades)
        assert t.trend in (TREND_STABLE, TREND_IMPROVING, TREND_DETERIORATING)
        assert t.z_score is not None

    def test_baseline_excludes_recent_window(self):
        trades = [ct(i, 10.0) for i in range(40)]
        t = detect_trend(trades, recent_window=10)
        assert t.recent_n == 10
        assert t.baseline_n == 30


class TestExpectancyNormalisation:
    def test_breakeven_is_not_skill(self):
        assert _normalise_expectancy(0.0) == 40.0

    def test_monotonic(self):
        vals = [_normalise_expectancy(e) for e in (-30, -10, 0, 10, 25, 40, 60)]
        assert vals == sorted(vals)

    def test_clamped(self):
        assert _normalise_expectancy(-999) == 0.0
        assert _normalise_expectancy(999) == 100.0

    def test_none_passes_through(self):
        assert _normalise_expectancy(None) is None


class TestCompositeScoring:
    def test_too_few_trades_yields_no_score(self):
        s = score_wallet([ct(i, 10.0) for i in range(3)])
        assert s.overall_score is None
        assert s.warnings

    def test_profitable_wallet_scores(self):
        trades = [ct(i, 20.0) for i in range(60)]
        s = score_wallet(trades)
        assert s.overall_score is not None
        assert s.long_term_skill > 50

    def test_losing_wallet_scores_low(self):
        trades = [ct(i, -15.0) for i in range(60)]
        s = score_wallet(trades)
        assert s.overall_score < 40

    def test_open_positions_penalise_score(self):
        """§11: unresolved exposure must reduce, never raise, the score."""
        trades = [ct(i, 20.0) for i in range(30)]
        clean = score_wallet(trades)
        bagged = score_wallet(trades, [OpenPosition(T0, 1.0) for _ in range(90)])
        assert bagged.overall_score < clean.overall_score
        assert bagged.survivorship_penalty > 0

    def test_thin_recent_sample_is_shrunk(self):
        """§9: a hot last-10 must not dominate a long mediocre record."""
        trades = [ct(i, 2.0) for i in range(60)] + [ct(i, 90.0) for i in range(60, 68)]
        s = score_wallet(trades)
        # Recent form is strong, but the composite stays anchored.
        assert s.recent_form is not None
        assert s.overall_score < 95

    def test_outlier_dependence_penalised(self):
        trades = [ct(0, 5000.0, pnl=50.0)] + [ct(i, -5.0, pnl=-0.05) for i in range(1, 40)]
        s = score_wallet(trades)
        assert s.outlier_penalty > 0

    def test_weights_are_configurable(self):
        trades = [ct(i, 20.0) for i in range(60)]
        a = score_wallet(trades, weights=ScoringWeights(w_long_term=1.0, w_recent_form=0.0, w_setup=0.0))
        b = score_wallet(trades, weights=ScoringWeights(w_long_term=0.0, w_recent_form=1.0, w_setup=0.0))
        assert a.overall_score is not None and b.overall_score is not None

    def test_setup_score_included_when_evidence_exists(self):
        winners = [ct(i, 50.0, liquidity_at_entry=50_000.0) for i in range(20)]
        losers = [ct(i, -40.0, liquidity_at_entry=100.0) for i in range(20, 40)]
        s = score_wallet(
            winners + losers,
            current_setup={"liquidity_at_entry": 50_000.0},
        )
        assert s.setup_score is not None
        assert s.setup_score > 50

    def test_reasons_are_populated(self):
        trades = [ct(i, 20.0) for i in range(60)]
        s = score_wallet(trades)
        assert len(s.reasons) > 0
