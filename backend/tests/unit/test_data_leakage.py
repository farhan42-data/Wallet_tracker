"""Data-leakage tests (§13).

The rule: evaluating a decision at time T may only use information whose
outcome was already known before T. These tests exist to make a leak fail
loudly rather than quietly inflate a backtest.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.services.intelligence.horizons import (
    CompletedTrade,
    OpenPosition,
    completed_before,
    build_multi_horizon_profile,
)
from app.services.intelligence.scoring import score_wallet, ScoringWeights
from app.services.intelligence.setup_similarity import score_setup

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def ct(day_entry: int, day_exit: int, ret: float, pnl: float = None,
       liq: float = 1000.0, mcap: float = 50000.0) -> CompletedTrade:
    return CompletedTrade(
        entry_time=T0 + timedelta(days=day_entry),
        exit_time=T0 + timedelta(days=day_exit),
        return_pct=ret,
        pnl_sol=pnl if pnl is not None else ret / 100.0,
        entry_value_sol=1.0,
        hold_seconds=(day_exit - day_entry) * 86400,
        liquidity_at_entry=liq,
        market_cap_at_entry=mcap,
        token_age_minutes=10.0,
    )


class TestCompletedBefore:
    def test_excludes_trades_closing_after_cutoff(self):
        trades = [ct(0, 1, 10.0), ct(2, 3, 20.0), ct(4, 5, 30.0)]
        known = completed_before(trades, T0 + timedelta(days=3, hours=12))
        assert [t.return_pct for t in known] == [10.0, 20.0]

    def test_trade_entered_before_but_closed_after_is_excluded(self):
        """The decisive case: entry is not enough, the outcome must be known."""
        trades = [ct(0, 100, 500.0)]  # entered day 0, closed day 100
        known = completed_before(trades, T0 + timedelta(days=10))
        assert known == []

    def test_boundary_is_strict(self):
        """A trade closing exactly at the cutoff is not yet known."""
        trades = [ct(0, 5, 10.0)]
        known = completed_before(trades, T0 + timedelta(days=5))
        assert known == []

    def test_none_cutoff_returns_all_sorted(self):
        trades = [ct(4, 5, 30.0), ct(0, 1, 10.0), ct(2, 3, 20.0)]
        known = completed_before(trades, None)
        assert [t.return_pct for t in known] == [10.0, 20.0, 30.0]


class TestProfileLeakage:
    def test_future_winners_do_not_improve_past_profile(self):
        past = [ct(i, i + 1, -50.0) for i in range(0, 20, 2)]
        future = [ct(i, i + 1, 900.0) for i in range(100, 140, 2)]

        cutoff = T0 + timedelta(days=50)
        p_before = build_multi_horizon_profile(past, as_of=cutoff)
        p_with_future = build_multi_horizon_profile(past + future, as_of=cutoff)

        assert p_before.completed_count == p_with_future.completed_count
        assert (
            p_before.get("all").expectancy_pct
            == p_with_future.get("all").expectancy_pct
        )

    def test_open_positions_excluded_from_completed_stats(self):
        """§11: an open position has no outcome and must not count as a win."""
        trades = [ct(i, i + 1, 10.0) for i in range(0, 10, 2)]
        opens = [OpenPosition(T0 + timedelta(days=1), 5.0) for _ in range(20)]

        p = build_multi_horizon_profile(trades, opens, as_of=T0 + timedelta(days=50))
        assert p.get("all").sample_size == 5
        assert p.completed_count == 5
        assert p.open_count == 20
        assert p.get("all").win_rate == 100.0  # of *completed* only

    def test_open_position_entered_after_cutoff_excluded(self):
        opens = [OpenPosition(T0 + timedelta(days=90), 5.0)]
        p = build_multi_horizon_profile([], opens, as_of=T0 + timedelta(days=10))
        assert p.open_count == 0


class TestScoringLeakage:
    def _history(self):
        # 20 mediocre trades early, 20 spectacular ones much later.
        early = [ct(i, i + 1, 1.0) for i in range(0, 40, 2)]
        late = [ct(i, i + 1, 400.0) for i in range(200, 240, 2)]
        return early, late

    def test_score_at_cutoff_ignores_later_success(self):
        early, late = self._history()
        cutoff = T0 + timedelta(days=100)

        a = score_wallet(early, as_of=cutoff)
        b = score_wallet(early + late, as_of=cutoff)

        assert a.overall_score == b.overall_score
        assert a.long_term_skill == b.long_term_skill
        assert a.recent_form == b.recent_form
        assert a.completed_trades == b.completed_trades

    def test_score_changes_once_future_is_in_the_past(self):
        """Sanity check that the cutoff is doing real work, not nulling data."""
        early, late = self._history()
        early_only = score_wallet(early + late, as_of=T0 + timedelta(days=100))
        everything = score_wallet(early + late, as_of=T0 + timedelta(days=400))
        assert everything.completed_trades > early_only.completed_trades
        assert everything.overall_score != early_only.overall_score

    def test_trend_uses_only_known_trades(self):
        early, late = self._history()
        cutoff = T0 + timedelta(days=100)
        s = score_wallet(early + late, as_of=cutoff)
        assert s.trend_detail.recent_n + s.trend_detail.baseline_n == len(early)


class TestSetupLeakage:
    def test_setup_evidence_limited_to_known_history(self):
        """Setup similarity must learn only from resolved past outcomes."""
        winners_now = [ct(i, i + 1, 100.0, liq=50_000.0) for i in range(0, 12, 2)]
        losers_now = [ct(i, i + 1, -80.0, liq=100.0) for i in range(1, 13, 2)]
        # Future trades that would invert the pattern.
        future = [ct(i, i + 1, 100.0, liq=100.0) for i in range(200, 260, 2)]

        cutoff = T0 + timedelta(days=50)
        known = completed_before(winners_now + losers_now + future, cutoff)
        leaked = winners_now + losers_now + future

        current = {"liquidity_at_entry": 50_000.0}
        honest = score_setup(known, current)
        cheating = score_setup(leaked, current)

        assert honest.score is not None
        assert honest.score != cheating.score
