"""The durable receive boundary (Milestone 5, P0-4).

THE RECEIVE INVARIANT

    An event is not accepted because it reached process memory. It is
    accepted when its EventObservation is durably committed.

Everything the receiver does is in service of that one sentence, and
everything it does NOT do follows from it.

The old path was:

    async for raw_msg in ws:
        await self._handle_message(msg)      # -> handle_wallet_event
                                             #    provider fetch, parse,
                                             #    signal, decision, risk,
                                             #    intent, paper execution

so the receive loop was blocked for the entire pipeline. Measured: five
notifications with a 300ms handler took 1511ms, gaps 306/302/301/301ms —
fully serialized. Worse, a handler exception was caught and logged while
the in-memory dedup cache had already recorded the signature, so a
transient failure consumed the event permanently.

The new path does one indexed INSERT and returns. Provider fetch,
parsing, signals, decisions, risk, intents and paper execution all move
to the worker, behind a claim.

WHAT THIS MODULE DELIBERATELY DOES NOT DO

No provider call. No parsing. No decision path. If any of those appear
here again, the receive loop is serialized again and the measurement
that justified this work becomes false.

IDENTITY AND DEDUPLICATION

`ON CONFLICT (wallet_id, signature) DO NOTHING` is the authority. The
listener's in-memory LRU stays, but only as an optimisation that saves a
round trip — it is process-local, bounded and does not survive a
restart, so it can never be the thing that decides. One signature
observed by two tracked wallets produces two observations; the same
signature twice for one wallet produces one.

PROVENANCE

`resolve_event_source` is called here, at the boundary, so REAL_EXTERNAL
is decided by the capability object the listener holds rather than by a
string anyone could set. The resolved label is stored on the
observation, and the worker reads it back rather than re-deciding — a
FIXTURE observation cannot become REAL_EXTERNAL by being processed.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, Optional

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

import app.core.database as _database
from app.core.logging import get_logger
from app.models.inbox import EventObservation, ObservationState
from app.models.wallet import TrackedWallet

logger = get_logger(__name__)

#: Keys carried on the in-memory event that must not be persisted. The
#: provenance capability is a module-private object() — not JSON, and
#: deliberately not reconstructable from stored data.
_NON_SERIALIZABLE = ("_provenance",)


@dataclass
class ReceiveResult:
    """What the receiver did. Returned for metrics and tests, not control."""

    accepted: bool = False
    observation_id: Optional[str] = None
    duplicate: bool = False
    rejected_reason: Optional[str] = None
    #: Time from entering the receiver to the commit returning.
    receive_ms: Optional[float] = None


def _storable(event: Dict[str, Any]) -> Dict[str, Any]:
    """The notification, minus anything that cannot be persisted."""
    return {k: v for k, v in event.items() if k not in _NON_SERIALIZABLE}


async def receive_observation(event: dict) -> ReceiveResult:
    """Durably accept one notification. Fast, and does nothing else.

    This is the function wired into `BlockchainListener.on_event`. It
    returns as soon as the observation is committed; processing happens
    later, in a worker, under a claim.
    """
    started = time.perf_counter()
    result = ReceiveResult()

    signature = event.get("signature")
    address = event.get("wallet_address")

    if not signature or not address:
        result.rejected_reason = (
            "Notification carried no signature or no attributed wallet."
        )
        result.receive_ms = round((time.perf_counter() - started) * 1000, 2)
        return result

    # Provenance is resolved at the boundary, by capability, never by
    # reading a caller-supplied string.
    from app.services.blockchain.listener import resolve_event_source

    event_source = resolve_event_source(event)

    async with _database.async_session_factory() as db:
        wallet_id = (await db.execute(
            select(TrackedWallet.id).where(
                TrackedWallet.address == address,
                TrackedWallet.is_active == True,        # noqa: E712
            )
        )).scalar_one_or_none()

        if wallet_id is None:
            # Refuse rather than store an unattributable observation: a
            # row whose wallet cannot be resolved is not evidence, and
            # the FK would reject it anyway.
            result.rejected_reason = (
                f"No active tracked wallet for {address[:12]} — "
                f"observation refused."
            )
            result.receive_ms = round(
                (time.perf_counter() - started) * 1000, 2
            )
            logger.warning(
                "Observation refused: wallet not tracked",
                wallet=address[:12], signature=signature[:16],
            )
            return result

        detected_at = _parse_detected_at(event.get("detected_at"))

        stmt = (
            pg_insert(EventObservation)
            .values([{
                "id": uuid.uuid4(),
                "wallet_id": wallet_id,
                "wallet_address": address,
                "signature": signature,
                "raw_notification": _storable(event),
                "subscription_id": event.get("subscription_id"),
                "slot": event.get("slot"),
                "detected_at": detected_at,
                "event_source": event_source,
                "state": ObservationState.RECEIVED.value,
            }])
            # The database is the authority on identity. The listener's
            # in-memory cache is only an optimisation.
            .on_conflict_do_nothing(
                index_elements=["wallet_id", "signature"]
            )
            .returning(EventObservation.id)
        )
        inserted = (await db.execute(stmt)).scalars().all()
        await db.commit()

    if inserted:
        result.accepted = True
        result.observation_id = str(inserted[0])
    else:
        # Already durably accepted by an earlier delivery. Accepted is
        # True because the event IS safely recorded — the caller asked
        # "is this event durable?", and it is.
        result.accepted = True
        result.duplicate = True

    result.receive_ms = round((time.perf_counter() - started) * 1000, 2)
    return result


def _parse_detected_at(value) -> datetime:
    """The listener stamps an ISO string; fall back to now()."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            pass
    return datetime.now(timezone.utc)
