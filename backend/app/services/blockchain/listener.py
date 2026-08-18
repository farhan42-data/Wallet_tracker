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
from app.services.observability.trace import EVENT_SOURCE_REAL_EXTERNAL

logger = get_logger(__name__)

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

        # Deduplicate
        if signature in self._seen_signatures:
            return
        self._seen_signatures.add(signature)

        # Trim dedup set
        if len(self._seen_signatures) > self._max_seen:
            # Keep most recent half
            self._seen_signatures = set(list(self._seen_signatures)[self._max_seen // 2:])

        self._last_event_at = datetime.now(timezone.utc)
        self._events_received += 1

        # Map the firing subscription back to the wallet it belongs to.
        # Without this the downstream pipeline cannot tell whose trade this
        # is, and every event would have to be re-attributed by brute force.
        subscription_id = params.get("subscription")
        wallet_address = None
        for addr, sub_id in self._subscriptions.items():
            if sub_id == subscription_id:
                wallet_address = addr
                break

        # Build event
        #
        # This is the real external ingestion boundary — the only place an
        # event genuinely arrives from the chain — so it is the only place
        # entitled to stamp REAL_EXTERNAL. Without this the pipeline falls
        # back to UNKNOWN and a genuine Helius event would be indexed as
        # unlabelled, which is precisely the evidence Gate H needs.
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
        }

        # Dispatch to handler
        if self.on_event:
            try:
                await self.on_event(event)
            except Exception as e:
                logger.error("Event handler error", signature=signature, error=str(e))
