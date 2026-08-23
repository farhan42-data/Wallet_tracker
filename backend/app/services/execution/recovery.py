"""Resolve broadcast transactions whose worker died before recording them.

THE SITUATION THIS EXISTS FOR

    sign -> COMMIT signature -> send -> [process killed] -> ???

The intent is `SUBMITTING`, its lease has expired, and
`submitted_signature` names a transaction that may or may not have
landed. The claim query deliberately refuses to re-claim it — doing so
would broadcast a second buy — so without this module the row would sit
there forever.

WHY RECONCILE RATHER THAN MARK UNKNOWN

Marking it UNKNOWN is safe and was the simpler option. It is also
strictly worse, because the chain already knows the answer. One
`getSignatureStatuses` call resolves the row to what actually happened:

    landed      -> CONFIRMED, and the position is created, so a real
                   holding stops being invisible to P&L and to the
                   exit path
    failed      -> FAILED, and the intent can be retried honestly
    not found   -> still UNKNOWN, and left alone

The middle case matters most for a system that can now sell: a position
that exists on-chain but not in `user_positions` would never be exited,
because the exit path looks up positions in the database. A silently
un-exitable holding is the same capital trap the missing exit path was.

`searchTransactionHistory` is set so a signature older than the node's
recent-status cache is still found. Without it, an outage lasting more
than a couple of minutes would report "not found" for a transaction that
landed perfectly well.

NOT FOUND IS NOT FAILED

A signature the chain has never seen may still be propagating, or may
have been dropped. Both look identical here. So "not found" leaves the
row exactly as it is and tries again on the next pass, up to a bounded
age, after which it becomes UNKNOWN and stops being touched — the same
"do nothing when the alternative is possibly doing it twice" rule the
executor follows.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from sqlalchemy import select, text

import app.core.database as _database
from app.core.logging import get_logger, safe_error
from app.models.execution_wallet import ExecutionWallet
from app.models.position import Execution, ExecutionState
from app.models.system import SystemEvent
from app.services.execution import rpc as solrpc
from app.services.execution.network import configured_network

logger = get_logger(__name__)

#: How long an unresolvable signature stays in reconciliation before it
#: is called UNKNOWN and left alone. Generous: a transaction that has
#: not appeared in fifteen minutes is not going to.
GIVE_UP_AFTER_MINUTES = 15

#: Orphans are rows whose lease has expired — the worker is gone. A live
#: worker mid-confirm must never be reconciled out from under.
_ORPHAN_SQL = text("""
    SELECT id, submitted_signature, correlation_id, decision_id,
           user_id, token_address, amount_sol, claim_generation,
           attempts, updated_at
      FROM trade_intents
     WHERE execution_mode = 'LIVE'
       AND submitted_signature IS NOT NULL
       AND state IN ('SUBMITTING', 'CONFIRMING')
       AND lease_expires_at IS NOT NULL
       AND lease_expires_at < now()
     ORDER BY updated_at
     LIMIT :limit
""")


@dataclass
class Resolution:
    """What one orphaned signature turned out to be."""

    intent_id: str
    signature: str
    outcome: str
    detail: Optional[str] = None
    position_id: Optional[str] = None


@dataclass
class RecoveryRun:
    examined: int = 0
    confirmed: int = 0
    failed: int = 0
    still_unknown: int = 0
    abandoned: int = 0
    errors: int = 0
    resolutions: List[Resolution] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "examined": self.examined,
            "confirmed": self.confirmed,
            "failed": self.failed,
            "still_unknown": self.still_unknown,
            "abandoned": self.abandoned,
            "errors": self.errors,
        }


async def reconcile_orphaned_signatures(*, limit: int = 20) -> RecoveryRun:
    """Ask the chain what happened to every abandoned broadcast."""
    run = RecoveryRun()

    async with _database.async_session_factory() as db:
        orphans = (await db.execute(_ORPHAN_SQL, {"limit": limit})).mappings().all()

    if not orphans:
        return run

    network = configured_network()
    rpc = solrpc.SolanaRpc(network)
    try:
        for row in orphans:
            run.examined += 1
            try:
                await _resolve_one(rpc, row, network, run)
            except Exception as exc:                       # noqa: BLE001
                run.errors += 1
                logger.error(
                    "Reconciling an orphaned signature raised",
                    intent=str(row["id"]),
                    error=safe_error(exc),
                )
    finally:
        await rpc.close()

    if run.confirmed or run.failed or run.abandoned:
        logger.warning(
            "Recovered abandoned broadcasts",
            **run.as_dict(),
        )
    return run


async def _resolve_one(rpc, row, network, run: RecoveryRun) -> None:
    signature = row["submitted_signature"]
    intent_id = row["id"]

    # One authoritative question, with history searched so an older
    # signature is still found.
    result = await rpc.call(
        "getSignatureStatuses",
        [[signature], {"searchTransactionHistory": True}],
    )
    value = ((result or {}).get("value") or [None])[0]

    if value is None:
        # The chain has never seen it. May still be propagating, may
        # have been dropped — indistinguishable, so do nothing yet.
        age = _age_minutes(row["updated_at"])
        if age is not None and age >= GIVE_UP_AFTER_MINUTES:
            await _finalise(
                intent_id, ExecutionState.UNKNOWN, signature,
                f"No trace of this transaction after {age:.0f} minutes. "
                f"It is recorded as UNKNOWN and will not be retried — a "
                f"transaction that MIGHT have landed must never be sent "
                f"a second time. Check the signature on an explorer.",
                row, network, run, outcome="ABANDONED",
            )
            run.abandoned += 1
        else:
            run.still_unknown += 1
        return

    if value.get("err") is not None:
        await _finalise(
            intent_id, ExecutionState.FAILED, signature,
            f"The abandoned transaction was found and had FAILED "
            f"on-chain: {str(value['err'])[:200]}. No position exists, "
            f"so no funds moved.",
            row, network, run, outcome="FAILED",
        )
        run.failed += 1
        return

    status = value.get("confirmationStatus")
    if status not in ("confirmed", "finalized"):
        run.still_unknown += 1
        return

    # It LANDED. There is a real holding the database does not know
    # about — the case that matters most, because an unrecorded position
    # can never be exited, which is the same capital trap as having no
    # exit path at all.
    #
    # The quantity comes from the chain. `getTokenAccountsByOwner` is
    # the same call the normal path uses to resolve a fill.
    quantity = None
    try:
        wallet_address = await _signer_address(row["user_id"], network)
        if wallet_address:
            quantity = await rpc.get_token_balance(
                wallet_address, row["token_address"]
            )
    except solrpc.RpcError as exc:
        logger.warning(
            "Recovered a confirmed trade but could not read its quantity",
            intent=str(intent_id), error=safe_error(exc),
        )

    await _finalise(
        intent_id, ExecutionState.CONFIRMED, signature,
        f"The abandoned transaction was found and had CONFIRMED on-chain "
        f"(slot {value.get('slot')}). The position has been recovered"
        + (
            f" with {quantity} tokens read from the chain."
            if quantity else
            " but its quantity could not be read, so it is recorded "
            "without one rather than with an invented figure."
        ),
        row, network, run, outcome="CONFIRMED", slot=value.get("slot"),
        quantity=quantity,
    )
    run.confirmed += 1


async def _signer_address(user_id, network) -> Optional[str]:
    """The active signing wallet's address for this user and chain."""
    async with _database.async_session_factory() as db:
        return (await db.execute(
            select(ExecutionWallet.address).where(
                ExecutionWallet.user_id == user_id,
                ExecutionWallet.network == network,
                ExecutionWallet.is_active == True,          # noqa: E712
            )
        )).scalars().first()


