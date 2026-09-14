"""Uniswap exit quotes on Robinhood Chain — PHASE 5.

What Jupiter is to Solana, for the question the portfolio marker asks:
"if we sold this position now, how much ETH would we get?" Read-only. It
quotes; it never builds, signs or sends anything.

WHY TWO PROTOCOL VERSIONS

Measured on mainnet over one 51-second window: Uniswap v4 carried 54% of
swaps and v3-style pools 44%, of which three quarters were the official
Uniswap v3 factory. v2 was 2%. A v4-only quoter would have left close to
half the tokens this chain trades unmarkable, so both are quoted and the
better exit wins — which is what a router would do with our order.

Not covered, and reported as such rather than guessed: v3 forks (other
factories, about 11% of swaps) and v2 pairs (about 2%). A token that only
trades there gets `NoRouteError` with that reason.

HOW A v4 POOL IS FOUND WITHOUT AN INDEXER

v4 is a singleton: every pool lives in one PoolManager, addressed by a
PoolId that is the hash of its PoolKey — (currency0, currency1, fee,
tickSpacing, hooks). A quote needs the whole key, and the key is not
queryable from the id. But `Initialize` logs it once, with both
currencies as INDEXED topics, so a topic-filtered log query for "pools
whose currency1 is this token" over the chain's whole history returns a
handful of logs in well under a second. Verified: one full-range lookup,
one log, 0.6 s.

Native ETH in v4 is the zero address, which always sorts first, so an
ETH pool is (0x0, token). WETH pools sort by address and are looked up
in whichever order the pair sorts.

THE MARK IS AN EXIT QUOTE, NOT A PRICE

The official Quoter contracts simulate the actual swap — through every
tick the trade would cross and through the pool's hooks, if it has any —
and revert it, so the answer includes price impact at OUR size and any
fee a hook charges. A spot price would not. On a thin meme-coin pool
that difference is most of the value.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple

from eth_abi import decode, encode
from eth_hash.auto import keccak

from app.core.logging import get_logger, safe_error
from app.services.blockchain.evm_rpc import (
    PUBLIC_RPC, WEI_PER_ETH, EvmRpcClient, RpcError, to_checksum_lower,
)
from app.services.blockchain.robinhood_provider import WETH_MAINNET
# Reused rather than redefined, so the marker's existing handling — no
# route is permanent, an unreachable router is transient — applies to
# this router without a second set of except clauses to keep in step.
from app.services.execution.jupiter import NoRouteError, QuoteError

logger = get_logger(__name__)

# ── Official deployments on chain 4663, each verified to hold bytecode ──
#: Uniswap v4 singleton. Every v4 pool on the chain lives here.
POOL_MANAGER = "0x8366a39cc670b4001a1121b8f6a443a643e40951"
V4_QUOTER = "0x8dc178efb8111bb0973dd9d722ebeff267c98f94"
V3_FACTORY = "0x1f7d7550b1b028f7571e69a784071f0205fd2efa"
V3_QUOTER_V2 = "0x33e885ed0ec9bf04ecfb19341582aadcb4c8a9e7"

#: v4's representation of native ETH.
NATIVE = "0x0000000000000000000000000000000000000000"

#: keccak256("Initialize(bytes32,address,address,uint24,int24,address,uint160,int24)")
INITIALIZE_TOPIC = (
    "0xdd466e674ea557f56295e2d0218a125ea4b4f0f6f3307b95f85e6110838d6438"
)

#: The v3 fee tiers the official factory enables.
V3_FEE_TIERS = (100, 500, 3000, 10000)

#: How long a token's pool list is trusted. Short, because new pools for
#: an existing token are normal here — a launchpad token graduating to a
#: deeper pool is exactly when the best exit moves.
POOL_CACHE_SECONDS = 600

VENUE_V4 = "UNISWAP_V4"
VENUE_V3 = "UNISWAP_V3"

_MAX_UINT128 = (1 << 128) - 1


def _selector(signature: str) -> str:
    return "0x" + keccak(signature.encode())[:4].hex()


_V4_QUOTE = _selector(
    "quoteExactInputSingle(((address,address,uint24,int24,address),"
    "bool,uint128,bytes))"
)
_V3_QUOTE = _selector(
    "quoteExactInputSingle((address,address,uint256,uint24,uint160))"
)
_V3_GET_POOL = _selector("getPool(address,address,uint24)")


def _topic(address: str) -> str:
    return "0x" + "0" * 24 + address.lower()[2:]


def _word(data: str, index: int) -> int:
    return int(data[2 + 64 * index: 2 + 64 * (index + 1)], 16)


def _signed24(value: int) -> int:
    value &= (1 << 24) - 1
    return value - (1 << 24) if value >= 1 << 23 else value


@dataclass(frozen=True)
class PoolKey:
    """A v4 pool's identity. Its hash is the PoolId."""

    currency0: str
    currency1: str
    fee: int
    tick_spacing: int
    hooks: str

    @property
    def pool_id(self) -> str:
        return "0x" + keccak(encode(
            ["address", "address", "uint24", "int24", "address"],
            [self.currency0, self.currency1, self.fee, self.tick_spacing,
             self.hooks],
        )).hex()

    @property
    def has_hooks(self) -> bool:
        return self.hooks.lower() != NATIVE

    def describe(self) -> str:
        hooks = f", hooks {self.hooks[:10]}…" if self.has_hooks else ""
        return (
            f"v4 fee {self.fee} tickSpacing {self.tick_spacing}{hooks}"
        )


