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
from app.core.logging import get_logger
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
        _provider = HeliusProvider()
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
        return {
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
        }


async def _already_stored(db: AsyncSession, signature: str) -> bool:
    """Idempotency check against persisted evidence (§46).

    The in-memory dedup set in the listener does not survive a restart, so
    the database is the authority.
    """
    found = await db.execute(
        select(WalletTransaction.id).where(
            WalletTransaction.signature == signature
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
            if await _already_stored(db, signature):
                result.is_duplicate = True
                result.stage = "duplicate"
                result.skipped_reason = (
                    "Signature already persisted — replay ignored (§46)."
                )
                return result.as_dict()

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

        # ── Fetch the full transaction ──────────────────────────────
        provider = _get_provider()
        with trace.stage("fetch"):
            parsed = await provider.get_transaction(signature)
        result.fetch_ms = trace.stages["fetch"].duration_ms

        if parsed is None:
            result.stage = "skipped"
            result.skipped_reason = "Provider returned no transaction detail."
            return result.as_dict()

        # get_transaction has no wallet context, so re-parse with it — that
        # is what makes flow-based swap detection possible.
        with trace.stage("parse"):
            if parsed.raw_data:
                parsed = provider._parse_helius_transaction(
                    parsed.raw_data, result.wallet_address
                )

        result.block_time = parsed.block_time
        if parsed.block_time:
            result.detection_latency_ms = round(
                (started - parsed.block_time).total_seconds() * 1000, 2
            )

        # ── Classify ────────────────────────────────────────────────
        if not parsed.is_swap:
            result.classification = (
                "TRANSFER" if parsed.transaction_type == "TRANSFER" else "AMBIGUOUS"
            )
            result.skipped_reason = (
                "Not a swap by this wallet — no trading signal."
            )
        else:
            if parsed.token_in_address == SOL_MINT:
                result.classification = "BUY"
                result.side = "BUY"
                result.token_address = parsed.token_out_address
            elif parsed.token_out_address == SOL_MINT:
                result.classification = "SELL"
                result.side = "SELL"
                result.token_address = parsed.token_in_address
            else:
                result.classification = "TOKEN_SWAP"
                result.token_address = parsed.token_out_address
            result.value_sol = parsed.value_sol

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
                .on_conflict_do_nothing(index_elements=["signature"])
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

        # ── Intelligence → decision → risk → paper (§6) ─────────────
        # A single session for the whole decision path, because each new
        # session costs a full network round trip to the database (§38/§39).
        if result.classification in ("BUY", "SELL") and result.token_address:
            async with _database.async_session_factory() as db:
                st = await runtime_state.get_state(db, wallet.user_id)
                allowed, block_reasons = runtime_state.can_open_new_trades(st)

                if result.classification == "SELL":
                    # A source sell closes any paper position we hold (§65).
                    await _handle_source_sell(db, wallet, parsed, result, trace)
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
        result.error = f"{type(e).__name__}: {e}"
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
        row = trace.to_row()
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


async def _handle_source_buy(db, wallet, parsed, result, runtime, trace=None) -> None:
    """BUY → Signal → Intelligence → StrategyRuntime → Risk → Intent → Paper."""
    from app.services.signal.service import create_signal, derive_price_sol
    from app.services.intelligence.snapshot import snapshot_for_wallet
    from app.services.strategy.runtime import (
        strategy_runtime, StrategyContext, MarketSnapshot,
    )
    from app.services.strategy.persistence import (
        persist_decision, persist_risk_event, persist_trade_intent,
        mark_intent, portfolio_state, PAPER_STARTING_CAPITAL_SOL,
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
    liquidity = (
        series.liquidity_proxy_sol(detected_at) if series else None
    )

    market = MarketSnapshot(
        token_address=result.token_address,
        timestamp=detected_at,
        price_sol=source_price,
        liquidity_sol=liquidity,
        price_quality="EXACT_OBSERVED",
    )

    # 4 — Portfolio state from persisted positions, not a module constant
    portfolio = await portfolio_state(
        db, wallet.user_id, PAPER_STARTING_CAPITAL_SOL, result.token_address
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
        trading_enabled=True,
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

    # 7 — TradeIntent, persisted before execution (§6). This is the
    #     funding stage: capital is committed here, before any fill.
    if trace is not None:
        with trace.stage("funding"):
            intent, _ = await persist_trade_intent(
                db, user_id=wallet.user_id, decision=decision_row,
                signal=signal, result=outcome,
                correlation_id=trace.correlation_id if trace is not None else None,
            )
    else:
        intent, _ = await persist_trade_intent(
            db, user_id=wallet.user_id, decision=decision_row,
            signal=signal, result=outcome,
            correlation_id=trace.correlation_id if trace is not None else None,
        )
    result.trade_intent_id = str(intent.id)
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


async def _handle_source_sell(db, wallet, parsed, result, trace=None) -> None:
    """SELL → close every open paper position in that token (§39)."""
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

    positions = await find_open_positions_for_token(
        db, wallet.user_id, result.token_address
    )
    if not positions:
        result.stage = "no_position"
        result.skipped_reason = "Source sold, but we hold no paper position."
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
