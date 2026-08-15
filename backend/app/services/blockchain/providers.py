"""Provider abstractions per §65 — swap implementations without coupling.

Each provider is an abstract interface. Implementations can be swapped
without changing the rest of the system.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Optional


# ── Data Transfer Objects ───────────────────────────────────────────


@dataclass
class ParsedTransaction:
    """Normalized transaction from any blockchain data provider."""
    signature: str
    slot: int
    block_time: datetime
    success: bool
    fee_sol: float

    # Classification
    transaction_type: str  # SWAP, TRANSFER, etc.
    is_swap: bool = False

    # Swap details
    token_in_address: str | None = None
    token_in_symbol: str | None = None
    token_in_amount: float | None = None
    token_out_address: str | None = None
    token_out_symbol: str | None = None
    token_out_amount: float | None = None

    # Value
    value_sol: float | None = None
    value_usd: float | None = None

    # Program
    program_id: str | None = None
    dex: str | None = None
    pool_address: str | None = None

    # Raw
    raw_data: dict | None = None


@dataclass
class TokenInfo:
    """Token metadata from any provider."""
    address: str
    symbol: str | None = None
    name: str | None = None
    decimals: int | None = None
    is_pump_fun: bool = False
    deployer_address: str | None = None
    created_at: datetime | None = None
    has_mint_authority: bool | None = None
    has_freeze_authority: bool | None = None
    metadata_uri: str | None = None


@dataclass
class MarketData:
    """Point-in-time market data."""
    token_address: str
    timestamp: datetime
    price_usd: float | None = None
    price_sol: float | None = None
    market_cap_usd: float | None = None
    liquidity_usd: float | None = None
    volume_24h_usd: float | None = None
    holder_count: int | None = None
    top_10_holder_pct: float | None = None
    data_source: str | None = None


@dataclass
class PoolState:
    """DEX pool state."""
    pool_address: str
    token_address: str
    reserve_sol: float
    reserve_token: float
    price_sol: float
    liquidity_usd: float | None = None


# ── Provider Interfaces ─────────────────────────────────────────────


class BlockchainDataProvider(ABC):
    """Abstraction for blockchain transaction data."""

    @abstractmethod
    async def get_wallet_transactions(
        self,
        wallet_address: str,
        before_signature: str | None = None,
        limit: int = 100,
    ) -> list[ParsedTransaction]:
        """Fetch parsed transactions for a wallet."""
        ...

    @abstractmethod
    async def get_transaction(self, signature: str) -> ParsedTransaction | None:
        """Fetch and parse a single transaction."""
        ...

    @abstractmethod
    async def validate_address(self, address: str) -> bool:
        """Check if a Solana address is valid."""
        ...

    @abstractmethod
    async def get_wallet_token_balances(self, wallet_address: str) -> dict[str, float]:
        """Get current token balances for a wallet."""
        ...


class MarketDataProvider(ABC):
    """Abstraction for token market data."""

    @abstractmethod
    async def get_token_price(self, token_address: str) -> MarketData | None:
        """Get current market data for a token."""
        ...

    @abstractmethod
    async def get_token_ohlcv(
        self,
        token_address: str,
        interval: str,
        start: datetime,
        end: datetime,
    ) -> list[dict]:
        """Get historical OHLCV data."""
        ...

    @abstractmethod
    async def get_pool_state(self, pool_address: str) -> PoolState | None:
        """Get current pool/liquidity state."""
        ...


class TokenMetadataProvider(ABC):
    """Abstraction for token metadata."""

    @abstractmethod
    async def get_token_info(self, token_address: str) -> TokenInfo | None:
        """Get token metadata."""
        ...

    @abstractmethod
    async def get_token_risk_signals(self, token_address: str) -> dict:
        """Get risk-relevant signals for a token."""
        ...


class ExecutionProvider(ABC):
    """Abstraction for transaction execution."""

    @abstractmethod
    async def build_swap_transaction(
        self,
        wallet_address: str,
        token_in: str,
        token_out: str,
        amount: float,
        slippage_bps: int,
    ) -> dict:
        """Build an unsigned swap transaction."""
        ...

    @abstractmethod
    async def simulate_transaction(self, transaction: bytes) -> dict:
        """Simulate a transaction before submission."""
        ...

    @abstractmethod
    async def submit_transaction(self, signed_transaction: bytes) -> str:
        """Submit a signed transaction and return signature."""
        ...

    @abstractmethod
    async def get_transaction_status(self, signature: str) -> dict:
        """Check confirmation status of a transaction."""
        ...


class WalletSigner(ABC):
    """Abstraction for transaction signing.

    In browser mode: Phantom wallet adapter handles this client-side.
    In automation mode: isolated signing service with hot wallet.
    """

    @abstractmethod
    async def sign_transaction(self, transaction: bytes) -> bytes:
        """Sign a transaction. Implementation depends on deployment mode."""
        ...

    @abstractmethod
    async def get_public_key(self) -> str:
        """Get the signer's public key."""
        ...
