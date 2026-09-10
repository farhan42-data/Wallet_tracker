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
    """One transaction, as any chain's provider reports it.

    THE FIELD NAMES ARE SOLANA'S, AND THAT IS DELIBERATE FOR NOW.

    This class called itself "normalized" while naming its fields
    `signature`, `slot`, `fee_sol` and `program_id` — Solana vocabulary
    throughout. It had one implementation, and an abstraction with one
    implementation is shaped around that implementation.

    Phase 0 of the Robinhood Chain migration adds the neutral vocabulary
    as READ-ONLY properties below rather than renaming the fields. The
    direction matters:

      * renaming would break every construction site, six of which are
        in tests, and the gate for this phase is that all 2,168 tests
        pass UNCHANGED. A phase that edits tests to make itself pass has
        proved nothing.
      * a rename is also a 1,373-site change across money-handling code
        for zero behaviour change, which would bury the real work where
        no reviewer could find it.

    So new code reads `tx_id`, `block_number`, `fee_native` and
    `value_native`; old code keeps reading `signature`, `slot`,
    `fee_sol` and `value_sol`; and both see the same value. The fields
    can be renamed later, alone, mechanically, with tests green either
    side.

    UNITS. `fee_sol` and `value_sol` are floats in NATIVE UNITS — 0.5
    means half a SOL, never 500000000 lamports. That is the property
    which lets sizing, risk and P&L port between chains untouched: a
    float in native units is decimals-agnostic, so 0.5 ETH behaves
    identically. Only the seven files that convert raw integers at the
    provider boundary care that SOL has 9 decimals and ETH has 18.
    """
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

    # ── Chain-neutral vocabulary ────────────────────────────────────
    #
    # Read-only aliases, so existing constructors are untouched. Each
    # names the same value in words that are true on any chain.

    @property
    def tx_id(self) -> str:
        """Solana calls this a signature; EVM calls it a transaction hash."""
        return self.signature

    @property
    def block_number(self) -> int:
        """Solana calls this a slot; EVM calls it a block number."""
        return self.slot

    @property
    def fee_native(self) -> float:
        """Fee in the chain's native asset. Float, native units."""
        return self.fee_sol

    @property
    def value_native(self) -> float | None:
        """Trade value in the chain's native asset. Float, native units."""
        return self.value_sol

    @property
    def venue(self) -> str | None:
        """Where it traded. `dex` on Solana; a router or pool on EVM."""
        return self.dex

    @property
    def contract_address(self) -> str | None:
        """Solana calls this a program id; EVM calls it a contract."""
        return self.program_id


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
    async def get_transaction(
        self,
        signature: str,
        wallet_address: str | None = None,
    ) -> ParsedTransaction | None:
        """Fetch and parse a single transaction.

        `wallet_address` is not optional in spirit — WITHOUT IT NO
        IMPLEMENTATION CAN CLASSIFY A SWAP. Both chains compute net asset
        flows from the perspective of one wallet, so "was this a buy or a
        sell" is not a question about a transaction, it is a question
        about a transaction AND a party to it.

        It was absent from this interface entirely, which meant a caller
        holding the abstract type could not ask the question the
        interface exists to answer, and each implementation grew its own
        out-of-band way to pass the wallet. On Solana that took the shape
        of fetching first and re-parsing afterwards — and the durable
        inbox once forgot the second step, so every real swap was
        classified AMBIGUOUS and the copy loop could not trade at all.

        Optional in the signature only so that callers which genuinely
        want the unattributed view (raw evidence, a status check) can
        omit it and get a transaction with `is_swap=False`.
        """
        ...

    @abstractmethod
    async def validate_address(self, address: str) -> bool:
        """Is this a well-formed address on the provider's chain?

        Named for the chain the IMPLEMENTATION serves, not for Solana —
        the previous docstring said "a Solana address" on an interface
        whose entire purpose is that it might not be. See
        `blockchain/chains.py` for the shared validator.
        """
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
