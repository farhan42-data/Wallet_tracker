"""Tracked wallet models — profiles, metrics, behavioral DNA."""

from __future__ import annotations

from typing import Optional, List, Dict

import uuid
from datetime import datetime
from enum import Enum as PyEnum

from sqlalchemy import (
    String, Float, Integer, Boolean, Text, DateTime, Enum, ForeignKey, Index,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class WalletStatus(str, PyEnum):
    MONITORING = "MONITORING"
    PAPER = "PAPER"
    LIVE = "LIVE"
    DISABLED = "DISABLED"
    INGESTING = "INGESTING"
    ERROR = "ERROR"


class TrackedWallet(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A public wallet the user wants to observe/copy."""

    __tablename__ = "tracked_wallets"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    address: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    #: Which chain this address lives on.
    #:
    #: Not cosmetic. The EVM listener derives a log filter from an
    #: address, and a base58 address yields a well-formed topic made of
    #: nonsense — accepted by the node, matching nothing, forever, with
    #: the listener reporting CONNECTED throughout. This column is what
    #: stops a wallet being subscribed on a chain it does not exist on.
    chain: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default="SOLANA",
    )
    label: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    status: Mapped[WalletStatus] = mapped_column(
        Enum(WalletStatus, name="wallet_status"),
        default=WalletStatus.MONITORING,
        nullable=False,
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    # Ingestion progress
    # Provenance (G1 §4). Fixtures seeded for tests are not evidence and
    # must never inflate a research sample. NULL means "never classified"
    # and is resolved structurally at read time.
    wallet_type: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # Last ingestion failure, so the UI can show FAILED with a reason
    # instead of an ambiguous "not running".
    last_ingestion_error: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    # Resumable ingestion state (G2 §4). `ingestion_cursor` is the Helius
    # `before` signature after the last successfully persisted page, so an
    # interrupted run continues from there instead of restarting at zero.
    # `history_complete` is only true once pagination genuinely exhausted —
    # hitting the max_transactions cap is NOT completion.
    ingestion_cursor: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    history_complete: Mapped[bool] = mapped_column(Boolean, default=False)
    ingestion_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    ingestion_completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    history_ingested: Mapped[bool] = mapped_column(Boolean, default=False)
    last_ingestion_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    oldest_transaction_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    newest_transaction_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    total_transactions: Mapped[int] = mapped_column(Integer, default=0)

    # Relationships
    user = relationship("User", back_populates="tracked_wallets")
    # passive_deletes lets PostgreSQL's ON DELETE CASCADE do the work.
    # Without it SQLAlchemy tries to de-associate children by setting
    # wallet_id = NULL, which violates their NOT NULL constraint and makes
    # deleting a wallet fail outright.
    profile = relationship(
        "WalletProfile", back_populates="wallet", uselist=False,
        lazy="selectin", cascade="all, delete", passive_deletes=True,
    )
    metrics = relationship(
        "WalletMetrics", back_populates="wallet", uselist=False,
        lazy="selectin", cascade="all, delete", passive_deletes=True,
    )

    __table_args__ = (
        UniqueConstraint("user_id", "address", name="uq_user_wallet"),
        Index("ix_tracked_wallets_user_status", "user_id", "status"),
    )


class WalletProfile(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Behavioral DNA / strategy fingerprint for a wallet."""

    __tablename__ = "wallet_profiles"

    wallet_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tracked_wallets.id", ondelete="CASCADE"),
        unique=True, nullable=False,
    )

    # Entry behavior
    typical_entry_mcap_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    typical_entry_liquidity_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    typical_token_age_minutes: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    avg_position_size_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Holding behavior
    median_hold_duration_seconds: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    scales_in: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    scales_out: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)

    # Exit behavior
    avg_partial_exit_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    avg_exit_count_per_trade: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Classification
    strategy_tags: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    # e.g. {"sniper": 0.8, "momentum": 0.6, "degen": 0.3}

    # Full behavioral DNA vector
    behavioral_dna: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    wallet = relationship("TrackedWallet", back_populates="profile")


class WalletMetrics(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Quantitative performance metrics for a wallet."""

    __tablename__ = "wallet_metrics"

    wallet_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tracked_wallets.id", ondelete="CASCADE"),
        unique=True, nullable=False,
    )

    # Core performance
    total_trades: Mapped[int] = mapped_column(Integer, default=0)
    winning_trades: Mapped[int] = mapped_column(Integer, default=0)
    losing_trades: Mapped[int] = mapped_column(Integer, default=0)
    win_rate: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # P&L
    total_pnl_sol: Mapped[float] = mapped_column(Float, default=0.0)
    total_pnl_usd: Mapped[float] = mapped_column(Float, default=0.0)
    avg_trade_pnl_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    median_trade_pnl_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    avg_win_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    avg_loss_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Risk-adjusted
    expectancy: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    profit_factor: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    max_drawdown_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Consistency
    consistency_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    outlier_dependence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    temporal_stability: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Composite
    skill_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Period tracking
    period_start: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    period_end: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    wallet = relationship("TrackedWallet", back_populates="metrics")


class WalletScoreSnapshot(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Point-in-time intelligent score for a wallet (§7, §21, §24).

    One row per scoring run. Keeping snapshots (rather than overwriting)
    makes score evolution auditable and lets walk-forward experiments be
    reproduced against exactly what was known at the time.
    """

    __tablename__ = "wallet_score_snapshots"

    wallet_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tracked_wallets.id", ondelete="CASCADE"),
        nullable=False,
    )
    wallet_address: Mapped[str] = mapped_column(String(64), nullable=False)

    # The instant this score describes. Nothing after it informed the score.
    as_of: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    overall_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    long_term_skill: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    recent_form: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    setup_score: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    skill_trend: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)

    recent_confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    long_term_confidence: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    completed_trades: Mapped[int] = mapped_column(Integer, default=0)
    open_positions: Mapped[int] = mapped_column(Integer, default=0)
    closed_ratio: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    outlier_penalty: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    survivorship_penalty: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    trend_adjustment: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Per-horizon ladder (§21) and full detail for auditing.
    horizon_ladder: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    detail: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    scoring_weights: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    reasons: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    warnings: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("ix_wallet_scores_wallet_time", "wallet_id", "as_of"),
    )


class ResearchExperiment(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Research log entry (§24). One row per scoring/backtest experiment."""

    __tablename__ = "research_experiments"

    experiment_key: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    hypothesis: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    wallet_cohort: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    date_range_start: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    date_range_end: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )

    features: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    scoring_weights: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    strategy_version: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    execution_assumptions: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    in_sample_result: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    out_of_sample_result: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    conclusion: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    __table_args__ = (
        Index("ix_research_experiments_key", "experiment_key", "created_at"),
    )
