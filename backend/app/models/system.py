"""System configuration, portfolio, and audit models."""

from __future__ import annotations

from typing import Optional, List, Dict

import uuid
from datetime import datetime

from sqlalchemy import (
    String, Float, Integer, Boolean, DateTime, ForeignKey, Index, Text,
)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class StrategyConfig(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Versioned strategy configuration."""

    __tablename__ = "strategy_configs"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    name: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    # Copy behavior
    copy_mode: Mapped[str] = mapped_column(String(32), default="ai_filtered")
    min_wallet_skill_score: Mapped[float] = mapped_column(Float, default=60.0)
    max_entry_deviation_pct: Mapped[float] = mapped_column(Float, default=5.0)
    allowed_risk_levels: Mapped[list] = mapped_column(JSONB, default=["LOW", "MEDIUM"])

    # Full config
    config: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    user = relationship("User", back_populates="strategy_configs")

    __table_args__ = (
        Index("ix_strategy_config_user", "user_id", "is_active"),
    )


class RiskConfig(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Versioned risk configuration."""

    __tablename__ = "risk_configs"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )

    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    max_position_pct: Mapped[float] = mapped_column(Float, default=2.0)
    max_token_exposure_pct: Mapped[float] = mapped_column(Float, default=5.0)
    max_total_exposure_pct: Mapped[float] = mapped_column(Float, default=25.0)
    max_daily_loss_pct: Mapped[float] = mapped_column(Float, default=5.0)
    max_slippage_bps: Mapped[int] = mapped_column(Integer, default=500)

    config: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    user = relationship("User", back_populates="risk_configs")

    __table_args__ = (
        Index("ix_risk_config_user", "user_id", "is_active"),
    )


class PortfolioSnapshot(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Periodic portfolio state snapshots."""

    __tablename__ = "portfolio_snapshots"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    total_equity_usd: Mapped[float] = mapped_column(Float, default=0.0)
    total_exposure_usd: Mapped[float] = mapped_column(Float, default=0.0)
    exposure_pct: Mapped[float] = mapped_column(Float, default=0.0)
    unrealized_pnl_usd: Mapped[float] = mapped_column(Float, default=0.0)
    realized_pnl_usd: Mapped[float] = mapped_column(Float, default=0.0)
    daily_pnl_usd: Mapped[float] = mapped_column(Float, default=0.0)
    drawdown_pct: Mapped[float] = mapped_column(Float, default=0.0)

    open_positions: Mapped[int] = mapped_column(Integer, default=0)
    positions_detail: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("ix_portfolio_snapshots", "user_id", "timestamp"),
    )


class SystemRuntimeState(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Authoritative server-side trading runtime state (§105, §106, §107).

    This is the single source of truth for trading mode and control flags.
    The frontend must never hold its own copy — it reads and writes here.
    One row per user.
    """

    __tablename__ = "system_runtime_state"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"),
        unique=True, nullable=False,
    )

    # Trading mode: OFF / PAPER / SHADOW / LIVE
    trading_mode: Mapped[str] = mapped_column(String(16), default="OFF", nullable=False)

    # Control flags
    is_paused: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    emergency_stop_active: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    emergency_stopped_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    emergency_stop_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Audit of last mode change
    last_mode_change_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    previous_trading_mode: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)

    __table_args__ = (
        Index("ix_runtime_state_user", "user_id"),
    )


class SystemEvent(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Operator log — system events for debugging."""

    __tablename__ = "system_events"

    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), default="INFO")
    source: Mapped[str] = mapped_column(String(64), nullable=False)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("ix_system_events_time", "created_at"),
        Index("ix_system_events_type", "event_type"),
    )


class AuditLog(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Immutable audit trail for all state-changing actions."""

    __tablename__ = "audit_logs"

    user_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id"), nullable=True,
    )
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_type: Mapped[str] = mapped_column(String(64), nullable=False)
    entity_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    details: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    ip_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    __table_args__ = (
        Index("ix_audit_logs_user", "user_id", "created_at"),
        Index("ix_audit_logs_action", "action", "created_at"),
    )
