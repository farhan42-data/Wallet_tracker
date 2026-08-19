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
import json
from datetime import datetime, timezone
from enum import Enum as PyEnum
from typing import Any, Callable, Coroutine

import websockets
from websockets.exceptions import ConnectionClosed

from app.core.config import settings
from app.core.logging import get_logger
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
        self._seen_signatures: set[str] = set()  # Dedup within session
        self._max_seen = 10000  # Trim dedup set
        self._reconnect_count = 0
        self._last_event_at: datetime | None = None
        self._status: ListenerStatus = ListenerStatus.STOPPED
        self._pending_subscribes: dict[int, str] = {}
        self._request_seq = 1000
        self._last_error: str | None = None
        self._connected_at: datetime | None = None
        self._events_received = 0
        #: Diagnostics. Notifications we declined to treat as evidence.
        self._unattributed_notifications = 0
        self._duplicate_notifications = 0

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
                self._last_error = f"{type(e).__name__}: {e}"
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

    async def unsubscribe_wallet(self, wallet_address: str):
        """Unsubscribe from a wallet."""
        sub_id = self._subscriptions.pop(wallet_address, None)
        if sub_id and sub_id > 0 and self._ws:
            try:
                msg = json.dumps({
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "logsUnsubscribe",
                    "params": [sub_id],
                })
                await self._ws.send(msg)
            except Exception:
                pass

    @property
    def is_connected(self) -> bool:
        return self._ws is not None and self._ws.open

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
            "reconnect_count": self._reconnect_count,
            "last_error": self._last_error,
        }

    async def _connect_and_listen(self):
        """Connect, resubscribe, and process messages."""
        logger.info("Connecting to WebSocket", url=self.ws_url[:50] + "...")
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

        self._request_seq += 1
        request_id = self._request_seq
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

    async def _handle_message(self, msg: dict):
        """Process incoming WebSocket notification."""
        # Subscription confirmation: {"result": <sub_id>, "id": <request_id>}
        if "method" not in msg:
            request_id = msg.get("id")
            if request_id in self._pending_subscribes:
                wallet = self._pending_subscribes.pop(request_id)
                sub_id = msg.get("result")
                if isinstance(sub_id, int):
                    self._subscriptions[wallet] = sub_id
                    logger.info(
                        "Subscription confirmed", wallet=wallet[:12], sub_id=sub_id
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

        wallet_address = None
        for addr, sub_id in self._subscriptions.items():
            # -1 marks a subscribe that has been sent but not confirmed,
            # so it is not yet an active subscription to attribute to.
            if sub_id == subscription_id and sub_id != -1:
                wallet_address = addr
                break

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
        if signature in self._seen_signatures:
            self._duplicate_notifications += 1
            return
        self._seen_signatures.add(signature)

        if len(self._seen_signatures) > self._max_seen:
            # Keep most recent half
            self._seen_signatures = set(list(self._seen_signatures)[self._max_seen // 2:])

        self._last_event_at = datetime.now(timezone.utc)
        self._events_received += 1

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
            "detected_at": self._last_event_at.isoformat(),
            "event_source": EVENT_SOURCE_REAL_EXTERNAL,
            PROVENANCE_KEY: _REAL_EXTERNAL_CAPABILITY,
        }

        # Dispatch to handler
        if self.on_event:
            try:
                await self.on_event(event)
            except Exception as e:
                logger.error("Event handler error", signature=signature, error=str(e))
