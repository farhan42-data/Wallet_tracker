"""Application configuration from environment variables.

All secrets come from environment variables — never from source control.
"""

from __future__ import annotations

from enum import Enum
from typing import Optional

from pydantic import Field
from pydantic_settings import BaseSettings


class Environment(str, Enum):
    DEVELOPMENT = "development"
    STAGING = "staging"
    PRODUCTION = "production"


class TradingMode(str, Enum):
    OFF = "OFF"
    PAPER = "PAPER"
    SHADOW = "SHADOW"
    LIVE = "LIVE"


class Settings(BaseSettings):
    """Central configuration. All values from env vars or .env file."""

    # --- Application ---
    APP_NAME: str = "Wallet Autopilot"
    ENVIRONMENT: Environment = Environment.DEVELOPMENT
    DEBUG: bool = False
    LOG_LEVEL: str = "INFO"
    API_HOST: str = "0.0.0.0"
    API_PORT: int = 8000
    SECRET_KEY: str = "CHANGE-ME-IN-PRODUCTION"
    CORS_ORIGINS: list[str] = ["http://localhost:3000"]

    # --- Database (Supabase PostgreSQL) ---
    DATABASE_URL: str = Field(
        default="postgresql+asyncpg://postgres:postgres@localhost:5432/wallet_autopilot",
        description="Async PostgreSQL connection string",
    )
    DATABASE_POOL_SIZE: int = 20
    DATABASE_MAX_OVERFLOW: int = 10
    DATABASE_ECHO: bool = False

    # --- Supabase ---
    SUPABASE_URL: Optional[str] = None
    SUPABASE_ANON_KEY: Optional[str] = None
    # Service role key: backend/worker only, NEVER exposed to browser
    SUPABASE_SERVICE_ROLE_KEY: Optional[str] = None

    # --- Redis ---
    REDIS_URL: str = "redis://localhost:6379/0"

    # --- Solana RPC ---
    SOLANA_RPC_HTTP_URL: str = "https://api.mainnet-beta.solana.com"
    SOLANA_RPC_WS_URL: str = "wss://api.mainnet-beta.solana.com"
    SOLANA_RPC_COMMITMENT: str = "confirmed"

    # --- Data Provider API Keys ---
    HELIUS_API_KEY: Optional[str] = None
    BIRDEYE_API_KEY: Optional[str] = None

    # --- Trading ---
    TRADING_MODE: TradingMode = TradingMode.OFF
    TRADING_ENABLED: bool = False

    # --- Risk Limits ---
    MAX_POSITION_PCT: float = 2.0  # % of portfolio per position
    MAX_TOKEN_EXPOSURE_PCT: float = 5.0  # % of portfolio per token
    MAX_TOTAL_EXPOSURE_PCT: float = 25.0  # % of portfolio total
    MAX_DAILY_LOSS_PCT: float = 5.0  # % max daily loss
    MAX_SLIPPAGE_BPS: int = 500  # basis points
    MAX_ENTRY_DEVIATION_PCT: float = 5.0  # % max price deviation from source

    # --- Currency conversion ---
    # RiskContext and the risk thresholds are USD-denominated, while the
    # execution ledger is SOL-denominated (§14). Converting between them
    # requires a rate. This is a CONFIGURED REFERENCE RATE, not a live
    # feed — a real price oracle is still an open dependency, and every
    # converted figure should be read with that in mind.
    SOL_USD_REFERENCE_RATE: float = 200.0

    # --- Wallet Intelligence ---
    MIN_WALLET_SKILL_SCORE: float = 60.0
    MIN_COPY_SCORE: float = 70.0
    HISTORICAL_LOOKBACK_DAYS: int = 90

    # --- Execution ---
    EXECUTION_TIMEOUT_SECONDS: int = 30
    CONFIRMATION_TIMEOUT_SECONDS: int = 60
    MAX_RETRIES: int = 3

    # --- Backtest ---
    DEFAULT_INITIAL_CAPITAL: float = 1000.0
    DEFAULT_LATENCY_SECONDS: float = 2.0
    DEFAULT_SLIPPAGE_BPS: int = 100

    model_config = {
        "env_file": ".env",
        "env_file_encoding": "utf-8",
        "case_sensitive": True,
        "extra": "ignore",  # Ignore unknown env vars (e.g. NEXT_PUBLIC_*)
    }


settings = Settings()
