"""Minimal EVM JSON-RPC client for Robinhood Chain.

PHASE 1 OF THE ROBINHOOD CHAIN MIGRATION. Read-only: this module fetches
and decodes, and has no way to sign or send anything.

WHY NOT web3.py

The dependency is large, brings its own async story, and this needs six
methods. The existing Solana stack talks raw JSON-RPC over httpx for the
same reason; matching that keeps one HTTP client, one timeout policy and
one retry story in the process rather than two.

WHAT THIS DELIBERATELY CANNOT DO

Plain EVM RPC has no "list this wallet's transactions". Ethereum nodes
index by block and by log topic, not by sender — `eth_getLogs` finds
events a wallet was a *party* to, not transactions it *sent*, and the
public endpoint caps block ranges. Wallet history needs an indexer
(Alchemy's transfers API, or Bitquery).

That gap is reported as an explicit unsupported-operation error rather
than an empty list, because an empty list is indistinguishable from "the
wallet did nothing" and would silently mean the system had no history to
score a wallet on.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, Dict, List, Optional

import httpx

from app.core.logging import get_logger, safe_error, scrub_secrets

logger = get_logger(__name__)

#: Public endpoints from the chain's own documentation. Rate-limited and
#: explicitly "not recommended for production" — fine for development
#: and for the read-only verification this phase exists to do. A
#: production deployment sets an Alchemy URL instead.
PUBLIC_RPC = {
    "mainnet": "https://rpc.mainnet.chain.robinhood.com",
    "testnet": "https://rpc.testnet.chain.robinhood.com",
}

#: keccak256("Transfer(address,address,uint256)")
TRANSFER_TOPIC = (
    "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
)

#: Swap events across the Uniswap versions live on this chain. Presence
#: of ANY of these in a receipt is what makes a transaction a swap; which
#: one it was becomes the `venue` label.
SWAP_TOPICS = {
    "0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f":
        "UNISWAP_V4",
    "0xc42079f94a6350d7e6235f29174924f928cc2ac818eb64fed8004e115fbcca67":
        "UNISWAP_V3",
    "0xd78ad95fa46c994b6551d0da85fc275fe613ce37657fb8d5e3d130840159d822":
        "UNISWAP_V2",
}

#: `decimals()` selector — first 4 bytes of keccak256("decimals()").
_DECIMALS_SELECTOR = "0x313ce567"

#: EVM native units. 18 decimals, against Solana's 9. This constant is
#: the ONLY place that difference is expressed on this side: everything
#: above the provider boundary works in floats of native units, which is
#: decimals-agnostic by construction.
WEI_PER_ETH = 10 ** 18

_TIMEOUT = 20.0

#: Blocks per `eth_getLogs` call. The public endpoint accepts ranges far
#: wider than this but caps a RESULT at 10,000 logs, so the unit of work
#: is bounded by what a busy range can return rather than by a range
#: limit. At the measured 9.8 blocks/s this is about 85 minutes of chain.
LOG_CHUNK_BLOCKS = 50_000

#: The narrowest range a too-large result is split down to before giving
#: up. Below this, a query that still overflows is not a sizing problem
#: and splitting further would only multiply calls.
MIN_LOG_SPLIT_BLOCKS = 256

#: Refusals that mean "ask for less", as opposed to "the request is
#: wrong". Measured wording: the public node says "logs matched by query
#: exceeds limit of 10000"; Alchemy's free tier says "you can make
#: eth_getLogs requests with up to a 10 block range"; geth-derived nodes
#: say "query returned more than 10000 results".
#:
#: Deliberately NOT "too many" or "limit" on their own: those also match
#: "Too many requests" and "rate limit", and splitting a range in answer
#: to a rate limit doubles the load on a node that has just asked for
#: less.
_SIZE_LIMIT = re.compile(
    r"(?i)exceed|more than \d+ results|too many (?:logs|results|blocks)"
    r"|too large|block range|range limit"
)

#: Retry budget for a rate-limited public endpoint. Three attempts with
#: doubling delay bounds the worst case at ~1.5s of waiting, which is
#: tolerable on a path where the alternative is dropping a trade.
_MAX_ATTEMPTS = 3
_RETRY_BASE_DELAY = 0.5


class RpcError(RuntimeError):
    """The node answered, and the answer was an error."""


class UnsupportedOperation(NotImplementedError):
    """This chain's RPC genuinely cannot answer that.

    Distinct from "not written yet" and from an empty result. An empty
    list would read as "the wallet did nothing", which is the wrong
    thing to believe about a wallet whose history we simply cannot see.
    """


def to_checksum_lower(address: Optional[str]) -> Optional[str]:
    """Lowercase an address for comparison.

    EVM addresses are case-insensitive; the mixed case in a checksummed
    address carries a checksum, not identity. Comparing two addresses
    without normalising is a bug that hides until someone pastes one
    from an explorer.
    """
    return address.lower() if address else None


def topic_to_address(topic: str) -> str:
    """An indexed address topic is 32 bytes; the address is the last 20."""
    return "0x" + topic[-40:]


def _to_int(value: Optional[str]) -> int:
    if value in (None, "", "0x"):
        return 0
    return int(value, 16)


def _rejection(method: str, resp: httpx.Response) -> str:
    """Why the node refused a request, in the node's own words.

    `raise_for_status()` was used here, and it threw away the one thing
    worth having. A node that refuses a request says why in a JSON-RPC
    error body — Alchemy answers an over-wide `eth_getLogs` with HTTP 400
    and a message naming its limit — and httpx's exception carried only
    "400 Bad Request" and the request URL. So the reason was discarded
    and the URL, which for a keyed provider carries the credential, was
    kept. Exactly backwards.

    The message is not trusted to be short or clean: it is truncated and
    passed through the scrubber, because a provider is free to echo the
    request back.
    """
    reason = ""
    try:
        body = resp.json()
        error = body.get("error") if isinstance(body, dict) else None
        if isinstance(error, dict):
            reason = str(error.get("message") or error)
        elif error:
            reason = str(error)
    except ValueError:
        reason = resp.text or ""
    reason = scrub_secrets(reason.strip() or "no reason given")[:300]
    return f"{method}: HTTP {resp.status_code} from the node: {reason}"


class EvmRpcClient:
    """Thin JSON-RPC caller. One client, reused across calls."""

    def __init__(self, url: str, timeout: float = _TIMEOUT):
        self.url = url
        self._timeout = timeout
        self._client: Optional[httpx.AsyncClient] = None
        self._id = 0

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def call(self, method: str, params: List[Any]) -> Any:
        """One JSON-RPC call, with backoff on rate limiting.

        The chain's own documentation calls the public endpoint
        "rate-limited and not recommended for production", and parsing a
        single swap costs several calls — transaction, receipt, block,
        and a `decimals()` per token. Without backoff a burst of those
        turns into a 429 and a lost transaction, which on the listener
        path would be a missed trade rather than a slow one.

        Retries only on 429 and 5xx. A 4xx that is not 429 means the
        request was wrong and repeating it will not help.
        """
        self._id += 1
        client = await self._get_client()
        payload = {
            "jsonrpc": "2.0", "id": self._id,
            "method": method, "params": params,
        }

        delay = _RETRY_BASE_DELAY
        last_exc: Optional[Exception] = None

        for attempt in range(_MAX_ATTEMPTS):
            try:
                resp = await client.post(self.url, json=payload)
            except httpx.HTTPError as exc:
                last_exc = exc
            else:
                if resp.status_code == 429 or resp.status_code >= 500:
                    last_exc = RpcError(
                        f"{method}: HTTP {resp.status_code} from the node"
                    )
                else:
                    if resp.status_code >= 400:
                        raise RpcError(_rejection(method, resp))
                    body = resp.json()
                    if "error" in body:
                        raise RpcError(
                            f"{method} failed: "
                            f"{body['error'].get('message', body['error'])}"
                        )
                    return body.get("result")

            if attempt < _MAX_ATTEMPTS - 1:
                await asyncio.sleep(delay)
                delay *= 2

        raise RpcError(
            f"{method} failed after {_MAX_ATTEMPTS} attempts: {last_exc}"
        )

    async def batch(self, calls: List[tuple]) -> List[Any]:
        """Several calls concurrently.

        A transaction needs its receipt and its block as well as itself;
        issuing those in sequence against a ~1s link costs three round
        trips for one answer.
        """
        results = await asyncio.gather(
            *(self.call(m, p) for m, p in calls), return_exceptions=True,
        )
        out = []
        for r in results:
            if isinstance(r, BaseException):
                logger.warning("RPC call in batch failed", error=safe_error(r))
                out.append(None)
            else:
                out.append(r)
        return out

    async def get_logs(
        self,
        from_block: int,
        to_block: int,
        topics: list,
        *,
        address: Optional[str] = None,
        chunk: int = LOG_CHUNK_BLOCKS,
    ) -> List[dict]:
        """Every log in `[from_block, to_block]` matching the filter.

        ALL OR NOTHING. Raises `RpcError` if any part of the range cannot
        be read, rather than returning the parts that could. The previous
        per-caller loops logged a failed chunk and carried on, which
        turned a refused query into a SHORTER HISTORY — indistinguishable
        from a wallet that simply traded less. It happened for real:
        pointed at Alchemy's free tier, every chunk was refused and a
        wallet's history came back empty without an error anywhere.

        A result the node calls too large is split in half and retried,
        down to `MIN_LOG_SPLIT_BLOCKS`. Busy ranges are uneven — a wallet
        that runs a bot can exceed the public node's 10,000-log cap in a
        few minutes of chain — and halving finds the size that works
        without making every quiet range pay for the busiest one.

        `topics` follows JSON-RPC: a list per position, where a nested
        list is an OR. One query can therefore cover many wallets.
        """
        out: List[dict] = []
        start = from_block
        while start <= to_block:
            end = min(start + chunk - 1, to_block)
            out.extend(await self._logs_range(start, end, topics, address))
            start = end + 1
        return out

    async def _logs_range(
        self, lo: int, hi: int, topics: list, address: Optional[str],
    ) -> List[dict]:
        params: Dict[str, Any] = {
            "fromBlock": hex(lo), "toBlock": hex(hi), "topics": topics,
        }
        if address:
            params["address"] = address
        try:
            return await self.call("eth_getLogs", [params]) or []
        except RpcError as exc:
            if hi - lo + 1 <= MIN_LOG_SPLIT_BLOCKS or not _SIZE_LIMIT.search(
                str(exc)
            ):
                raise
            mid = (lo + hi) // 2
            return (
                await self._logs_range(lo, mid, topics, address)
                + await self._logs_range(mid + 1, hi, topics, address)
            )

    # ── The handful of methods this phase needs ─────────────────────

    async def chain_id(self) -> int:
        return _to_int(await self.call("eth_chainId", []))

    async def block_number(self) -> int:
        return _to_int(await self.call("eth_blockNumber", []))

    async def get_transaction(self, tx_hash: str) -> Optional[dict]:
        return await self.call("eth_getTransactionByHash", [tx_hash])

    async def get_receipt(self, tx_hash: str) -> Optional[dict]:
        return await self.call("eth_getTransactionReceipt", [tx_hash])

    async def get_block(self, block: str, full: bool = False) -> Optional[dict]:
        return await self.call("eth_getBlockByNumber", [block, full])

    async def get_balance(self, address: str) -> int:
        """Native balance in wei."""
        return _to_int(await self.call("eth_getBalance", [address, "latest"]))

    async def get_token_decimals(self, token: str) -> Optional[int]:
        """ERC-20 `decimals()`, or None if the contract does not answer.

        None rather than a default of 18. Assuming 18 for a token that
        actually uses 6 misreports the amount by a factor of a trillion,
        and this value scales a number the system may later trade on.
        """
        try:
            raw = await self.call(
                "eth_call",
                [{"to": token, "data": _DECIMALS_SELECTOR}, "latest"],
            )
        except (RpcError, httpx.HTTPError) as exc:
            logger.warning(
                "decimals() call failed", token=token, error=safe_error(exc),
            )
            return None
        if raw in (None, "", "0x"):
            return None
        try:
            value = int(raw, 16)
        except ValueError:
            return None
        # A sane ERC-20 is 0-36. Anything else means we decoded something
        # that was not a decimals() return.
        return value if 0 <= value <= 36 else None
