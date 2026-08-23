"""Blockchain WebSocket listener — live wallet monitoring (§12).

Requirements:
- Low latency
- Automatic reconnect with exponential backoff
- Heartbeat
- Deduplication via signature + instruction index
- Persistent processing state
- Idempotency
"""

from __future__ import annotations

import asyncio
from collections import OrderedDict
import json
from datetime import datetime, timezone
from enum import Enum as PyEnum
from typing import Any, Callable, Coroutine

import websockets
from websockets.exceptions import ConnectionClosed

from app.core.config import settings
from app.core.logging import get_logger, redact_url, safe_error
from app.services.observability.trace import (
    EVENT_SOURCE_FIXTURE,
    EVENT_SOURCE_INJECTED,
    EVENT_SOURCE_REAL_EXTERNAL,
    EVENT_SOURCE_UNKNOWN,
)

logger = get_logger(__name__)

# ── Real-external provenance ─────────────────────────────────────────
#
# `REAL_EXTERNAL` is the whole of Gate H's evidence, so the authority to
# apply it must be structurally separate from the string itself.
#
# It used to be the string: the pipeline read `event["event_source"]`, so
# anything able to build a dict could declare itself a genuine chain
# event. The documentation claimed only the ingestion boundary could
# apply the label while the implementation enforced nothing.
#
# The authority is now this object's IDENTITY. It is module-private and
# is attached to the event here, at the only place an event genuinely
# arrives from the chain; `resolve_event_source` grants REAL_EXTERNAL
# only when the object it finds *is* this one. A declared string is
# never sufficient, and a forged one is downgraded rather than honoured.
_REAL_EXTERNAL_CAPABILITY = object()

#: Key the capability travels under. Its value is an object, not a
#: string, so it cannot survive JSON or be typed into a fixture.
PROVENANCE_KEY = "_provenance"


def resolve_event_source(event: dict) -> str:
    """The trustworthy provenance label for an event.

    REAL_EXTERNAL requires the capability. FIXTURE and INJECTED are
    self-declared, which is fine — neither is evidence of anything, and
    both must keep working for tests. Anything else, including a *claimed*
    REAL_EXTERNAL without the capability, is UNKNOWN: an unproven claim is
    downgraded, never honoured.
    """
    if event.get(PROVENANCE_KEY) is _REAL_EXTERNAL_CAPABILITY:
        return EVENT_SOURCE_REAL_EXTERNAL

    declared = event.get("event_source", EVENT_SOURCE_UNKNOWN)
    if declared in (EVENT_SOURCE_FIXTURE, EVENT_SOURCE_INJECTED):
        return declared
    return EVENT_SOURCE_UNKNOWN

# Maximum reconnect backoff
MAX_BACKOFF_SECONDS = 60
HEARTBEAT_INTERVAL = 30


class ListenerStatus(str, PyEnum):
    """Real listener states (§8, §104). Never hardcoded by callers."""
    STOPPED = "STOPPED"
    CONNECTING = "CONNECTING"
    CONNECTED = "CONNECTED"
    RECONNECTING = "RECONNECTING"
    DEGRADED = "DEGRADED"
    ERROR = "ERROR"


