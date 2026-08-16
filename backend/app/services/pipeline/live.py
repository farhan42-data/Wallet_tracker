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

from app.core.database import async_session_factory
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
    """Entry point invoked by the listener for every detected signature."""
    started = datetime.now(timezone.utc)
    signature = event.get("signature")
    result = LiveEventResult(
        signature=signature or "",
        wallet_address=event.get("wallet_address"),
        detected_at=started,
    )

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
        async with async_session_factory() as db:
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
        fetch_start = datetime.now(timezone.utc)
        provider = _get_provider()
        parsed = await provider.get_transaction(signature)
        result.fetch_ms = round(
            (datetime.now(timezone.utc) - fetch_start).total_seconds() * 1000, 2
        )

        if parsed is None:
            result.stage = "skipped"
            result.skipped_reason = "Provider returned no transaction detail."
            return result.as_dict()

        # get_transaction has no wallet context, so re-parse with it — that
        # is what makes flow-based swap detection possible.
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
        async with async_session_factory() as db:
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
            async with async_session_factory() as db:
                st = await runtime_state.get_state(db, wallet.user_id)
                allowed, block_reasons = runtime_state.can_open_new_trades(st)

                if result.classification == "SELL":
                    # A source sell closes any paper position we hold (§65).
                    await _handle_source_sell(db, wallet, parsed, result)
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

                await _handle_source_buy(db, wallet, parsed, result, st)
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


async def _handle_source_buy(db, wallet, parsed, result, runtime) -> None:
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
    outcome = strategy_runtime.evaluate(ctx)

    result.decision = outcome.action
    result.decision_reasons = outcome.reasons
    result.risk_verdict = "APPROVE" if outcome.risk_approved else "REJECT"
    result.risk_reasons = outcome.risk_reasons

    # 6 — Persist Decision + RiskEvent. A SKIP is recorded too (§4).
    decision_row, _ = await persist_decision(
        db, signal=signal, user_id=wallet.user_id, wallet_id=wallet.id,
        result=outcome, intelligence=snapshot,
    )
    result.decision_id = str(decision_row.id)

    await persist_risk_event(
        db, user_id=wallet.user_id, decision=decision_row, result=outcome
    )

    if outcome.action in ("SKIP", "WATCH") or outcome.notional_sol <= 0:
        result.stage = "decision"
        result.skipped_reason = "; ".join(outcome.reasons) or outcome.action
        return
    if not outcome.risk_approved:
        result.stage = "risk_rejected"
        result.skipped_reason = "; ".join(outcome.risk_reasons)
        return

    # 7 — TradeIntent, persisted before execution (§6)
    intent, _ = await persist_trade_intent(
        db, user_id=wallet.user_id, decision=decision_row,
        signal=signal, result=outcome,
    )
    result.trade_intent_id = str(intent.id)
    await mark_intent(db, intent, ExecutionState.SUBMITTING)

    # 8 — Paper execution consumes the intent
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


async def _handle_source_sell(db, wallet, parsed, result) -> None:
    """SELL → close every open paper position in that token (§39)."""
    from app.services.signal.service import create_signal, derive_price_sol
    from app.services.execution.paper import (
        paper_executor, find_open_positions_for_token, EXIT_MIRROR_SOURCE,
    )

    detected_at = result.detected_at or datetime.now(timezone.utc)

    signal, _ = await create_signal(
        db, wallet=wallet, parsed=parsed, side="SELL",
        token_address=result.token_address, detected_at=detected_at,
    )
    if signal is not None:
        result.signal_id = str(signal.id)

    positions = await find_open_positions_for_token(
        db, wallet.user_id, result.token_address
    )
    if not positions:
        result.stage = "no_position"
        result.skipped_reason = "Source sold, but we hold no paper position."
        return

    exit_price = derive_price_sol(parsed)
    if exit_price is None or exit_price <= 0:
        result.stage = "exit_blocked"
        result.skipped_reason = (
            "Source sold but no usable exit price could be derived — the "
            "position is left OPEN rather than closed at an invented price."
        )
        return

    closed = []
    for pos in positions:
        r = await paper_executor.submit_exit(
            db, position=pos, observed_price_sol=exit_price,
            source_signature=result.signature, exit_reason=EXIT_MIRROR_SOURCE,
        )
        if r.accepted:
            closed.append(r.as_dict())

    result.paper = {"closed": closed}
    result.stage = "paper_closed" if closed else "exit_duplicate"
