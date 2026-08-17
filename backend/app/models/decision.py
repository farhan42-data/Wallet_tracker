"""Signal, decision, and risk event models."""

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


class DecisionOutcome(str, PyEnum):
    COPY = "COPY"
    SKIP = "SKIP"
    WATCH = "WATCH"
    DELAY = "DELAY"


class RiskVerdict(str, PyEnum):
    APPROVE = "APPROVE"
    REJECT = "REJECT"


class Signal(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A detected wallet event that triggers analysis."""

    __tablename__ = "signals"

    # Canonical id for the processing run that produced this record
    # (G2-B Gate L). Distinct from the Solana signature and from this
    # row's own primary key.
    correlation_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True
    )

    wallet_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tracked_wallets.id", ondelete="CASCADE"),
        nullable=False,
    )
    wallet_address: Mapped[str] = mapped_column(String(64), nullable=False)

    # Source transaction
    transaction_signature: Mapped[str] = mapped_column(String(128), nullable=False)
    detected_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    source_block_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    detection_latency_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Token
    token_address: Mapped[str] = mapped_column(String(64), nullable=False)
    token_symbol: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    side: Mapped[str] = mapped_column(String(8), nullable=False)  # BUY/SELL

    # Source entry
    source_entry_price_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    source_entry_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    source_quantity: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    source_value_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Current executable
    current_price_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    entry_deviation_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Market context
    market_cap_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    liquidity_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Idempotency
    idempotency_key: Mapped[str] = mapped_column(String(256), unique=True, nullable=False)

    # Status
    processed: Mapped[bool] = mapped_column(default=False)

    __table_args__ = (
        Index("ix_signals_wallet_time", "wallet_id", "detected_at"),
        Index("ix_signals_token", "token_address"),
        Index("ix_signals_idempotency", "idempotency_key"),
    )


class Decision(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Copy/Skip decision record with reasons."""

    __tablename__ = "decisions"

    # Canonical id for the processing run that produced this record
    # (G2-B Gate L). Distinct from the Solana signature and from this
    # row's own primary key.
    correlation_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True
    )

    signal_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("signals.id", ondelete="CASCADE"),
        nullable=False,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    wallet_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tracked_wallets.id", ondelete="CASCADE"),
        nullable=False,
    )

    # Decision
    outcome: Mapped[DecisionOutcome] = mapped_column(
        Enum(DecisionOutcome, name="decision_outcome"), nullable=False,
    )
    copy_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Score components
    wallet_skill_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    setup_similarity_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    entry_timing_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    price_deviation_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    liquidity_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    token_risk_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Reasons
    reasons: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)

    # Risk verdict
    risk_verdict: Mapped[Optional[RiskVerdict]] = mapped_column(
        Enum(RiskVerdict, name="risk_verdict"), nullable=True,
    )
    risk_reasons: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)

    # Configuration at decision time
    strategy_config_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("strategy_configs.id"), nullable=True,
    )
    risk_config_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("risk_configs.id"), nullable=True,
    )

    decision_latency_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    __table_args__ = (
        Index("ix_decisions_user_time", "user_id", "created_at"),
        Index("ix_decisions_outcome", "outcome"),
    )


class RiskEvent(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Risk engine events: vetoes, limit breaches, alerts."""

    __tablename__ = "risk_events"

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
    event_type: Mapped[str] = mapped_column(String(64), nullable=False)
    severity: Mapped[str] = mapped_column(String(16), nullable=False)  # INFO/WARNING/CRITICAL
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    # Related entities
    decision_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("decisions.id"), nullable=True,
    )
    position_id: Mapped[Optional[uuid.UUID]] = mapped_column(UUID(as_uuid=True), nullable=True)

    resolved: Mapped[bool] = mapped_column(default=False)

    __table_args__ = (
        Index("ix_risk_events_user_time", "user_id", "created_at"),
        Index("ix_risk_events_severity", "severity"),
    )