async def _finalise(
    intent_id, state, signature, message, row, network, run, *,
    outcome: str, slot=None, quantity=None,
) -> None:
    """Write the resolution: intent state, execution row, and position.

    Not fenced, deliberately, and for the same reason the worker's
    post-broadcast write is not: the transaction already happened. A
    fence exists to stop a stale worker from inventing an outcome;
    refusing to record an outcome the CHAIN reported would just lose it.
    """
    from app.services.execution.worker import record_position_from_parts

    async with _database.async_session_factory() as db:
        position_id = None
        if state is ExecutionState.CONFIRMED:
            wallet = (await db.execute(
                select(ExecutionWallet).where(
                    ExecutionWallet.user_id == row["user_id"],
                    ExecutionWallet.network == network,
                    ExecutionWallet.is_active == True,      # noqa: E712
                )
            )).scalars().first()
            if wallet is not None:
                # Quantity is read from the CHAIN, exactly as the normal
                # path does. The quote's estimate is not a fill, and a
                # recovered position must not be the one place that
                # forgets it — a fabricated quantity here would be a P&L
                # error that never surfaces.
                position_id = await record_position_from_parts(
                    db,
                    user_id=row["user_id"],
                    correlation_id=row["correlation_id"],
                    decision_id=row["decision_id"],
                    execution_wallet_id=wallet.id,
                    token_address=row["token_address"],
                    entry_signature=signature,
                    quantity=quantity,
                    fill_price_sol=(
                        (row["amount_sol"] / quantity)
                        if quantity else None
                    ),
                    notional_sol=row["amount_sol"],
                )

        db.add(Execution(
            correlation_id=row["correlation_id"],
            trade_intent_id=intent_id,
            position_id=position_id,
            transaction_signature=signature,
            state=state,
            success=(
                True if state is ExecutionState.CONFIRMED
                else (None if state is ExecutionState.UNKNOWN else False)
            ),
            error_message=message,
            network=network.value,
            attempt_no=row["attempts"],
        ))
        db.add(SystemEvent(
            event_type=f"EXECUTION_RECOVERED_{outcome}",
            severity=(
                "WARNING" if outcome == "CONFIRMED" else
                "CRITICAL" if outcome == "ABANDONED" else "INFO"
            ),
            source="execution_recovery",
            message=message,
            details={
                "intent_id": str(intent_id),
                "signature": signature,
                "outcome": outcome,
                "slot": slot,
                "position_id": str(position_id) if position_id else None,
            },
        ))
        await db.execute(
            text(
                "UPDATE trade_intents SET state = :s, last_error = :e, "
                "lease_expires_at = NULL, next_attempt_at = NULL, "
                "updated_at = now() WHERE id = :i"
            ),
            {"s": state.value, "e": message, "i": intent_id},
        )
        await db.commit()

    run.resolutions.append(Resolution(
        intent_id=str(intent_id), signature=signature,
        outcome=outcome, detail=message,
        position_id=str(position_id) if position_id else None,
    ))


def _age_minutes(updated_at) -> Optional[float]:
    if updated_at is None:
        return None
    if updated_at.tzinfo is None:
        updated_at = updated_at.replace(tzinfo=timezone.utc)
    return (
        datetime.now(timezone.utc) - updated_at
    ).total_seconds() / 60.0
