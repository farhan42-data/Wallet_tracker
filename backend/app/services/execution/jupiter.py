"""Jupiter v6 — quotes and swap transactions.

Jupiter aggregates Solana's DEXes, including the pump.fun AMM this
product targets, so one integration covers routing rather than a
per-venue implementation per DEX. It builds the transaction; it does not
sign or send one. Signing is `signer.py`, broadcasting is `rpc.py`, and
the separation is deliberate — a module that could quote AND sign AND
send would be one mistake away from doing all three unasked.

WHAT A QUOTE IS, AND WHAT IT IS NOT

A quote is a routing plan with an expected output at a moment in time.
It is not a promise. Between quote and confirmation the pool moves, and
on a fresh meme coin it moves a lot. `slippageBps` is what bounds the
damage: the swap instruction fails ON-CHAIN if the realised output is
worse, which costs a fee and buys nothing — strictly better than filling
at any price.

So `expected_out` is never recorded as the fill. The FILL is read back
from the confirmed transaction, and until confirmation there is no fill
to speak of. That distinction is why `PaperOrder.observed_price_sol` and
`fill_price_sol` are separate columns, and live execution keeps it.

DEVNET

Jupiter's routing exists on mainnet. On devnet there is essentially no
liquidity and quotes will legitimately fail — that is not a bug in this
module, and `NoRouteError` says so explicitly rather than reporting a
generic failure that would look like broken code. Devnet's purpose here
is to prove the SUBMIT and CONFIRM path with real transactions; the
quote path is exercised against mainnet quotes read-only, which is free
and moves nothing.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Optional

import httpx

from app.core.config import settings
from app.core.logging import get_logger, safe_error

logger = get_logger(__name__)

SOL_MINT = "So11111111111111111111111111111111111111112"
LAMPORTS_PER_SOL = 1_000_000_000

ROUTE_JUPITER_V6 = "JUPITER_V6"


class QuoteError(RuntimeError):
    """The router could not be reached, or refused the request."""


class NoRouteError(QuoteError):
    """No route exists for this pair and size.

    A distinct type because the correct handling is different: retrying
    a transport error is sensible, retrying "this token has no
    liquidity" is not. It maps to a PERMANENT failure so the intent is
    refused with a reason rather than retried until it exhausts a budget.
    """


@dataclass
class SwapQuote:
    """A routing plan, at a moment, with its uncertainty stated."""

    input_mint: str
    output_mint: str
    in_amount_lamports: int
    #: What the router EXPECTS out, in the token's base units. Never
    #: recorded as a fill — see the module docstring.
    expected_out_raw: int
    #: Worst case the swap will still accept, after slippage.
    min_out_raw: int
    slippage_bps: int
    price_impact_pct: Optional[float] = None
    route_label: str = ROUTE_JUPITER_V6
    #: The raw response, snapshotted onto the execution row. A route
    #: cannot be reconstructed once liquidity moves.
    raw: Dict[str, Any] = field(default_factory=dict)

    @property
    def in_amount_sol(self) -> float:
        return self.in_amount_lamports / LAMPORTS_PER_SOL

    def as_dict(self) -> dict:
        return {
            "input_mint": self.input_mint,
            "output_mint": self.output_mint,
            "in_amount_lamports": self.in_amount_lamports,
            "in_amount_sol": self.in_amount_sol,
            "expected_out_raw": self.expected_out_raw,
            "min_out_raw": self.min_out_raw,
            "slippage_bps": self.slippage_bps,
            "price_impact_pct": self.price_impact_pct,
            "route": self.route_label,
            "note": (
                "expected_out is the router's estimate at quote time, not "
                "a fill. The fill is read from the confirmed transaction."
            ),
        }


class JupiterClient:
    """Quote and swap-transaction builder."""

    def __init__(self, base_url: Optional[str] = None):
        self.base_url = (base_url or settings.JUPITER_QUOTE_URL).rstrip("/")
        self._client: Optional[httpx.AsyncClient] = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=settings.EXECUTION_TIMEOUT_SECONDS
            )
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    # ── Quote ───────────────────────────────────────────────────────

    async def quote_buy(
        self,
        token_mint: str,
        notional_sol: float,
        *,
        slippage_bps: Optional[int] = None,
    ) -> SwapQuote:
        """SOL → token. `notional_sol` is what we are willing to spend."""
        lamports = int(round(notional_sol * LAMPORTS_PER_SOL))
        if lamports <= 0:
            raise QuoteError(
                f"Refusing to quote a non-positive amount "
                f"({notional_sol} SOL)."
            )
        return await self._quote(
            SOL_MINT, token_mint, lamports, slippage_bps,
        )

    async def quote_sell(
        self,
        token_mint: str,
        amount_raw: int,
        *,
        slippage_bps: Optional[int] = None,
    ) -> SwapQuote:
        """Token → SOL. `amount_raw` is in the token's base units.

        Base units, not a UI amount, because decimals differ per mint
        and a float UI amount cannot express an exact full-balance exit.
        Selling "all of it" has to mean the exact integer we hold, or a
        dust remainder is left behind and the token account cannot be
        closed to reclaim its rent.
        """
        if amount_raw <= 0:
            raise QuoteError(
                f"Refusing to quote a non-positive amount ({amount_raw})."
            )
        return await self._quote(
            token_mint, SOL_MINT, amount_raw, slippage_bps,
        )

    async def _quote(
        self,
        input_mint: str,
        output_mint: str,
        amount: int,
        slippage_bps: Optional[int],
    ) -> SwapQuote:
        slippage = (
            slippage_bps if slippage_bps is not None
            else settings.SWAP_SLIPPAGE_BPS
        )
        params = {
            "inputMint": input_mint,
            "outputMint": output_mint,
            "amount": str(amount),
            "slippageBps": str(slippage),
            # Direct routes only would miss most meme-coin pairs; multi-hop
            # is how a new token with one pool against SOL is reachable.
            "onlyDirectRoutes": "false",
            # Legacy transactions cannot express the account lists a
            # multi-hop route needs.
            "asLegacyTransaction": "false",
        }

        client = await self._get_client()
        try:
            resp = await client.get(f"{self.base_url}/quote", params=params)
        except Exception as exc:                           # noqa: BLE001
            raise QuoteError(
                f"Could not reach the swap router: {safe_error(exc)}"
            ) from exc

        if resp.status_code == 404 or resp.status_code == 400:
            # Jupiter answers "no route" with a 4xx and a message body.
            detail = _message_of(resp)
            raise NoRouteError(
                f"No swap route for {output_mint[:10]}… at this size: "
                f"{detail}"
            )
        if resp.status_code >= 400:
            raise QuoteError(
                f"Swap router returned {resp.status_code}: "
                f"{_message_of(resp)}"
            )

        body = resp.json()
        if not body or not body.get("outAmount"):
            raise NoRouteError(
                f"Swap router returned no route for {output_mint[:10]}…"
            )

        return SwapQuote(
            input_mint=input_mint,
            output_mint=output_mint,
            in_amount_lamports=int(body.get("inAmount") or amount),
            expected_out_raw=int(body["outAmount"]),
            min_out_raw=int(body.get("otherAmountThreshold") or 0),
            slippage_bps=int(body.get("slippageBps") or slippage),
            price_impact_pct=_as_float(body.get("priceImpactPct")),
            raw=body,
        )

    # ── Transaction ─────────────────────────────────────────────────

    async def build_swap_transaction(
        self, quote: SwapQuote, user_public_key: str,
    ) -> str:
        """Base64 unsigned transaction for `quote`, payable by that key.

        `wrapAndUnwrapSol` is true so a SOL-denominated swap does not
        require the caller to manage a wrapped-SOL account by hand, and
        an exit returns native SOL rather than leaving wSOL stranded.
        """
        payload = {
            "quoteResponse": quote.raw,
            "userPublicKey": user_public_key,
            "wrapAndUnwrapSol": True,
            "dynamicComputeUnitLimit": True,
            "prioritizationFeeLamports": {
                "priorityLevelWithMaxLamports": {
                    "maxLamports": settings.SWAP_PRIORITY_FEE_MICROLAMPORTS,
                    "priorityLevel": "high",
                }
            },
        }

        client = await self._get_client()
        try:
            resp = await client.post(f"{self.base_url}/swap", json=payload)
        except Exception as exc:                           # noqa: BLE001
            raise QuoteError(
                f"Could not build the swap transaction: {safe_error(exc)}"
            ) from exc

        if resp.status_code >= 400:
            raise QuoteError(
                f"Swap builder returned {resp.status_code}: "
                f"{_message_of(resp)}"
            )

        body = resp.json()
        tx = body.get("swapTransaction")
        if not tx:
            raise QuoteError(
                "Swap builder returned no transaction."
            )
        return tx


def _message_of(resp) -> str:
    """A short, safe description of an HTTP error body."""
    try:
        body = resp.json()
        if isinstance(body, dict):
            return str(
                body.get("error")
                or body.get("message")
                or body
            )[:300]
        return str(body)[:300]
    except Exception:                                      # noqa: BLE001
        return (resp.text or "")[:300]


def _as_float(value) -> Optional[float]:
    """Never fabricate a zero for an absent number (§66)."""
    if value is None:
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


#: Shared client. Stateless per call; holds one connection pool.
jupiter = JupiterClient()
