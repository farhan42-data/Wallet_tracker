"""Tests for survivorship-bias detection (§9).

A wallet that sells winners and holds losers shows a spectacular closed-trade
win rate while its real portfolio bleeds. The analysis must discount that,
not report the flattering number.
"""

from __future__ import annotations

import pytest

from app.services.intelligence.pipeline import assess_survivorship_bias
from app.services.intelligence.wallet_analyzer import ReconstructedTrade


def trade(is_open: bool, entry_sol: float = 1.0, pnl: float = 0.0):
    return ReconstructedTrade(
        token_address="TokenA111111111111111111111111111111111111",
        entry_value_sol=entry_sol,
        realized_pnl_sol=None if is_open else pnl,
        return_pct=None if is_open else pnl / entry_sol * 100,
        is_open=is_open,
    )


class TestBiasRiskBands:
    def test_no_trades(self):
        r = assess_survivorship_bias([])
        assert r["bias_risk"] == "UNKNOWN"
        assert r["confidence_multiplier"] == 0.0

    def test_mostly_closed_is_low_risk(self):
        trades = [trade(False, pnl=0.1) for _ in range(9)] + [trade(True)]
        r = assess_survivorship_bias(trades)
        assert r["bias_risk"] == "LOW"
        assert r["confidence_multiplier"] == 1.0
        assert r["warning"] is None

    def test_half_closed_is_moderate(self):
        trades = [trade(False, pnl=0.1) for _ in range(5)] + [trade(True) for _ in range(5)]
        r = assess_survivorship_bias(trades)
        assert r["bias_risk"] == "MODERATE"
        assert r["confidence_multiplier"] == 0.85

    def test_quarter_closed_is_high(self):
        trades = [trade(False, pnl=0.1) for _ in range(3)] + [trade(True) for _ in range(7)]
        r = assess_survivorship_bias(trades)
        assert r["bias_risk"] == "HIGH"
        assert r["warning"] is not None

    def test_mostly_open_is_severe(self):
        trades = [trade(False, pnl=0.1)] + [trade(True) for _ in range(19)]
        r = assess_survivorship_bias(trades)
        assert r["bias_risk"] == "SEVERE"
        assert r["confidence_multiplier"] == 0.35
        assert r["warning"] is not None


class TestWorstCaseAccounting:
    def test_worst_case_subtracts_stranded_capital(self):
        """The honest bound: assume every unclosed position is worthless."""
        trades = [
            trade(False, entry_sol=1.0, pnl=5.0),   # +5 realised
            trade(True, entry_sol=10.0),            # 10 SOL stranded
        ]
        r = assess_survivorship_bias(trades)
        assert r["realized_pnl_sol"] == pytest.approx(5.0)
        assert r["stranded_capital_sol"] == pytest.approx(10.0)
        assert r["worst_case_pnl_sol"] == pytest.approx(-5.0)

    def test_profitable_record_can_flip_negative(self):
        """The exact pattern seen on real pump.fun wallets."""
        closed = [trade(False, entry_sol=1.0, pnl=2.0) for _ in range(5)]
        opened = [trade(True, entry_sol=5.0) for _ in range(20)]
        r = assess_survivorship_bias(closed + opened)
        assert r["realized_pnl_sol"] > 0
        assert r["worst_case_pnl_sol"] < 0
        assert r["bias_risk"] == "SEVERE"

    def test_counts_are_reported(self):
        trades = [trade(False, pnl=1.0) for _ in range(4)] + [trade(True) for _ in range(6)]
        r = assess_survivorship_bias(trades)
        assert r["total_positions"] == 10
        assert r["closed_positions"] == 4
        assert r["open_positions"] == 6
        assert r["closed_ratio"] == pytest.approx(0.4)


class TestScoreDiscounting:
    def test_multiplier_monotonically_decreases(self):
        """More unresolved history must never increase confidence."""
        ratios = []
        for closed_n in (10, 5, 3, 1):
            trades = (
                [trade(False, pnl=0.1) for _ in range(closed_n)]
                + [trade(True) for _ in range(10 - closed_n)]
            )
            ratios.append(assess_survivorship_bias(trades)["confidence_multiplier"])
        assert ratios == sorted(ratios, reverse=True)
