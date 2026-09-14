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
from app.services.blockchain.chains import Chain, validate_address
from app.services.blockchain.evm_rpc import (
    PUBLIC_RPC, TRANSFER_TOPIC, EvmRpcClient, RpcError, _to_int,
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

#: How often the WebSocket transport also SWEEPS by `eth_getLogs`.
#:
#: A push subscription has two blind spots, and both lose trades without
#: any error: the seconds between a dropped socket and its replacement,
#: and a subscription the provider stops serving while the socket stays
#: open. The sweep re-reads everything since the last block it verified,
#: so either gap is closed within this interval. Duplicates it produces
#: are suppressed by the recent cache and, failing that, by the receive
#: boundary's idempotency — a repeated detection costs nothing, a missed
#: one costs a trade.
SWEEP_INTERVAL_SECONDS = 30.0

#: Widest range one sweep will re-read. Beyond it the listener was not
#: watching for a long time (hours), and the oldest part is reported
#: rather than silently scanned for minutes on a rate-limited node.
MAX_SWEEP_BLOCKS = 500_000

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
        logs_url: Optional[str] = None,
        sweep_interval: float = SWEEP_INTERVAL_SECONDS,
    ):
        self.on_event = on_event
        self.network = network
        self.rpc = EvmRpcClient(rpc_url or PUBLIC_RPC[network])
        #: Range scans go to their own endpoint. Alchemy's free tier
        #: refuses `eth_getLogs` over more than 10 blocks — one second of
        #: this chain — so a sweep or poll sent to it always fails. See
        #: `ROBINHOOD_LOGS_RPC_URL`.
        self.logs = EvmRpcClient(logs_url or PUBLIC_RPC[network])
        #: A JSON-RPC-over-WebSocket URL, if the deployment has one.
        #: The public sequencer feed is NOT one and must not be passed
        #: here — see the module docstring.
        self.ws_url = ws_url
        self.poll_interval = poll_interval
        self.sweep_interval = sweep_interval

        self.status = ListenerStatus.STOPPED
        self._watched: Set[str] = set()
        self._running = False
        self._task: Optional[asyncio.Task] = None
        #: Highest block VERIFIED by a successful scan. Advanced only
        #: after a scan succeeds, so a failed one is re-read next time.
        self._last_block: Optional[int] = None
        #: Insertion-ordered, so the oldest entry is the one evicted.
        self._recent: Dict[str, None] = {}

        # WebSocket subscription state. Created per connection.
        self._dirty: Optional[asyncio.Event] = None
        self._sub_ids: List[str] = []
        self._sub_generation = 0
        #: eth_subscribe request id -> the generation that sent it, so a
        #: confirmation that arrives after a newer set was requested is
        #: recognised as stale and cancelled rather than leaked.
        self._pending_subs: Dict[int, int] = {}
        self._request_seq = 0

        # Reported to the health endpoint, so "is it working" is
        # answered with counters rather than a hardcoded string.
        self.events_received = 0
        self.duplicate_notifications = 0
        self.failed_acceptances = 0
        self.reconnect_count = 0
        self.subscription_updates = 0
        self.sweeps = 0
        self.sweep_failures = 0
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

    async def subscribe_wallet(self, wallet_address: str) -> bool:
        """Watch a wallet. Idempotent, and effective on a LIVE socket.

        THE RUNTIME MANAGER'S INTERFACE. `sync_subscriptions` and
        `register_wallet` call `subscribe_wallet` / `unsubscribe_wallet`
        — the Solana listener's names. This class only had `subscribe`
        and `unsubscribe`, so the first Robinhood wallet the reconciler
        tried to watch raised AttributeError on every pass and was never
        monitored. It went unnoticed because with zero wallets the loop
        that calls it never runs.

        And adding to the watched set was not enough on its own: the
        WebSocket transport sent `eth_subscribe` once, at connect time,
        so a wallet added afterwards was watched in name only until the
        next reconnect. Now the change is applied to the open socket.

        Refuses a non-EVM address. The manager filters by chain, and this
        is the second line: a base58 address lowercased into a topic is a
        filter that silently matches nothing, forever.
        """
        ok, error = validate_address(wallet_address, Chain.ROBINHOOD)
        if not ok:
            logger.warning(
                "Refusing to watch a non-EVM address",
                address=str(wallet_address)[:12], error=error,
            )
            return False

        address = wallet_address.lower()
        if address not in self._watched:
            self._watched.add(address)
            self._mark_dirty()
        return True

    async def unsubscribe_wallet(self, wallet_address: str) -> bool:
        address = str(wallet_address).lower()
        if address in self._watched:
            self._watched.discard(address)
            self._mark_dirty()
        return True

    #: The Phase 3 names, kept so existing callers keep working.
    subscribe = subscribe_wallet
    unsubscribe = unsubscribe_wallet

    def _mark_dirty(self) -> None:
        """Ask the connection task to re-send the subscription set.

        A flag rather than a send from here: the reconciler adds wallets
        one call at a time, and coalescing means ten additions cost one
        update rather than ten. It also keeps every socket write on the
        connection's own task.
        """
        if self._dirty is not None:
            self._dirty.set()

    def _next_request_id(self) -> int:
        self._request_seq += 1
        return self._request_seq

    def _filters(self) -> List[list]:
        """Two filters that together cover every watched wallet.

        One per topic POSITION — the wallet as sender, and as recipient —
        with every watched wallet as an OR inside the position. Two
        subscriptions in total, however many wallets, instead of two per
        wallet. Verified: Alchemy accepts an OR-list here.

        Never called with nothing watched: an EMPTY list in a topic
        position is a wildcard, and would subscribe to every Transfer on
        the chain.
        """
        topics = [self._topic(w) for w in sorted(self._watched)]
        return [
            [TRANSFER_TOPIC, topics, None],
            [TRANSFER_TOPIC, None, topics],
        ]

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
        await self.logs.close()
        self.status = ListenerStatus.STOPPED

    async def _run_once(self) -> None:
        if self.ws_url:
            await self._run_websocket()
        else:
            await self._run_polling()

    # ── Scanning: shared by both transports ─────────────────────────

    async def _sweep(self) -> bool:
        """Scan from the last verified block to the head.

        The polling transport IS this, on a short interval. The
        WebSocket transport runs it on a long one as its completeness
        guarantee.

        With nothing watched there is nothing to verify, so the mark is
        dropped: a wallet added an hour later must be watched from THEN,
        not handed an hour of trades it was never subscribed for — each
        of which would arrive looking like a fresh signal to copy.
        """
        if not self._watched:
            self._last_block = None
            return True

        head = await self.logs.block_number()
        if self._last_block is None:
            self._last_block = head
            return True
        if head <= self._last_block:
            return True

        # Deliberately re-reads a few blocks. See POLL_OVERLAP_BLOCKS: a
        # skipped block is a missed trade, a repeated one is free.
        from_block = max(0, self._last_block - POLL_OVERLAP_BLOCKS)
        if head - from_block > MAX_SWEEP_BLOCKS:
            logger.warning(
                "Sweep window capped; the oldest blocks were not re-read",
                unverified_from=from_block, unverified_to=head - MAX_SWEEP_BLOCKS,
            )
            from_block = head - MAX_SWEEP_BLOCKS

        self.sweeps += 1
        if await self._scan(from_block, head):
            # ONLY after success. It used to be advanced unconditionally
            # by the poll loop, even when the scan had failed and
            # returned early — so the comment promising a re-read was
            # false, and every block in a failed window was a trade that
            # nothing would ever look at again.
            self._last_block = head
            return True
        self.sweep_failures += 1
        return False

    async def _scan(self, from_block: int, to_block: int) -> bool:
        """One pass over a block range for every watched wallet.

        Two queries for ALL wallets (see `_filters`), not two per wallet.
        Returns False if the range could not be read in full, in which
        case nothing is advanced and the next sweep reads it again.

        Deduplicated per (wallet, transaction) within the pass. One swap
        emits several Transfer logs and is matched by both topic queries
        — observed live, the same hash twice in one scan — and the
        boundary, while idempotent, charges a database round trip to be
        told so.
        """
        if not self._watched:
            return True

        logs: List[dict] = []
        try:
            for topics in self._filters():
                logs.extend(
                    await self.logs.get_logs(from_block, to_block, topics)
                )
        except RpcError as exc:
            # Degraded, not dead: the caller keeps the old mark.
            self.status = ListenerStatus.DEGRADED
            self.last_error = safe_error(exc)
            logger.warning(
                "Log scan failed",
                from_block=from_block, to_block=to_block,
                error=self.last_error,
            )
            return False

        logs.sort(key=lambda l: (
            _to_int(l.get("blockNumber")), _to_int(l.get("logIndex")),
        ))
        seen: Set[tuple] = set()
        for log in logs:
            tx_hash = log.get("transactionHash")
            for wallet in self._wallets_for(log):
                if (wallet, tx_hash) in seen:
                    continue
                seen.add((wallet, tx_hash))
                await self._emit(tx_hash, wallet)

        self.status = ListenerStatus.CONNECTED
        return True

    # ── Polling transport ───────────────────────────────────────────

    async def _run_polling(self) -> None:
        """Sweep on a short interval. Needs no API key."""
        self.status = ListenerStatus.CONNECTED
        self.connected_at = datetime.now(timezone.utc)
        logger.info("Robinhood listener started", transport="POLLING")

        while self._running:
            await self._sweep()
            await asyncio.sleep(self.poll_interval)

    # ── WebSocket transport ─────────────────────────────────────────

    async def _run_websocket(self) -> None:
        """`eth_subscribe` to logs, plus a periodic completeness sweep.

        Requires JSON-RPC over WebSocket. The public sequencer feed does
        not speak it; a provider endpoint such as Alchemy does.
        """
        import websockets

        self._dirty = asyncio.Event()
        self._sub_ids = []
        self._pending_subs = {}

        async with websockets.connect(self.ws_url, open_timeout=20) as ws:
            self.status = ListenerStatus.CONNECTED
            self.connected_at = datetime.now(timezone.utc)
            logger.info("Robinhood listener started", transport="WEBSOCKET")

            # Subscribe BEFORE sweeping. The other order leaves a window
            # between the end of the scan and the start of the
            # subscription in which a trade is seen by neither.
            await self._resubscribe(ws)
            await self._sweep()
            loop = asyncio.get_running_loop()
            next_sweep = loop.time() + self.sweep_interval

            recv = asyncio.ensure_future(ws.recv())
            changed = asyncio.ensure_future(self._dirty.wait())
            try:
                while self._running:
                    done, _ = await asyncio.wait(
                        {recv, changed},
                        timeout=max(0.0, next_sweep - loop.time()),
                        return_when=asyncio.FIRST_COMPLETED,
                    )

                    if changed in done:
                        self._dirty.clear()
                        await self._resubscribe(ws)
                        changed = asyncio.ensure_future(self._dirty.wait())

                    if recv in done:
                        # A closed socket raises here, which ends this
                        # connection and hands control back to start().
                        raw = recv.result()
                        recv = asyncio.ensure_future(ws.recv())
                        await self._handle_frame(ws, raw)

                    if loop.time() >= next_sweep:
                        await self._sweep()
                        next_sweep = loop.time() + self.sweep_interval
            finally:
                recv.cancel()
                changed.cancel()
                self._dirty = None

    async def _resubscribe(self, ws) -> None:
        """Replace the live subscriptions with ones for the current set.

        MAKE BEFORE BREAK. The new subscriptions are requested before
        the old ones are cancelled, so there is no instant at which a
        still-watched wallet is uncovered. The overlap delivers some
        events twice; those are suppressed as duplicates. A removed
        wallet's stragglers from the old subscription are dropped by
        `_wallets_for`, which only answers for wallets still watched.
        """
        self._sub_generation += 1
        old, self._sub_ids = self._sub_ids, []

        if self._watched:
            for topics in self._filters():
                request_id = self._next_request_id()
                self._pending_subs[request_id] = self._sub_generation
                await ws.send(json.dumps({
                    "jsonrpc": "2.0", "id": request_id,
                    "method": "eth_subscribe",
                    "params": ["logs", {"topics": topics}],
                }))

        for sub_id in old:
            await self._send_unsubscribe(ws, sub_id)
        self.subscription_updates += 1

    async def _send_unsubscribe(self, ws, sub_id: str) -> None:
        await ws.send(json.dumps({
            "jsonrpc": "2.0", "id": self._next_request_id(),
            "method": "eth_unsubscribe", "params": [sub_id],
        }))

    async def _handle_frame(self, ws, raw) -> None:
        msg = json.loads(raw)

        request_id = msg.get("id")
        if request_id is not None:
            generation = self._pending_subs.pop(request_id, None)
            if generation is None:
                return  # an unsubscribe acknowledgement
            if "error" in msg:
                # Surfaced, not swallowed: a refused subscription is a
                # listener that is watching nothing while reporting
                # connected. Raising ends the connection, and start()
                # retries with backoff and records why.
                raise RpcError(f"eth_subscribe refused: {msg['error']}")
            sub_id = msg.get("result")
            if generation == self._sub_generation:
                self._sub_ids.append(sub_id)
            else:
                # Confirmed after a newer set was requested. Cancel it,
                # or it streams for the life of the connection.
                await self._send_unsubscribe(ws, sub_id)
            return

        if msg.get("method") != "eth_subscription":
            return
        log = (msg.get("params") or {}).get("result") or {}
        if log.get("removed"):
            return
        tx_hash = log.get("transactionHash")
        if not tx_hash:
            return
        for wallet in self._wallets_for(log):
            await self._emit(tx_hash, wallet)

    def _wallets_for(self, log: dict) -> List[str]:
        """Every watched wallet this log belongs to.

        A subscription filters server-side, but the delivered frame does
        not say which filter matched, so the wallets are recovered from
        the indexed topics. A LIST, because one transfer can be between
        two watched wallets and belongs to both.
        """
        topics = log.get("topics") or []
        out: List[str] = []
        for topic in topics[1:3]:
            if not topic:
                continue
            candidate = "0x" + topic[-40:].lower()
            if candidate in self._watched and candidate not in out:
                out.append(candidate)
        return out

    def _wallet_for(self, log: dict) -> Optional[str]:
        """The first watched wallet in a log. Kept for existing callers."""
        wallets = self._wallets_for(log)
        return wallets[0] if wallets else None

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
            "live_subscriptions": len(self._sub_ids),
            "subscription_updates": self.subscription_updates,
            "sweeps": self.sweeps,
            "sweep_failures": self.sweep_failures,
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
