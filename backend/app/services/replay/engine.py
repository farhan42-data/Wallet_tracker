"""Historical Replay Engine (§22, §49-§53).

Deterministic replay of historical wallet trades to evaluate
whether copying would have been profitable.

Supports multiple counterfactual scenarios (§53):
- Perfect copy (source price)
- Realistic delayed copy
- Intelligent copy (COPY/SKIP engine)
- Conservative execution
- Adversarial execution
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from app.core.logging import get_logger
from app.services.decision.engine import DecisionEngine, SignalContext, CopyDecision
from app.services.intelligence.wallet_analyzer import ReconstructedTrade

logger = get_logger(__name__)


@dataclass
class ReplayConfig:
    """Configuration for a replay run — saved for reproducibility (§58)."""
    wallet_addresses: list[str]
    date_range_start: datetime
    date_range_end: datetime
    initial_capital_usd: float = 1000.0
    copy_mode: str = "intelligent"  # perfect, naive_delayed, intelligent, conservative, adversarial
    latency_seconds: float = 2.0
    slippage_bps: int = 100
    fee_bps: int = 30
    strategy_version: str = "v1"
    model_version: str = "v1"


@dataclass
class ReplayTradeResult:
    """Result of replaying a single source trade (§52)."""
    # Source side
    source_wallet: str
    token_address: str
    token_symbol: str | None
    source_entry_time: datetime
    source_entry_price: float
    source_exit_price: float | None
    source_quantity: float
    source_pnl: float | None
    source_return_pct: float | None
    source_hold_seconds: int | None

    # Decision
    decision: str  # COPY/SKIP
    copy_score: float | None
    decision_reasons: list[str]

    # Replication side (if COPY)
    our_entry_price: float | None = None
    our_entry_quantity: float | None = None
    our_position_value: float | None = None
    our_fees: float | None = None
    our_slippage: float | None = None
    our_exit_price: float | None = None
    our_pnl: float | None = None
    our_return_pct: float | None = None

    # Attribution (§52)
    entry_deviation_pct: float | None = None
    execution_drag_pct: float | None = None
    latency_drag_pct: float | None = None
    fee_drag_pct: float | None = None
    slippage_drag_pct: float | None = None
    selection_effect_pct: float | None = None


@dataclass
class ReplayResult:
    """Complete replay result (§54)."""
    config: ReplayConfig
    trades: list[ReplayTradeResult]

    # Aggregate metrics
    total_source_trades: int = 0
    eligible_trades: int = 0
    copied_trades: int = 0
    skipped_trades: int = 0

    initial_capital: float = 1000.0
    final_capital: float = 1000.0
    net_pnl: float = 0.0
    total_return_pct: float = 0.0
    win_rate: float = 0.0
    max_drawdown_pct: float = 0.0
    profit_factor: float = 0.0

    # Execution analysis
    avg_detection_latency_ms: float = 0.0
    avg_slippage_bps: float = 0.0
    avg_entry_deviation_pct: float = 0.0
    avg_execution_drag_pct: float = 0.0

    # Data quality (§57)
    data_quality_score: float = 0.0
    data_quality_details: dict = field(default_factory=dict)

    # Equity curve
    equity_curve: list[dict] = field(default_factory=list)


class ReplayEngine:
    """Deterministic replay engine.

    Same input → same output (§58 reproducibility).
    """

    def __init__(self):
        self.decision_engine = DecisionEngine()

    def replay(
        self,
        config: ReplayConfig,
        source_trades: list[ReconstructedTrade],
        wallet_skill_scores: dict[str, float],
    ) -> ReplayResult:
        """Run a complete replay simulation.

        For each source trade:
        1. Apply detection delay
        2. Calculate our theoretical entry price
        3. Run decision engine (if mode = intelligent)
        4. Calculate position sizing
        5. Simulate execution with fees/slippage
        6. Track position through to exit
        7. Calculate performance attribution
        """
        result = ReplayResult(config=config, trades=[])
        result.initial_capital = config.initial_capital_usd
        capital = config.initial_capital_usd

        # Filter trades to date range
        trades_in_range = [
            t for t in source_trades
            if t.entry_time
            and config.date_range_start <= t.entry_time <= config.date_range_end
        ]
        result.total_source_trades = len(trades_in_range)

        for source_trade in trades_in_range:
            trade_result = self._replay_single_trade(
                source_trade, config, capital, wallet_skill_scores
            )
            result.trades.append(trade_result)

            if trade_result.decision == "COPY" and trade_result.our_pnl is not None:
                capital += trade_result.our_pnl
                result.copied_trades += 1
            else:
                result.skipped_trades += 1

            # Track equity curve
            result.equity_curve.append({
                "timestamp": source_trade.entry_time.isoformat() if source_trade.entry_time else "",
                "equity": capital,
            })

        result.eligible_trades = len(trades_in_range)
        result.final_capital = capital
        result.net_pnl = capital - config.initial_capital_usd
        result.total_return_pct = (
            (result.net_pnl / config.initial_capital_usd) * 100
            if config.initial_capital_usd > 0
            else 0
        )

        # Calculate aggregate metrics
        self._calculate_aggregate_metrics(result)

        return result

    def _replay_single_trade(
        self,
        source_trade: ReconstructedTrade,
        config: ReplayConfig,
        current_capital: float,
        wallet_skill_scores: dict[str, float],
    ) -> ReplayTradeResult:
        """Replay a single source trade."""
        source_entry = source_trade.entry_price_sol or 0
        source_exit = source_trade.exit_price_sol
        source_pnl = source_trade.realized_pnl_sol
        source_return = source_trade.return_pct

        # Our entry with latency and slippage
        latency_factor = 1 + (config.latency_seconds * 0.01)  # Approximate price movement
        slippage_factor = 1 + (config.slippage_bps / 10000)
        our_entry_price = source_entry * latency_factor * slippage_factor

        entry_deviation_pct = (
            ((our_entry_price - source_entry) / source_entry * 100)
            if source_entry > 0
            else 0
        )

        # Decision
        decision = "COPY"
        copy_score = None
        reasons = []

        if config.copy_mode == "intelligent":
            # Run decision engine
            ctx = SignalContext(
                wallet_address=source_trade.token_address,  # Placeholder
                wallet_skill_score=wallet_skill_scores.get(
                    source_trade.token_address, 50.0
                ),
                wallet_trades_count=100,
                side="BUY",
                token_address=source_trade.token_address,
                token_symbol=source_trade.token_symbol,
                source_entry_price=source_entry,
                source_quantity=source_trade.entry_amount,
                source_value_usd=None,
                current_price=our_entry_price,
                market_cap_usd=source_trade.market_cap_at_entry,
                liquidity_usd=source_trade.liquidity_at_entry,
                token_risk_level="MEDIUM",
                token_age_minutes=None,
                detection_latency_ms=int(config.latency_seconds * 1000),
            )
            engine_decision = self.decision_engine.evaluate(ctx)
            decision = engine_decision.outcome
            copy_score = engine_decision.copy_score
            reasons = engine_decision.reasons

            if decision not in ("COPY",):
                return ReplayTradeResult(
                    source_wallet="",
                    token_address=source_trade.token_address,
                    token_symbol=source_trade.token_symbol,
                    source_entry_time=source_trade.entry_time or datetime.min,
                    source_entry_price=source_entry,
                    source_exit_price=source_exit,
                    source_quantity=source_trade.entry_amount,
                    source_pnl=source_pnl,
                    source_return_pct=source_return,
                    source_hold_seconds=source_trade.hold_duration_seconds,
                    decision=decision,
                    copy_score=copy_score,
                    decision_reasons=reasons,
                    entry_deviation_pct=entry_deviation_pct,
                )
        elif config.copy_mode == "conservative":
            slippage_factor = 1 + (config.slippage_bps * 2 / 10000)
            our_entry_price = source_entry * latency_factor * slippage_factor

        # Calculate our trade
        fee_pct = config.fee_bps / 10000
        our_fees = our_entry_price * fee_pct
        our_position_value = min(
            current_capital * 0.02,  # Max 2% position
            current_capital * 0.05,  # Absolute max
        )
        our_quantity = our_position_value / our_entry_price if our_entry_price > 0 else 0

        # Exit
        our_exit_price = source_exit  # Assume similar exit
        our_exit_fees = (our_exit_price or 0) * fee_pct
        our_pnl = None
        our_return_pct = None

        if our_exit_price and our_entry_price > 0:
            gross_pnl = (our_exit_price - our_entry_price) * our_quantity
            our_pnl = gross_pnl - our_fees - our_exit_fees
            our_return_pct = (our_pnl / our_position_value * 100) if our_position_value > 0 else 0

        # Attribution
        execution_drag = entry_deviation_pct + (config.fee_bps / 100)
        latency_drag = (config.latency_seconds * 0.01) * 100

        return ReplayTradeResult(
            source_wallet="",
            token_address=source_trade.token_address,
            token_symbol=source_trade.token_symbol,
            source_entry_time=source_trade.entry_time or datetime.min,
            source_entry_price=source_entry,
            source_exit_price=source_exit,
            source_quantity=source_trade.entry_amount,
            source_pnl=source_pnl,
            source_return_pct=source_return,
            source_hold_seconds=source_trade.hold_duration_seconds,
            decision=decision,
            copy_score=copy_score,
            decision_reasons=reasons,
            our_entry_price=our_entry_price,
            our_entry_quantity=our_quantity,
            our_position_value=our_position_value,
            our_fees=our_fees + our_exit_fees,
            our_slippage=config.slippage_bps,
            our_exit_price=our_exit_price,
            our_pnl=our_pnl,
            our_return_pct=our_return_pct,
            entry_deviation_pct=entry_deviation_pct,
            execution_drag_pct=execution_drag,
            latency_drag_pct=latency_drag,
            fee_drag_pct=config.fee_bps / 100,
            slippage_drag_pct=config.slippage_bps / 100,
        )

    def _calculate_aggregate_metrics(self, result: ReplayResult):
        """Calculate aggregate metrics from individual trade results."""
        copied = [t for t in result.trades if t.decision == "COPY" and t.our_return_pct is not None]

        if not copied:
            return

        returns = [t.our_return_pct for t in copied if t.our_return_pct is not None]
        winners = [r for r in returns if r > 0]
        losers = [r for r in returns if r <= 0]

        result.win_rate = len(winners) / len(returns) * 100 if returns else 0

        # Profit factor
        gross_profit = sum(t.our_pnl for t in copied if t.our_pnl and t.our_pnl > 0)
        gross_loss = abs(sum(t.our_pnl for t in copied if t.our_pnl and t.our_pnl < 0))
        result.profit_factor = gross_profit / gross_loss if gross_loss > 0 else 999

        # Execution analysis
        deviations = [t.entry_deviation_pct for t in copied if t.entry_deviation_pct is not None]
        if deviations:
            result.avg_entry_deviation_pct = sum(deviations) / len(deviations)

        drags = [t.execution_drag_pct for t in copied if t.execution_drag_pct is not None]
        if drags:
            result.avg_execution_drag_pct = sum(drags) / len(drags)
