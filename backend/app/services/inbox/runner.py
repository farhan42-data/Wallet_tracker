"""Durable processing of one observation through the REAL pipeline.

Milestone 4. This is no longer a representative slice: TXN B runs the
actual `_handle_source_buy` / `_handle_source_sell` used by the live
path, so signals, decisions, risk events, trade intents, paper orders,
paper positions and the trace row are all produced by production code.

    TXN A   claim ownership, generation, lease        COMMIT
    ---     provider fetch + parse + classify         no transaction
    TXN B   raw evidence, execution gate, decision
            chain, paper effects, trace row,
            fenced completion                          COMMIT or ROLLBACK

Two boundaries, both deliberate.

The network is OUTSIDE any transaction. Holding one open across a
provider round trip is how a ~940ms link turns into lock contention, and
parse failures are classified PERMANENT — they must not raise while a
transaction is open.

The fence is the LAST statement INSIDE TXN B. That ordering is the whole
invariant: if a newer generation has taken the observation, `complete()`
matches zero rows, the caller rolls back, and every downstream row
written above disappears with it. Checking ownership in a separate
transaction after committing the side effects would prove nothing — the
stale effects would already be durable.

The legacy `handle_wallet_event` path is untouched and still commits in
stages. It remains what the current listener calls; Milestone 5 moves
the listener onto this path.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

from sqlalchemy.dialects.postgresql import insert as pg_insert

import app.core.database as _database
from app.core.logging import get_logger
from app.models.transaction import WalletTransaction
from app.services.inbox.claim import Claim, claim_next, complete, record_failure
from app.services.inbox.failure import ProviderLag
from app.services.pipeline.live import (
    LiveEventResult, classify_parsed, persist_trace_in,
)

logger = get_logger(__name__)


@dataclass
class AttemptOutcome:
    """What happened, and how long it took.

    `duration_ms` exists to answer a question with evidence rather than
    assertion: is the 120s lease actually long enough? Claiming it is
    adequate without measuring is exactly the sort of unverified claim
    this project keeps having to retract.
    """

    observation_id: Optional[str] = None
    claimed: bool = False
    final_state: Optional[str] = None
    stage: Optional[str] = None
    error_class: Optional[str] = None
    duration_ms: Optional[float] = None
    fetch_ms: Optional[float] = None
    pipeline_ms: Optional[float] = None
    stage_reached: Optional[str] = None


async def run_once(
    worker_id: str,
    provider,
    *,
    lease_seconds: int = 120,
    jitter: float = 0.0,
) -> Optional[AttemptOutcome]:
    """Claim one observation and make one attempt. None if queue empty."""
    started = time.perf_counter()

    # ── TXN A: claim ────────────────────────────────────────────────
    async with _database.async_session_factory() as db:
        claim = await claim_next(db, worker_id, lease_seconds=lease_seconds)
        await db.commit()

    if claim is None:
        return None

    outcome = AttemptOutcome(
        observation_id=str(claim.observation_id), claimed=True
    )

    # ── Network: NO transaction open ────────────────────────────────
    stage = "fetch"
    try:
        fetch_started = time.perf_counter()
        parsed = await provider.get_transaction(claim.signature)
        outcome.fetch_ms = round(
            (time.perf_counter() - fetch_started) * 1000, 2
        )

        if parsed is None:
            # Helius indexing lags the WebSocket that told us this
            # exists. Retryable, and labelled as timing so "we were
            # early" never reads as "the provider failed".
            raise ProviderLag(
                f"No transaction detail yet for {claim.signature[:16]}"
            )

        # Parsing is CPU-only and belongs outside the transaction, with
        # the network work. A parse failure is classified PERMANENT, so
        # it must not be holding a transaction open when it raises.
        stage = "parse"
        result, trace = _begin_result(claim)

        # RE-PARSE WITH THE WALLET. Without this, nothing is ever a swap.
        #
        # `get_transaction(signature)` has no wallet context, and
        # `_parse_helius_transaction` computes net asset flows only
        # `if wallet_address and success`. Parsed without a wallet, every
        # transaction comes back `is_swap=False` with token_in,
        # token_out and value_sol all None — so `classify_parsed` returns
        # AMBIGUOUS, the runner returns before the decision chain, and no
        # Signal, Decision, sizing, risk verdict or paper order is ever
        # produced. The durable path could not copy a trade at all.
        #
        # Reproduced on a real PUMP_AMM swap
        # (3xxfDWmLYkJz2d6ncNVpVvUp1gxJFQqD3NYdW…): Helius reported
        # is_swap=True, the pipeline stored is_swap=False with every swap
        # field NULL.
        #
        # `pipeline/live.py` already does exactly this, with a comment
        # saying why. The inbox runner was written without it, so the two
        # paths disagreed about what a swap is — and the one the runtime
        # actually uses was the broken one.
        if parsed.raw_data:
            parsed = provider._parse_helius_transaction(
                parsed.raw_data, claim.wallet_address
            )

        classify_parsed(parsed, result)

        stage = "pipeline"
        # ── TXN B: the WHOLE downstream chain + the fence, one txn ──
        #
        # Every durable side effect the observation produces lives here:
        # raw evidence, signal, decision, risk event, trade intent,
        # paper order, paper position, and the trace row. The fence is
        # the LAST statement, inside the same transaction, so a stale
        # generation cannot leave any of them behind.
        async with _database.async_session_factory() as db:
            pipeline_started = time.perf_counter()
            await run_pipeline_in_transaction(
                db, claim, parsed, result=result, trace=trace,
            )
            outcome.pipeline_ms = round(
                (time.perf_counter() - pipeline_started) * 1000, 2
            )
            outcome.stage_reached = result.stage

            if not await complete(db, claim):
                # A newer generation owns this. EVERYTHING written above
                # goes with the rollback — this is the invariant.
                await db.rollback()
                outcome.final_state = "STALE"
                outcome.stage = stage
                outcome.duration_ms = round(
                    (time.perf_counter() - started) * 1000, 2
                )
                return outcome
            await db.commit()

        outcome.final_state = "COMPLETED"

    except BaseException as exc:                      # noqa: BLE001
        from app.services.inbox.failure import classify

        outcome.error_class = classify(exc)[1]
        async with _database.async_session_factory() as db:
            outcome.final_state = await record_failure(
                db, claim, exc, stage=stage, jitter=jitter
            )
            await db.commit()

    outcome.stage = stage
    outcome.duration_ms = round((time.perf_counter() - started) * 1000, 2)
    return outcome


def _begin_result(claim: Claim):
    """A LiveEventResult and EventTrace for THIS attempt.

    The correlation id is minted per attempt, not per observation: a
    retry is a second run and gets its own trace. `processing_attempts`
    is what ties the attempts together, so an operator can still ask for
    every attempt on one observation without the ids colliding.

    Provenance comes from the observation's stored `event_source`, which
    the ingestion boundary set. It is read, never inferred — a FIXTURE
    observation must not become REAL_EXTERNAL by passing through here.
    """
    from app.services.observability.trace import EventTrace, new_correlation_id

    # DETECTION TIME IS WHEN WE SAW IT, NOT WHEN WE GOT TO IT.
    #
    # This was `datetime.now()`, which is the moment a worker claimed
    # the observation — and a durable observation can wait. Observed on
    # a real event: block time 15:13:19, received by the listener 36
    # seconds later at 15:13:55, and processed at 16:51 THE NEXT DAY
    # because the backend was stopped in between. The inbox did exactly
    # its job; the timestamp did not.
    #
    # Everything downstream inherited the wrong instant. `Signal.
    # detected_at` claimed the trade was seen a day after it happened,
    # the dashboard showed that as the event time — which is why a real
    # whale sell appeared at a time the user knew nothing had happened —
    # and `detection_latency_ms` came out at 92,289,909ms, measuring how
    # long the process was down rather than how fast we detect.
    #
    # `observed_at` comes from `event_observations.detected_at`, written
    # by the receive boundary at the instant the notification arrived.
    # Falls back to now() only if it is somehow absent, which is the old
    # behaviour and no worse than it was.
    result = LiveEventResult(
        signature=claim.signature,
        wallet_address=claim.wallet_address,
        detected_at=claim.observed_at or datetime.now(timezone.utc),
    )
    trace = EventTrace(
        correlation_id=new_correlation_id(),
        source_signature=claim.signature,
        wallet_address=claim.wallet_address,
    ).begin(event_source=claim.event_source or "UNKNOWN")
    result.correlation_id = trace.correlation_id
    return result, trace


async def run_pipeline_in_transaction(
    db, claim: Claim, parsed, *, result, trace
) -> None:
    """Every durable side effect for this observation. NO COMMIT.

    Commits are the caller's business, because the caller is the only
    one that knows whether the fence accepted. Nothing in here may
    commit or open its own session — that is what makes the rollback
    total.
    """
    from app.models.wallet import TrackedWallet
    from app.services.pipeline.live import (
        _handle_source_buy, _handle_source_sell,
    )
    from app.services.runtime import state as runtime_state
    from sqlalchemy import select

    wallet = (await db.execute(
        select(TrackedWallet).where(TrackedWallet.id == claim.wallet_id)
    )).scalar_one_or_none()
    if wallet is None:
        # The wallet is gone. Retrying cannot bring it back.
        from app.services.inbox.failure import PermanentFailure

        raise PermanentFailure(
            f"Observation references wallet {claim.wallet_id} which no "
            f"longer exists"
        )

    # 1 — Raw evidence.
    with trace.stage("persist"):
        await _persist_raw(db, claim, parsed)
    result.persisted = True
    result.stage = "persisted"

    if result.classification not in ("BUY", "SELL") or not result.token_address:
        await persist_trace_in(db, trace, result)
        return

    # 2 — The execution boundary, exactly as the live path applies it.
    st = await runtime_state.get_state(db, wallet.user_id)
    exec_allowed, exec_reasons = runtime_state.execution_enabled(st)
    if not exec_allowed:
        result.stage = "no_execution"
        result.skipped_reason = (
            "Event observed but execution is disabled: "
            + "; ".join(exec_reasons)
        )
        await persist_trace_in(db, trace, result)
        return

    # 3 — The real decision/risk/execution chain.
    if result.classification == "SELL":
        await _handle_source_sell(
            db, wallet, parsed, result, trace, runtime=st
        )
    else:
        allowed, block_reasons = runtime_state.can_open_new_trades(st)
        if not allowed:
            result.stage = "no_trade"
            result.skipped_reason = (
                "Signal detected but trading is not enabled: "
                + "; ".join(block_reasons)
            )
        else:
            await _handle_source_buy(db, wallet, parsed, result, st, trace)

    # 4 — The trace is a downstream effect too, so it lives in TXN B and
    #     rolls back with everything else.
    await persist_trace_in(db, trace, result)


async def _persist_raw(db, claim: Claim, parsed) -> None:
    """Raw evidence, idempotent on the observation identity.

    `ON CONFLICT DO NOTHING` because a retry after a partially-applied
    earlier attempt must not fail on the row that attempt wrote.
    """
    from app.services.ingestion.ingest import _row_from_parsed

    row = _row_from_parsed(parsed, claim.wallet_id, claim.wallet_address)
    await db.execute(
        pg_insert(WalletTransaction)
        .values([row])
        .on_conflict_do_nothing(index_elements=["wallet_id", "signature"])
    )
