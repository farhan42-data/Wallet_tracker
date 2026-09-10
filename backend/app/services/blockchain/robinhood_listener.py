"""Real-time detection on Robinhood Chain.

PHASE 3 OF THE ROBINHOOD CHAIN MIGRATION. Detects that a watched wallet
traded and hands the fact to the durable receive boundary. It does not
parse, decide, or execute — those already exist, are chain-agnostic, and
must not be duplicated here.

WHY THIS IS SO MUCH SMALLER THAN THE SOLANA LISTENER

Because the hard part is already built and is not chain-specific. The
receive boundary does one indexed INSERT and returns; claiming, leasing,
fencing, parsing, deciding and executing all happen later in workers
that never learn which chain produced the row. A listener's entire job
is to call `on_event` with a transaction id and a wallet, exactly as the
Solana listener does.

TRANSPORTS, AND WHY THERE ARE TWO

The documented `wss://feed.*.chain.robinhood.com` is an ARBITRUM
SEQUENCER FEED, not a JSON-RPC endpoint. Probed directly: it ignores
`eth_subscribe` entirely and pushes frames of the form

    {"version":1,"messages":[{"sequenceNumber":…,"message":{…,"l2Msg":…}}]}

where `blockNumber` in the header is the L1 block and `l2Msg` is a
base64, batched, Arbitrum-encoded blob of L2 transactions. Extracting
transactions from it means reimplementing a meaningful part of an
Arbitrum node — fragile, and wrong to own here.

So:

  WSS      `eth_subscribe` to `logs`, filtered by topic. Standard, push
           based, low latency. Needs a provider that exposes JSON-RPC
           over WebSocket — Alchemy does; the public feed does not.

  POLLING  `eth_getLogs` on an interval, same topic filters. No API key,
           works on the public endpoint today, and higher latency by
           construction.

Polling is the default precisely because it needs nothing. A deployment
that sets a WebSocket URL gets the better transport; one that does not
still works. The alternative — requiring a key before anything can be
demonstrated — would have made this phase unverifiable.

DETECTION IS BY ERC-20 TRANSFER TOPIC, exactly as the history scan in
phase 2. A buy transfers the token TO the wallet and a sell transfers it
FROM the wallet, so both sides are found by filtering the two indexed
topic positions. That symmetry is deliberate: history and live detection
find the same set of transactions, so a wallet's backfill and its live
feed cannot disagree about what counts as a trade.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from enum import Enum as PyEnum
from typing import Callable, Coroutine, Dict, List, Optional, Set

import httpx

from app.core.logging import get_logger, safe_error
from app.services.blockchain.evm_rpc import (
    PUBLIC_RPC, TRANSFER_TOPIC, EvmRpcClient, RpcError,
)
# The provenance capability is an OBJECT, not a string, and is imported
# from the module that owns it. That is the whole design: a listener can
# hold it because it genuinely observed the chain, and nothing else can
# forge REAL_EXTERNAL by writing the words into a dict.
from app.services.blockchain.listener import (
    EVENT_SOURCE_REAL_EXTERNAL, PROVENANCE_KEY, _REAL_EXTERNAL_CAPABILITY,
)

logger = get_logger(__name__)

#: How often the polling transport asks for new logs. Two seconds is the
#: same order as this chain's block time, so it is roughly one query per
#: block — fast enough that detection latency is dominated by the block
#: itself rather than by the poll, and slow enough not to exhaust a
#: rate-limited public endpoint.
POLL_INTERVAL_SECONDS = 2.0

#: Blocks re-examined on each poll beyond the last one seen.
#:
#: NOT an optimisation — a correctness margin. A reorg, a slow node, or a
#: poll that lands mid-block can otherwise skip a block entirely, and a
#: skipped block is a MISSED TRADE that nothing later recovers. Overlap
#: costs duplicate detections, and duplicates are already free: the
#: receive boundary is idempotent on (wallet, tx id).
POLL_OVERLAP_BLOCKS = 3

MAX_BACKOFF_SECONDS = 60

#: Recently accepted (wallet, tx) pairs remembered in process.
#:
#: A swap emits several ERC-20 Transfer logs, and the WebSocket delivers
#: one push PER LOG — measured live, the same transaction arrived three
#: times in four seconds. The polling path deduplicated within a scan;
#: the push path had no equivalent, so every swap cost several redundant
#: round trips to the receive boundary.
#:
#: Bounded, because an unbounded set in a process watching a busy chain
#: is a slow memory leak. Eviction is harmless: the boundary is
#: idempotent on (wallet, tx id), so a forgotten entry costs one wasted
#: insert attempt, never a double trade.
RECENT_CACHE_SIZE = 1024


class ListenerStatus(str, PyEnum):
    """Mirrors the Solana listener's states so health reporting is one shape."""

    STOPPED = "STOPPED"
    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    RECONNECTING = "RECONNECTING"
    DEGRADED = "DEGRADED"
    ERROR = "ERROR"


