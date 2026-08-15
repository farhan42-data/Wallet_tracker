"""Backtesting models — runs, trades, metrics."""

from __future__ import annotations

from typing import Optional, List, Dict

import uuid
from datetime import datetime
from enum import Enum as PyEnum

from sqlalchemy import (
    String, Float, Integer, DateTime, ForeignKey, Index, Text,
)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class BacktestRun(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A complete backtest run — reproducible by configuration."""

    __tablename__ = "backtest_runs"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Identity & reproduction (§58)
    name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    description: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Configuration
    wallet_addresses: Mapped[list] = mapped_column(JSONB, nullable=False)
    date_range_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    date_range_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    # §14: monetary fields carry their unit in the name. The execution
    # ledger is SOL-denominated; USD is a separate mark-to-market view.
    # These are NEVER silently converted into one another.
    initial_capital_sol: Mapped[float] = mapped_column(Float, nullable=False, default=10.0)
    initial_capital_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    sol_usd_rate_at_run: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Strategy/model versions
    strategy_version: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    model_version: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    # Assumptions
    latency_seconds: Mapped[float] = mapped_column(Float, default=2.0)
    slippage_bps: Mapped[int] = mapped_column(Integer, default=100)
    fee_bps: Mapped[int] = mapped_column(Integer, default=30)

    # Copy mode
    copy_mode: Mapped[str] = mapped_column(String(32), default="intelligent")
    # "perfect", "naive_delayed", "intelligent", "conservative", "adversarial"

    # Full configuration snapshot
    config_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    # Results
    status: Mapped[str] = mapped_column(String(32), default="pending")
    # pending, running, completed, failed

    # Data quality (§57)
    data_quality_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    data_quality_details: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("ix_backtest_runs_user", "user_id", "created_at"),
    )


class BacktestTrade(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Individual trade within a backtest run — source vs replica."""

    __tablename__ = "backtest_trades"

    backtest_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("backtest_runs.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Source side (§52)
    source_wallet_address: Mapped[str] = mapped_column(String(64), nullable=False)
    token_address: Mapped[str] = mapped_column(String(64), nullable=False)
    token_symbol: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    source_entry_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_entry_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    source_exit_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    source_quantity: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    source_position_value: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    source_hold_time_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    source_realized_pnl: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    source_return_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Replication side
    decision: Mapped[str] = mapped_column(String(16), nullable=False)  # COPY/SKIP
    decision_reasons: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    copy_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    detected_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    simulated_entry_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    simulated_entry_quantity: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    simulated_position_value: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    simulated_fees: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    simulated_slippage: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    simulated_exit_price: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    simulated_exit_fees: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    simulated_pnl: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    simulated_return_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Performance attribution (§52)
    entry_deviation_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    execution_drag_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    latency_drag_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    fee_drag_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    slippage_drag_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    selection_effect_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Market context
    market_cap_at_entry: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    liquidity_at_entry: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    __table_args__ = (
        Index("ix_bt_trades_run", "backtest_run_id", "source_entry_time"),
    )


class BacktestMetrics(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Aggregate metrics for a completed backtest run."""

    __tablename__ = "backtest_metrics"

    backtest_run_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("backtest_runs.id", ondelete="CASCADE"),
        unique=True, nullable=False,
    )

    # Counts
    total_source_trades: Mapped[int] = mapped_column(Integer, default=0)
    eligible_trades: Mapped[int] = mapped_column(Integer, default=0)
    copied_trades: Mapped[int] = mapped_column(Integer, default=0)
    skipped_trades: Mapped[int] = mapped_column(Integer, default=0)

    # Capital
    initial_capital: Mapped[float] = mapped_column(Float, nullable=False)
    final_capital: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    net_pnl: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    total_return_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Performance
    win_rate: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    profit_factor: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    expectancy: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    avg_trade_return_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    median_trade_return_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    max_drawdown_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Execution analysis (§54)
    avg_detection_latency_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    avg_slippage_bps: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    avg_entry_deviation_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    avg_execution_drag_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    failed_trade_rate: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Equity curve (stored as JSON array of {timestamp, equity})
    equity_curve: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    drawdown_curve: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    monthly_returns: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("ix_bt_metrics_run", "backtest_run_id"),
    )
