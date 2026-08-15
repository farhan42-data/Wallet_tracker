"""User model."""

from __future__ import annotations

from typing import Optional, List, Dict

import uuid

from sqlalchemy import String, Boolean
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class User(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    __tablename__ = "users"

    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    hashed_password: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # Supabase auth UID for SSO integration
    supabase_uid: Mapped[Optional[str]] = mapped_column(String(255), unique=True, nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)

    # The user's own execution wallet (public address only)
    execution_wallet_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    # Relationships
    tracked_wallets = relationship("TrackedWallet", back_populates="user", lazy="selectin")
    strategy_configs = relationship("StrategyConfig", back_populates="user", lazy="selectin")
    risk_configs = relationship("RiskConfig", back_populates="user", lazy="selectin")
