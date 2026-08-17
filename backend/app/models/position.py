"""Position, trade intent, and execution models."""

from __future__ import annotations

from typing import Optional, List, Dict

import uuid
from datetime import datetime
from enum import Enum as PyEnum

from sqlalchemy import (
    String, Float, Integer, DateTime, Enum, ForeignKey, Index, Text,
)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class ExecutionState(str, PyEnum):
    """§20 — Execution state machine."""
    DETECTED = "DETECTED"
    ANALYZING = "ANALYZING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    SUBMITTING = "SUBMITTING"
    SUBMITTED = "SUBMITTED"
    CONFIRMING = "CONFIRMING"
    CONFIRMED = "CONFIRMED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


class PositionAction(str, PyEnum):
    HOLD = "HOLD"
    PARTIAL_EXIT = "PARTIAL_EXIT"
    FULL_EXIT = "FULL_EXIT"
    EMERGENCY_EXIT = "EMERGENCY_EXIT"


class SourceWalletPosition(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Tracks the source wallet's position in a token."""

    __tablename__ = "source_wallet_positions"

    wallet_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tracked_wallets.id", ondelete="CASCADE"),
        nullable=False,
    )
    wallet_address: Mapped[str] = mapped_column(String(64), nullable=False)
    token_address: Mapped[str] = mapped_column(String(64), nullable=False)
    token_symbol: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    # Position state
    is_open: Mapped[bool] = mapped_column(default=True)
    quantity: Mapped[float] = mapped_column(Float, default=0.0)
    avg_entry_price_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    avg_entry_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    total_entry_value_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    entry_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    exit_time: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Realized P&L
    realized_pnl_usd: Mapped[float] = mapped_column(Float, default=0.0)
    realized_pnl_sol: Mapped[float] = mapped_column(Float, default=0.0)

    # Partial exits
    partial_exits: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("ix_src_pos_wallet_token", "wallet_id", "token_address"),
        Index("ix_src_pos_open", "wallet_id", "is_open"),
    )


class UserPosition(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """User's position created by copying a source wallet trade."""

    __tablename__ = "user_positions"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    decision_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("decisions.id"), nullable=True,
    )
    source_position_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("source_wallet_positions.id"), nullable=True,
    )

    # Token
    token_address: Mapped[str] = mapped_column(String(64), nullable=False)
    token_symbol: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    # Position state
    is_open: Mapped[bool] = mapped_column(default=True)
    state: Mapped[ExecutionState] = mapped_column(
        Enum(ExecutionState, name="execution_state"),
        default=ExecutionState.DETECTED,
    )

    # Entry
    entry_price_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    entry_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    entry_amount: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    entry_value_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    entry_value_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    entry_time: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    entry_slippage_bps: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Exit
    exit_price_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    exit_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    exit_amount: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    exit_value_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    exit_time: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # P&L
    realized_pnl_usd: Mapped[float] = mapped_column(Float, default=0.0)
    realized_pnl_sol: Mapped[float] = mapped_column(Float, default=0.0)
    unrealized_pnl_usd: Mapped[float] = mapped_column(Float, default=0.0)
    return_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Execution analysis
    detection_latency_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    execution_latency_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    total_fees_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    execution_drag_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Trading mode
    is_paper: Mapped[bool] = mapped_column(default=True)

    # Partial exits
    partial_exits: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("ix_user_pos_user_open", "user_id", "is_open"),
        Index("ix_user_pos_token", "user_id", "token_address"),
    )


class PositionEvent(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Events in a position's lifecycle."""

    __tablename__ = "position_events"

    position_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("user_positions.id", ondelete="CASCADE"),
        nullable=False,
    )
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    state_before: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    state_after: Mapped[str] = mapped_column(String(32), nullable=False)
    details: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("ix_pos_events_position", "position_id", "created_at"),
    )


