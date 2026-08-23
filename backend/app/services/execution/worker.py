"""The live execution worker.

    TXN A   claim an approved LIVE intent, lease it        COMMIT
    ---     quote, build, sign, simulate, submit, confirm  NO transaction
    TXN B   execution row, position, fenced completion     COMMIT / ROLLBACK

The same two-boundary shape as `inbox/runner.py`, for the same reason:
the network is outside any transaction. Here it matters more, not less —
confirmation polling runs up to 90 seconds, and a transaction held open
that long against a pool of eight connections would starve the whole
application.

The fence is the LAST statement inside TXN B. If a newer generation has
taken the intent, `finish_intent` matches zero rows, the caller rolls
back, and the execution row and position written above disappear with
it.

THE ONE PLACE THE SHAPE DIFFERS FROM THE INBOX

A rolled-back TXN B in the inbox loses nothing: the observation is
reprocessed and produces the same records. Here, TXN B may be recording
a transaction that ALREADY LANDED on-chain. A rollback does not un-send
it.

So the fence is only reachable in the pre-broadcast branches, and once a
signature exists the intent's terminal state is written unconditionally,
outside the fence, in its own transaction. Losing a lease is not a
reason to forget that we broadcast something. This is the deliberate
exception to the fencing rule, it is the only one, and it is written
down here because a future reader will otherwise "fix" it.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func, select, text

import app.core.database as _database
from app.core.config import settings
from app.core.logging import get_logger, safe_error
from app.models.execution_wallet import ExecutionWallet
from app.models.position import Execution, ExecutionState, UserPosition
from app.models.system import SystemEvent
from app.services.execution import queue as execqueue
from app.services.execution.live import live_executor
from app.services.execution.network import configured_network
from app.services.inbox.claim import new_worker_id

logger = get_logger(__name__)

IDLE_POLL_SECONDS = 2.0
ERROR_BACKOFF_SECONDS = 5.0

#: Idle polls between reconciliation passes. Recovery only has work
#: after a crash, so it runs on the idle path rather than competing
#: with live execution — roughly once a minute at a 2s poll.
RECOVERY_EVERY_N_IDLE_POLLS = 30


@dataclass
class ExecutionOutcome:
    """What one attempt did. Returned for tests and metrics."""

    intent_id: Optional[str] = None
    claimed: bool = False
    final_state: Optional[str] = None
    signature: Optional[str] = None
    refusal_code: Optional[str] = None
    error: Optional[str] = None
    duration_ms: Optional[float] = None
    opened_position: bool = False


async def run_once(worker_id: str) -> Optional[ExecutionOutcome]:
    """Claim one live intent and make one attempt. None if queue empty."""
    started = time.perf_counter()

    # ── TXN A: claim ────────────────────────────────────────────────
    async with _database.async_session_factory() as db:
        claim = await execqueue.claim_next_intent(db, worker_id)
        await db.commit()

    if claim is None:
        return None

    outcome = ExecutionOutcome(intent_id=str(claim.intent_id), claimed=True)

    # ── Pre-flight checks that need no network ──────────────────────
    #
    # Staleness applies to ENTRIES only. An entry expires because a
    # stale price makes it a different trade; an exit that is late is
    # still the right trade, and refusing it would strand the position
    # in the wallet permanently. Exit intents carry no TTL for the same
    # reason, so this is belt and braces.
    if claim.side == "BUY" and execqueue.intent_is_stale(claim):
        async with _database.async_session_factory() as db:
            await execqueue.finish_intent(
                db, claim, "REJECTED",
                last_error=(
                    "The trade intent expired before it could be "
                    "executed. A meme-coin entry priced minutes ago is "
                    "not the trade the strategy approved, so it is "
                    "refused rather than executed late."
                ),
            )
            await db.commit()
        outcome.final_state = "REJECTED"
        outcome.refusal_code = "INTENT_EXPIRED"
        outcome.duration_ms = _ms(started)
        return outcome

    network = configured_network()

    async with _database.async_session_factory() as db:
        wallet = (await db.execute(
            select(ExecutionWallet).where(
                ExecutionWallet.user_id == claim.user_id,
                ExecutionWallet.network == network,
                ExecutionWallet.is_active == True,          # noqa: E712
            )
        )).scalars().first()
        recent = await _recent_live_trade_count(db, claim.user_id)

    if wallet is None or not wallet.can_sign:
        async with _database.async_session_factory() as db:
            await execqueue.finish_intent(
                db, claim, "REJECTED",
                last_error=(
                    f"No active delegated signing wallet for "
                    f"{network.value}. Create and fund one from Settings "
                    f"before enabling LIVE."
                ),
            )
            await db.commit()
        outcome.final_state = "REJECTED"
        outcome.refusal_code = "NO_SIGNING_WALLET"
        outcome.duration_ms = _ms(started)
        return outcome

    # ── The pre-broadcast signature commit ──────────────────────────
    #
    # Invoked by the executor AFTER signing and BEFORE sending, in its
    # own short transaction. This is what makes a crash survivable: once
    # it returns True the database names the outstanding transaction, so
    # a process killed mid-broadcast leaves a row `recovery.py` can
    # resolve against the chain instead of one the claim query would
    # happily retry into a second buy.
    #
    # Returning False (the fence rejected the write) means another worker
    # owns this intent now, and the executor must not send.
    async def _persist_signature(signature: str) -> bool:
        async with _database.async_session_factory() as sdb:
            ok = await execqueue.record_submitted_signature(
                sdb, claim, signature
            )
            await sdb.commit()
        if not ok:
            logger.warning(
                "Claim lost before broadcast; nothing was sent",
                intent=str(claim.intent_id), signature=signature[:16],
            )
        return ok

    # ── SELL: close a real position ─────────────────────────────────
    if claim.side == "SELL":
        return await _run_exit(
            claim, wallet, outcome, started, _persist_signature,
        )

    # ── Network work. NO transaction open. ──────────────────────────
    try:
        attempt = await live_executor.execute_entry(
            wallet=wallet,
            token_address=claim.token_address,
            notional_sol=float(claim.amount_sol or 0.0),
            recent_trade_count=recent,
            on_signature=_persist_signature,
        )
    except Exception as exc:                               # noqa: BLE001
        # An unexpected error BEFORE any broadcast — the executor
        # converts every expected failure into an attempt. Recorded and
        # retried, because nothing was sent.
        async with _database.async_session_factory() as db:
            await execqueue.release_for_retry(db, claim, safe_error(exc))
            await db.commit()
        outcome.final_state = "RETRY"
        outcome.error = safe_error(exc)
        outcome.duration_ms = _ms(started)
        logger.error(
            "Live execution attempt raised before broadcast",
            intent=str(claim.intent_id), error=safe_error(exc),
        )
        return outcome

    outcome.signature = attempt.signature
    outcome.refusal_code = attempt.refusal_code
    outcome.error = attempt.error
    outcome.opened_position = attempt.opened_position

    # ── Retry path: ONLY when nothing was broadcast ─────────────────
    if attempt.may_retry:
        async with _database.async_session_factory() as db:
            await execqueue.release_for_retry(
                db, claim, attempt.error or "transient failure"
            )
            await db.commit()
        outcome.final_state = "RETRY"
        outcome.duration_ms = _ms(started)
        return outcome

    # ── TXN B: record what happened ─────────────────────────────────
    async with _database.async_session_factory() as db:
        position_id = None
        if attempt.opened_position:
            position_id = await _record_position(db, claim, attempt, wallet)

        db.add(Execution(
            correlation_id=claim.correlation_id,
            trade_intent_id=claim.intent_id,
            position_id=position_id,
            execution_wallet_id=wallet.id,
            transaction_signature=attempt.signature,
            state=attempt.state,
            # None, not False, when the outcome is UNKNOWN: "we do not
            # know" must not be recorded as "it did not work".
            success=(
                True if attempt.state == ExecutionState.CONFIRMED
                else (
                    None if attempt.state == ExecutionState.UNKNOWN
                    else False
                )
            ),
            error_message=attempt.error,
            executed_price_usd=None,
            executed_amount=attempt.filled_quantity,
            fee_sol=attempt.fee_sol,
            submitted_at=attempt.submitted_at,
            confirmed_at=attempt.confirmed_at,
            simulation_result=attempt.simulation,
            route=(attempt.quote.route_label if attempt.quote else None),
            quote_snapshot=(
                attempt.quote.as_dict() if attempt.quote else None
            ),
            priority_fee_lamports=settings.SWAP_PRIORITY_FEE_MICROLAMPORTS,
            network=attempt.network,
            attempt_no=claim.attempt_number,
        ))

        db.add(SystemEvent(
            event_type=f"LIVE_EXECUTION_{attempt.state.value}",
            severity=(
                "INFO" if attempt.state == ExecutionState.CONFIRMED
                else "CRITICAL" if attempt.state == ExecutionState.UNKNOWN
                else "WARNING"
            ),
            source="execution_worker",
            message=_event_message(attempt, claim),
            details=attempt.as_dict(),
        ))

        # The fence, LAST — but only where a rollback is safe.
        #
        # See the module docstring. Once a signature exists, the
        # terminal state is written unconditionally: losing a lease is
        # not a reason to forget that we broadcast a transaction.
        if attempt.signature is None:
            if not await execqueue.finish_intent(
                db, claim, attempt.state.value,
                last_error=attempt.error,
            ):
                await db.rollback()
                outcome.final_state = "STALE"
                outcome.duration_ms = _ms(started)
                return outcome
        else:
            await db.execute(
                text(
                    "UPDATE trade_intents SET state = :s, "
                    "last_error = :e, lease_expires_at = NULL, "
                    "next_attempt_at = NULL, updated_at = now() "
                    "WHERE id = :i"
                ),
                {
                    "s": attempt.state.value,
                    "e": attempt.error,
                    "i": claim.intent_id,
                },
            )

        await db.commit()

    outcome.final_state = attempt.state.value
    outcome.duration_ms = _ms(started)
    return outcome


async def _record_position(db, claim, attempt, wallet) -> Optional[str]:
    """Create the real position for a confirmed entry."""
    return await record_position_from_parts(
        db,
        user_id=claim.user_id,
        correlation_id=claim.correlation_id,
        decision_id=claim.decision_id,
        execution_wallet_id=wallet.id,
        token_address=attempt.token_address,
        entry_signature=attempt.signature,
        quantity=attempt.filled_quantity,
        fill_price_sol=attempt.fill_price_sol,
        notional_sol=attempt.requested_notional_sol,
        fees_sol=attempt.fee_sol,
        entry_time=attempt.confirmed_at,
    )


async def record_position_from_parts(
    db,
    *,
    user_id,
    correlation_id,
    decision_id,
    execution_wallet_id,
    token_address,
    entry_signature,
    quantity,
    fill_price_sol,
    notional_sol,
    fees_sol=None,
    entry_time=None,
) -> Optional[str]:
    """THE one writer of a real position. Shared by the worker and recovery.

    Two callers create real positions: the normal path, and
    `recovery.py` when it finds that an abandoned broadcast actually
    landed. They must produce identical rows — a recovered position that
    differed in shape from a normal one would be a second definition of
    what a live position is, and the exit path reads both.

    Guarded by `uq_user_pos_source_observation`, so a duplicate cannot
    be created even if both paths run for the same observation. On
    conflict the existing row is returned rather than raising: the trade
    happened once, and the second caller should attach to the position
    that already exists.
    """
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    # The source observation this position mirrors, resolved from the
    # decision's signal. Attribution is what makes "source vs mine"
    # answerable AND what the exit path matches on, so it is looked up
    # rather than left null.
    from app.models.decision import Decision, Signal

    row = (await db.execute(
        select(Signal.wallet_address, Signal.transaction_signature,
               Signal.token_symbol)
        .join(Decision, Decision.signal_id == Signal.id)
        .where(Decision.id == decision_id)
    )).first()
    source_wallet = row[0] if row else None
    source_signature = row[1] if row else None
    token_symbol = row[2] if row else None

    now = datetime.now(timezone.utc)
    stmt = (
        pg_insert(UserPosition)
        .values([{
            "user_id": user_id,
            "correlation_id": correlation_id,
            "decision_id": decision_id,
            "execution_wallet_id": execution_wallet_id,
            "source_wallet_address": source_wallet,
            "source_signature": source_signature,
            "entry_signature": entry_signature,
            "token_address": token_address,
            "token_symbol": token_symbol,
            "is_open": True,
            "state": ExecutionState.CONFIRMED,
            "is_paper": False,
            "quantity": quantity,
            "entry_amount": quantity,
            "entry_price_sol": fill_price_sol,
            "entry_value_sol": notional_sol,
            "notional_sol": notional_sol,
            "entry_fees_sol": fees_sol,
            "entry_time": entry_time or now,
            "realized_pnl_usd": 0.0,
            "realized_pnl_sol": 0.0,
            "unrealized_pnl_usd": 0.0,
            # No mark yet, and NOT zero. The marker fills this in.
            "mark_quality": "UNKNOWN",
        }])
        .on_conflict_do_nothing(
            index_elements=[
                "user_id", "source_wallet_address", "source_signature",
            ],
        )
        .returning(UserPosition.id)
    )
    inserted = (await db.execute(stmt)).scalars().all()
    if inserted:
        return inserted[0]

    existing = (await db.execute(
        select(UserPosition.id).where(
            UserPosition.user_id == user_id,
            UserPosition.source_wallet_address == source_wallet,
            UserPosition.source_signature == source_signature,
        )
    )).scalars().first()
    logger.warning(
        "A position for this source observation already existed; the "
        "execution record is attached to it rather than creating a "
        "second position",
        position=str(existing),
    )
    return existing


async def _recent_live_trade_count(db, user_id) -> int:
    """Confirmed or in-flight live entries in the last 24h.

    Counts UNKNOWN as a trade. It may have landed, and the daily cap
    exists to bound exposure — resolving the ambiguity in the direction
    that permits MORE trading would defeat it.
    """
    since = datetime.now(timezone.utc) - timedelta(days=1)
    return (await db.execute(
        select(func.count()).select_from(Execution).where(
            Execution.created_at >= since,
            Execution.state.in_((
                ExecutionState.CONFIRMED,
                ExecutionState.SUBMITTED,
                ExecutionState.CONFIRMING,
                ExecutionState.UNKNOWN,
            )),
        )
    )).scalar() or 0


def _event_message(attempt, claim) -> str:
    if attempt.state == ExecutionState.CONFIRMED:
        return (
            f"LIVE BUY confirmed: {attempt.filled_quantity} "
            f"{attempt.token_address[:10]}… for "
            f"{attempt.requested_notional_sol:.6f} SOL "
            f"({attempt.signature[:16]}…)"
        )
    if attempt.state == ExecutionState.UNKNOWN:
        return (
            f"LIVE BUY outcome UNKNOWN for {attempt.signature[:16]}…. The "
            f"transaction was broadcast and did not confirm in time. It "
            f"may still land, so it will NOT be retried. Check the "
            f"signature on the explorer."
        )
    if attempt.state == ExecutionState.REJECTED:
        return (
            f"LIVE BUY refused ({attempt.refusal_code}): {attempt.error}"
        )
    return f"LIVE BUY failed: {attempt.error}"


def _ms(started: float) -> float:
    return round((time.perf_counter() - started) * 1000, 2)


class ExecutionWorker:
    """Claims and executes live trade intents until told to stop.

    Correctness does not depend on this loop running. Intents are
    durable the moment the pipeline commits; with no worker they simply
    wait. The loop is throughput.
    """

    def __init__(self, worker_id: Optional[str] = None):
        self.worker_id = worker_id or new_worker_id()
        self._running = False
        self._task: Optional[asyncio.Task] = None
        self.executed = 0
        self.refused = 0
        self.failed = 0
        self.idle_polls = 0
        self.consecutive_loop_errors = 0
        self.last_loop_error: Optional[str] = None
        #: Orphaned broadcasts resolved against the chain.
        self.recovered = 0

    def start(self) -> asyncio.Task:
        self._running = True
        self._task = asyncio.create_task(
            self._loop(), name="execution-worker"
        )
        return self._task

    async def _loop(self) -> None:
        logger.info("Execution worker started", worker_id=self.worker_id)
        while self._running:
            try:
                outcome = await run_once(self.worker_id)
                self.consecutive_loop_errors = 0

                if outcome is None:
                    self.idle_polls += 1
                    # Nothing to execute — a good moment to resolve any
                    # transaction a crashed worker left outstanding.
                    # These rows are deliberately unclaimable, so nothing
                    # else will ever pick them up.
                    if self.idle_polls % RECOVERY_EVERY_N_IDLE_POLLS == 0:
                        await self._reconcile()
                    await asyncio.sleep(IDLE_POLL_SECONDS)
                    continue

                if outcome.final_state == ExecutionState.CONFIRMED.value:
                    self.executed += 1
                elif outcome.final_state == ExecutionState.REJECTED.value:
                    self.refused += 1
                else:
                    self.failed += 1
            except asyncio.CancelledError:
                break
            except Exception as exc:                       # noqa: BLE001
                self.consecutive_loop_errors += 1
                self.last_loop_error = safe_error(exc)
                logger.error(
                    "Execution worker loop error",
                    error=self.last_loop_error,
                    consecutive=self.consecutive_loop_errors,
                )
                await asyncio.sleep(ERROR_BACKOFF_SECONDS)
        logger.info("Execution worker stopped", worker_id=self.worker_id)

    async def _reconcile(self) -> None:
        """Resolve abandoned broadcasts. Never fatal to the loop.

        A recovery failure must not stop the worker executing new
        trades: the orphaned rows are already safe — unclaimable, so
        they cannot be double-sent — and will be retried on the next
        pass.
        """
        from app.services.execution.recovery import (
            reconcile_orphaned_signatures,
        )

        try:
            run = await reconcile_orphaned_signatures()
            self.recovered += run.confirmed + run.failed + run.abandoned
        except Exception as exc:                           # noqa: BLE001
            logger.warning(
                "Reconciliation pass failed; orphaned broadcasts remain "
                "unclaimable and will be retried",
                error=safe_error(exc),
            )

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None

    def health(self) -> dict:
        return {
            "worker_id": self.worker_id,
            "running": self._running,
            "executed": self.executed,
            "refused": self.refused,
            "failed": self.failed,
            "idle_polls": self.idle_polls,
            "recovered": self.recovered,
            "consecutive_loop_errors": self.consecutive_loop_errors,
            "last_loop_error": self.last_loop_error,
        }


async def _run_exit(
    claim, wallet, outcome, started, on_signature,
) -> ExecutionOutcome:
    """Sell a real position, then close it. Same two-boundary shape.

    Separate from the entry path because almost nothing is shared: no
    sizing, no caps, no staleness, and the terminal record updates an
    existing position rather than creating one. Forcing both through a
    single function would mean a chain of `if side ==` inside every gate
    — which is how an entry gate eventually gets applied to an exit.
    """
    from app.services.execution.live import execute_exit
    from app.services.execution.live_positions import close_live_position

    async with _database.async_session_factory() as db:
        position = (await db.execute(
            select(UserPosition).where(UserPosition.id == claim.position_id)
        )).scalar_one_or_none()

    if position is None or not position.is_open:
        async with _database.async_session_factory() as db:
            await execqueue.finish_intent(
                db, claim, "REJECTED",
                last_error=(
                    "The position this exit refers to no longer exists "
                    "or is already closed. Nothing was submitted."
                ),
            )
            await db.commit()
        outcome.final_state = "REJECTED"
        outcome.refusal_code = "POSITION_NOT_OPEN"
        outcome.duration_ms = _ms(started)
        return outcome

    try:
        attempt = await execute_exit(
            wallet=wallet, position=position, on_signature=on_signature,
        )
    except Exception as exc:                               # noqa: BLE001
        async with _database.async_session_factory() as db:
            await execqueue.release_for_retry(db, claim, safe_error(exc))
            await db.commit()
        outcome.final_state = "RETRY"
        outcome.error = safe_error(exc)
        outcome.duration_ms = _ms(started)
        return outcome

    outcome.signature = attempt.signature
    outcome.refusal_code = attempt.refusal_code
    outcome.error = attempt.error

    if attempt.may_retry:
        async with _database.async_session_factory() as db:
            await execqueue.release_for_retry(
                db, claim, attempt.error or "transient failure"
            )
            await db.commit()
        outcome.final_state = "RETRY"
        outcome.duration_ms = _ms(started)
        return outcome

    async with _database.async_session_factory() as db:
        pos = (await db.execute(
            select(UserPosition).where(UserPosition.id == claim.position_id)
        )).scalar_one_or_none()

        closed = False
        if pos is not None:
            # Only a CONFIRMED sale closes it. A failed, refused or
            # UNKNOWN exit leaves the position OPEN, because the tokens
            # are still there and a later attempt must be able to find
            # them.
            closed = await close_live_position(db, pos, attempt)

        db.add(Execution(
            correlation_id=claim.correlation_id,
            trade_intent_id=claim.intent_id,
            position_id=claim.position_id,
            execution_wallet_id=wallet.id,
            transaction_signature=attempt.signature,
            state=attempt.state,
            success=(
                True if attempt.state == ExecutionState.CONFIRMED
                else (
                    None if attempt.state == ExecutionState.UNKNOWN
                    else False
                )
            ),
            error_message=attempt.error,
            executed_amount=attempt.sold_quantity,
            submitted_at=attempt.submitted_at,
            confirmed_at=attempt.confirmed_at,
            simulation_result=attempt.simulation,
            route=(attempt.quote.route_label if attempt.quote else None),
            quote_snapshot=(
                attempt.quote.as_dict() if attempt.quote else None
            ),
            network=attempt.network,
            attempt_no=claim.attempt_number,
        ))
        db.add(SystemEvent(
            event_type=f"LIVE_EXIT_{attempt.state.value}",
            severity=(
                "INFO" if closed
                else "CRITICAL" if attempt.state == ExecutionState.UNKNOWN
                else "WARNING"
            ),
            source="execution_worker",
            message=(
                f"LIVE SELL confirmed: {attempt.sold_quantity} "
                f"{attempt.token_address[:10]}… for "
                f"{attempt.proceeds_sol:.6f} SOL "
                f"(P&L {attempt.realized_pnl_sol:+.6f} SOL)"
                if closed else
                f"LIVE SELL {attempt.state.value}: {attempt.error}"
            ),
            details=attempt.as_dict(),
        ))

        # Same rule as the entry path: once a signature exists the
        # terminal state is written unconditionally. A rollback cannot
        # un-send a transaction.
        if attempt.signature is None:
            if not await execqueue.finish_intent(
                db, claim, attempt.state.value, last_error=attempt.error,
            ):
                await db.rollback()
                outcome.final_state = "STALE"
                outcome.duration_ms = _ms(started)
                return outcome
        else:
            await db.execute(
                text(
                    "UPDATE trade_intents SET state = :s, last_error = :e, "
                    "lease_expires_at = NULL, next_attempt_at = NULL, "
                    "updated_at = now() WHERE id = :i"
                ),
                {
                    "s": attempt.state.value,
                    "e": attempt.error,
                    "i": claim.intent_id,
                },
            )
        await db.commit()

    outcome.final_state = attempt.state.value
    outcome.opened_position = False
    outcome.duration_ms = _ms(started)
    return outcome
