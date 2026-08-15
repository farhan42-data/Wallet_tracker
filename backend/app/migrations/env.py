"""Alembic migration environment configuration."""

from __future__ import annotations

import asyncio
import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import create_async_engine, async_engine_from_config

from app.models.base import Base
# Import all models so they're registered with Base.metadata
from app.models.user import User  # noqa: F401
from app.models.wallet import TrackedWallet, WalletProfile, WalletMetrics  # noqa: F401
from app.models.transaction import WalletTransaction, WalletTrade  # noqa: F401
from app.models.token import Token, TokenMarketSnapshot  # noqa: F401
from app.models.decision import Signal, Decision, RiskEvent  # noqa: F401
from app.models.position import (  # noqa: F401
    SourceWalletPosition, UserPosition, PositionEvent,
    TradeIntent, Execution,
)
from app.models.backtest import BacktestRun, BacktestTrade, BacktestMetrics  # noqa: F401
from app.models.system import (  # noqa: F401
    StrategyConfig, RiskConfig, PortfolioSnapshot,
    SystemEvent, AuditLog,
)

config = context.config

# Get DATABASE_URL from environment (bypass configparser interpolation
# which chokes on percent-encoded passwords).
_database_url = os.getenv("DATABASE_URL")

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _get_url() -> str:
    """Return the database URL, preferring the env var."""
    return _database_url or config.get_main_option("sqlalchemy.url")


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    context.configure(
        url=_get_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    """Run migrations in 'online' mode with async engine."""
    url = _get_url()
    if _database_url:
        # Build engine directly from URL to avoid configparser % issues
        connectable = create_async_engine(url, poolclass=pool.NullPool)
    else:
        connectable = async_engine_from_config(
            config.get_section(config.config_ini_section, {}),
            prefix="sqlalchemy.",
            poolclass=pool.NullPool,
        )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