class TradeIntent(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A validated intent to trade — idempotency boundary for execution."""

    __tablename__ = "trade_intents"

    # Canonical id for the processing run that produced this record
    # (G2-B Gate L). Distinct from the Solana signature and from this
    # row's own primary key.
    correlation_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    decision_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("decisions.id", ondelete="CASCADE"),
        nullable=False,
    )
    position_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("user_positions.id"), nullable=True,
    )

    # Intent identity
    idempotency_key: Mapped[str] = mapped_column(String(256), unique=True, nullable=False)

    # What to do
    side: Mapped[str] = mapped_column(String(8), nullable=False)  # BUY/SELL
    token_address: Mapped[str] = mapped_column(String(64), nullable=False)
    amount_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    amount_token: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    max_slippage_bps: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # State
    state: Mapped[ExecutionState] = mapped_column(
        Enum(ExecutionState, name="execution_state", create_type=False),
        default=ExecutionState.APPROVED,
    )
    is_stale: Mapped[bool] = mapped_column(default=False)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_trade_intents_user", "user_id", "created_at"),
        Index("ix_trade_intents_state", "state"),
    )


class Execution(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Record of an attempted transaction execution."""

    __tablename__ = "executions"

    trade_intent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("trade_intents.id", ondelete="CASCADE"),
        nullable=False,
    )
    position_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("user_positions.id"), nullable=True,
    )

    # Transaction
    transaction_signature: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    state: Mapped[ExecutionState] = mapped_column(
        Enum(ExecutionState, name="execution_state", create_type=False),
        default=ExecutionState.SUBMITTING,
    )

    # Result
    success: Mapped[Optional[bool]] = mapped_column(default=None, nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    fee_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    slippage_bps: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    executed_price_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    executed_amount: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Timing
    submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    confirmed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Simulation result (pre-execution check)
    simulation_result: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("ix_executions_intent", "trade_intent_id"),
        Index("ix_executions_sig", "transaction_signature"),
    )


class PaperOrder(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A simulated order (§7). No key, no signing, no broadcast.

    Every monetary field names its unit (§14). The execution ledger is
    SOL-denominated; USD is a separate mark-to-market view.
    """

    __tablename__ = "paper_orders"

    # Canonical id for the processing run that produced this record
    # (G2-B Gate L). Distinct from the Solana signature and from this
    # row's own primary key.
    correlation_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    decision_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("decisions.id"), nullable=True
    )
    trade_intent_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("trade_intents.id"), nullable=True
    )
    position_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("paper_positions.id"), nullable=True
    )

    # Idempotency: one order per (source signature, side) — a replayed
    # blockchain event must never create a second fill (§46, §67G).
    idempotency_key: Mapped[str] = mapped_column(String(256), unique=True, nullable=False)

    source_signature: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    source_wallet_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    token_address: Mapped[str] = mapped_column(String(64), nullable=False)
    token_symbol: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    side: Mapped[str] = mapped_column(String(8), nullable=False)  # BUY / SELL

    requested_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    observed_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    fill_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    quantity: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    notional_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    fees_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    slippage_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    price_quality: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="FILLED")
    rejected_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    strategy_version: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    detection_latency_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    __table_args__ = (
        Index("ix_paper_orders_user_time", "user_id", "created_at"),
        Index("ix_paper_orders_token", "token_address"),
    )


class PaperPosition(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A simulated position tracked to exit (§7, §34)."""

    __tablename__ = "paper_positions"

    # Canonical id for the processing run that produced this record
    # (G2-B Gate L). Distinct from the Solana signature and from this
    # row's own primary key.
    correlation_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    source_wallet_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    token_address: Mapped[str] = mapped_column(String(64), nullable=False)
    token_symbol: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    is_open: Mapped[bool] = mapped_column(default=True)

    entry_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    entry_price_sol: Mapped[float] = mapped_column(Float, nullable=False)
    quantity: Mapped[float] = mapped_column(Float, nullable=False)
    notional_sol: Mapped[float] = mapped_column(Float, nullable=False)
    entry_fees_sol: Mapped[float] = mapped_column(Float, default=0.0)

    exit_time: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    exit_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    exit_fees_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    exit_reason: Mapped[Optional[str]] = mapped_column(String(48), nullable=True)

    realized_pnl_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    return_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    hold_duration_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Mark-to-market. UNKNOWN when no reliable price exists — never 0 (§66).
    mark_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    mark_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    unrealized_pnl_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    mark_quality: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)

    strategy_version: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    wallet_score_at_entry: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    decision_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("ix_paper_pos_user_open", "user_id", "is_open"),
        Index("ix_paper_pos_token", "token_address", "is_open"),
    )
