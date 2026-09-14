"""Robinhood Chain data provider. READ-ONLY.

PHASE 1 OF THE ROBINHOOD CHAIN MIGRATION. It fetches and decodes. It
cannot sign, submit, or write to the database, and nothing wires it into
the running pipeline yet — `DEFAULT_CHAIN` is still SOLANA.

PARSING MIRRORS THE SOLANA PARSER, DELIBERATELY

The Solana path computes NET ASSET FLOWS for a specific wallet, and
`_parse_helius_transaction` only does so `if wallet_address and success`.
That design is not an accident of Helius — it is the only robust way to
answer "what did this wallet actually end up with", and it is even more
necessary here.

The reason is visible in real data. A single Robinhood Chain swap
observed while building this had 17 logs and 8 ERC-20 transfers, hopping
through a router and several pools. Decoding the Uniswap `Swap` events
would describe what the POOLS did; only netting the transfers where the
wallet is a party describes what the WALLET did.

So the same rule holds on both chains: no wallet context, no swap
classification. A transaction parsed without a wallet returns
`is_swap=False` with empty swap fields — which is exactly the defect
this project once had on the Solana durable path, where events were
parsed without wallet context and every real swap was classified
AMBIGUOUS. Reproducing that here would be unforgivable, so the docstring
says it and a test asserts it.

WETH IS TREATED AS THE NATIVE ASSET

Routers wrap ETH, so a "buy with ETH" appears on-chain as a WETH
transfer. Counting WETH separately from ETH would classify half of all
buys as token-to-token swaps. Verified on chain: WETH here is
`0x0bd7d308f8e1639fab988df18a8011f41eacad73`, the second most
transferred token on the network.

EXITS NEED AN INFERENCE, AND IT IS LABELLED AS ONE

A sell into native ETH ends with an unwrap and an internal call, and
internal calls emit no log — so the proceeds are invisible to log
netting. Tracing would answer it; the public endpoint offers neither
`debug_traceTransaction` nor `trace_transaction`. The unwrap is
therefore inferred from a WETH burn inside a transaction the wallet
sent, with the limits of that inference written at the code.

DECIMALS ARE READ, NEVER ASSUMED

Amounts arrive as raw integers and must be scaled by the token's own
`decimals()`. Defaulting to 18 would be wrong for real tokens on this
chain — USDG, one of the most-transferred, uses 6. That is a factor of
a trillion on a number the system may size a position from, so an
unknown decimals value yields a null amount rather than a guess.
"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import httpx

from app.core.logging import get_logger, safe_error
from app.services.blockchain.chains import Chain, validate_address
from app.services.blockchain.evm_rpc import (
    LOG_CHUNK_BLOCKS, PUBLIC_RPC, SWAP_TOPICS, TRANSFER_TOPIC, WEI_PER_ETH,
    EvmRpcClient, RpcError, UnsupportedOperation, _to_int,
    to_checksum_lower, topic_to_address,
)
from app.services.blockchain.providers import (
    BlockchainDataProvider, ParsedTransaction,
)

logger = get_logger(__name__)

#: Wrapped ETH on Robinhood Chain mainnet. Verified on chain by symbol()
#: and decimals(): "WETH", 18.
WETH_MAINNET = "0x0bd7d308f8e1639fab988df18a8011f41eacad73"

#: The sentinel this codebase already uses for "the native asset", so
#: that `classify_parsed` — which compares `token_in_address` against the
#: native mint to decide BUY vs SELL — needs no change to work here.
#: On Solana that constant is the wrapped-SOL mint; this is its analogue.
NATIVE_SENTINEL = WETH_MAINNET

#: Below this, a net flow is dust from a rounding artefact or a fee
#: rebate rather than a leg of the trade.
_DUST = 1e-12

#: The burn/mint counterparty. A WETH transfer TO it is an unwrap.
ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"

# LOG_CHUNK_BLOCKS now lives in evm_rpc, beside the one reader that
# uses it; it is re-exported here for existing importers.

#: How far back a history scan reaches by default. Bounded so a caller
#: cannot accidentally ask a rate-limited endpoint for the whole chain;
#: an explicit argument raises it when a deeper backfill is wanted.
#:
#: MEASURED, AND SHORT: this chain produces ~9.8 blocks a second, so
#: 250,000 blocks is about SEVEN HOURS of history. Enough to see what a
#: wallet is doing now; not enough to judge its record.
DEFAULT_LOOKBACK_BLOCKS = 250_000


class RobinhoodProvider(BlockchainDataProvider):
    """Robinhood Chain, over JSON-RPC. Read-only."""

    def __init__(
        self,
        rpc_url: Optional[str] = None,
        network: str = "mainnet",
        weth_address: str = WETH_MAINNET,
        logs_url: Optional[str] = None,
    ):
        self.network = network
        self.rpc = EvmRpcClient(rpc_url or PUBLIC_RPC[network])
        #: RANGE QUERIES GO TO A SEPARATE ENDPOINT, and must.
        #:
        #: Alchemy's free tier refuses `eth_getLogs` over more than 10
        #: blocks — one second of this chain. The history scan asks for
        #: 50,000 at a time, so with the Alchemy URL configured every
        #: chunk was refused and wallet history came back empty. The
        #: public node accepts wide ranges (capped at 10,000 results,
        #: which `get_logs` splits around), so it is the default here,
        #: while single-transaction reads stay on the faster keyed
        #: endpoint. A deployment on a paid plan can point both at it.
        self.logs = EvmRpcClient(logs_url or PUBLIC_RPC[network])
        self.weth = to_checksum_lower(weth_address)
        self._decimals_cache: Dict[str, Optional[int]] = {}

    async def close(self) -> None:
        await self.rpc.close()
        await self.logs.close()

    # ── Interface ───────────────────────────────────────────────────

    async def validate_address(self, address: str) -> bool:
        """Well-formed as an EVM address. Delegates to the shared seam."""
        ok, _ = validate_address(address, Chain.ROBINHOOD)
        return ok

    async def get_transaction(
        self, signature: str, wallet_address: Optional[str] = None,
    ) -> Optional[ParsedTransaction]:
        """Fetch and parse one transaction.

        `wallet_address` is optional to satisfy the interface, and
        WITHOUT IT NOTHING IS CLASSIFIED AS A SWAP — see the module
        docstring. The caller that wants swap fields must say whose
        swap it is.
        """
        try:
            tx, receipt = await self.rpc.batch([
                ("eth_getTransactionByHash", [signature]),
                ("eth_getTransactionReceipt", [signature]),
            ])
        except (RpcError, httpx.HTTPError) as exc:
            logger.warning(
                "Transaction fetch failed",
                tx=signature[:18], error=safe_error(exc),
            )
            return None

        if not tx or not receipt:
            return None

        block = await self.rpc.get_block(tx["blockNumber"], False)
        return await self._parse(tx, receipt, block, wallet_address)

    async def get_wallet_transactions(
        self,
        wallet_address: str,
        before_signature: str | None = None,
        limit: int = 100,
        lookback_blocks: int = DEFAULT_LOOKBACK_BLOCKS,
    ) -> List[ParsedTransaction]:
        """A wallet's recent swaps, from ERC-20 Transfer topics.

        NO INDEXER AND NO API KEY. Phase 1 declared this impossible on
        plain RPC and raised. That was half right and worth correcting:
        a node cannot list transactions BY SENDER, but ERC-20 `Transfer`
        indexes `from` and `to` as topics, so every token movement a
        wallet was a party to IS queryable.

        And token movement is exactly what a swap is. A buy transfers the
        token TO the wallet; a sell transfers it FROM the wallet. Two
        topic-filtered queries per range therefore find both sides —
        verified against a known transaction before this was written.

        Choosing this over Bitquery or Alchemy is deliberate. It removes
        a third-party from the path, needs no key, and cannot rate-limit
        the product separately from the chain itself. The cost is speed,
        which matters for backfill and not for correctness.

        THE LIMITS, PLAINLY:

          * Only transactions with an ERC-20 transfer involving the
            wallet. A pure-ETH send is invisible — and irrelevant, since
            it is not a swap.
          * Deep history is slow. The public endpoint rate-limits hard,
            so a long lookback is many chunked calls with backoff.
            `lookback_blocks` bounds it rather than letting a caller
            accidentally request the genesis block.
          * `before_signature` is not implemented as a cursor; ordering
            is by block, newest first, and `limit` truncates.
        """
        wallet = to_checksum_lower(wallet_address)
        out: List[ParsedTransaction] = []
        for h in (await self._history_hashes(wallet, lookback_blocks))[:limit]:
            parsed = await self.get_transaction(h, wallet_address=wallet)
            if parsed is not None:
                out.append(parsed)
        return out

    async def iter_wallet_history(
        self,
        wallet_address: str,
        max_transactions: int = 2000,
        page_size: int = 100,
        start_cursor: Optional[str] = None,
        on_page=None,
        lookback_blocks: int = DEFAULT_LOOKBACK_BLOCKS,
    ):
        """Pages of a wallet's history, newest first — what ingestion calls.

        MISSING UNTIL NOW, and ingestion depends on it: `ingest.py`
        walks `provider.iter_wallet_history(...)`, a method only the
        Helius provider had. Adding a Robinhood wallet therefore raised
        AttributeError before a single transaction was read.

        Same contract as the Helius version. The cursor is the hash of
        the last transaction in the page, and `on_page(cursor,
        exhausted)` is called after the consumer has processed the page,
        so a crash replays at most one page — harmless, because rows are
        unique on (wallet, signature).

        Resumption: the list of hashes is recomputed, and paging restarts
        just after `start_cursor`. If that hash is no longer inside the
        lookback window, paging starts from the newest — replayed rows
        are no-ops, and silently skipping ones never stored would not be.
        """
        wallet = to_checksum_lower(wallet_address)
        hashes = await self._history_hashes(wallet, lookback_blocks)

        if start_cursor and start_cursor in hashes:
            hashes = hashes[hashes.index(start_cursor) + 1:]
        hashes = hashes[:max_transactions]

        if not hashes:
            if on_page:
                await on_page(start_cursor, True)
            return

        for i in range(0, len(hashes), page_size):
            chunk = hashes[i:i + page_size]
            page: List[ParsedTransaction] = []
            for h in chunk:
                parsed = await self.get_transaction(h, wallet_address=wallet)
                if parsed is not None:
                    page.append(parsed)
            if page:
                yield page
            if on_page:
                await on_page(chunk[-1], i + page_size >= len(hashes))

    async def _history_hashes(
        self, wallet: str, lookback_blocks: int,
    ) -> List[str]:
        """Transaction hashes the wallet was party to, newest first.

        Two topic-filtered queries — the wallet as sender, and as
        recipient — because one call cannot OR across topic POSITIONS.
        Ordered by (block, log index) rather than by query order, which
        is what "newest first" has to mean once the two result sets are
        merged.

        Raises if the range cannot be read in full. See
        `EvmRpcClient.get_logs`: a hole must fail, not shorten.
        """
        topic = "0x" + "0" * 24 + wallet[2:]
        # The head as the LOGS node sees it. The keyed endpoint can be a
        # few blocks ahead, and asking a node for blocks it has not
        # produced yet is refused or silently short.
        latest = await self.logs.block_number()
        start = max(0, latest - lookback_blocks)

        found: Dict[str, tuple] = {}
        for topics in (
            [TRANSFER_TOPIC, topic, None],
            [TRANSFER_TOPIC, None, topic],
        ):
            for log in await self.logs.get_logs(start, latest, topics):
                h = log.get("transactionHash")
                if not h:
                    continue
                position = (
                    _to_int(log.get("blockNumber")),
                    _to_int(log.get("logIndex")),
                )
                if h not in found or position < found[h]:
                    found[h] = position

        return sorted(found, key=lambda h: found[h], reverse=True)

    async def get_wallet_token_balances(
        self, wallet_address: str,
    ) -> Dict[str, float]:
        """Native balance only, keyed by the WETH sentinel.

        ERC-20 balances need the list of tokens to ask about — there is
        no "enumerate my tokens" call on EVM, unlike Solana's token
        accounts. Returning only what can actually be read is the honest
        answer; the ERC-20 half arrives with the indexer in phase 2.
        """
        wei = await self.rpc.get_balance(wallet_address)
        return {NATIVE_SENTINEL: wei / WEI_PER_ETH}

    # ── Parsing ─────────────────────────────────────────────────────

    async def _decimals(self, token: str) -> Optional[int]:
        token = to_checksum_lower(token)
        if token not in self._decimals_cache:
            self._decimals_cache[token] = (
                await self.rpc.get_token_decimals(token)
            )
        return self._decimals_cache[token]

    def _net_flows(
        self, receipt: dict, wallet: str,
    ) -> Dict[str, int]:
        """Raw net ERC-20 movement per token, from the wallet's view.

        Positive means the wallet ended up with more of it. Intermediate
        hops cancel out by construction, which is why netting beats
        reading the first and last transfer of a multi-hop route.
        """
        flows: Dict[str, int] = {}
        for log in receipt.get("logs") or []:
            topics = log.get("topics") or []
            if not topics or topics[0].lower() != TRANSFER_TOPIC:
                continue
            # An ERC-721 Transfer has a third indexed topic and no data;
            # skipping it keeps NFTs out of a fungible-amount sum.
            if len(topics) != 3:
                continue

            token = to_checksum_lower(log["address"])
            frm = to_checksum_lower(topic_to_address(topics[1]))
            to = to_checksum_lower(topic_to_address(topics[2]))
            amount = _to_int(log.get("data"))
            if amount == 0:
                continue

            if to == wallet:
                flows[token] = flows.get(token, 0) + amount
            if frm == wallet:
                flows[token] = flows.get(token, 0) - amount
        return flows

    @staticmethod
    def _venue(receipt: dict) -> Optional[str]:
        for log in receipt.get("logs") or []:
            topics = log.get("topics") or []
            if topics and topics[0].lower() in SWAP_TOPICS:
                return SWAP_TOPICS[topics[0].lower()]
        return None

    async def _native_received(
        self, tx: dict, wallet: str, fee_wei: int,
    ) -> int:
        """Wei of ETH `wallet` received in `tx`, from its balance change.

        Zero when the change cannot be attributed to this transaction
        alone. RAISES when the balances cannot be read: returning zero
        there would turn a transient failure into a permanently missed
        SELL, while raising lets the inbox retry (an `RpcError` is
        RETRYABLE).
        """
        block = _to_int(tx.get("blockNumber"))
        before, after, sent_before, sent_after = await self.rpc.batch([
            ("eth_getBalance", [wallet, hex(block - 1)]),
            ("eth_getBalance", [wallet, hex(block)]),
            ("eth_getTransactionCount", [wallet, hex(block - 1)]),
            ("eth_getTransactionCount", [wallet, hex(block)]),
        ])
        if None in (before, after, sent_before, sent_after):
            raise RpcError(
                "balance lookup failed, so it is unknown whether this "
                "transaction sold into ETH"
            )
        if _to_int(sent_after) - _to_int(sent_before) != 1:
            return 0
        return (
            _to_int(after) - _to_int(before) + fee_wei
            + _to_int(tx.get("value"))
        )

    async def _parse(
        self,
        tx: dict,
        receipt: dict,
        block: Optional[dict],
        wallet_address: Optional[str],
    ) -> ParsedTransaction:
        success = _to_int(receipt.get("status")) == 1
        gas_used = _to_int(receipt.get("gasUsed"))
        gas_price = _to_int(
            receipt.get("effectiveGasPrice") or tx.get("gasPrice")
        )
        fee_native = (gas_used * gas_price) / WEI_PER_ETH

        block_time = datetime.now(timezone.utc)
        if block and block.get("timestamp"):
            block_time = datetime.fromtimestamp(
                _to_int(block["timestamp"]), tz=timezone.utc,
            )

        venue = self._venue(receipt)

        parsed = ParsedTransaction(
            signature=tx.get("hash", ""),
            slot=_to_int(tx.get("blockNumber")),
            block_time=block_time,
            success=success,
            fee_sol=fee_native,
            transaction_type="SWAP" if venue else "TRANSFER",
            is_swap=False,
            dex=venue,
            program_id=to_checksum_lower(receipt.get("to") or tx.get("to")),
            raw_data={"tx": tx, "receipt": receipt},
        )

        # THE SAME GUARD THE SOLANA PARSER HAS. Net flows are meaningless
        # without a wallet to be net FOR, and a failed transaction moved
        # nothing regardless of what its logs say.
        if not wallet_address or not success or not venue:
            return parsed

        wallet = to_checksum_lower(wallet_address)
        raw_flows = self._net_flows(receipt, wallet)

        wallet_sent_tx = to_checksum_lower(tx.get("from")) == wallet

        # Native ETH the wallet spent as tx.value, folded into the WETH
        # position so a native-in swap and a WETH-in swap classify the
        # same way. The router's own wrap (a mint from the zero address
        # to the router) does not involve the wallet and is correctly
        # ignored by the flow netting, so nothing is double-counted.
        native_sent = _to_int(tx.get("value"))
        if native_sent and wallet_sent_tx:
            raw_flows[self.weth] = raw_flows.get(self.weth, 0) - native_sent

        # ── THE EXIT LEG, WHICH LOGS DO NOT SHOW ────────────────────
        #
        # A sell into native ETH ends with the router UNWRAPPING WETH and
        # forwarding ETH by internal call. Internal calls emit no log, so
        # the wallet's proceeds are invisible: the netting above sees a
        # token going out and nothing coming back, and the transaction
        # classifies as "not a swap".
        #
        # That is not a cosmetic gap. It is precisely the SELL half of
        # the copy loop — the exits — so leaving it unparsed would build
        # a system that can enter positions and never recognise leaving
        # one.
        #
        # `debug_traceTransaction` and `trace_transaction` would answer
        # this properly. Both are unavailable on the public endpoint
        # (verified: "the method does not exist/is not available"), so
        # the unwrap is inferred from its on-chain signature instead: a
        # WETH transfer to the zero address inside a transaction THIS
        # WALLET SENT.
        #
        # WHERE THIS IS WRONG, STATED PLAINLY. The unwrapped amount is
        # credited to the wallet, and in a transaction that routes to a
        # different recipient the ETH goes to that recipient instead.
        # It is bounded by requiring the wallet to be the sender, which
        # covers a user swapping for themselves — the case this product
        # copies. An indexer with traces in phase 2 replaces the
        # inference with a fact.
        if wallet_sent_tx:
            unwrapped = 0
            for log in receipt.get("logs") or []:
                topics = log.get("topics") or []
                if (
                    len(topics) == 3
                    and topics[0].lower() == TRANSFER_TOPIC
                    and to_checksum_lower(log["address"]) == self.weth
                    and to_checksum_lower(topic_to_address(topics[2]))
                    == ZERO_ADDRESS
                ):
                    unwrapped += _to_int(log.get("data"))
            if unwrapped:
                raw_flows[self.weth] = raw_flows.get(self.weth, 0) + unwrapped

        # ── A SELL INTO NATIVE ETH, WHICH NO LOG SHOWS AT ALL ───────
        #
        # The unwrap inference above covers routes through WETH. Uniswap
        # v4 pools pair tokens with NATIVE ETH directly — 54% of new v4
        # pools, measured — and the PoolManager pays the seller by
        # internal call. No WETH moves, nothing is logged, and a real sell
        # arrived here as "token out, nothing back": AMBIGUOUS, never a
        # SELL, and so never mirrored as an exit. Found on live mainnet
        # traffic, not in review.
        #
        # The wallet's ETH balance is the fact the logs are missing. What
        # it received is its balance change across the block, plus the
        # gas it paid, plus any value it sent. Verified against real
        # sells: EXACT to the wei, and on a pool whose hook takes 1% it
        # matched what the seller received rather than the pool's own
        # Swap event, which reports the amount before the hook's cut.
        #
        # Only when it can be attributed. The wallet must have sent this
        # transaction and exactly ONE transaction in the block — the
        # nonce says so — or the balance change mixes several trades.
        # Still inferred, not traced: ETH sent to the wallet by someone
        # else in the same block would be counted. `debug_trace*` would
        # make it a fact, and is not available on the public endpoint.
        outgoing_raw = [v for v in raw_flows.values() if v < 0]
        incoming_raw = [v for v in raw_flows.values() if v > 0]
        if (
            wallet_sent_tx
            and not raw_flows.get(self.weth)
            and outgoing_raw and not incoming_raw
        ):
            received = await self._native_received(
                tx, wallet, gas_used * gas_price,
            )
            if received > 0:
                raw_flows[self.weth] = received

        scaled: List[Tuple[str, float]] = []
        for token, raw in raw_flows.items():
            decimals = await self._decimals(token)
            if decimals is None:
                # Cannot scale it, so cannot state an amount. Skipping it
                # is safer than guessing 18 — USDG on this chain is 6,
                # and that error is a factor of a trillion.
                logger.warning("Unknown token decimals", token=token)
                continue
            value = raw / (10 ** decimals)
            if abs(value) > _DUST:
                scaled.append((token, value))

        outgoing = sorted([f for f in scaled if f[1] < 0], key=lambda f: f[1])
        incoming = sorted(
            [f for f in scaled if f[1] > 0], key=lambda f: -f[1]
        )
        if not outgoing or not incoming:
            # A swap by the pool's reckoning, but this wallet was not
            # both sides of it — a router, an LP, or a fee recipient.
            return parsed

        token_in, amount_in = outgoing[0]
        token_out, amount_out = incoming[0]

        parsed.is_swap = True
        parsed.token_in_address = token_in
        parsed.token_in_amount = abs(amount_in)
        parsed.token_out_address = token_out
        parsed.token_out_amount = amount_out

        # The native leg, whichever side it is on. `classify_parsed`
        # reads this to decide BUY vs SELL, so it must be the ETH value
        # of the trade and not the token quantity.
        if token_in == self.weth:
            parsed.value_sol = abs(amount_in)
        elif token_out == self.weth:
            parsed.value_sol = amount_out

        return parsed