@dataclass
class ExitQuote:
    """The best exit found, and what it was chosen from."""

    token: str
    amount_in_raw: int
    #: Wei. ETH and WETH are valued 1:1 — WETH is redeemable for exactly
    #: one ETH at the contract, with no market in between.
    expected_out_raw: int
    venue: str
    route: str
    pools_quoted: int
    pools_found: int

    @property
    def expected_out_eth(self) -> float:
        return self.expected_out_raw / WEI_PER_ETH


class UniswapQuoter:
    """Best exit into ETH across the official Uniswap v4 and v3 pools."""

    #: Divides `expected_out_raw` into native units. The marker reads
    #: this instead of assuming lamports.
    native_base_units = WEI_PER_ETH
    native_symbol = "ETH"

    def __init__(
        self,
        rpc_url: Optional[str] = None,
        logs_url: Optional[str] = None,
        network: str = "mainnet",
        weth_address: str = WETH_MAINNET,
    ):
        self.rpc = EvmRpcClient(rpc_url or PUBLIC_RPC[network])
        #: Pool discovery is a range query; see ROBINHOOD_LOGS_RPC_URL.
        self.logs = EvmRpcClient(logs_url or PUBLIC_RPC[network])
        self.weth = to_checksum_lower(weth_address)
        self._v4_cache: Dict[str, Tuple[float, List[PoolKey]]] = {}
        self._v3_cache: Dict[str, Tuple[float, List[Tuple[str, int]]]] = {}
        self._decimals: Dict[str, Optional[int]] = {}

    async def close(self) -> None:
        await self.rpc.close()
        await self.logs.close()

    # ── Amounts ─────────────────────────────────────────────────────

    async def raw_amount_for(self, token: str, quantity: float) -> int:
        """Base units for `quantity` tokens, from the token's REAL decimals.

        The Solana marker assumes six decimals because pump.fun tokens
        have six and the value is not stored. Here it can be read, and
        must be: most ERC-20s use 18, USDG on this chain uses 6, and a
        wrong guess scales the mark by a power of ten. A token whose
        decimals cannot be read is not quoted at all.
        """
        token = token.lower()
        if token not in self._decimals:
            self._decimals[token] = await self.rpc.get_token_decimals(token)
        decimals = self._decimals[token]
        if decimals is None:
            raise QuoteError(
                f"decimals() could not be read for {token[:10]}…, so the "
                f"position's size in base units is unknown."
            )
        return max(1, int(round(quantity * (10 ** decimals))))

    # ── Quote ───────────────────────────────────────────────────────

    async def quote_sell(
        self, token: str, amount_raw: int, *, block: str = "latest",
    ) -> ExitQuote:
        """Sell `amount_raw` of `token` for ETH: the best exit available.

        `block` exists for verification — quoting at the block before a
        real swap must reproduce that swap's output — and is "latest"
        for marking.
        """
        token = to_checksum_lower(token)
        if amount_raw <= 0:
            raise QuoteError(
                f"Refusing to quote a non-positive amount ({amount_raw})."
            )

        try:
            v4_pools = await self.v4_pools_for(token)
            v3_pools = await self.v3_pools_for(token)
        except RpcError as exc:
            raise QuoteError(
                f"Pool discovery failed: {safe_error(exc)}"
            ) from exc

        found = len(v4_pools) + len(v3_pools)
        if not found:
            raise NoRouteError(
                f"No official Uniswap v4 or v3 pool pairs {token[:10]}… "
                f"with ETH or WETH. It may trade only on a fork or a v2 "
                f"pair, which this quoter does not cover."
            )

        candidates: List[Tuple[int, str, str]] = []
        failures: List[str] = []
        transport_errors = 0

        for key in v4_pools:
            if amount_raw > _MAX_UINT128:
                failures.append(f"{key.describe()}: amount exceeds uint128")
                continue
            try:
                out = await self._quote_v4(key, token, amount_raw, block)
                candidates.append((out, VENUE_V4, key.describe()))
            except _Reverted as exc:
                failures.append(f"{key.describe()}: {exc}")
            except RpcError as exc:
                transport_errors += 1
                failures.append(f"{key.describe()}: {safe_error(exc)}")

        for pool, fee in v3_pools:
            try:
                out = await self._quote_v3(token, fee, amount_raw, block)
                candidates.append((out, VENUE_V3, f"v3 fee {fee} pool {pool[:10]}…"))
            except _Reverted as exc:
                failures.append(f"v3 fee {fee}: {exc}")
            except RpcError as exc:
                transport_errors += 1
                failures.append(f"v3 fee {fee}: {safe_error(exc)}")

        priced = [c for c in candidates if c[0] > 0]
        if not priced:
            detail = "; ".join(failures[:4]) or "every quote returned zero"
            if transport_errors == found:
                # Nothing was learned about liquidity at all.
                raise QuoteError(f"Every quote call failed: {detail}")
            raise NoRouteError(
                f"{found} pool(s) found for {token[:10]}…, none can absorb "
                f"this sale: {detail}"
            )

        out, venue, route = max(priced, key=lambda c: c[0])
        return ExitQuote(
            token=token,
            amount_in_raw=amount_raw,
            expected_out_raw=out,
            venue=venue,
            route=route,
            pools_quoted=len(candidates),
            pools_found=found,
        )

    async def _quote_v4(
        self, key: PoolKey, token: str, amount: int, block: str,
    ) -> int:
        # Selling `token`: if it is currency0 the swap runs 0 -> 1.
        zero_for_one = key.currency0.lower() == token
        data = _V4_QUOTE + encode(
            ["((address,address,uint24,int24,address),bool,uint128,bytes)"],
            [((key.currency0, key.currency1, key.fee, key.tick_spacing,
               key.hooks), zero_for_one, amount, b"")],
        ).hex()
        raw = await self._eth_call(V4_QUOTER, data, block)
        amount_out, _gas = decode(["uint256", "uint256"], bytes.fromhex(raw[2:]))
        return int(amount_out)

    async def _quote_v3(
        self, token: str, fee: int, amount: int, block: str,
    ) -> int:
        data = _V3_QUOTE + encode(
            ["(address,address,uint256,uint24,uint160)"],
            [(token, self.weth, amount, fee, 0)],
        ).hex()
        raw = await self._eth_call(V3_QUOTER_V2, data, block)
        amount_out = decode(
            ["uint256", "uint160", "uint32", "uint256"], bytes.fromhex(raw[2:]),
        )[0]
        return int(amount_out)

    async def _eth_call(self, to: str, data: str, block: str) -> str:
        """An eth_call where a REVERT is an answer, not a failure.

        The quoters answer "this swap cannot happen" by reverting — no
        liquidity in range, a hook that refuses, an amount the pool
        cannot fill. That is information about the pool, and it must be
        told apart from the node being unreachable, which says nothing.
        """
        try:
            raw = await self.rpc.call(
                "eth_call", [{"to": to, "data": data}, block],
            )
        except RpcError as exc:
            if "revert" in str(exc).lower():
                raise _Reverted(str(exc)[-120:]) from exc
            raise
        if not raw or raw == "0x":
            raise _Reverted("empty return data")
        return raw

    # ── Discovery ───────────────────────────────────────────────────

    async def v4_pools_for(self, token: str) -> List[PoolKey]:
        """Every v4 pool pairing `token` with native ETH or WETH."""
        token = to_checksum_lower(token)
        cached = self._v4_cache.get(token)
        if cached and cached[0] > time.monotonic():
            return cached[1]

        head = await self.logs.block_number()
        low, high = sorted([token, self.weth])
        logs: List[dict] = []
        for currency0, currency1 in ((NATIVE, token), (low, high)):
            logs += await self.logs.get_logs(
                0, head,
                [INITIALIZE_TOPIC, None, _topic(currency0), _topic(currency1)],
                address=POOL_MANAGER,
                # One query over all history: the filter is selective
                # enough to return a handful of logs, and 50,000-block
                # chunks would turn it into twelve hundred calls.
                chunk=head + 1,
            )

        pools = [k for k in (self._key_from_initialize(l) for l in logs) if k]
        self._v4_cache[token] = (time.monotonic() + POOL_CACHE_SECONDS, pools)
        return pools

    async def pool_key(self, pool_id: str) -> Optional[PoolKey]:
        """Recover a PoolKey from the PoolId a Swap event carries."""
        head = await self.logs.block_number()
        logs = await self.logs.get_logs(
            0, head, [INITIALIZE_TOPIC, pool_id.lower()],
            address=POOL_MANAGER, chunk=head + 1,
        )
        return self._key_from_initialize(logs[0]) if logs else None

    @staticmethod
    def _key_from_initialize(log: dict) -> Optional[PoolKey]:
        """Decode an Initialize log, and check the key hashes to its id.

        The check is not ceremony. A key decoded wrongly — a byte offset
        off by one word — would produce a pool that does not exist, and
        every quote against it would revert, which reads as "no
        liquidity" rather than as a bug.
        """
        topics = log.get("topics") or []
        data = log.get("data") or ""
        if len(topics) < 4 or len(data) < 2 + 64 * 3:
            return None
        key = PoolKey(
            currency0="0x" + topics[2][-40:],
            currency1="0x" + topics[3][-40:],
            fee=_word(data, 0) & ((1 << 24) - 1),
            tick_spacing=_signed24(_word(data, 1)),
            hooks="0x" + data[2 + 64 * 2 + 24: 2 + 64 * 3],
        )
        if key.pool_id != topics[1].lower():
            logger.warning(
                "Initialize log did not hash to its PoolId; ignored",
                pool_id=topics[1][:18],
            )
            return None
        return key

    async def v3_pools_for(self, token: str) -> List[Tuple[str, int]]:
        """Official v3 pools pairing `token` with WETH, per fee tier."""
        token = to_checksum_lower(token)
        cached = self._v3_cache.get(token)
        if cached and cached[0] > time.monotonic():
            return cached[1]

        results = await self.rpc.batch([
            ("eth_call", [{"to": V3_FACTORY, "data": _V3_GET_POOL + encode(
                ["address", "address", "uint24"], [token, self.weth, fee],
            ).hex()}, "latest"])
            for fee in V3_FEE_TIERS
        ])
        if any(r is None for r in results):
            # `batch` turns a failed call into None. An unanswered tier is
            # unknown, not absent, so the list is not cached as complete.
            raise RpcError("v3 factory lookup did not answer for every fee tier")

        pools = []
        for fee, raw in zip(V3_FEE_TIERS, results):
            pool = "0x" + raw[-40:]
            if int(pool, 16) != 0:
                pools.append((pool, fee))
        self._v3_cache[token] = (time.monotonic() + POOL_CACHE_SECONDS, pools)
        return pools


class _Reverted(Exception):
    """A quoter reverted: the pool cannot fill this swap."""
