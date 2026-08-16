"""Wallet removal lifecycle (G1 §3).

Removal previously flipped `is_active` and returned success. Nothing was
unsubscribed, no running ingestion was stopped, and the list endpoint did
not filter on the flag — so the wallet stayed on screen and kept its live
subscription. It looked like deletion was broken; in fact it half-happened
and was then rendered as if it had not.

Two distinct operations are provided, because they have different
consequences and the caller must choose deliberately:

- `remove_from_tracking` — stop watching. Historical trades and research
  observations are RETAINED. Reversible.
- `purge_wallet_data` — erase the wallet and everything referencing it.
  Every foreign key onto `tracked_wallets` is ON DELETE CASCADE, so this
  destroys wallet_trades, signals, decisions and score snapshots. It is
  irreversible and destroys research evidence.

Ordering matters in removal: the subscription is dropped BEFORE the
database flag changes, so there is no window in which a wallet is invisible
to the UI while still delivering events into the pipeline.
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models.wallet import TrackedWallet, WalletStatus
from app.services.wallets.provenance import (
    NON_EVIDENCE_TYPES, effective_type,
)

logger = get_logger(__name__)

# Tables whose rows are destroyed by a purge, in the order they are
# reported to the operator. Every one of these cascades from
# tracked_wallets, verified against information_schema.
CASCADING_TABLES = [
    "wallet_transactions",
    "wallet_trades",
    "source_wallet_positions",
    "signals",
    "decisions",
    "wallet_metrics",
    "wallet_profiles",
    "wallet_score_snapshots",
]


@dataclass
class RemovalResult:
    """Everything that happened, so the caller can verify rather than trust."""

    wallet_id: str
    address: str
    operation: str
    ok: bool
    steps: List[dict] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    retained_records: Optional[Dict[str, int]] = None
    deleted_records: Optional[Dict[str, int]] = None

    def step(self, name: str, status: str, detail: str = "") -> None:
        self.steps.append({"step": name, "status": status, "detail": detail})

    def as_dict(self) -> dict:
        return asdict(self)


async def _record_counts(db: AsyncSession, wallet_id) -> Dict[str, int]:
    """Count dependent rows, for an honest before/after report."""
    from app.models.transaction import WalletTrade, WalletTransaction

    counts: Dict[str, int] = {}
    for label, model in (
        ("wallet_transactions", WalletTransaction),
        ("wallet_trades", WalletTrade),
    ):
        counts[label] = (await db.execute(
            select(func.count()).select_from(model)
            .where(model.wallet_id == wallet_id)
        )).scalar() or 0
    return counts


async def _drop_subscription(address: str, result: RemovalResult) -> bool:
    """Unsubscribe and VERIFY the subscription is really gone.

    Returns True when the address is confirmed absent from the listener's
    live subscription set.
    """
    try:
        from app.services.runtime.manager import runtime_manager
    except Exception as exc:  # pragma: no cover - import guard
        result.step("unsubscribe", "SKIPPED", f"Runtime manager unavailable: {exc}")
        return False

    listener = getattr(runtime_manager, "listener", None)
    if listener is None:
        result.step(
            "unsubscribe", "LISTENER_UNAVAILABLE",
            "No listener is running, so no live subscription can exist.",
        )
        return True

    try:
        await runtime_manager.unregister_wallet(address)
    except Exception as exc:
        result.step("unsubscribe", "FAILED", str(exc))
        result.warnings.append(
            f"Unsubscribe raised {type(exc).__name__}: {exc}. The wallet was "
            f"not removed, because removing it while still subscribed would "
            f"let events keep entering the pipeline."
        )
        return False

    # Verify rather than assume.
    still = address in set(getattr(listener, "subscribed_wallets", []) or [])
    if still:
        result.step(
            "unsubscribe", "FAILED",
            "Listener still reports an open subscription after unsubscribe.",
        )
        return False

    result.step("unsubscribe", "CONFIRMED", "Address absent from listener.")
    return True


def _stop_ingestion(wallet_id, result: RemovalResult) -> None:
    """Mark any running ingestion job for this wallet as cancelled."""
    try:
        from app.services.worker import jobs
    except Exception as exc:  # pragma: no cover
        result.step("stop_ingestion", "SKIPPED", str(exc))
        return

    key = f"wallet:{wallet_id}"
    status = jobs.job_status(key)
    if status == "RUNNING":
        jobs.request_cancel(key)
        result.step(
            "stop_ingestion", "CANCEL_REQUESTED",
            "Ingestion was running; cancellation requested.",
        )
    else:
        result.step(
            "stop_ingestion", "NOT_RUNNING",
            f"No ingestion job active (status {status or 'IDLE'}).",
        )


async def remove_from_tracking(
    db: AsyncSession, wallet: TrackedWallet
) -> RemovalResult:
    """Stop tracking a wallet, retaining its historical data.

    Order is deliberate: unsubscribe and confirm first, then stop
    ingestion, then flip the registry flags. If the unsubscribe cannot be
    confirmed the operation ABORTS rather than leaving a hidden wallet
    that still feeds the pipeline.
    """
    result = RemovalResult(
        wallet_id=str(wallet.id),
        address=wallet.address,
        operation="REMOVE_FROM_TRACKING",
        ok=False,
    )

    was_monitoring = (
        str(getattr(wallet.status, "value", wallet.status)) == "MONITORING"
    )
    result.step(
        "inspect", "OK",
        f"status={getattr(wallet.status, 'value', wallet.status)}, "
        f"is_active={wallet.is_active}",
    )

    if was_monitoring:
        if not await _drop_subscription(wallet.address, result):
            result.ok = False
            return result
    else:
        result.step(
            "unsubscribe", "NOT_APPLICABLE",
            "Wallet was not in MONITORING, so no live subscription existed.",
        )

    _stop_ingestion(wallet.id, result)

    retained = await _record_counts(db, wallet.id)
    wallet.is_active = False
    wallet.status = WalletStatus.DISABLED
    await db.flush()
    result.step(
        "deactivate", "OK",
        "is_active=False, status=DISABLED. The wallet no longer appears in "
        "active tracking and cannot produce new signals.",
    )

    result.retained_records = retained
    result.step(
        "retain_history", "OK",
        f"Retained {retained.get('wallet_trades', 0)} trade(s) and "
        f"{retained.get('wallet_transactions', 0)} transaction(s) for "
        f"research. Use the purge operation to erase them.",
    )
    result.ok = True

    logger.info(
        "Wallet removed from tracking",
        wallet=wallet.address, retained=retained,
    )
    return result


async def purge_wallet_data(
    db: AsyncSession, wallet: TrackedWallet
) -> RemovalResult:
    """Delete the wallet and every record that references it.

    Irreversible. Every foreign key onto tracked_wallets cascades, so this
    destroys the wallet's research history as well as its registry entry.
    """
    result = RemovalResult(
        wallet_id=str(wallet.id),
        address=wallet.address,
        operation="PURGE_ALL_DATA",
        ok=False,
    )

    was_monitoring = (
        str(getattr(wallet.status, "value", wallet.status)) == "MONITORING"
    )
    if was_monitoring and not await _drop_subscription(wallet.address, result):
        return result
    if not was_monitoring:
        result.step("unsubscribe", "NOT_APPLICABLE", "Wallet was not monitored.")

    _stop_ingestion(wallet.id, result)

    counts = await _record_counts(db, wallet.id)
    address = wallet.address
    await db.delete(wallet)
    await db.flush()

    result.deleted_records = counts
    result.step(
        "delete", "OK",
        f"Wallet row deleted. Cascade removed {counts.get('wallet_trades', 0)} "
        f"trade(s), {counts.get('wallet_transactions', 0)} transaction(s) and "
        f"all dependent rows in: {', '.join(CASCADING_TABLES)}.",
    )
    result.ok = True

    logger.warning(
        "Wallet data purged", wallet=address, deleted=counts,
    )
    return result


async def find_non_evidence_wallets(
    db: AsyncSession, user_id=None
) -> List[TrackedWallet]:
    """Every tracked wallet whose provenance is not REAL.

    Deliberately NOT scoped to a user by default. Fixture wallets were
    seeded under their own user ids, which made them invisible to the
    user-scoped API and unreachable by DELETE — while the research runner,
    which does not scope by user, happily counted them. Maintenance has to
    see the whole registry to clean that up.
    """
    stmt = select(TrackedWallet)
    if user_id is not None:
        stmt = stmt.where(TrackedWallet.user_id == user_id)
    rows = (await db.execute(stmt)).scalars().all()
    return [
        w for w in rows
        if effective_type(w.address, getattr(w, "wallet_type", None))
        in NON_EVIDENCE_TYPES
    ]


async def find_orphaned_wallets(
    db: AsyncSession, user_id
) -> List[TrackedWallet]:
    """Wallets owned by some other user id than the API operates on.

    These are invisible to every user-scoped endpoint yet still present in
    the registry — so they can still hold subscriptions and still be
    picked up by services that query the table without a user filter.
    """
    rows = (await db.execute(
        select(TrackedWallet).where(TrackedWallet.user_id != user_id)
    )).scalars().all()
    return list(rows)