class BlockchainListener:
    """Persistent WebSocket subscription to tracked wallet activity."""

    def __init__(
        self,
        ws_url: str | None = None,
        on_event: Callable[[dict], Coroutine] | None = None,
    ):
        self.ws_url = ws_url or settings.SOLANA_RPC_WS_URL
        # If using Helius, the WS URL needs the API key
        if settings.HELIUS_API_KEY and "helius" not in self.ws_url:
            self.ws_url = f"wss://mainnet.helius-rpc.com/?api-key={settings.HELIUS_API_KEY}"

        self.on_event = on_event
        self._ws = None
        self._subscriptions: dict[str, int] = {}  # wallet_address -> subscription_id
        self._running = False
        # (wallet_address, signature) -> None, in insertion order.
        #
        # An OrderedDict because the old plain `set` could not express
        # "most recent": trimming sliced a list built from set iteration
        # order, which is hash layout, so an arbitrary half survived.
        #
        # Keyed on the WALLET as well as the signature. One chain
        # transaction involving two tracked wallets arrives as two
        # notifications sharing a signature, and a signature-only key
        # dropped the second before the pipeline could see it.
        self._seen_signatures: "OrderedDict[tuple[str, str], None]" = (
            OrderedDict()
        )
        self._max_seen = 10000  # Bound on the dedup cache
        self._reconnect_count = 0
        self._last_event_at: datetime | None = None
        self._status: ListenerStatus = ListenerStatus.STOPPED
        self._pending_subscribes: dict[int, str] = {}
        #: Request ids whose wallet was unsubscribed while the subscribe
        #: was still in flight. The confirmation must not resurrect it.
        self._cancelled_subscribes: set[int] = set()
        self._request_seq = 1000
        #: request_id -> subscription id we asked the server to drop.
        self._pending_unsubscribes: dict[int, int] = {}
        self._last_error: str | None = None
        self._connected_at: datetime | None = None
        self._events_received = 0
        #: Diagnostics. Notifications we declined to treat as evidence.
        self._unattributed_notifications = 0
        self._duplicate_notifications = 0
        #: Notifications whose DURABLE acceptance failed. Deliberately
        #: separate from `events_received`, which counts only evidence
        #: that reached the database.
        self._failed_acceptances = 0

    async def start(self):
        """Start the listener with auto-reconnect."""
        self._running = True
        self._status = ListenerStatus.CONNECTING
        while self._running:
            try:
                await self._connect_and_listen()
            except Exception as e:
                if not self._running:
                    break
                backoff = min(2 ** self._reconnect_count, MAX_BACKOFF_SECONDS)
                self._reconnect_count += 1
                self._last_error = safe_error(e)
                # Repeated failures mean the feed is unreliable, not merely
                # reconnecting — surface that distinction to health checks.
                self._status = (
                    ListenerStatus.DEGRADED if self._reconnect_count >= 3
                    else ListenerStatus.RECONNECTING
                )
                logger.warning(
                    "WebSocket disconnected, reconnecting",
                    error=str(e),
                    backoff=backoff,
                    reconnect_count=self._reconnect_count,
                )
                await asyncio.sleep(backoff)

    async def stop(self):
        """Gracefully stop the listener."""
        self._running = False
        self._status = ListenerStatus.STOPPED
        if self._ws:
            await self._ws.close()
            self._ws = None

    async def subscribe_wallet(self, wallet_address: str):
        """Subscribe to transaction events for a wallet."""
        if wallet_address in self._subscriptions:
            return

        if self._ws:
            # Confirmation arrives asynchronously via _handle_message.
            await self._send_subscribe(wallet_address)
        else:
            # Queued; subscribed on connect.
            self._subscriptions[wallet_address] = -1

    def _next_request_id(self) -> int:
        """The one allocator for every JSON-RPC request this client sends.

        `logsUnsubscribe` used a hardcoded `id: 2`, so two concurrent
        unsubscribes were indistinguishable in the response stream and
        neither was ever confirmed. It avoided colliding with
        `logsSubscribe` only because this counter happens to start at
        1000 — an accident of initialisation, not a guarantee.
        """
        self._request_seq += 1
        return self._request_seq

    async def _send_unsubscribe(self, sub_id: int) -> None:
        """Tell the server to stop streaming one subscription."""
        if not self._ws:
            return
        request_id = self._next_request_id()
        self._pending_unsubscribes[request_id] = sub_id
        try:
            await self._ws.send(json.dumps({
                "jsonrpc": "2.0",
                "id": request_id,
                "method": "logsUnsubscribe",
                "params": [sub_id],
            }))
        except Exception:
            # Best effort: a dead socket already ended the subscription.
            pass

    async def unsubscribe_wallet(self, wallet_address: str):
        """Unsubscribe from a wallet."""
        sub_id = self._subscriptions.pop(wallet_address, None)

        # Cancel any subscribe still in flight for this wallet. Without
        # this the confirmation re-added the wallet to _subscriptions and
        # it silently resumed producing REAL_EXTERNAL events (BLOCKER 6).
        for request_id in [
            rid for rid, w in self._pending_subscribes.items()
            if w == wallet_address
        ]:
            self._pending_subscribes.pop(request_id, None)
            self._cancelled_subscribes.add(request_id)

        if sub_id and sub_id > 0:
            await self._send_unsubscribe(sub_id)

    @property
    def is_connected(self) -> bool:
        """Liveness of the socket, across websockets library versions.

        `self._ws.open` existed on `WebSocketClientProtocol` up to
        websockets 13 and was REMOVED in 14, where the client object
        became `ClientConnection` and liveness moved to `.state`.

        That difference took down `/api/health/detailed` with

            AttributeError: 'ClientConnection' object has no attribute 'open'

        which is worth more than a compatibility note. Health reporting is
        what an operator consults when something is wrong, so it must be
        the most robust code in the service, not the most brittle: an
        attribute rename should never be able to make the system look
        entirely dead. It also raised a 500 that, before the error
        envelope existed, reached the browser with no CORS header and was
        displayed as "cannot reach the backend".

        `requirements.txt` pins `websockets>=9.0,<12.0`, so this cannot
        happen in a correctly provisioned environment — it happened
        because the process was launched with the SYSTEM interpreter
        (websockets 15.0.1) rather than the project venv (10.4). Pinning
        is the primary fix; this is defence in depth for a health path.

        Falls back to `not closed` rather than assuming connected: an
        unknown library shape must not be reported as healthy.
        """
        ws = self._ws
        if ws is None:
            return False

        # websockets < 14
        open_attr = getattr(ws, "open", None)
        if isinstance(open_attr, bool):
            return open_attr

        # websockets >= 14: State.OPEN on the connection object.
        state = getattr(ws, "state", None)
        if state is not None:
            name = getattr(state, "name", None)
            if isinstance(name, str):
                return name.upper() == "OPEN"

        # Last resort: a socket with no close code has not closed.
        return getattr(ws, "close_code", None) is None

    @property
    def last_event_at(self) -> datetime | None:
        return self._last_event_at

    @property
    def subscribed_wallets(self) -> list[str]:
        return list(self._subscriptions.keys())

    @property
    def status(self) -> str:
        return self._status.value

    def health(self) -> dict:
        """Actual runtime state — never a hardcoded value (§8)."""
        return {
            "status": self._status.value,
            "connected": self.is_connected,
            "subscribed_wallet_count": len(self._subscriptions),
            "subscribed_wallets": list(self._subscriptions.keys()),
            "last_event_at": (
                self._last_event_at.isoformat() if self._last_event_at else None
            ),
            "connected_at": (
                self._connected_at.isoformat() if self._connected_at else None
            ),
            "events_received": self._events_received,
            "unattributed_notifications": self._unattributed_notifications,
            "duplicate_notifications": self._duplicate_notifications,
            "failed_acceptances": self._failed_acceptances,
            "reconnect_count": self._reconnect_count,
            "last_error": self._last_error,
        }

    async def _connect_and_listen(self):
        """Connect, resubscribe, and process messages."""
        # Redacted structurally, never truncated: the Helius key lives in
        # the query string, and `url[:50]` kept the first twelve
        # characters of it on every connect and reconnect.
        logger.info("Connecting to WebSocket", endpoint=redact_url(self.ws_url))
        async with websockets.connect(
            self.ws_url,
            ping_interval=HEARTBEAT_INTERVAL,
            ping_timeout=10,
            max_size=10 * 1024 * 1024,
        ) as ws:
            self._ws = ws
            self._reconnect_count = 0
            self._status = ListenerStatus.CONNECTED
            self._connected_at = datetime.now(timezone.utc)
            self._last_error = None
            logger.info("WebSocket connected")

            # Resubscribe all wallets
            wallets_to_sub = list(self._subscriptions.keys())
            self._pending_subscribes.clear()
            # Stale ids from the previous connection mean nothing now.
            self._cancelled_subscribes.clear()
            self._pending_unsubscribes.clear()
            for wallet in wallets_to_sub:
                await self._send_subscribe(wallet)

            # Listen for messages
            async for raw_msg in ws:
                try:
                    msg = json.loads(raw_msg)
                    await self._handle_message(msg)
                except json.JSONDecodeError:
                    logger.warning("Non-JSON WebSocket message")
                except Exception as e:
                    logger.error("Error handling WS message", error=str(e))

    async def _send_subscribe(self, wallet_address: str) -> int | None:
        """Send a logsSubscribe request for a wallet.

        Deliberately does NOT read the reply. The receive loop owns the
        socket, and calling recv() here raises "cannot call recv while
        another coroutine is already waiting". Instead we tag the request
        with a unique id and let _handle_message correlate the confirmation
        back to the wallet.

        Returns None because the subscription id is not known yet; it is
        filled in asynchronously once the confirmation arrives.
        """
        if not self._ws:
            return None

        request_id = self._next_request_id()
        self._pending_subscribes[request_id] = wallet_address

        msg = json.dumps({
            "jsonrpc": "2.0",
            "id": request_id,
            "method": "logsSubscribe",
            "params": [
                {"mentions": [wallet_address]},
                {"commitment": settings.SOLANA_RPC_COMMITMENT},
            ],
        })
        await self._ws.send(msg)
        # Mark as pending; the real id replaces this on confirmation.
        self._subscriptions[wallet_address] = -1
        return None

    def has_seen_observation(self, wallet_address: str, signature: str) -> bool:
        """Did THIS listener process observe (wallet, signature)?

        The authoritative question for Gate H attribution: evidence must
        be bound to the process that produced it, and to the exact wallet
        it was attributed to. `gate_h_run.py` previously asked
        `signature in self._seen_signatures`, which stopped working the
        moment the cache became observation-keyed — silently, because a
        `str` simply never matches a tuple.

        Callers must use this rather than the cache directly, so the
        representation can change again without breaking attribution.

        Process-local and bounded, like the cache behind it: a False can
        mean "not seen" OR "evicted after 10,000 newer observations". It
        is sound as CONFIRMATION of this run's evidence, which is what
        Gate H needs, and must never be used as proof of absence.
        """
        return self._dedup_key(wallet_address, signature) in (
            self._seen_signatures
        )

    @staticmethod
    def _dedup_key(wallet_address: str, signature: str) -> tuple:
        """Identity of one OBSERVATION, matching the database's.

        `wallet_transactions` is unique on (wallet_id, signature); this
        cache must agree, or it would suppress observations the database
        would have accepted.
        """
        return (wallet_address, signature)

    async def _handle_message(self, msg: dict):
        """Process incoming WebSocket notification."""
        # Subscription confirmation: {"result": <sub_id>, "id": <request_id>}
        if "method" not in msg:
            request_id = msg.get("id")

            # An unsubscribe reply. Recorded so a failure to stop a
            # subscription is visible rather than silently dropped.
            if request_id in self._pending_unsubscribes:
                sub_id = self._pending_unsubscribes.pop(request_id)
                if msg.get("result") is not True:
                    self._last_error = (
                        f"Unsubscribe for subscription {sub_id} was not "
                        f"acknowledged: {msg.get('error') or msg.get('result')}"
                    )
                    logger.warning(
                        "Unsubscribe not acknowledged",
                        sub_id=sub_id, response=msg.get("result"),
                    )
                else:
                    logger.info("Unsubscribe confirmed", sub_id=sub_id)
                return

            # A confirmation for a cancelled request. The server-side
            # subscription is real now, so dropping our record is not
            # enough — it would keep streaming to us. Tell it to stop.
            if request_id in self._cancelled_subscribes:
                self._cancelled_subscribes.discard(request_id)
                sub_id = msg.get("result")
                if isinstance(sub_id, int):
                    logger.info(
                        "Cancelling a subscription confirmed after "
                        "unsubscribe",
                        sub_id=sub_id,
                    )
                    await self._send_unsubscribe(sub_id)
                return

            if request_id in self._pending_subscribes:
                wallet = self._pending_subscribes.pop(request_id)
                sub_id = msg.get("result")
                if isinstance(sub_id, int):
                    # Refuse to let one id map to two wallets. Attribution
                    # is a reverse lookup, so a shared id would silently
                    # credit one wallet's transaction to another — wrong
                    # evidence, which is worse than missing evidence.
                    clash = [
                        w for w, existing in self._subscriptions.items()
                        if existing == sub_id and w != wallet
                    ]
                    if clash:
                        self._subscriptions.pop(wallet, None)
                        self._last_error = (
                            f"Subscription id {sub_id} already belongs to "
                            f"another wallet; refusing ambiguous attribution"
                        )
                        logger.error(
                            "Ambiguous subscription id refused",
                            sub_id=sub_id,
                            wallet=wallet[:12],
                            held_by=[w[:12] for w in clash],
                        )
                    else:
                        self._subscriptions[wallet] = sub_id
                        logger.info(
                            "Subscription confirmed",
                            wallet=wallet[:12], sub_id=sub_id,
                        )
                else:
                    self._subscriptions.pop(wallet, None)
                    err = msg.get("error")
                    self._last_error = f"Subscribe failed for {wallet[:12]}: {err}"
                    logger.warning("Subscription rejected", wallet=wallet[:12], error=err)
            return

        if msg["method"] != "logsNotification":
            return

        params = msg.get("params", {})
        result = params.get("result", {})
        value = result.get("value", {})

        signature = value.get("signature")
        if not signature:
            return

        # ── Acceptance, before any counter moves ────────────────────
        #
        # `events_received` is Gate H's headline number, so it must count
        # notifications for wallets we actually subscribed to — not every
        # frame that arrives on the socket. It used to increment before
        # attribution, so an unmapped subscription could raise the count
        # and produce a REAL_EXTERNAL event with wallet_address=None: an
        # event we could not say whose it was, presented as proof the
        # live path works.
        subscription_id = params.get("subscription")
        if subscription_id is None:
            logger.debug("Notification without a subscription id ignored")
            return

        # Collect ALL holders rather than breaking on the first match: if
        # an id were ever ambiguous, taking the first would attribute one
        # wallet's transaction to another, silently.
        holders = [
            addr for addr, sub_id in self._subscriptions.items()
            # -1 marks a subscribe that has been sent but not confirmed,
            # so it is not yet an active subscription to attribute to.
            if sub_id == subscription_id and sub_id != -1
        ]

        if len(holders) > 1:
            self._unattributed_notifications += 1
            self._last_error = (
                f"Subscription id {subscription_id} maps to "
                f"{len(holders)} wallets; attribution refused"
            )
            logger.error(
                "Ambiguous subscription attribution refused",
                subscription_id=subscription_id,
                wallet_count=len(holders),
            )
            return

        wallet_address = holders[0] if holders else None

        if wallet_address is None:
            self._unattributed_notifications += 1
            logger.warning(
                "Notification for an unknown subscription ignored",
                subscription_id=subscription_id,
                signature=signature[:16],
            )
            return

        # ── Deduplicate ─────────────────────────────────────────────
        #
        # After attribution, so a replayed signature cannot inflate the
        # count either. A duplicate is idempotent: seen once, counted
        # once, dispatched once.
        key = self._dedup_key(wallet_address, signature)
        if key in self._seen_signatures:
            self._duplicate_notifications += 1
            return

        # NOTHING is recorded yet. The cache entry and the counter both
        # move only AFTER durable acceptance succeeds (see below).
        #
        # They used to move here, before dispatch. With the handler being
        # `receive_observation`, that made the process-local cache able
        # to suppress an event whose database commit had FAILED: the key
        # was already present, the exception was logged, and every
        # redelivery was discarded as a duplicate until eviction or a
        # restart. The cache is an optimisation and must never be able to
        # veto an observation that was never durably accepted.
        detected_at = datetime.now(timezone.utc)

        # Build the trusted external event.
        #
        # This is the real external ingestion boundary — the only place an
        # event genuinely arrives from the chain — so it is the only place
        # that attaches the provenance capability. The `event_source`
        # string below is the public representation for logs and storage;
        # the capability is what the pipeline actually trusts.
        event = {
            "type": "wallet_transaction",
            "signature": signature,
            "wallet_address": wallet_address,
            "subscription_id": subscription_id,
            "slot": result.get("context", {}).get("slot"),
            "logs": value.get("logs", []),
            "err": value.get("err"),
            "detected_at": detected_at.isoformat(),
            "event_source": EVENT_SOURCE_REAL_EXTERNAL,
            PROVENANCE_KEY: _REAL_EXTERNAL_CAPABILITY,
        }

        # ── Durable acceptance, THEN the optimisation ───────────────
        #
        # The handler is the durable receive boundary. Only once it has
        # committed (or the database has confirmed the row already
        # exists) may this notification be remembered locally or counted
        # as received evidence.
        if not self.on_event:
            return

        try:
            outcome = await self.on_event(event)
        except Exception as e:
            # Durable acceptance failed. Record nothing: no cache entry,
            # no accepted-evidence count. A redelivery must be able to
            # try again, and the database identity remains the authority
            # on whether it is genuinely a duplicate.
            self._failed_acceptances += 1
            self._last_error = safe_error(e)
            logger.error(
                "Durable acceptance failed; notification NOT recorded "
                "locally so a redelivery can retry",
                signature=signature[:16], wallet=wallet_address[:12],
                error=safe_error(e),
            )
            return

        # A handler may report refusal without raising — an untracked
        # wallet, say. That is not durable acceptance either.
        if getattr(outcome, "accepted", True) is False:
            self._failed_acceptances += 1
            logger.warning(
                "Notification not durably accepted",
                signature=signature[:16], wallet=wallet_address[:12],
                reason=getattr(outcome, "rejected_reason", None),
            )
            return

        # Durably accepted. Safe to remember locally now.
        self._seen_signatures[key] = None
        while len(self._seen_signatures) > self._max_seen:
            self._seen_signatures.popitem(last=False)

        # A DATABASE-confirmed duplicate is accepted evidence, but it is
        # not NEW evidence. Counting it would inflate `events_received`
        # whenever a redelivery arrived after the local cache had evicted
        # the key or the process had restarted — and `events_received` is
        # Gate H's stop condition, so an inflated count means the runner
        # stops on an event it already had.
        #
        # `duplicate` comes from the database's ON CONFLICT result, so
        # "seen once, counted once" now survives cache eviction and
        # restart rather than depending on a bounded in-memory structure.
        if getattr(outcome, "duplicate", False):
            self._duplicate_notifications += 1
            return

        self._last_event_at = detected_at
        self._events_received += 1
