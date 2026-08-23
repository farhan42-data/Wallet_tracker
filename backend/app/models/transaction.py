"""Wallet transaction and reconstructed trade models."""

from __future__ import annotations

from typing import Optional, List, Dict

import uuid
from datetime import datetime
from enum import Enum as PyEnum

from sqlalchemy import (
    String, Float, Integer, BigInteger, Text, DateTime, Enum, ForeignKey, Index,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class TransactionType(str, PyEnum):
    SWAP = "SWAP"
    TRANSFER = "TRANSFER"
    LIQUIDITY_ADD = "LIQUIDITY_ADD"
    LIQUIDITY_REMOVE = "LIQUIDITY_REMOVE"
    STAKE = "STAKE"
    UNSTAKE = "UNSTAKE"
    AIRDROP = "AIRDROP"
    NFT = "NFT"
    CONTRACT_INTERACTION = "CONTRACT_INTERACTION"
    FUNDING = "FUNDING"
    UNKNOWN = "UNKNOWN"


class TradeSide(str, PyEnum):
    BUY = "BUY"
    SELL = "SELL"


class DataQuality(str, PyEnum):
    EXACT = "EXACT"
    ESTIMATED = "ESTIMATED"
    MISSING = "MISSING"


class WalletTransaction(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Raw normalized blockchain transaction for a tracked wallet."""

    __tablename__ = "wallet_transactions"

    wallet_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tracked_wallets.id", ondelete="CASCADE"),
        nullable=False,
    )
    wallet_address: Mapped[str] = mapped_column(String(64), nullable=False)

    # Blockchain identity
    # NOT globally unique. One chain transaction can involve several
    # tracked wallets — routine on pump.fun — and a global UNIQUE meant the
    # second wallet's observation was rejected as a duplicate, silently
    # destroying its attribution. Identity is the OBSERVATION:
    # (wallet_id, signature). See ix_wallet_tx_wallet_signature below.
    signature: Mapped[str] = mapped_column(String(128), nullable=False)
    slot: Mapped[int] = mapped_column(BigInteger, nullable=False)
    block_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    instruction_index: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Classification
    transaction_type: Mapped[TransactionType] = mapped_column(
        Enum(TransactionType, name="transaction_type"),
        default=TransactionType.UNKNOWN,
    )
    is_swap: Mapped[bool] = mapped_column(default=False)

    # Token details
    token_in_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    token_in_symbol: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    token_in_amount: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    token_out_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    token_out_symbol: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    token_out_amount: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Value
    value_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    value_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # DEX / Program
    program_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    dex: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    pool_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    # Status
    success: Mapped[bool] = mapped_column(default=True)
    fee_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Raw evidence
    raw_data: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        # The observation identity, and the ON CONFLICT target for every
        # writer of this table.
        UniqueConstraint(
            "wallet_id", "signature", name="uq_wallet_tx_wallet_signature",
        ),
        Index("ix_wallet_tx_wallet_time", "wallet_id", "block_time"),
        # Still indexed on its own: "which wallets were in this
        # transaction?" is now a real question with more than one answer.
        Index("ix_wallet_tx_signature", "signature"),
        Index("ix_wallet_tx_wallet_type", "wallet_id", "transaction_type"),
        Index("ix_wallet_tx_token_out", "token_out_address", "block_time"),
    )


class WalletTrade(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Reconstructed trade from one or more swap transactions.

    A trade represents a complete position: entry → (optional partials) → exit.
    """

    __tablename__ = "wallet_trades"

    wallet_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tracked_wallets.id", ondelete="CASCADE"),
        nullable=False,
    )
    wallet_address: Mapped[str] = mapped_column(String(64), nullable=False)

    # Token
    token_address: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    token_symbol: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    # Entry
    side: Mapped[TradeSide] = mapped_column(Enum(TradeSide, name="trade_side"), nullable=False)
    entry_signature: Mapped[str] = mapped_column(String(128), nullable=False)
    entry_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    entry_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    entry_price_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    entry_amount: Mapped[float] = mapped_column(Float, nullable=False)
    entry_value_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    entry_value_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Exit (filled when position is closed)
    exit_signature: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    exit_time: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    exit_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    exit_price_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    exit_amount: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    exit_value_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    exit_value_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # P&L
    realized_pnl_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    realized_pnl_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    return_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Timing
    hold_duration_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Market context at entry
    market_cap_at_entry: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    liquidity_at_entry: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    token_age_minutes_at_entry: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Partial exits
    partial_exits: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)
    exit_count: Mapped[int] = mapped_column(Integer, default=0)

    # Data quality
    price_data_quality: Mapped[DataQuality] = mapped_column(
        Enum(DataQuality, name="data_quality"),
        default=DataQuality.EXACT,
    )

    # Status
    is_open: Mapped[bool] = mapped_column(default=True)

    __table_args__ = (
        Index("ix_wallet_trades_wallet_time", "wallet_id", "entry_time"),
        Index("ix_wallet_trades_token_time", "token_address", "entry_time"),
        Index("ix_wallet_trades_wallet_open", "wallet_id", "is_open"),
    )
