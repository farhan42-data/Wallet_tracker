"""Tests for wallet analyzer — trade reconstruction, metrics, skill score."""

from __future__ import annotations

from datetime import datetime, timezone, timedelta

import pytest

from app.services.intelligence.wallet_analyzer import (
    WalletAnalyzer,
    ReconstructedTrade,
)
from app.services.blockchain.providers import ParsedTransaction

SOL_MINT = "So11111111111111111111111111111111111111112"
TOKEN_A = "TokenA111111111111111111111111111111111111"
TOKEN_B = "TokenB222222222222222222222222222222222222"


def make_swap(
    signature: str,
    block_time: datetime,
    token_in: str,
    token_in_amount: float,
    token_out: str,
    token_out_amount: float,
    value_sol: float | None = None,
) -> ParsedTransaction:
    return ParsedTransaction(
        signature=signature,
        slot=100,
        block_time=block_time,
        success=True,
        fee_sol=0.000005,
        transaction_type="SWAP",
        is_swap=True,
        token_in_address=token_in,
        token_in_amount=token_in_amount,
        token_out_address=token_out,
        token_out_amount=token_out_amount,
        value_sol=value_sol or (token_in_amount if token_in == SOL_MINT else token_out_amount),
    )


class TestTradeReconstruction:
    def setup_method(self):
        self.analyzer = WalletAnalyzer()
        self.wallet = "TestWallet111111111111111111111111111111"

    def test_simple_buy_sell_trade(self):
        """Buy 1000 TOKEN-A for 1 SOL, sell 1000 TOKEN-A for 1.5 SOL."""
        t0 = datetime(2025, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(hours=1)

        txs = [
            make_swap("buy1", t0, SOL_MINT, 1.0, TOKEN_A, 1000.0),
            make_swap("sell1", t1, TOKEN_A, 1000.0, SOL_MINT, 1.5),
        ]

        trades = self.analyzer.reconstruct_trades(txs, self.wallet)
        assert len(trades) == 1

        trade = trades[0]
        assert trade.token_address == TOKEN_A
        assert not trade.is_open
        assert trade.entry_value_sol == 1.0
        assert trade.exit_value_sol == 1.5
        assert trade.realized_pnl_sol == pytest.approx(0.5)
        assert trade.return_pct == pytest.approx(50.0)
        assert trade.hold_duration_seconds == 3600

    def test_open_trade(self):
        """Buy only — should be marked as open."""
        t0 = datetime(2025, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

        txs = [
            make_swap("buy1", t0, SOL_MINT, 2.0, TOKEN_A, 5000.0),
        ]

        trades = self.analyzer.reconstruct_trades(txs, self.wallet)
        assert len(trades) == 1
        assert trades[0].is_open is True
        assert trades[0].realized_pnl_sol is None

    def test_losing_trade(self):
        """Buy and sell at a loss."""
        t0 = datetime(2025, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(minutes=30)

        txs = [
            make_swap("buy1", t0, SOL_MINT, 2.0, TOKEN_A, 4000.0),
            make_swap("sell1", t1, TOKEN_A, 4000.0, SOL_MINT, 0.5),
        ]

        trades = self.analyzer.reconstruct_trades(txs, self.wallet)
        assert len(trades) == 1

        trade = trades[0]
        assert trade.realized_pnl_sol == pytest.approx(-1.5)
        assert trade.return_pct == pytest.approx(-75.0)

    def test_multiple_tokens(self):
        """Trades in different tokens should be separate."""
        t0 = datetime(2025, 1, 1, 12, 0, 0, tzinfo=timezone.utc)
        t1 = t0 + timedelta(minutes=10)
        t2 = t0 + timedelta(minutes=20)
        t3 = t0 + timedelta(minutes=30)

        txs = [
            make_swap("buy_a", t0, SOL_MINT, 1.0, TOKEN_A, 1000.0),
            make_swap("buy_b", t1, SOL_MINT, 0.5, TOKEN_B, 2000.0),
            make_swap("sell_a", t2, TOKEN_A, 1000.0, SOL_MINT, 1.2),
            make_swap("sell_b", t3, TOKEN_B, 2000.0, SOL_MINT, 0.3),
        ]

        trades = self.analyzer.reconstruct_trades(txs, self.wallet)
        assert len(trades) == 2

        trade_a = next(t for t in trades if t.token_address == TOKEN_A)
        trade_b = next(t for t in trades if t.token_address == TOKEN_B)

        assert trade_a.return_pct == pytest.approx(20.0)
        assert trade_b.return_pct == pytest.approx(-40.0)

    def test_failed_swap_ignored(self):
        """Failed transactions should not count as trades."""
        t0 = datetime(2025, 1, 1, 12, 0, 0, tzinfo=timezone.utc)

        failed_swap = ParsedTransaction(
            signature="fail1",
            slot=100,
            block_time=t0,
            success=False,  # Failed
            fee_sol=0.000005,
            transaction_type="SWAP",
            is_swap=True,
            token_in_address=SOL_MINT,
            token_in_amount=1.0,
            token_out_address=TOKEN_A,
            token_out_amount=1000.0,
            value_sol=1.0,
        )

        trades = self.analyzer.reconstruct_trades([failed_swap], self.wallet)
        assert len(trades) == 0


class TestWalletMetrics:
    def setup_method(self):
        self.analyzer = WalletAnalyzer()

    def _make_trade(self, return_pct: float, pnl_sol: float) -> ReconstructedTrade:
        return ReconstructedTrade(
            token_address=TOKEN_A,
            entry_value_sol=1.0,
            exit_value_sol=1.0 + pnl_sol,
            realized_pnl_sol=pnl_sol,
            return_pct=return_pct,
            hold_duration_seconds=600,
            is_open=False,
        )

    def test_basic_metrics(self):
        trades = [
            self._make_trade(50.0, 0.5),
            self._make_trade(20.0, 0.2),
            self._make_trade(-10.0, -0.1),
            self._make_trade(-30.0, -0.3),
            self._make_trade(100.0, 1.0),
        ]

        metrics = self.analyzer.calculate_metrics(trades)

        assert metrics["closed_trades"] == 5
        assert metrics["winning_trades"] == 3
        assert metrics["losing_trades"] == 2
        assert metrics["win_rate"] == 60.0
        assert metrics["total_pnl_sol"] == pytest.approx(1.3)

    def test_empty_trades(self):
        metrics = self.analyzer.calculate_metrics([])
        assert metrics["total_trades"] == 0
        assert metrics["closed_trades"] == 0

    def test_all_winners(self):
        trades = [
            self._make_trade(10.0, 0.1),
            self._make_trade(20.0, 0.2),
            self._make_trade(5.0, 0.05),
        ]

        metrics = self.analyzer.calculate_metrics(trades)
        assert metrics["win_rate"] == 100.0
        assert metrics["profit_factor"] == 999  # capped at 999 (inf)


class TestSkillScore:
    def setup_method(self):
        self.analyzer = WalletAnalyzer()

    def test_insufficient_data(self):
        """Fewer than 5 trades → score 0."""
        metrics = {"closed_trades": 3, "win_rate": 80.0}
        score = self.analyzer.calculate_skill_score(metrics)
        assert score.overall == 0

    def test_good_wallet(self):
        """A wallet with good stats should score high."""
        metrics = {
            "closed_trades": 100,
            "win_rate": 65.0,
            "expectancy": 5.0,
            "profit_factor": 2.5,
            "max_drawdown_pct": 15.0,
            "avg_trade_pnl_pct": 8.0,
            "avg_win_pct": 20.0,
            "avg_loss_pct": 10.0,
        }
        score = self.analyzer.calculate_skill_score(metrics)
        assert score.overall > 60

    def test_bad_wallet(self):
        """A wallet with poor stats should score low."""
        metrics = {
            "closed_trades": 30,
            "win_rate": 35.0,
            "expectancy": -2.0,
            "profit_factor": 0.6,
            "max_drawdown_pct": 80.0,
            "avg_trade_pnl_pct": -5.0,
            "avg_win_pct": 8.0,
            "avg_loss_pct": 15.0,
        }
        score = self.analyzer.calculate_skill_score(metrics)
        assert score.overall < 40
