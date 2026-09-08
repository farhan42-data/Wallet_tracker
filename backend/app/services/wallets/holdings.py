"""What a TRACKED wallet actually holds, read from the chain.

The dashboard could say what a monitored wallet had TRADED — 1,672
reconstructed trades — but not what it HOLDS. Those are different
questions and only one of them was answerable:

    wallet_trades          what we reconstructed from parsed swaps
    on-chain token accounts what the wallet demonstrably owns right now

Reconstruction can drift. It only sees swaps we parsed, so a transfer
in, an airdrop, or a swap on a venue we could not decode is invisible to
it. The chain cannot drift, because it is the thing being described. So
this module reads the chain and returns BOTH, labelled, rather than
picking one and hoping.

WHY THE PUBLIC RPC AND NOT HELIUS

`execution/rpc.py` deliberately prefers the Helius endpoint: an entry is
time-sensitive and the public endpoints rate-limit hard enough to lose
one. None of that applies here. A balance read is a dashboard refresh —
if it is a second slow, or occasionally rate-limited, the panel says so
and tries again on the next poll.

Meanwhile Helius credits are finite and, on the free plan, exhaustible:
this deployment hit 1,000,000/1,000,000 and every request — including
the WebSocket the copy loop depends on — began returning 429. Spending
that budget on balance polling would take credits from the one thing
that cannot be done any other way. The public endpoint is the correct
place for reads that tolerate latency.

MAINNET, ALWAYS, REGARDLESS OF `EXECUTION_NETWORK`

Tracked wallets are somebody else's wallets on mainnet. Execution may be
pointed at devnet while we watch them, so this must not follow the
execution network — asking devnet what a mainnet wallet holds returns a
confident, wrong, empty answer.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import List, Optional

import httpx

from app.core.config import settings
from app.core.logging import get_logger, safe_error

logger = get_logger(__name__)

LAMPORTS_PER_SOL = 1_000_000_000

#: The SPL Token program. Token accounts are owned by it, so asking for
#: the owner's accounts under this program is how "everything this
#: wallet holds" is expressed as one RPC call.
SPL_TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"

#: Token-2022, the successor program. A wallet can hold balances under
#: either, and querying only the original silently omits the newer ones.
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"

#: Wrapped SOL. Reported inside the native balance rather than as a
#: token holding, so a wallet is not shown as holding "SOL" twice.
WSOL_MINT = "So11111111111111111111111111111111111111112"


class HoldingsUnavailable(RuntimeError):
    """The chain could not be read. NOT the same as holding nothing."""


@dataclass
class TokenHolding:
    mint: str
    amount: float
    decimals: int

    def as_dict(self) -> dict:
        return {
            "mint": self.mint,
            "amount": self.amount,
            "decimals": self.decimals,
        }


@dataclass
class WalletHoldings:
    """A point-in-time reading, with the time it was taken.

    `fetched_at` travels with the numbers for the same reason
    `ExecutionWallet.last_balance_at` does: a balance with no timestamp
    is indistinguishable from a current one.
    """

    address: str
    sol_balance: Optional[float] = None
    tokens: List[TokenHolding] = field(default_factory=list)
    fetched_at: Optional[datetime] = None
    error: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "address": self.address,
            "sol_balance": self.sol_balance,
            # NULL, never 0, when the read failed. Zero is a claim that
            # the wallet is empty; null says we do not know.
            "token_count": len(self.tokens) if self.error is None else None,
            "tokens": [t.as_dict() for t in self.tokens],
            "fetched_at": (
                self.fetched_at.isoformat() if self.fetched_at else None
            ),
            "error": self.error,
        }


def _mainnet_rpc_url() -> str:
    """The public mainnet endpoint. See the module docstring."""
    return settings.SOLANA_RPC_HTTP_URL


async def _rpc(client: httpx.AsyncClient, method: str, params: list):
    resp = await client.post(
        _mainnet_rpc_url(),
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": params,
        },
    )
    resp.raise_for_status()
    body = resp.json()
    if "error" in body:
        raise HoldingsUnavailable(
            f"{method} refused: {body['error'].get('message', 'unknown')}"
        )
    return body.get("result")


def _parse_token_accounts(result) -> List[TokenHolding]:
    """Token accounts → holdings, skipping dust and wrapped SOL.

    A wallet accumulates empty token accounts: every token it has ever
    fully sold leaves one behind with a zero balance. Listing them as
    holdings would report a wallet that sold everything as holding
    forty tokens, so a zero balance is not a holding.
    """
    holdings: List[TokenHolding] = []
    for acct in (result or {}).get("value") or []:
        try:
            info = acct["account"]["data"]["parsed"]["info"]
            mint = info["mint"]
            amount_info = info["tokenAmount"]
            amount = float(amount_info.get("uiAmount") or 0.0)
        except (KeyError, TypeError, ValueError):
            continue

        if amount <= 0:
            continue
        if mint == WSOL_MINT:
            # Counted in the native balance instead; showing it as a
            # token too would double-report the same SOL.
            continue

        holdings.append(TokenHolding(
            mint=mint,
            amount=amount,
            decimals=int(amount_info.get("decimals") or 0),
        ))

    holdings.sort(key=lambda h: h.amount, reverse=True)
    return holdings


async def fetch_holdings(address: str, *, timeout: float = 15.0) -> WalletHoldings:
    """Live SOL balance and token holdings for one address.

    Never raises for a network or RPC failure: the result carries an
    `error` and null values instead. A holdings panel that throws takes
    the whole wallet row down with it, and "we could not read the chain
    just now" is a normal, recoverable condition on a public endpoint.
    """
    out = WalletHoldings(address=address)

    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            # Both token programs plus the native balance, concurrently.
            # Three sequential round trips to a public endpoint is most
            # of a second for no reason.
            balance, spl, t22 = await asyncio.gather(
                _rpc(client, "getBalance", [
                    address, {"commitment": settings.SOLANA_RPC_COMMITMENT},
                ]),
                _rpc(client, "getTokenAccountsByOwner", [
                    address,
                    {"programId": SPL_TOKEN_PROGRAM},
                    {"encoding": "jsonParsed",
                     "commitment": settings.SOLANA_RPC_COMMITMENT},
                ]),
                _rpc(client, "getTokenAccountsByOwner", [
                    address,
                    {"programId": TOKEN_2022_PROGRAM},
                    {"encoding": "jsonParsed",
                     "commitment": settings.SOLANA_RPC_COMMITMENT},
                ]),
                return_exceptions=True,
            )

        if isinstance(balance, BaseException):
            raise balance
        lamports = (
            balance.get("value") if isinstance(balance, dict) else balance
        )
        out.sol_balance = int(lamports or 0) / LAMPORTS_PER_SOL

        tokens: List[TokenHolding] = []
        for chunk in (spl, t22):
            # Token-2022 is far rarer; if only that call failed, the SPL
            # holdings are still worth showing.
            if isinstance(chunk, BaseException):
                logger.warning(
                    "Token account read failed for one program",
                    wallet=address[:12], error=safe_error(chunk),
                )
                continue
            tokens.extend(_parse_token_accounts(chunk))
        out.tokens = tokens
        out.fetched_at = datetime.now(timezone.utc)

    except Exception as exc:                            # noqa: BLE001
        out.error = safe_error(exc)
        logger.warning(
            "Holdings read failed",
            wallet=address[:12], error=out.error,
        )

    return out
