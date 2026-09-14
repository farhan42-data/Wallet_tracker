"""Live event pipeline (§4, §46, §49).

Turns a raw WebSocket signature into a persisted, auditable decision:

    signature
      → fetch full transaction
      → parse the wallet's own asset flows
      → classify BUY / SELL / TRANSFER / AMBIGUOUS
      → persist raw evidence (idempotent)
      → reconstruct against open positions
      → wallet intelligence snapshot AS OF THIS INSTANT
      → graded decision (SKIP/WATCH/COPY_SMALL/NORMAL/HIGH_CONVICTION)
      → risk gate
      → paper execution
      → paper position, closed when the source sells

A signature is the idempotency key (§46): replaying the same event after a
reconnect or restart must never produce a second stored transaction, a
second decision, or a second paper fill.

Nothing here touches a wallet, a key, or an RPC submission. Real execution
remains disabled and fails closed.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

# Resolved at CALL time via the module, never bound at import. An
# import-time binding captures whichever engine existed when this
# module was first imported, so a test that swaps the engine gets
# ignored and its writes land in the wrong database.
import app.core.database as _database
from app.core.logging import get_logger, scrub_secrets, safe_error
from app.models.wallet import TrackedWallet, WalletStatus
from app.models.transaction import WalletTransaction, TransactionType
from app.models.system import SystemEvent
from app.services.blockchain.helius_provider import HeliusProvider, SOL_MINT
from app.services.ingestion.ingest import _row_from_parsed
from app.services.runtime import state as runtime_state

logger = get_logger(__name__)

# One provider for the process; the listener fires frequently.
_provider: Optional[HeliusProvider] = None


def _get_provider() -> HeliusProvider:
    global _provider
    if _provider is None:
        # Through the registry, so the live path follows ACTIVE_CHAIN
        # rather than naming one chain's implementation.
        from app.services.blockchain.chains import provider_for

        _provider = provider_for()
    return _provider


@dataclass
class LiveEventResult:
    """Outcome of processing one blockchain event, with latency breakdown (§29)."""

    signature: str
    wallet_address: Optional[str] = None
    stage: str = "received"
    classification: str = "UNKNOWN"
    is_duplicate: bool = False
    persisted: bool = False
    token_address: Optional[str] = None
    value_sol: Optional[float] = None
    side: Optional[str] = None

    detected_at: Optional[datetime] = None
    block_time: Optional[datetime] = None
    fetch_ms: Optional[float] = None
    total_ms: Optional[float] = None
    detection_latency_ms: Optional[float] = None
    #: Canonical id for this processing run (G2-B Gate L).
    correlation_id: Optional[str] = None

    skipped_reason: Optional[str] = None
    error: Optional[str] = None
    # Decision / execution trace (§53)
    wallet_score: Optional[float] = None
    wallet_trend: Optional[str] = None
    decision: Optional[str] = None
    decision_reasons: List[str] = field(default_factory=list)
    risk_verdict: Optional[str] = None
    risk_reasons: List[str] = field(default_factory=list)
    paper: Optional[dict] = None
    signal_id: Optional[str] = None
    decision_id: Optional[str] = None
    trade_intent_id: Optional[str] = None
    position_id: Optional[str] = None

    def as_dict(self) -> dict:
        """Scrubbed on the way out (BLOCKER 11).

        This dict is not just an API response: it is written verbatim into
        `SystemEvent.details`, so any credential in `error` would be
        persisted, not merely logged. `error` is built from `str(e)`, and a
        provider exception embeds the credentialled request URL. Scrubbing
        here covers every consumer of the result at once.
        """
        return scrub_secrets({
            "signature": self.signature,
            "wallet_address": self.wallet_address,
            "stage": self.stage,
            "classification": self.classification,
            "is_duplicate": self.is_duplicate,
            "persisted": self.persisted,
            "token_address": self.token_address,
            "value_sol": self.value_sol,
            "side": self.side,
            "block_time": self.block_time.isoformat() if self.block_time else None,
            "fetch_ms": self.fetch_ms,
            "total_ms": self.total_ms,
            "detection_latency_ms": self.detection_latency_ms,
            "correlation_id": self.correlation_id,
            "skipped_reason": self.skipped_reason,
            "error": self.error,
            "wallet_score": self.wallet_score,
            "wallet_trend": self.wallet_trend,
            "decision": self.decision,
            "decision_reasons": self.decision_reasons,
            "risk_verdict": self.risk_verdict,
            "risk_reasons": self.risk_reasons,
            "paper": self.paper,
            "signal_id": self.signal_id,
            "decision_id": self.decision_id,
            "trade_intent_id": self.trade_intent_id,
            "position_id": self.position_id,
        })


def classify_parsed(parsed, result: "LiveEventResult") -> None:
    """BUY / SELL / TOKEN_SWAP / TRANSFER / AMBIGUOUS, from asset flows.

    Pure — no database, no network. Extracted so the durable inbox
    runner classifies with the SAME code the legacy path uses. A second
    copy would be a second definition of what a BUY is, and the two
    would drift.
    """
    if not parsed.is_swap:
        result.classification = (
            "TRANSFER" if parsed.transaction_type == "TRANSFER"
            else "AMBIGUOUS"
        )
        result.skipped_reason = "Not a swap by this wallet — no trading signal."
        return

    # "Was the native asset on one side of this?" — asked of the seam
    # rather than compared against SOL_MINT directly.
    #
    # The literal comparison was correct while Solana was the only chain
    # and silently wrong the moment it was not: a correctly parsed
    # Robinhood Chain SELL has WETH on the out side, does not equal
    # SOL_MINT, and fell through to TOKEN_SWAP — a real exit that the
    # copy loop would never have recognised. Found by running a real
    # mainnet transaction through this function, not by reading it.
    #
    # Solana behaviour is unchanged: SOL_MINT is in `NATIVE_MINTS`.
    from app.services.blockchain.chains import is_native_asset

    if is_native_asset(parsed.token_in_address):
        result.classification = "BUY"
        result.side = "BUY"
        result.token_address = parsed.token_out_address
    elif is_native_asset(parsed.token_out_address):
        result.classification = "SELL"
        result.side = "SELL"
        result.token_address = parsed.token_in_address
    else:
        result.classification = "TOKEN_SWAP"
        result.token_address = parsed.token_out_address
    result.value_sol = parsed.value_sol


async def persist_trace_in(db, trace, result) -> None:
    """Write the trace row into the CALLER'S session.

    `_persist_trace` opens its own session and commits, which is right
    for the legacy path — the trace must survive even when the pipeline
    raised. It is wrong inside TXN B, where the trace is one of the
    downstream effects that must roll back with everything else if the
    fence rejects a stale worker. Same row, caller's transaction.
    """
    from sqlalchemy.dialects.postgresql import insert as _pg_insert

    from app.models.trace import PipelineTrace

    trace.finish(outcome_stage=result.stage)
    row = scrub_secrets(trace.to_row())
    row["wall_clock_span_ms"] = trace.wall_clock_span_ms()
    await db.execute(
        _pg_insert(PipelineTrace)
        .values(**row)
        .on_conflict_do_nothing(index_elements=["correlation_id"])
    )


async def _already_stored(
    db: AsyncSession, signature: str, wallet_id: uuid.UUID
) -> bool:
    """Idempotency check against persisted evidence (§46).

    The in-memory dedup set in the listener does not survive a restart, so
    the database is the authority.

    Scoped to the WALLET. Without `wallet_id` this asked "has anyone
    stored this signature?", so one chain transaction involving two
    tracked wallets was processed for whichever wallet arrived first and
    discarded for the other. It is also only a fast path — the atomic
    claim is the ON CONFLICT insert below, which is what actually decides.
    """
    found = await db.execute(
        select(WalletTransaction.id).where(
            WalletTransaction.signature == signature,
            WalletTransaction.wallet_id == wallet_id,
        )
    )
    return found.scalar_one_or_none() is not None


async def handle_wallet_event(event: dict) -> dict:
    """Persist the measured trace regardless of how processing ends."""
    trace_box = {}
    try:
        return await _handle_wallet_event_inner(event, trace_box)
    finally:
        t = trace_box.get("trace")
        if t is not None:
            await _persist_trace(t, trace_box.get("result") or _NullResult())


class _NullResult:
    stage = "unknown"


async def _handle_wallet_event_inner(event: dict, trace_box: dict) -> dict:
    """Entry point invoked by the listener for every detected signature.

    Mints the canonical correlation_id for this processing run and begins
    stage measurement (G2-B Gates I and L). The id belongs to the RUN, not
    the transaction: replaying the same signature is a second run and gets
    a second id.
    """
    from app.services.observability.trace import EventTrace, new_correlation_id
    # Provenance is resolved by the ingestion boundary's own rule, not by
    # reading a caller-supplied string: REAL_EXTERNAL requires a
    # capability that only the listener holds, so a forged claim is
    # downgraded to UNKNOWN rather than honoured (Gate H).
    from app.services.blockchain.listener import (
        resolve_event_source as _resolve_event_source,
    )

    started = datetime.now(timezone.utc)
    signature = event.get("signature")
    trace = EventTrace(
        correlation_id=event.get("correlation_id") or new_correlation_id(),
        source_signature=signature,
        wallet_address=event.get("wallet_address"),
    ).begin(event_source=_resolve_event_source(event))

    result = LiveEventResult(
        signature=signature or "",
        wallet_address=event.get("wallet_address"),
        detected_at=started,
    )
    result.correlation_id = trace.correlation_id
    trace_box["trace"] = trace
    trace_box["result"] = result

    if not signature:
        result.stage = "rejected"
        result.error = "Event carried no signature."
        return result.as_dict()

    # A failed transaction never moved assets; nothing to reconstruct.
    if event.get("err") is not None:
        result.stage = "skipped"
        result.classification = "FAILED"
        result.skipped_reason = "Transaction failed on-chain."
        return result.as_dict()

    try:
        async with _database.async_session_factory() as db:
            # Attribution BEFORE deduplication. The order matters: identity
            # is (wallet, signature), so "have we seen this?" is not a
            # question that can be asked until we know whose observation it
            # is. Asking it first is what discarded the second tracked
            # wallet in a shared transaction.
            wallet = None
            if result.wallet_address:
                wallet = (await db.execute(
                    select(TrackedWallet).where(
                        TrackedWallet.address == result.wallet_address,
                        TrackedWallet.is_active == True,
                    )
                )).scalar_one_or_none()

            if wallet is None:
                result.stage = "skipped"
                result.skipped_reason = (
                    "Event could not be attributed to a tracked wallet."
                )
                return result.as_dict()

            if await _already_stored(db, signature, wallet.id):
                result.is_duplicate = True
                result.stage = "duplicate"
                result.skipped_reason = (
                    "Observation already persisted — replay ignored (§46)."
                )
                return result.as_dict()

        # ── Fetch the full transaction ──────────────────────────────
        provider = _get_provider()
        with trace.stage("fetch"):
            # With the wallet: net flows — and therefore swap detection —
            # are computed for a wallet. Through the provider interface,
            # never a provider's private parser; see inbox/runner.py.
            parsed = await provider.get_transaction(
                signature, wallet_address=result.wallet_address,
            )
        result.fetch_ms = trace.stages["fetch"].duration_ms

        if parsed is None:
            result.stage = "skipped"
            result.skipped_reason = "Provider returned no transaction detail."
            return result.as_dict()

        result.block_time = parsed.block_time
        if parsed.block_time:
            result.detection_latency_ms = round(
                (started - parsed.block_time).total_seconds() * 1000, 2
            )

        # ── Classify ────────────────────────────────────────────────
        # Timed as the "parse" stage. Decoding the transaction now happens
        # inside the provider call and is counted in "fetch"; this stage
        # is interpreting the decoded flows as BUY / SELL / other.
        with trace.stage("parse"):
            classify_parsed(parsed, result)

        # ── Persist raw evidence, idempotently ──────────────────────
        async with _database.async_session_factory() as db:
          # Measures RAW TRANSACTION EVIDENCE persistence only. The trace
          # row itself is written afterwards, outside the measured
          # pipeline, so this is not "complete pipeline persistence".
          with trace.stage("persist"):
            row = _row_from_parsed(parsed, wallet.id, wallet.address)
            stmt = (
                pg_insert(WalletTransaction)
                .values([row])
                .on_conflict_do_nothing(index_elements=["wallet_id", "signature"])
                .returning(WalletTransaction.id)
            )
            inserted = (await db.execute(stmt)).scalars().all()
            result.persisted = len(inserted) > 0
            if not result.persisted:
                result.is_duplicate = True

            result.total_ms = round(
                (datetime.now(timezone.utc) - started).total_seconds() * 1000, 2
            )

            db.add(SystemEvent(
                event_type="LIVE_EVENT_PROCESSED",
                severity="INFO",
                source="live_pipeline",
                message=(
                    f"{result.classification} detected for "
                    f"{wallet.address[:12]}… ({signature[:16]}…)"
                ),
                details=result.as_dict(),
            ))
            await db.commit()

        result.stage = "persisted" if result.persisted else "duplicate"

        # Losing the atomic claim ENDS the run (BLOCKER 4).
        #
        # `on_conflict_do_nothing` is what actually decides which delivery
        # owns this observation; `_already_stored` above is only a fast
        # path, and two concurrent deliveries both clear it. Previously the
        # loser set is_duplicate=True and carried on into decision, risk
        # and execution. Reproduced: a duplicate wrote a second risk_events
        # row. The other downstream tables happened to survive because they
        # each carry their own idempotency key — risk_events does not, and
        # relying on every future writer to remember one is not an
        # invariant. The claim is checked once, here, for all of them.
        if not result.persisted:
            result.skipped_reason = (
                "Observation claimed by a concurrent delivery — this run "
                "stops before any downstream processing (§46)."
            )
            return result.as_dict()

        # ── Intelligence → decision → risk → paper (§6) ─────────────
        # A single session for the whole decision path, because each new
        # session costs a full network round trip to the database (§38/§39).
        if result.classification in ("BUY", "SELL") and result.token_address:
            async with _database.async_session_factory() as db:
                st = await runtime_state.get_state(db, wallet.user_id)
                # The execution boundary, checked BEFORE either branch.
                #
                # It used to be `can_open_new_trades` consulted only on the
                # BUY path, so a SELL under OFF still created a Signal and
                # could insert a PaperOrder and close a position. The gate
                # is now asked the prior question — is the system executing
                # at all — and asked once, for every classification, so no
                # branch can route around it.
                exec_allowed, exec_reasons = runtime_state.execution_enabled(st)
                if not exec_allowed:
                    result.stage = "no_execution"
                    result.skipped_reason = (
                        "Event observed but execution is disabled: "
                        + "; ".join(exec_reasons)
                    )
                    await db.commit()
                    return result.as_dict()

                allowed, block_reasons = runtime_state.can_open_new_trades(st)

                if result.classification == "SELL":
                    # A source sell closes any paper position we hold (§65).
                    await _handle_source_sell(db, wallet, parsed, result, trace, runtime=st)
                    await db.commit()
                    return result.as_dict()

                if not allowed:
                    result.stage = "no_trade"
                    result.skipped_reason = (
                        "Signal detected but trading is not enabled: "
                        + "; ".join(block_reasons)
                    )
                    await db.commit()
                    return result.as_dict()

                await _handle_source_buy(db, wallet, parsed, result, st, trace)
                await db.commit()

        logger.info(
            "Live event processed",
            signature=signature[:16],
            classification=result.classification,
            stage=result.stage,
            total_ms=result.total_ms,
        )

    except Exception as e:
        result.stage = "error"
        result.error = safe_error(e)
        logger.error("Live event failed", signature=signature[:16], error=str(e))

    return result.as_dict()


# ── Pipeline stages, all via the shared domain services (§76-3) ─────
#
# There is deliberately NO decision or risk logic in this module. It
# orchestrates; StrategyRuntime decides. Two implementations of "should we
# trade" is how a backtest ends up proving something the live system never
# does.


#: In-process record of observability failures, so a test (or an operator)
#: can assert they were surfaced rather than swallowed.
TRACE_PERSISTENCE_FAILURES: list = []


async def _persist_trace(trace, result) -> None:
    """Write the measured trace. Never raises into the pipeline.

    A tracing failure must not fail an event: observability is there to
    describe processing, not to gate it.
    """
    from app.models.trace import PipelineTrace
    from sqlalchemy.dialects.postgresql import insert as _pg_insert
    # Resolved at call time, not import time: the session factory is
    # rebindable (integration tests swap in a NullPool engine), and a
    # module-level binding would silently write to the wrong engine.
    import app.core.database as _db

    try:
        trace.finish(outcome_stage=result.stage)
        # Same reason as LiveEventResult.as_dict: trace rows carry stage
        # notes and error text straight into the database.
        row = scrub_secrets(trace.to_row())
        row["wall_clock_span_ms"] = trace.wall_clock_span_ms()
        async with _db.async_session_factory() as db:
            await db.execute(
                _pg_insert(PipelineTrace)
                .values(**row)
                .on_conflict_do_nothing(index_elements=["correlation_id"])
            )
            await db.commit()
    except Exception as exc:
        # Non-fatal to the event pipeline, but NOT silent. A silent
        # observability failure is how the VARCHAR(16) overflow hid: the
        # pipeline worked, records were stamped, and no trace appeared.
        detail = {
            "correlation_id": getattr(trace, "correlation_id", None),
            "source_signature": getattr(trace, "source_signature", None),
            "failure_stage": "trace_persistence",
            "exception_type": type(exc).__name__,
            "error": str(exc)[:400],
            "outcome_stage": getattr(result, "stage", None),
        }
        logger.error("Trace persistence failed", **detail)
        TRACE_PERSISTENCE_FAILURES.append(detail)
        try:
            # Durable, queryable record of the observability failure.
            import app.core.database as _db2
            from app.models.system import SystemEvent as _SysEvent

            async with _db2.async_session_factory() as db2:
                db2.add(_SysEvent(
                    event_type="TRACE_PERSISTENCE_FAILED",
                    severity="ERROR",
                    source="observability",
                    message=(
                        f"Could not persist pipeline trace "
                        f"{detail['correlation_id']}: {detail['exception_type']}"
                    ),
                    details=detail,
                ))
                await db2.commit()
        except Exception as inner:
            logger.error(
                "Could not record the trace-persistence failure either",
                correlation_id=detail["correlation_id"],
                exception_type=type(inner).__name__,
            )


def _scope_skip_decision(reason_code: str, detail: str):
    """A SKIP that says the token was never eligible.

    Built explicitly rather than by running the strategy, because the
    strategy was never consulted — scoring a wallet's USDC rotation and
    reporting "score too low" would be a fabricated reason for a
    rejection that happened for an entirely different cause.

    `risk_approved` stays False and no RiskEvent is written: risk never
    evaluated this, and recording an approval it did not give would put
    a false verdict in the audit trail.
    """
    from app.services.strategy.runtime import ACTION_SKIP, StrategyDecision

    return StrategyDecision(
        action=ACTION_SKIP,
        outcome="SKIP",
        reasons=[f"{reason_code}: {detail}"],
        risk_approved=False,
        risk_reasons=[
            "Risk was not evaluated — the token is outside the product's "
            "trade scope, so no position was ever proposed."
        ],
    )


async def _handle_source_buy(db, wallet, parsed, result, runtime, trace=None) -> None:
    """BUY → Signal → Intelligence → StrategyRuntime → Risk → Intent → Paper."""
    from app.services.signal.service import create_signal, derive_price_sol
    from app.services.intelligence.snapshot import snapshot_for_wallet
    from app.services.strategy.runtime import (
        strategy_runtime, StrategyContext, MarketSnapshot,
    )
    from app.services.strategy.persistence import (
        persist_decision, persist_risk_event, persist_trade_intent,
        mark_intent, portfolio_state, paper_starting_capital_sol,
    )
    from app.services.execution.paper import paper_executor
    from app.models.position import ExecutionState

    detected_at = result.detected_at or datetime.now(timezone.utc)

    # 1 — Signal
    signal, created = await create_signal(
        db, wallet=wallet, parsed=parsed, side="BUY",
        token_address=result.token_address, detected_at=detected_at,
        correlation_id=trace.correlation_id if trace is not None else None,
    )
    if signal is None:
        result.stage = "no_signal"
        result.skipped_reason = (
            "Could not derive an executable price from the source swap — "
            "refusing to invent one (§57)."
        )
        return
    result.signal_id = str(signal.id)

    # 1b — Trade scope. Is this a token the product copies at all?
    #
    # AFTER the Signal, deliberately. The source's move is real activity
    # and belongs in the feed whether or not we mirror it — "what did the
    # wallet do, and why didn't we copy it" is the question the dashboard
    # exists to answer, and a rotation into USDC that left no trace at
    # all would read as the system having missed the event.
    #
    # This gate is on the BUY path only. An exit must never be blocked by
    # scope: if a position is open, we close it when the source sells,
    # regardless of what the deny list says now. Scope decides what we
    # may ENTER, never what we may leave.
    #
    # It also lives here rather than in StrategyRuntime. Scope is a
    # product-domain admissibility rule, not a strategy judgement — the
    # same category as services/scope.py's tenant admissibility. Putting
    # it in the shared evaluator would change what the backtest replays
    # and invalidate the frozen research cohorts, which is a different
    # decision from the one being made here.
    from app.services.tokens import scope as token_scope

    allowed, scope_code, scope_detail = token_scope.in_scope(result.token_address)
    if not allowed:
        outcome = _scope_skip_decision(scope_code, scope_detail)
        decision_row, _ = await persist_decision(
            db, signal=signal, user_id=wallet.user_id, wallet_id=wallet.id,
            result=outcome, intelligence=None,
            correlation_id=trace.correlation_id if trace is not None else None,
        )
        result.decision_id = str(decision_row.id)
        result.decision = outcome.action
        result.decision_reasons = outcome.reasons
        result.stage = "out_of_scope"
        result.skipped_reason = scope_detail
        logger.info(
            "Source trade observed but out of scope",
            wallet=wallet.address[:12],
            token=token_scope.describe(result.token_address),
            reason=scope_code,
        )
        return

    # 2 — Wallet intelligence AS OF this instant (§19)
    snapshot = await snapshot_for_wallet(
        db, wallet_id=wallet.id, wallet_address=wallet.address,
        as_of=parsed.block_time or detected_at,
        current_setup={"entry_value_sol": parsed.value_sol},
    )
    result.wallet_score = snapshot.overall_score
    result.wallet_trend = snapshot.trend

    # 3 — Market snapshot. Executable price is the source print until a
    #     live quote provider exists; its quality is labelled, not implied.
    source_price = derive_price_sol(parsed)

    # Liquidity comes from real observed swap volume in this token. It is a
    # volume proxy, not pool depth, and is named as such — but it is
    # measured, not invented. When no prints exist it stays None and the
    # risk engine will fail closed rather than guess (§21, §82).
    from app.services.intelligence.price_series import build_price_series
    # A fixture wallet's own prints are the only price evidence an E2E
    # test has. Production wallets are REAL, so this is False for them and
    # synthetic prints never price a real decision (G2-B Gate D).
    from app.services.wallets.provenance import counts_as_evidence as _cae
    _is_fixture = not _cae(
        getattr(wallet, "address", ""), getattr(wallet, "wallet_type", None)
    ) if wallet is not None else False
    series_map = await build_price_series(
        db, [result.token_address], include_non_evidence=_is_fixture
    )
    series = series_map.get(result.token_address)
    # The print COUNT travels with the volume. Volume alone cannot say
    # whether it is a depth signal or just the source's own trade echoed
    # back: for a token we are seeing for the first time those are the
    # same number, and sizing against a share of it would cap every copy
    # at a fraction of what the source staked.
    liquidity, liquidity_prints = (
        series.liquidity_evidence(detected_at) if series else (None, 0)
    )

    market = MarketSnapshot(
        token_address=result.token_address,
        timestamp=detected_at,
        price_sol=source_price,
        liquidity_sol=liquidity,
        liquidity_prints=liquidity_prints,
        price_quality="EXACT_OBSERVED",
    )

    # 4 — Portfolio state from persisted positions, not a module constant
    portfolio = await portfolio_state(
        db, wallet.user_id, paper_starting_capital_sol(), result.token_address
    )

    # 5 — The single strategy path
    ctx = StrategyContext(
        timestamp=detected_at,
        wallet_address=wallet.address,
        token_address=result.token_address,
        side="BUY",
        source_price_sol=source_price,
        source_quantity=parsed.token_out_amount,
        source_value_sol=parsed.value_sol,
        executable_price_sol=source_price,
        detection_latency_ms=int(result.detection_latency_ms or 0),
        intelligence=snapshot,
        market=market,
        portfolio=portfolio,
        # Was hardcoded True, which made the risk engine's
        # `_check_trading_enabled` veto unreachable from the live path and
        # left `settings.TRADING_ENABLED` with no effect anywhere in the
        # application. `execution_enabled` already blocked us before here,
        # so this is defence in depth rather than the primary gate — but a
        # gate that lies about its input is not defence.
        trading_enabled=runtime_state.execution_enabled(runtime)[0],
        emergency_stop=runtime.emergency_stop_active,
        is_paused=runtime.is_paused,
    )
    # The shared evaluator runs decision and risk together, so both stages
    # are stamped around it rather than inventing a boundary that does not
    # exist in the code (G2-B Gate I).
    if trace is not None:
        with trace.stage("decision"):
            outcome = strategy_runtime.evaluate(ctx)
        trace.stages["risk"].started_at = trace.stages["decision"].started_at
        trace.stages["risk"].completed_at = trace.stages["decision"].completed_at
        trace.stages["risk"].duration_ms = trace.stages["decision"].duration_ms
        # NOT independently measured (G2-B item 3). Splitting
        # StrategyRuntime.evaluate() purely to manufacture a timing
        # boundary would change the strategy architecture, which this
        # phase forbids — so the status says what is actually true.
        trace.stages["risk"].status = "COMBINED_WITH_DECISION"
        trace.stages["risk"].note = (
            "Risk is evaluated inside the shared strategy call; its "
            "independent duration is not measurable without changing "
            "strategy architecture."
        )
    else:
        outcome = strategy_runtime.evaluate(ctx)

    result.decision = outcome.action
    result.decision_reasons = outcome.reasons
    result.risk_verdict = "APPROVE" if outcome.risk_approved else "REJECT"
    result.risk_reasons = outcome.risk_reasons

    # 6 — Persist Decision + RiskEvent. A SKIP is recorded too (§4).
    decision_row, _ = await persist_decision(
        db, signal=signal, user_id=wallet.user_id, wallet_id=wallet.id,
        result=outcome, intelligence=snapshot,
        correlation_id=trace.correlation_id if trace is not None else None,
    )
    result.decision_id = str(decision_row.id)

    await persist_risk_event(
        db, user_id=wallet.user_id, decision=decision_row, result=outcome,
        correlation_id=trace.correlation_id if trace is not None else None,
    )

    if outcome.action in ("SKIP", "WATCH") or outcome.notional_sol <= 0:
        result.stage = "decision"
        result.skipped_reason = "; ".join(outcome.reasons) or outcome.action
        return
    if not outcome.risk_approved:
        result.stage = "risk_rejected"
        result.skipped_reason = "; ".join(outcome.risk_reasons)
        return

    # 6b — How will this be executed?
    #
    # Decided BEFORE the intent is written, so the mode travels with the
    # row. `route_entry` takes the runtime state we already loaded
    # rather than reading it again — the decision and its execution must
    # describe the same system, and a re-read could straddle a mode
    # change.
    from app.services.execution.router import route_entry

    route = route_entry(runtime)

    # 7 — TradeIntent, persisted before execution (§6). This is the
    #     funding stage: capital is committed here, before any fill.
    if trace is not None:
        with trace.stage("funding"):
            intent, _ = await persist_trade_intent(
                db, user_id=wallet.user_id, decision=decision_row,
                signal=signal, result=outcome,
                correlation_id=trace.correlation_id if trace is not None else None,
                execution_mode=route.execution_mode,
            )
    else:
        intent, _ = await persist_trade_intent(
            db, user_id=wallet.user_id, decision=decision_row,
            signal=signal, result=outcome,
            correlation_id=trace.correlation_id if trace is not None else None,
            execution_mode=route.execution_mode,
        )
    result.trade_intent_id = str(intent.id)

    # SHADOW stops here: real decision, real intent, hypothetical
    # execution (§105, P0-12). The intent is left in its pre-submission
    # state rather than marked SUBMITTING, because nothing is submitted.
    mutation_allowed, mutation_reasons = runtime_state.portfolio_mutation_allowed(
        runtime
    )
    if not mutation_allowed:
        result.stage = "shadow_decision"
        result.skipped_reason = (
            "Decision recorded without simulated execution: "
            + "; ".join(mutation_reasons)
        )
        return

    # LIVE stops here, and that is the whole point of the deferral.
    #
    # A real swap is a quote, a signature, a broadcast and up to ninety
    # seconds of confirmation polling. This function runs inside the
    # durable runner's TXN B, which deliberately holds NO network work —
    # a transaction open across a ~190 ms link for ninety seconds would
    # pin one of eight connections and outlive the 120 s inbox lease,
    # getting the observation reclaimed out from under a worker that is
    # already broadcasting.
    #
    # So the intent is committed in APPROVED and `execution/worker.py`
    # claims it under its own lease. The intent is deliberately NOT
    # marked SUBMITTING here: nothing has been submitted, and the claim
    # is what makes that transition true.
    if route.defers_to_worker:
        result.stage = "live_queued"
        result.skipped_reason = (
            "Decision approved and committed for LIVE execution. The "
            "execution worker will quote, sign, submit and confirm the "
            "swap outside this transaction."
        )
        logger.info(
            "Live execution queued",
            intent=str(intent.id),
            token=result.token_address[:10] if result.token_address else None,
            notional_sol=outcome.notional_sol,
        )
        return

    if not route.fills_inline:
        result.stage = "no_execution"
        result.skipped_reason = "; ".join(route.reasons)
        return

    await mark_intent(db, intent, ExecutionState.SUBMITTING)

    # 8 — Paper execution consumes the intent
    _exec_stage = (
        trace.stage("execution") if trace is not None
        else __import__("contextlib").nullcontext()
    )
    with _exec_stage:
      exec_result = await paper_executor.submit_entry(
        db,
        user_id=wallet.user_id,
        token_address=result.token_address,
        observed_price_sol=source_price,
        notional_sol=outcome.notional_sol,
        source_signature=result.signature,
        source_wallet_address=wallet.address,
        decision_id=decision_row.id,
        detection_latency_ms=result.detection_latency_ms,
        wallet_score_at_entry=snapshot.overall_score,
        correlation_id=(trace.correlation_id if trace is not None else None),
        decision_snapshot={
            "strategy": outcome.as_dict(),
            "intelligence": snapshot.as_dict(),
            "market": market.as_dict(),
        },
      )

    await mark_intent(
        db, intent,
        ExecutionState.CONFIRMED if exec_result.accepted else ExecutionState.FAILED,
    )

    result.paper = exec_result.as_dict()
    result.position_id = exec_result.position_id
    result.stage = "paper_filled" if exec_result.accepted else "paper_rejected"
    if not exec_result.accepted:
        result.skipped_reason = exec_result.reason


async def _handle_source_sell(
    db, wallet, parsed, result, trace=None, runtime=None
) -> None:
    """SELL → close this source's open paper positions (§39).

    `runtime` is optional so existing callers keep working, but it is
    never ASSUMED: when absent the state is loaded from the database
    rather than defaulting to "mutation allowed". A missing argument must
    not be a way to bypass the SHADOW boundary.
    """
    from app.services.signal.service import create_signal, derive_price_sol
    from app.services.execution.paper import (
        paper_executor, find_open_positions_for_token, EXIT_MIRROR_SOURCE,
    )

    detected_at = result.detected_at or datetime.now(timezone.utc)

    signal, _ = await create_signal(
        db, wallet=wallet, parsed=parsed, side="SELL",
        token_address=result.token_address, detected_at=detected_at,
        correlation_id=trace.correlation_id if trace is not None else None,
    )
    if signal is not None:
        result.signal_id = str(signal.id)

    # Resolve the runtime state BEFORE routing.
    #
    # `runtime` is an optional argument so existing callers keep
    # working, and it was previously loaded further down, just before
    # the SHADOW check. Routing needs it earlier — the exit has to know
    # which ledger it is closing before it looks a position up — and
    # reading `.trading_mode` off a None was an AttributeError that the
    # paper exit test caught immediately.
    #
    # Still never ASSUMED: when absent it is loaded from the database
    # rather than defaulting to "mutation allowed". A missing argument
    # must not be a way to bypass the SHADOW boundary.
    if runtime is None:
        runtime = await runtime_state.get_state(db, wallet.user_id)

    # ── Which LEDGER holds the position we must close? ──────────────
    #
    # This branch used to call `paper_executor.submit_exit`
    # UNCONDITIONALLY and look positions up in `PaperPosition` only. In
    # LIVE mode that closed a simulated position while the real tokens
    # stayed in the delegated wallet forever — the system could buy and
    # could never sell. Nothing in the codebase set
    # `UserPosition.is_open = False`.
    #
    # An exit is now routed the same way an entry is, so the ledger that
    # was opened is the ledger that gets closed.
    from app.services.execution.router import route_entry
    from app.services.execution.live_positions import (
        find_open_live_positions_for_token,
    )

    exit_route = route_entry(runtime)

    if exit_route.defers_to_worker:
        # LIVE. Find the REAL positions and hand them to the execution
        # worker, for the same reason an entry is deferred: selling is a
        # quote, a signature, a broadcast and up to 90s of confirmation
        # polling, none of which may happen inside this transaction.
        live_positions = await find_open_live_positions_for_token(
            db, wallet.user_id, result.token_address,
            source_wallet_address=wallet.address,
        )
        if not live_positions:
            result.stage = "no_position"
            result.skipped_reason = (
                "Source sold, but we hold no live position mirroring "
                "this wallet."
            )
            if trace is not None:
                trace.skip(
                    "execution",
                    "Source sold but no open live position exists in "
                    "this token, so no exit was submitted.",
                )
            return

        await _queue_live_exits(
            db, wallet, signal, live_positions, result, trace,
        )
        return

    # PAPER (and anything else that fills inline).
    #
    # Scoped to the wallet that actually sold. A mirrored position copies
    # ONE source; another tracked wallet selling the same token is not
    # this position's exit signal (P0-11).
    positions = await find_open_positions_for_token(
        db, wallet.user_id, result.token_address,
        source_wallet_address=wallet.address,
    )
    if not positions:
        result.stage = "no_position"
        result.skipped_reason = (
            "Source sold, but we hold no paper position mirroring this wallet."
        )
        # Nothing was executed, so execution has no duration. Recording a
        # zero here would claim an instantaneous exit that never happened.
        if trace is not None:
            trace.skip(
                "execution",
                "Source sold but we hold no open paper position in this "
                "token, so no exit was submitted.",
            )
        return

    exit_price = derive_price_sol(parsed)
    if exit_price is None or exit_price <= 0:
        result.stage = "exit_blocked"
        result.skipped_reason = (
            "Source sold but no usable exit price could be derived — the "
            "position is left OPEN rather than closed at an invented price."
        )
        if trace is not None:
            trace.skip(
                "execution",
                "No usable exit price could be derived, so no exit was "
                "submitted and the position was left open.",
            )
        return

    # SHADOW does not keep a book, so it has no position to close and must
    # not close one that PAPER opened earlier (§105, P0-12).
    #
    # `runtime` is guaranteed non-None by the resolution above; the
    # lazy load that used to sit here is gone rather than left as a
    # no-op, because a second "load it if missing" reads as though the
    # first might not have run.
    mutation_allowed, mutation_reasons = runtime_state.portfolio_mutation_allowed(
        runtime
    )
    if not mutation_allowed:
        result.stage = "shadow_exit"
        result.skipped_reason = (
            "Source sell observed without simulated exit: "
            + "; ".join(mutation_reasons)
        )
        return

    # The exit is the SELL side's execution. Measured around the calls that
    # actually run, exactly as the BUY path measures submit_entry — the
    # boundary spans every position closed by this one source sell.
    closed = []
    _exec_stage = (
        trace.stage("execution") if trace is not None
        else __import__("contextlib").nullcontext()
    )
    with _exec_stage:
        for pos in positions:
            r = await paper_executor.submit_exit(
                db, position=pos, observed_price_sol=exit_price,
                source_signature=result.signature, exit_reason=EXIT_MIRROR_SOURCE,
            )
            if r.accepted:
                closed.append(r.as_dict())

    result.paper = {"closed": closed}
    result.stage = "paper_closed" if closed else "exit_duplicate"


async def _queue_live_exits(
    db, wallet, signal, positions, result, trace=None
) -> None:
    """Create SELL intents the execution worker will act on.

    One intent per open position, each idempotent on
    (source wallet, source sell signature, position). A replayed source
    sell must not queue a second exit for a position already being sold.

    NO EXIT GATE HERE. Scope, the notional cap and the daily trade count
    all bound what may be ENTERED; none may block an exit. A token that
    lands on the deny list after we bought it must still be sellable,
    and a position larger than the cap is precisely the one that most
    needs closing.
    """
    from sqlalchemy.exc import IntegrityError

    from app.models.position import ExecutionState, TradeIntent

    queued = []
    for pos in positions:
        key = (
            f"exit:{wallet.address}:{result.signature}:{pos.id}"
        )
        intent = TradeIntent(
            correlation_id=(
                trace.correlation_id if trace is not None else None
            ),
            user_id=wallet.user_id,
            decision_id=pos.decision_id,
            position_id=pos.id,
            idempotency_key=key,
            side="SELL",
            token_address=result.token_address,
            # The SIZE of an exit is whatever the wallet holds, read
            # from the chain at execution time. Recording a notional
            # here would be an entry-shaped number that the exit path
            # would then have to ignore.
            amount_sol=None,
            state=ExecutionState.APPROVED,
            is_stale=False,
            # No TTL. An entry expires because a stale price makes it a
            # different trade; an exit that is late is still the right
            # trade, and expiring it would strand the position.
            expires_at=None,
            execution_mode="LIVE",
        )
        try:
            async with db.begin_nested():
                db.add(intent)
                await db.flush()
            queued.append(str(intent.id))
        except IntegrityError:
            # Already queued by an earlier delivery of this same source
            # sell. Idempotent, not an error.
            continue

    result.stage = "live_exit_queued" if queued else "exit_duplicate"
    result.skipped_reason = (
        f"Source sold. {len(queued)} live exit(s) queued for execution; "
        f"the worker will sell the full on-chain balance."
        if queued else
        "Source sold, but an exit was already queued for this event."
    )
    logger.warning(
        "Live exit queued",
        wallet=wallet.address[:12],
        token=(result.token_address or "")[:10],
        positions=len(positions), queued=len(queued),
    )