class RobinhoodListener:
    """Watches wallets on Robinhood Chain and reports their trades."""

    def __init__(
        self,
        on_event: Optional[Callable[[dict], Coroutine]] = None,
        rpc_url: Optional[str] = None,
        ws_url: Optional[str] = None,
        network: str = "mainnet",
        poll_interval: float = POLL_INTERVAL_SECONDS,
    ):
        self.on_event = on_event
        self.network = network
        self.rpc = EvmRpcClient(rpc_url or PUBLIC_RPC[network])
        #: A JSON-RPC-over-WebSocket URL, if the deployment has one.
        #: The public sequencer feed is NOT one and must not be passed
        #: here — see the module docstring.
        self.ws_url = ws_url
        self.poll_interval = poll_interval

        self.status = ListenerStatus.STOPPED
        self._watched: Set[str] = set()
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self._last_block: Optional[int] = None
        #: Insertion-ordered, so the oldest entry is the one evicted.
        self._recent: Dict[str, None] = {}

        # Reported to the health endpoint, so "is it working" is
        # answered with counters rather than a hardcoded string.
        self.events_received = 0
        self.duplicate_notifications = 0
        self.failed_acceptances = 0
        self.reconnect_count = 0
        self.last_event_at: Optional[datetime] = None
        self.connected_at: Optional[datetime] = None
        self.last_error: Optional[str] = None

    # ── Subscriptions ───────────────────────────────────────────────

    @property
    def transport(self) -> str:
        return "WEBSOCKET" if self.ws_url else "POLLING"

    @property
    def subscribed_wallets(self) -> List[str]:
        return sorted(self._watched)

    def _topic(self, address: str) -> str:
        return "0x" + "0" * 24 + address.lower()[2:]

    async def subscribe(self, wallet_address: str) -> bool:
        """Watch a wallet. Idempotent."""
        self._watched.add(wallet_address.lower())
        return True

    async def unsubscribe(self, wallet_address: str) -> bool:
        self._watched.discard(wallet_address.lower())
        return True

    # ── Lifecycle ───────────────────────────────────────────────────

    async def start(self) -> None:
        """Run until stopped, reconnecting with backoff.

        Never returns on its own. The caller creates a task; an
        exception inside one cycle must not end the listener, because a
        listener that quits on a transient network error is a listener
        that silently stops watching.
        """
        self._running = True
        backoff = 1.0

        while self._running:
            try:
                self.status = ListenerStatus.CONNECTING
                await self._run_once()
                backoff = 1.0
            except asyncio.CancelledError:
                raise
            except Exception as exc:                     # noqa: BLE001
                self.last_error = safe_error(exc)
                self.status = ListenerStatus.RECONNECTING
                self.reconnect_count += 1
                logger.warning(
                    "Robinhood listener cycle failed; retrying",
                    error=self.last_error, backoff=backoff,
                )
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)

        self.status = ListenerStatus.STOPPED

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
        await self.rpc.close()
        self.status = ListenerStatus.STOPPED

    async def _run_once(self) -> None:
        if self.ws_url:
            await self._run_websocket()
        else:
            await self._run_polling()

    # ── Polling transport ───────────────────────────────────────────

    async def _run_polling(self) -> None:
        """Ask for new logs on an interval. Needs no API key."""
        self._last_block = await self.rpc.block_number()
        self.status = ListenerStatus.CONNECTED
        self.connected_at = datetime.now(timezone.utc)
        logger.info(
            "Robinhood listener started",
            transport="POLLING", from_block=self._last_block,
        )

        while self._running:
            await asyncio.sleep(self.poll_interval)
            if not self._watched:
                continue

            latest = await self.rpc.block_number()
            if latest <= (self._last_block or 0):
                continue

            # Deliberately re-reads a few blocks. See POLL_OVERLAP_BLOCKS:
            # a skipped block is a missed trade, a repeated one is free.
            from_block = max(0, (self._last_block or latest) - POLL_OVERLAP_BLOCKS)
            await self._scan(from_block, latest)
            self._last_block = latest

    async def _scan(self, from_block: int, to_block: int) -> None:
        """One pass over a block range for every watched wallet.

        Deduplicated PER WALLET within the pass. One swap emits several
        Transfer logs and is matched by both topic queries, so the same
        transaction arrives repeatedly — observed live, the same hash
        emitted twice in a single scan.

        The receive boundary is idempotent on (wallet, tx id), so this
        was never a correctness problem. It was a cost one: every
        duplicate is a database round trip to be told something already
        known, on a path whose whole design is to stay cheap enough to
        keep up with a chain.
        """
        for wallet in list(self._watched):
            topic = self._topic(wallet)
            for topics in (
                [TRANSFER_TOPIC, topic, None],
                [TRANSFER_TOPIC, None, topic],
            ):
                try:
                    logs = await self.rpc.call("eth_getLogs", [{
                        "fromBlock": hex(from_block),
                        "toBlock": hex(to_block),
                        "topics": topics,
                    }]) or []
                except (RpcError, httpx.HTTPError) as exc:
                    # Degraded, not dead. The next poll re-reads this
                    # range because `_last_block` is only advanced after
                    # a successful scan.
                    self.status = ListenerStatus.DEGRADED
                    self.last_error = safe_error(exc)
                    logger.warning(
                        "Log scan failed",
                        wallet=wallet[:12], error=self.last_error,
                    )
                    return

                for log in logs:
                    await self._emit(log.get("transactionHash"), wallet)

            self.status = ListenerStatus.CONNECTED

    # ── WebSocket transport ─────────────────────────────────────────

    async def _run_websocket(self) -> None:
        """`eth_subscribe` to logs. Requires JSON-RPC over WebSocket.

        The public sequencer feed does not speak this protocol; a
        provider endpoint such as Alchemy does.
        """
        import websockets

        async with websockets.connect(self.ws_url, open_timeout=20) as ws:
            self.status = ListenerStatus.CONNECTED
            self.connected_at = datetime.now(timezone.utc)
            logger.info("Robinhood listener started", transport="WEBSOCKET")

            # One subscription per wallet per topic position. Filtering
            # server-side matters: subscribing to every Transfer on a
            # chain doing thousands per minute would deliver a firehose
            # to be discarded locally.
            sub_id = 0
            for wallet in list(self._watched):
                topic = self._topic(wallet)
                for topics in (
                    [TRANSFER_TOPIC, topic, None],
                    [TRANSFER_TOPIC, None, topic],
                ):
                    sub_id += 1
                    await ws.send(json.dumps({
                        "jsonrpc": "2.0", "id": sub_id,
                        "method": "eth_subscribe",
                        "params": ["logs", {"topics": topics}],
                    }))

            while self._running:
                raw = await ws.recv()
                msg = json.loads(raw)
                if msg.get("method") != "eth_subscription":
                    continue
                log = (msg.get("params") or {}).get("result") or {}
                tx_hash = log.get("transactionHash")
                if not tx_hash:
                    continue
                wallet = self._wallet_for(log)
                if wallet:
                    await self._emit(tx_hash, wallet)

    def _wallet_for(self, log: dict) -> Optional[str]:
        """Which watched wallet this log belongs to.

        A subscription filters server-side, but the delivered frame does
        not say which of our subscriptions matched it, so the wallet is
        recovered from the indexed topics.
        """
        topics = log.get("topics") or []
        for topic in topics[1:3]:
            if not topic:
                continue
            candidate = "0x" + topic[-40:].lower()
            if candidate in self._watched:
                return candidate
        return None

    # ── The durable boundary ────────────────────────────────────────

    async def _emit(self, tx_hash: Optional[str], wallet: str) -> None:
        """Hand one detection to the receive boundary. Nothing more.

        THE EVENT SHAPE MATCHES THE SOLANA LISTENER'S EXACTLY, because
        `receive_observation` is chain-agnostic and reads `signature` and
        `wallet_address`. Keeping the key named `signature` for what EVM
        calls a transaction hash is deliberate: the durable schema, the
        idempotency key and every downstream consumer already use that
        name, and renaming it here would fork the pipeline in two for a
        vocabulary preference.

        `_REAL_EXTERNAL_CAPABILITY` is attached because this listener
        genuinely observed the chain. It is an object rather than a
        string precisely so that nothing which did not observe the chain
        can claim to have done so.
        """
        if not tx_hash or not self.on_event:
            return

        key = f"{wallet}:{tx_hash}"
        if key in self._recent:
            self.duplicate_notifications += 1
            return

        event = {
            "type": "wallet_transaction",
            "signature": tx_hash,
            "wallet_address": wallet,
            "subscription_id": None,
            "slot": None,
            "logs": [],
            "err": None,
            "detected_at": datetime.now(timezone.utc).isoformat(),
            "event_source": EVENT_SOURCE_REAL_EXTERNAL,
            PROVENANCE_KEY: _REAL_EXTERNAL_CAPABILITY,
        }

        try:
            outcome = await self.on_event(event)
        except Exception as exc:                          # noqa: BLE001
            # A failed acceptance must NOT be counted as received. The
            # Solana listener learned this the hard way: recording the
            # signature locally before the database confirmed it meant a
            # swallowed exception consumed the event permanently.
            self.failed_acceptances += 1
            self.last_error = safe_error(exc)
            logger.warning(
                "Receive boundary rejected an event",
                tx=str(tx_hash)[:18], error=self.last_error,
            )
            return

        if getattr(outcome, "duplicate", False):
            self.duplicate_notifications += 1
            return

        # REMEMBERED ONLY AFTER THE BOUNDARY ACCEPTED IT.
        #
        # This ordering is the whole point. The Solana listener recorded
        # a signature locally BEFORE the database confirmed it, so a
        # swallowed exception consumed the event permanently — the
        # listener believed it was done and never retried. Every early
        # return above leaves the key unrecorded, so a failed acceptance
        # is seen again on the next delivery.
        self._recent[key] = None
        while len(self._recent) > RECENT_CACHE_SIZE:
            self._recent.pop(next(iter(self._recent)))

        self.events_received += 1
        self.last_event_at = datetime.now(timezone.utc)

    # ── Health ──────────────────────────────────────────────────────

    def health(self) -> dict:
        return {
            "status": self.status.value,
            "chain": "ROBINHOOD",
            "network": self.network,
            "transport": self.transport,
            "connected": self.status is ListenerStatus.CONNECTED,
            "subscribed_wallet_count": len(self._watched),
            "subscribed_wallets": self.subscribed_wallets,
            "events_received": self.events_received,
            "duplicate_notifications": self.duplicate_notifications,
            "failed_acceptances": self.failed_acceptances,
            "reconnect_count": self.reconnect_count,
            "last_block_scanned": self._last_block,
            "connected_at": (
                self.connected_at.isoformat() if self.connected_at else None
            ),
            "last_event_at": (
                self.last_event_at.isoformat() if self.last_event_at else None
            ),
            "last_error": self.last_error,
            "detail": (
                f"{self.transport} transport, watching "
                f"{len(self._watched)} wallet(s)."
            ),
        }
