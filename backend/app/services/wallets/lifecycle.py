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

FORENSIC PROCESSING HISTORY FOLLOWS THE SAME RULE (decided explicitly,
not inherited from a foreign key). `event_observations` and its
`processing_attempts` cascade from `tracked_wallets`, so PURGE_ALL_DATA
destroys the record of every event ever observed for that wallet and
every attempt made to process it.

That is the intended semantic. "Erase the wallet and everything
referencing it" would be a false promise if a per-wallet audit trail
survived it, and retaining attempt history keyed to a wallet that no
longer exists creates exactly the orphaned-personal-data problem an
explicit purge is meant to resolve. REMOVE_FROM_TRACKING remains the
operation that keeps evidence: it retains observations and attempts
along with trades and research history, and is reversible.

An operator who needs the forensic history must export it BEFORE
purging; nothing reconstructs it afterwards.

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

from app.core.logging import get_logger, safe_error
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
    # The durable event inbox. Listed DELIBERATELY, not by accident of a
    # foreign key: PURGE_ALL_DATA destroys forensic processing history
    # too (Option A, see the module docstring). Naming them here keeps
    # the operator's deletion report truthful about what was destroyed.
    "event_observations",
    "processing_attempts",
    "ingestion_jobs",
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
    from app.models.inbox import EventObservation

    for label, model in (
        ("wallet_transactions", WalletTransaction),
        ("wallet_trades", WalletTrade),
        # Counted so the purge report states how much forensic history
        # it destroyed, rather than silently omitting it.
        ("event_observations", EventObservation),
    ):
        counts[label] = (await db.execute(
            select(func.count()).select_from(model)
            .where(model.wallet_id == wallet_id)
        )).scalar() or 0
    return counts


async def _runtime_holds_subscription(address: str) -> tuple:
    """Does the LISTENER actually hold this address? (finding 2.)

    Returns (holds, listener_present).

    The database `status` is NOT the authority here. The project already
    models desired-versus-actual monitoring — `derive_states` reads the
    listener's real subscription set for exactly this reason — but
    removal was gating its unsubscribe on `wallet.status == MONITORING`.
    A wallet whose row said DISABLED while the listener still held the
    subscription was therefore never unsubscribed, and kept delivering
    notifications after removal reported success.

    The row remains useful diagnostics; it is not the authority.
    """
    try:
        from app.services.runtime.manager import runtime_manager
    except Exception:                     # pragma: no cover - import guard
        return (False, False)

    listener = getattr(runtime_manager, "listener", None)
    if listener is None:
        return (False, False)

    try:
        subscribed = set(listener.subscribed_wallets or ())
    except Exception:
        # Cannot read actual state. Assume it MIGHT hold the address and
        # attempt the unsubscribe rather than skipping it.
        return (True, True)
    return (address in subscribed, True)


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


async def _cancel_live_observations(
    db: AsyncSession, wallet_id, result: RemovalResult
) -> Optional[int]:
    """Terminate durable inbox work for a wallet being removed (P0-8).

    Ordering is the point. This runs AFTER the subscription is dropped
    and BEFORE the wallet's own row changes:

        unsubscribe   -> no NEW observations can arrive
        cancel        -> queued and in-flight observations become terminal
        deactivate    -> the wallet stops being tracked

    Cancelling first would leave a window where the listener could
    deliver a fresh observation into an inbox that had just been
    cleared, and it would be claimable.

    FAILS CLOSED. Returns None when cancellation did not succeed, and
    the caller MUST abort: a wallet deactivated or deleted while its
    observations remain claimable would keep producing signals after the
    operator was told it had been removed. A warning is not sufficient
    for that — the operation did not do what its name says.

    In-flight work needs no separate race check. `cancel_for_wallet`
    moves the row to CANCELLED, and `complete()` requires
    `state = 'PROCESSING'` — so a worker holding a claim finds its
    fenced completion rejected and its whole TXN B rolls back. One
    mechanism, the existing generation/state fence, not a second
    cancellation path.
    """
    from app.services.inbox.claim import cancel_for_wallet

    try:
        cancelled = await cancel_for_wallet(db, wallet_id)
    except Exception as exc:
        result.step("cancel_live_observations", "FAILED", safe_error(exc))
        result.warnings.append(
            f"Durable inbox work could not be cancelled: {safe_error(exc)}. "
            f"The lifecycle operation was ABORTED — removing a wallet whose "
            f"queued observations can still be claimed would let a removed "
            f"wallet keep producing signals."
        )
        return None

    result.step(
        "cancel_live_observations", "OK",
        f"{cancelled} non-terminal observation(s) moved to CANCELLED. "
        f"Terminal rows (COMPLETED/FAILED/POISONED) are history and were "
        f"left untouched.",
    )
    return cancelled


