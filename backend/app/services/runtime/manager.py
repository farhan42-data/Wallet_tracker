"""Application runtime service manager (§62, §61, §3).

This is the orchestration layer that was missing. Previously a wallet could
be marked MONITORING in the database while nothing was subscribed to it —
the status was a label, not a fact. This manager makes the two agree:

    wallet.status == MONITORING  <=>  an active WebSocket subscription

It owns the listener lifecycle, reconciles subscriptions against the
database, and reports **actual** runtime state to the health endpoint
rather than a hardcoded string.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any

from sqlalchemy import select

from app.core.config import settings
# Resolved at CALL time via the module, never bound at import. An
# import-time binding captures whichever engine existed when this
# module was first imported, so a test that swaps the engine gets
# ignored and its writes land in the wrong database.
import app.core.database as _database
from app.core.logging import get_logger
from app.models.wallet import TrackedWallet, WalletStatus
from app.models.system import SystemEvent
from app.services.blockchain.listener import BlockchainListener, ListenerStatus

logger = get_logger(__name__)


class RuntimeServiceManager:
    """Single owner of long-lived background services."""

    def __init__(self):
        self._listener: Optional[BlockchainListener] = None
        self._listener_task: Optional[asyncio.Task] = None
        self._started_at: Optional[datetime] = None
        self._start_error: Optional[str] = None
        self._event_handler = None

    # ── Lifecycle ───────────────────────────────────────────────────

    async def startup(self) -> None:
        """Start services and subscribe every MONITORING wallet (§62)."""
        self._started_at = datetime.now(timezone.utc)
        self._start_error = None

        if not settings.HELIUS_API_KEY:
            self._start_error = (
                "HELIUS_API_KEY is not configured — the blockchain listener "
                "cannot start. Wallets will not be monitored."
            )
            logger.warning("Listener not started", reason=self._start_error)
            return

        # Imported here to avoid a circular import at module load.
        from app.services.pipeline.live import handle_wallet_event

        self._event_handler = handle_wallet_event
        self._listener = BlockchainListener(on_event=self._event_handler)

        # start() runs an infinite reconnect loop, so it must not be awaited.
        self._listener_task = asyncio.create_task(
            self._listener.start(), name="blockchain-listener"
        )

        # Give the socket a moment to establish before subscribing.
        await asyncio.sleep(1.5)
        count = await self.sync_subscriptions()

        logger.info(
            "Runtime services started",
            listener_status=self._listener.status,
            subscribed=count,
        )

    async def shutdown(self) -> None:
        """Stop services cleanly (§62)."""
        if self._listener:
            await self._listener.stop()
        if self._listener_task:
            self._listener_task.cancel()
            try:
                await self._listener_task
            except (asyncio.CancelledError, Exception):
                pass
        self._listener = None
        self._listener_task = None
        logger.info("Runtime services stopped")

    # ── Subscription reconciliation ─────────────────────────────────

    async def sync_subscriptions(self) -> int:
        """Make live subscriptions match MONITORING wallets in the database.

        Subscribes wallets that should be monitored and unsubscribes those
        that should not, so the two can never silently diverge (§61).
        """
        if not self._listener:
            return 0

        async with _database.async_session_factory() as db:
            rows = (await db.execute(
                select(TrackedWallet.address).where(
                    TrackedWallet.status == WalletStatus.MONITORING,
                    TrackedWallet.is_active == True,
                )
            )).scalars().all()

        desired = set(rows)
        current = set(self._listener.subscribed_wallets)

        for address in desired - current:
            await self._listener.subscribe_wallet(address)
        for address in current - desired:
            await self._listener.unsubscribe_wallet(address)

        return len(desired)

    async def register_wallet(self, address: str) -> bool:
        """Subscribe a wallet that has just been set to MONITORING."""
        if not self._listener:
            return False
        await self._listener.subscribe_wallet(address)
        return True

    async def unregister_wallet(self, address: str) -> bool:
        """Drop the subscription for a wallet leaving MONITORING."""
        if not self._listener:
            return False
        await self._listener.unsubscribe_wallet(address)
        return True

    # ── Health ──────────────────────────────────────────────────────

    @property
    def listener(self) -> Optional[BlockchainListener]:
        return self._listener

    def listener_health(self) -> Dict[str, Any]:
        """Real listener state for the health endpoint (§8)."""
        if self._listener is None:
            return {
                "status": ListenerStatus.STOPPED.value,
                "connected": False,
                "subscribed_wallet_count": 0,
                "subscribed_wallets": [],
                "last_event_at": None,
                "events_received": 0,
                "reconnect_count": 0,
                "last_error": self._start_error,
                "detail": self._start_error or "Listener has not been started.",
            }

        health = self._listener.health()
        status = health["status"]

        if status == ListenerStatus.CONNECTED.value:
            if health["subscribed_wallet_count"] == 0:
                health["detail"] = (
                    "Connected, but no wallet is set to MONITORING — nothing "
                    "is being watched."
                )
            else:
                health["detail"] = (
                    f"Connected and watching "
                    f"{health['subscribed_wallet_count']} wallet(s)."
                )
        elif status == ListenerStatus.DEGRADED.value:
            health["detail"] = (
                f"Repeated reconnects ({health['reconnect_count']}). "
                f"Last error: {health['last_error']}"
            )
        else:
            health["detail"] = health.get("last_error") or f"Listener {status}."

        return health

    def runtime_health(self) -> Dict[str, Any]:
        return {
            "started_at": self._started_at.isoformat() if self._started_at else None,
            "listener": self.listener_health(),
        }


# Application-wide singleton. The FastAPI lifespan owns its lifecycle.
runtime_manager = RuntimeServiceManager()
