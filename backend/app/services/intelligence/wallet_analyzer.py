"""Wallet Intelligence — skill scoring, behavioral DNA, metrics (§8-§11).

This is the analytical core. It takes raw transaction history and produces:
1. Reconstructed trades (positions from swaps)
2. Performance metrics (win rate, expectancy, drawdown, etc.)
3. Behavioral DNA (entry/holding/exit patterns)
4. Composite skill score (risk-adjusted, not just P&L)
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone, timedelta
from typing import Optional

import numpy as np

from app.core.logging import get_logger
from app.services.blockchain.providers import ParsedTransaction

logger = get_logger(__name__)

SOL_MINT = "So11111111111111111111111111111111111111112"


@dataclass
class ReconstructedTrade:
    """A complete entry → exit trade reconstructed from swaps."""
    token_address: str
    token_symbol: str | None = None

    # Entry
    entry_signature: str = ""
    entry_time: datetime | None = None
    entry_price_sol: float | None = None
    entry_amount: float = 0.0
    entry_value_sol: float = 0.0
    side: str = "BUY"

    # Exit
    exit_signature: str | None = None
    exit_time: datetime | None = None
    exit_price_sol: float | None = None
    exit_amount: float | None = None
    exit_value_sol: float | None = None

    # P&L
    realized_pnl_sol: float | None = None
    return_pct: float | None = None
    hold_duration_seconds: int | None = None
    is_open: bool = True

    # Market context at entry
    market_cap_at_entry: float | None = None
    liquidity_at_entry: float | None = None

    # Partial exits
    partial_exits: list = field(default_factory=list)


@dataclass
class WalletSkillScore:
    """Composite skill score per §9 — not just total P&L."""
    overall: float = 0.0

    # Components (0-100 each)
    risk_adjusted_return: float = 0.0
    consistency: float = 0.0
    win_rate_score: float = 0.0
    expectancy_score: float = 0.0
    profit_factor_score: float = 0.0
    drawdown_score: float = 0.0
    sample_size_score: float = 0.0
    outlier_independence: float = 0.0
    temporal_stability: float = 0.0
    recency_score: float = 0.0


@dataclass
class BehavioralDNA:
    """Wallet behavioral fingerprint per §11."""
    # Entry behavior
    typical_token_age_minutes: float | None = None
    typical_entry_mcap: float | None = None
    typical_liquidity: float | None = None
    avg_position_size_sol: float | None = None

    # Holding behavior
    median_hold_seconds: float | None = None
    scales_in: bool = False
    scales_out: bool = False

    # Exit behavior
    avg_exit_count: float = 1.0
    avg_partial_exit_pct: float | None = None

    # Strategy tags
    strategy_tags: dict = field(default_factory=dict)


class WalletAnalyzer:
    """Analyzes wallet transaction history to produce intelligence."""

    def reconstruct_trades(
        self, transactions: list[ParsedTransaction], wallet_address: str
    ) -> list[ReconstructedTrade]:
        """Reconstruct trades from a sequence of swap transactions.

        Groups buy/sell swaps by token to form complete positions.
        Per §8: do not treat every token transfer as a trade.
        """
        # Filter to successful swaps only
        swaps = [
            tx for tx in transactions
            if tx.is_swap and tx.success
        ]

        # Sort chronologically
        swaps.sort(key=lambda tx: tx.block_time)

        # Track open positions per token
        open_positions: dict[str, ReconstructedTrade] = {}
        closed_trades: list[ReconstructedTrade] = []

        for swap in swaps:
            # Determine if this is a BUY or SELL for the non-SOL token
            non_sol_token = None
            is_buy = False

            if swap.token_in_address == SOL_MINT and swap.token_out_address:
                # Spending SOL → buying token
                non_sol_token = swap.token_out_address
                is_buy = True
            elif swap.token_out_address == SOL_MINT and swap.token_in_address:
                # Receiving SOL → selling token
                non_sol_token = swap.token_in_address
                is_buy = False
            elif swap.token_in_address and swap.token_out_address:
                # Token-to-token swap — treat token_out as the bought token
                non_sol_token = swap.token_out_address
                is_buy = True
            else:
                continue

            if is_buy:
                if non_sol_token in open_positions:
                    # Adding to existing position (scaling in)
                    pos = open_positions[non_sol_token]
                    pos.entry_amount += swap.token_out_amount or 0
                    pos.entry_value_sol += swap.value_sol or swap.token_in_amount or 0
                    if pos.entry_amount > 0 and pos.entry_value_sol > 0:
                        pos.entry_price_sol = pos.entry_value_sol / pos.entry_amount
                else:
                    # New position
                    entry_value = swap.value_sol or swap.token_in_amount or 0
                    entry_amount = swap.token_out_amount or 0
                    entry_price = entry_value / entry_amount if entry_amount > 0 else None

                    open_positions[non_sol_token] = ReconstructedTrade(
                        token_address=non_sol_token,
                        token_symbol=swap.token_out_symbol,
                        entry_signature=swap.signature,
                        entry_time=swap.block_time,
                        entry_price_sol=entry_price,
                        entry_amount=entry_amount,
                        entry_value_sol=entry_value,
                        side="BUY",
                    )
            else:
                # Selling token
                if non_sol_token in open_positions:
                    pos = open_positions[non_sol_token]
                    sell_amount = swap.token_in_amount or 0
                    sell_value = swap.value_sol or swap.token_out_amount or 0
                    sell_price = sell_value / sell_amount if sell_amount > 0 else None

                    # Calculate if this is a partial or full exit
                    remaining = pos.entry_amount - sell_amount

                    if remaining <= pos.entry_amount * 0.01:
                        # Full exit (within 1% tolerance)
                        pos.exit_signature = swap.signature
                        pos.exit_time = swap.block_time
                        pos.exit_price_sol = sell_price
                        pos.exit_amount = sell_amount
                        pos.exit_value_sol = sell_value
                        pos.is_open = False

                        # Calculate P&L
                        if pos.entry_value_sol and sell_value:
                            pos.realized_pnl_sol = sell_value - pos.entry_value_sol
                            pos.return_pct = (
                                (sell_value / pos.entry_value_sol - 1) * 100
                                if pos.entry_value_sol > 0
                                else None
                            )

                        # Hold duration
                        if pos.entry_time and pos.exit_time:
                            pos.hold_duration_seconds = int(
                                (pos.exit_time - pos.entry_time).total_seconds()
                            )

                        closed_trades.append(pos)
                        del open_positions[non_sol_token]
                    else:
                        # Partial exit
                        pos.partial_exits.append({
                            "signature": swap.signature,
                            "time": swap.block_time.isoformat(),
                            "amount": sell_amount,
                            "value_sol": sell_value,
                            "price_sol": sell_price,
                        })
                        pos.entry_amount = remaining

        # Still-open positions
        for pos in open_positions.values():
            closed_trades.append(pos)

        return closed_trades

    def calculate_metrics(self, trades: list[ReconstructedTrade]) -> dict:
        """Calculate wallet performance metrics per §9."""
        closed = [t for t in trades if not t.is_open and t.return_pct is not None]

        if not closed:
            return {
                "total_trades": len(trades),
                "closed_trades": 0,
                "open_trades": len([t for t in trades if t.is_open]),
            }

        returns = [t.return_pct for t in closed]
        pnls = [t.realized_pnl_sol or 0 for t in closed]

        winners = [r for r in returns if r > 0]
        losers = [r for r in returns if r <= 0]

        win_rate = len(winners) / len(returns) * 100 if returns else 0
        avg_win = np.mean(winners) if winners else 0
        avg_loss = abs(np.mean(losers)) if losers else 0

        # Expectancy = (win_rate * avg_win) - (loss_rate * avg_loss)
        loss_rate = 100 - win_rate
        expectancy = (win_rate / 100 * avg_win) - (loss_rate / 100 * avg_loss)

        # Profit factor = gross_profit / gross_loss
        gross_profit = sum(p for p in pnls if p > 0)
        gross_loss = abs(sum(p for p in pnls if p < 0))
        profit_factor = gross_profit / gross_loss if gross_loss > 0 else float("inf")

        # Max drawdown (from cumulative P&L)
        cumulative = np.cumsum(pnls)
        peak = np.maximum.accumulate(cumulative)
        drawdowns = (peak - cumulative)
        max_drawdown = np.max(drawdowns) if len(drawdowns) > 0 else 0
        max_drawdown_pct = (
            max_drawdown / np.max(peak) * 100 if np.max(peak) > 0 else 0
        )

        # Hold duration stats
        hold_durations = [
            t.hold_duration_seconds
            for t in closed
            if t.hold_duration_seconds is not None
        ]

        return {
            "total_trades": len(trades),
            "closed_trades": len(closed),
            "open_trades": len([t for t in trades if t.is_open]),
            "winning_trades": len(winners),
            "losing_trades": len(losers),
            "win_rate": round(win_rate, 2),
            "total_pnl_sol": round(sum(pnls), 6),
            "avg_trade_pnl_pct": round(float(np.mean(returns)), 2),
            "median_trade_pnl_pct": round(float(np.median(returns)), 2),
            "avg_win_pct": round(float(avg_win), 2),
            "avg_loss_pct": round(float(avg_loss), 2),
            "expectancy": round(float(expectancy), 4),
            "profit_factor": round(float(min(profit_factor, 999)), 2),
            "max_drawdown_pct": round(float(max_drawdown_pct), 2),
            "median_hold_seconds": (
                int(np.median(hold_durations)) if hold_durations else None
            ),
            "avg_hold_seconds": (
                int(np.mean(hold_durations)) if hold_durations else None
            ),
        }

    def calculate_skill_score(self, metrics: dict) -> WalletSkillScore:
        """Calculate composite skill score per §9.

        Not just P&L — risk-adjusted, consistency-weighted, sample-size-aware.
        A wallet with one lucky trade should not outrank consistent performance.
        """
        score = WalletSkillScore()

        closed = metrics.get("closed_trades", 0)
        if closed < 5:
            # Not enough data for meaningful scoring
            score.overall = 0
            return score

        # 1. Sample size (more trades = more confidence)
        score.sample_size_score = min(100, closed / 2)

        # 2. Win rate (50% baseline)
        win_rate = metrics.get("win_rate", 0)
        score.win_rate_score = min(100, max(0, (win_rate - 30) / 0.4))

        # 3. Expectancy
        exp = metrics.get("expectancy", 0)
        score.expectancy_score = min(100, max(0, exp * 5 + 50))

        # 4. Profit factor
        pf = metrics.get("profit_factor", 0)
        if pf >= 999:
            score.profit_factor_score = 100
        else:
            score.profit_factor_score = min(100, max(0, (pf - 0.5) * 40))

        # 5. Drawdown (lower = better)
        dd = metrics.get("max_drawdown_pct", 100)
        score.drawdown_score = max(0, 100 - dd)

        # 6. Consistency (low std dev of returns = more consistent)
        # Approximation: avg_win/avg_loss ratio
        avg_win = metrics.get("avg_win_pct", 0)
        avg_loss = metrics.get("avg_loss_pct", 0.01)
        ratio = avg_win / avg_loss if avg_loss > 0 else 0
        score.consistency = min(100, ratio * 25)

        # 7. Risk-adjusted return
        avg_return = metrics.get("avg_trade_pnl_pct", 0)
        score.risk_adjusted_return = min(100, max(0, avg_return + 50))

        # Composite weighted score
        weights = {
            "risk_adjusted_return": 0.15,
            "consistency": 0.15,
            "win_rate_score": 0.10,
            "expectancy_score": 0.20,
            "profit_factor_score": 0.15,
            "drawdown_score": 0.10,
            "sample_size_score": 0.10,
            "outlier_independence": 0.05,
        }

        weighted_sum = (
            score.risk_adjusted_return * weights["risk_adjusted_return"]
            + score.consistency * weights["consistency"]
            + score.win_rate_score * weights["win_rate_score"]
            + score.expectancy_score * weights["expectancy_score"]
            + score.profit_factor_score * weights["profit_factor_score"]
            + score.drawdown_score * weights["drawdown_score"]
            + score.sample_size_score * weights["sample_size_score"]
        )

        score.overall = round(min(100, max(0, weighted_sum)), 1)
        return score

    def extract_behavioral_dna(self, trades: list[ReconstructedTrade]) -> BehavioralDNA:
        """Extract behavioral fingerprint from trades per §11."""
        dna = BehavioralDNA()

        closed = [t for t in trades if not t.is_open]
        if not closed:
            return dna

        # Hold durations
        hold_durations = [
            t.hold_duration_seconds
            for t in closed
            if t.hold_duration_seconds is not None
        ]
        if hold_durations:
            dna.median_hold_seconds = float(np.median(hold_durations))

        # Position sizes
        sizes = [t.entry_value_sol for t in trades if t.entry_value_sol and t.entry_value_sol > 0]
        if sizes:
            dna.avg_position_size_sol = float(np.mean(sizes))

        # Scaling behavior
        has_partial = [t for t in closed if t.partial_exits]
        dna.scales_out = len(has_partial) > len(closed) * 0.2

        # Exit counts
        exit_counts = [1 + len(t.partial_exits) for t in closed]
        dna.avg_exit_count = float(np.mean(exit_counts))

        # Strategy classification heuristics
        if dna.median_hold_seconds is not None:
            if dna.median_hold_seconds < 120:
                dna.strategy_tags["sniper"] = 0.8
            elif dna.median_hold_seconds < 600:
                dna.strategy_tags["momentum"] = 0.7
            elif dna.median_hold_seconds < 3600:
                dna.strategy_tags["swing"] = 0.6
            else:
                dna.strategy_tags["holder"] = 0.5

        return dna
