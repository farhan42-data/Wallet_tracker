"""Token and market snapshot models."""

from __future__ import annotations

from typing import Optional, List, Dict

import uuid
from datetime import datetime
from enum import Enum as PyEnum

from sqlalchemy import (
    String, Float, Integer, BigInteger, Boolean, DateTime, Enum, Index,
)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class TokenRiskLevel(str, PyEnum):
    LOW = "LOW"
    MEDIUM = "MEDIUM"
    HIGH = "HIGH"
    UNKNOWN = "UNKNOWN"


class Token(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Token metadata and risk assessment."""

    __tablename__ = "tokens"

    address: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    symbol: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    decimals: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Origin
    is_pump_fun: Mapped[bool] = mapped_column(Boolean, default=False)
    deployer_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at_slot: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    created_at_time: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Current state
    current_price_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    current_market_cap_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    current_liquidity_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Authorities
    has_mint_authority: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    has_freeze_authority: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)

    # Risk
    risk_level: Mapped[TokenRiskLevel] = mapped_column(
        Enum(TokenRiskLevel, name="token_risk_level"),
        default=TokenRiskLevel.UNKNOWN,
    )
    risk_signals: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    # Metadata
    metadata_uri: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    last_updated: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        Index("ix_tokens_address", "address"),
        Index("ix_tokens_symbol", "symbol"),
        Index("ix_tokens_risk", "risk_level"),
    )


class TokenMarketSnapshot(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Point-in-time market data for a token."""

    __tablename__ = "token_market_snapshots"

    token_address: Mapped[str] = mapped_column(String(64), nullable=False)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)

    price_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    market_cap_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    liquidity_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    volume_24h_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Pool state
    pool_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    pool_reserve_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    pool_reserve_token: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Holder info
    holder_count: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    top_10_holder_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Data quality
    data_source: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    __table_args__ = (
        Index("ix_token_snapshots_addr_time", "token_address", "timestamp"),
    )