async def _cancel_historical_ingestion(
    db: AsyncSession, wallet_id, result: RemovalResult
) -> Optional[int]:
    """Cancel durable ingestion jobs. FAILS CLOSED.

    Replaces `_stop_ingestion`, which called `jobs.request_cancel()` —
    writing a key into a process-local set that `is_cancelled()` never
    read from the ingestion path, and that vanished on restart. It
    reported "CANCEL_REQUESTED" while cancelling nothing.

    The authority is now `ingestion_jobs.state`: the job becomes
    CANCELLED, and `complete_job` requires `state = 'PROCESSING'`, so a
    worker mid-run finds its fenced completion rejected.

    Returns None on failure, and the caller MUST abort — deactivating a
    wallet whose ingestion can still complete would let a removed wallet
    keep writing evidence and flip its own status.
    """
    from app.services.ingestion.queue import cancel_jobs_for_wallet

    try:
        cancelled = await cancel_jobs_for_wallet(db, wallet_id)
    except Exception as exc:
        result.step("cancel_historical_ingestion", "FAILED", safe_error(exc))
        result.warnings.append(
            f"Historical ingestion could not be cancelled: "
            f"{safe_error(exc)}. The lifecycle operation was ABORTED."
        )
        return None

    result.step(
        "cancel_historical_ingestion", "OK",
        f"{cancelled} non-terminal ingestion job(s) moved to CANCELLED. "
        f"Terminal jobs are history and were left untouched.",
    )
    return cancelled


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

    db_status = str(getattr(wallet.status, "value", wallet.status))
    holds, listener_present = await _runtime_holds_subscription(wallet.address)
    result.step(
        "inspect", "OK",
        f"status={db_status}, is_active={wallet.is_active}, "
        f"runtime_subscribed={holds} (authority: listener, not status)",
    )

    if holds:
        if not await _drop_subscription(wallet.address, result):
            result.ok = False
            return result
    elif not listener_present:
        result.step(
            "unsubscribe", "LISTENER_UNAVAILABLE",
            "No listener is running, so no live subscription can exist.",
        )
    else:
        result.step(
            "unsubscribe", "NOT_APPLICABLE",
            f"The listener does not hold this address, so there is no live "
            f"subscription to drop (database status was {db_status}).",
        )

    # Two distinct classes of durable work, each fail-closed and
    # reported by name so an operator knows WHICH one failed.
    if await _cancel_historical_ingestion(db, wallet.id, result) is None:
        result.ok = False
        return result
    if await _cancel_live_observations(db, wallet.id, result) is None:
        # Fail closed: the wallet stays tracked and active.
        result.ok = False
        return result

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

    db_status = str(getattr(wallet.status, "value", wallet.status))
    holds, listener_present = await _runtime_holds_subscription(wallet.address)
    if holds:
        if not await _drop_subscription(wallet.address, result):
            return result
    elif not listener_present:
        result.step(
            "unsubscribe", "LISTENER_UNAVAILABLE",
            "No listener is running, so no live subscription can exist.",
        )
    else:
        result.step(
            "unsubscribe", "NOT_APPLICABLE",
            f"The listener does not hold this address (database status was "
            f"{db_status}).",
        )

    # Cancelled explicitly even though the FK cascade will delete these
    # rows moments later: a worker holding a claim must be stopped by the
    # STATE fence, deterministically, rather than by whether its
    # transaction happens to lose a race with a cascading delete.
    if await _cancel_live_observations(db, wallet.id, result) is None:
        # Fail closed: nothing is deleted. A partial purge must never be
        # reported as success.
        result.ok = False
        return result
    if await _cancel_historical_ingestion(db, wallet.id, result) is None:
        result.ok = False
        return result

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
