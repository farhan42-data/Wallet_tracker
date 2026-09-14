"""`mark_position`: the native-unit conversion at the heart of Phase 5.

The marker's own comment says it plainly — `expected_out_raw` is lamports
from Jupiter and wei from Uniswap, and "dividing by the wrong one is a
factor of a billion." That conversion, and the P&L and quality labels
built on it, had no direct test: the function was only reachable through
`mark_open_positions`, which needs a database session and live positions.
But `mark_position` itself takes a plain position object and a quote
client and never touches the session — so a fake client pins every
branch offline: the ETH path, the SOL fallback, and each way a mark is
refused rather than guessed.

The router is identified structurally, not by name: a client that exposes
`native_base_units`/`native_symbol` is quoting in wei; one that does not
falls back to lamports and SOL. These tests exercise both without any
network or database.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.services.blockchain.evm_rpc import WEI_PER_ETH
from app.services.execution import jupiter as jup
from app.services.execution.marker import (
    MARK_NO_QUANTITY,
    MARK_NO_ROUTE,
    MARK_ROUTER_QUOTE,
    MARK_UNAVAILABLE,
    mark_position,
)

TOKEN = "0x" + "ab" * 20


def _position(quantity, notional_sol, *, token=TOKEN, pid="p1"):
    return SimpleNamespace(
        id=pid, token_address=token, quantity=quantity, notional_sol=notional_sol,
    )


class _UniswapLike:
    """A quoter that answers in wei, like `UniswapQuoter`."""

    native_base_units = WEI_PER_ETH
    native_symbol = "ETH"

    def __init__(self, out_raw, *, decimals=18, route="v3 fee 3000"):
        self.out_raw = out_raw
        self.decimals = decimals
        self.route = route
        self.amount_seen = None

    async def raw_amount_for(self, token, quantity):
        return max(1, int(round(quantity * (10 ** self.decimals))))

    async def quote_sell(self, token, amount_raw):
        self.amount_seen = amount_raw
        return SimpleNamespace(expected_out_raw=self.out_raw, route=self.route)

    async def close(self):
        pass


class _JupiterLike:
    """A quoter with no native metadata: the lamports/SOL fallback."""

    def __init__(self, out_raw, *, route="jupiter"):
        self.out_raw = out_raw
        self.route = route
        self.amount_seen = None

    async def quote_sell(self, token, amount_raw):
        self.amount_seen = amount_raw
        return SimpleNamespace(expected_out_raw=self.out_raw, route=self.route)


class _Raising:
    native_base_units = WEI_PER_ETH
    native_symbol = "ETH"

    def __init__(self, exc):
        self.exc = exc

    async def raw_amount_for(self, token, quantity):
        return 1

    async def quote_sell(self, token, amount_raw):
        raise self.exc


@pytest.mark.asyncio
async def test_wei_quote_converts_by_1e18_not_1e9():
    # 2 ETH out on a 100-token position costing 1.5 ETH. If the code
    # divided by lamports (1e9) this would read as 2e9 ETH — the exact
    # billion-fold error the module warns about.
    client = _UniswapLike(out_raw=2 * WEI_PER_ETH)
    result = await mark_position(client, _position(100, 1.5), is_paper=True)

    assert result.quality == MARK_ROUTER_QUOTE
    assert result.priced is True
    assert result.mark_price_sol == pytest.approx(2.0 / 100)   # ETH per token
    assert result.unrealized_pnl_sol == pytest.approx(0.5)      # 2.0 out − 1.5 cost
    assert "ETH" in result.detail
    # The exit was quoted at the token's real 18 decimals, not the 6-decimal
    # Solana approximation.
    assert client.amount_seen == 100 * 10 ** 18


@pytest.mark.asyncio
async def test_lamports_fallback_when_client_has_no_native_metadata():
    client = _JupiterLike(out_raw=3 * jup.LAMPORTS_PER_SOL)
    result = await mark_position(client, _position(50, 1.0), is_paper=True)

    assert result.quality == MARK_ROUTER_QUOTE
    assert result.mark_price_sol == pytest.approx(3.0 / 50)     # SOL per token
    assert result.unrealized_pnl_sol == pytest.approx(2.0)
    assert "SOL" in result.detail


@pytest.mark.asyncio
async def test_no_route_leaves_the_mark_null():
    client = _Raising(jup.NoRouteError("no pool"))
    result = await mark_position(client, _position(10, 1.0), is_paper=True)

    assert result.quality == MARK_NO_ROUTE
    assert result.mark_price_sol is None
    assert result.unrealized_pnl_sol is None
    assert result.priced is False


@pytest.mark.asyncio
async def test_unreachable_router_leaves_the_mark_null():
    client = _Raising(jup.QuoteError("node down"))
    result = await mark_position(client, _position(10, 1.0), is_paper=True)

    assert result.quality == MARK_UNAVAILABLE
    assert result.mark_price_sol is None
    assert result.priced is False


@pytest.mark.asyncio
async def test_missing_quantity_is_unknown_and_never_quotes():
    client = _UniswapLike(out_raw=WEI_PER_ETH)
    for bad in (None, 0, -3):
        result = await mark_position(client, _position(bad, 1.0), is_paper=True)
        assert result.quality == MARK_NO_QUANTITY
        assert result.priced is False
    # A position with no size must not reach the router at all.
    assert client.amount_seen is None
