"""Persistence for every pipeline stage (§4, §5, §6, §76-2).

Each stage writes its own row so the chain is auditable end to end:

    Signal → Decision → RiskEvent → TradeIntent → PaperOrder → Position

No stage is allowed to be silent. A SKIP is persisted just as a COPY is,
because "why didn't it trade?" is the question this system exists to
answer.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional, Tuple

from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models.decision import Signal, Decision, RiskEvent, DecisionOutcome, RiskVerdict
from app.models.position import TradeIntent, ExecutionState, PaperPosition
from app.services.strategy.runtime import StrategyDecision

logger = get_logger(__name__)

# A trade intent older than this is stale and must not be executed (§6).
INTENT_TTL_SECONDS = 120


def _sizing_columns(result: StrategyDecision) -> dict:
    """The sizing audit trail for one decision.

    Returns empty when sizing never ran, so the columns stay NULL rather
    than recording zeros the engine never computed. A zero notional and
    an absent notional are different facts and the schema keeps them
    apart.
    """
    sizing = getattr(result, "sizing", None)
    if sizing is None:
        return {}
    return {
        "source_value_sol": sizing.source_value_sol,
        "available_capital_sol": sizing.available_capital_sol,
        "requested_notional_sol": sizing.requested_notional_sol,
        "approved_notional_sol": sizing.approved_notional_sol,
        "binding_constraint": (
            sizing.rejection_reason or sizing.binding_constraint
        ),
        "sizing_method": sizing.method,
        "liquidity_quality": sizing.liquidity_quality,
        "sizing_detail": sizing.as_dict(),
    }


async def persist_decision(
    db: AsyncSession,
    *,
    signal: Signal,
    user_id: uuid.UUID,
    wallet_id: uuid.UUID,
    result: StrategyDecision,
    intelligence,
    correlation_id: Optional[str] = None,
) -> Tuple[Decision, bool]:
    """Persist the Decision. Idempotent per signal (§4)."""
    existing = (await db.execute(
        select(Decision).where(Decision.signal_id == signal.id)
    )).scalar_one_or_none()
    if existing is not None:
        return existing, False

    try:
        outcome = DecisionOutcome(result.outcome)
    except ValueError:
        outcome = DecisionOutcome.SKIP

    reasons = list(result.reasons)
    # Record the graded action and versions alongside the coarse outcome so
    # a persisted decision can be reproduced later (§74).
    reasons.append(f"action={result.action}")
    reasons.append(
        f"versions: strategy={result.strategy_version}, "
        f"scoring={result.scoring_version}, risk={result.risk_version}"
    )

    decision = Decision(
        # Canonical id for the processing run (G2-B Gate L).
        correlation_id=correlation_id,
        signal_id=signal.id,
        user_id=user_id,
        wallet_id=wallet_id,
        outcome=outcome,
        copy_score=result.copy_score,
        confidence=result.confidence,
        wallet_skill_score=(
            intelligence.overall_score if intelligence else None
        ),
        setup_similarity_score=result.component_scores.get("setup_similarity"),
        entry_timing_score=result.component_scores.get("entry_timing"),
        price_deviation_score=result.component_scores.get("price_deviation"),
        liquidity_score=result.component_scores.get("liquidity"),
        token_risk_score=result.component_scores.get("token_risk"),
        reasons=reasons,
        risk_verdict=(
            RiskVerdict.APPROVE if result.risk_approved else RiskVerdict.REJECT
        ),
        risk_reasons=result.risk_reasons,
        decision_latency_ms=signal.detection_latency_ms,
        # ── Sizing record (migration 0014) ──────────────────────────
        #
        # Written for EVERY decision, including SKIP. That is the whole
        # point: a refusal caused by exhausted capital and a refusal
        # caused by a low wallet score used to be the same empty record.
        #
        # `sizing` is None only when evaluation stopped before the sizing
        # stage — no executable price, or an unscorable wallet. Those
        # leave NULLs, which honestly say "sizing never ran" rather than
        # implying a zero it never computed.
        **_sizing_columns(result),
    )
    # The database decides (see create_signal for the full rationale).
    # `decisions` has no idempotency key, so the identity is signal_id and
    # the partial unique index added in 0009 is what enforces it.
    try:
        async with db.begin_nested():
            db.add(decision)
            await db.flush()
    except IntegrityError:
        existing = (await db.execute(
            select(Decision).where(Decision.signal_id == signal.id)
        )).scalar_one_or_none()
        if existing is None:
            raise
        return existing, False

    signal.processed = True
    logger.info(
        "Decision persisted",
        outcome=outcome.value,
        action=result.action,
        score=result.copy_score,
    )
    return decision, True


async def persist_risk_event(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    decision: Decision,
    result: StrategyDecision,
    correlation_id: Optional[str] = None,
) -> RiskEvent:
    """Every decision reaching risk gets ONE RiskEvent (§5).

    The domain invariant is one decision, one risk verdict, and this is
    the only writer of `risk_events` in the codebase — so this function
    is where that invariant lives. `uq_risk_events_decision_id` enforces
    it in the database, because a retried attempt would otherwise write
    a second verdict for the same decision, and the risk record is meant
    to be the auditable statement of what the engine decided.
    """
    approved = result.risk_approved

    # A retry must not write a second verdict for the same decision.
    # Unlike signals and intents this table had no idempotency key, so
    # the guard is the decision it belongs to (uq_risk_events_decision_id).
    existing = (await db.execute(
        select(RiskEvent).where(RiskEvent.decision_id == decision.id)
    )).scalar_one_or_none()
    if existing is not None:
        return existing

    event = RiskEvent(
        # Canonical id for the processing run (G2-B Gate L).
        correlation_id=correlation_id,
        user_id=user_id,
        event_type="RISK_APPROVED" if approved else "RISK_REJECTED",
        severity="INFO" if approved else "WARNING",
        message=(
            "Risk approved the proposed entry."
            if approved
            else "Risk rejected the proposed entry: "
            + "; ".join(result.risk_reasons or ["no reason recorded"])
        ),
        details={
            "action": result.action,
            "notional_sol": result.notional_sol,
            "copy_score": result.copy_score,
            "risk_reasons": result.risk_reasons,
            "risk_version": result.risk_version,
        },
        decision_id=decision.id,
        resolved=approved,
    )
    # The database decides, as everywhere else in this module.
    try:
        async with db.begin_nested():
            db.add(event)
            await db.flush()
    except IntegrityError:
        existing = (await db.execute(
            select(RiskEvent).where(RiskEvent.decision_id == decision.id)
        )).scalar_one_or_none()
        if existing is None:
            raise
        return existing
    return event



async def _intent_by_key(db: AsyncSession, key: str) -> Optional[TradeIntent]:
    return (await db.execute(
        select(TradeIntent).where(TradeIntent.idempotency_key == key)
    )).scalar_one_or_none()


async def persist_trade_intent(
    db: AsyncSession,
    *,
    user_id: uuid.UUID,
    decision: Decision,
    signal: Signal,
    result: StrategyDecision,
    correlation_id: Optional[str] = None,
    execution_mode: Optional[str] = None,
) -> Tuple[Optional[TradeIntent], bool]:
    """Create the TradeIntent an approved decision must pass through (§6).

    Persisted BEFORE execution and consumed by the executor, so a crash
    between the two leaves an auditable APPROVED intent rather than a
    silently lost trade.

    `execution_mode` comes from `execution/router.route_entry`. It
    defaults to None so existing callers — the backtest in particular —
    keep working and produce intents no live worker can ever claim.
    """
    # Wallet-scoped for the same reason the signal key is: one chain
    # transaction can involve several tracked wallets, and a shared key
    # would hand the second wallet the first wallet's intent.
    key = (
        f"intent:{signal.wallet_address}:"
        f"{signal.transaction_signature}:{signal.side}"
    )

    existing = await _intent_by_key(db, key)
    if existing is not None:
        return existing, False

    now = datetime.now(timezone.utc)
    intent = TradeIntent(
        # Canonical id for the processing run (G2-B Gate L).
        correlation_id=correlation_id,
        user_id=user_id,
        decision_id=decision.id,
        idempotency_key=key,
        side=signal.side,
        token_address=signal.token_address,
        amount_sol=result.notional_sol,
        max_slippage_bps=None,
        state=ExecutionState.APPROVED,
        is_stale=False,
        expires_at=now + timedelta(seconds=INTENT_TTL_SECONDS),
        # Which executor owns this intent, decided HERE, at creation.
        #
        # The execution worker claims `execution_mode = 'LIVE'` and
        # nothing else. Recording the mode now — rather than letting the
        # worker re-derive it from runtime state later — is what stops
        # an intent approved under PAPER from being really executed
        # after someone flips a switch. The decision and the execution
        # must describe the same system.
        #
        # None when the caller did not route (older call sites, and the
        # backtest). An unrouted intent is permanently unclaimable,
        # which is the safe default.
        execution_mode=execution_mode,
    )
    # The database decides (see create_signal for the full rationale).
    try:
        async with db.begin_nested():
            db.add(intent)
            await db.flush()
    except IntegrityError:
        existing = await _intent_by_key(db, key)
        if existing is None:
            raise
        return existing, False
    return intent, True


async def mark_intent(
    db: AsyncSession, intent: TradeIntent, state: ExecutionState
) -> None:
    intent.state = state
    await db.flush()


async def portfolio_state(
    db: AsyncSession,
    user_id: uuid.UUID,
    starting_capital_sol: float,
    token_address: Optional[str] = None,
):
    """Current paper portfolio, computed from persisted positions (§8).

    Capital is not a constant in a module — it is derived from what the
    portfolio has actually done.
    """
    from app.services.strategy.runtime import PortfolioState

    rows = (await db.execute(
        select(PaperPosition).where(PaperPosition.user_id == user_id)
    )).scalars().all()

    closed = [p for p in rows if not p.is_open]
    open_pos = [p for p in rows if p.is_open]

    realized = sum(p.realized_pnl_sol or 0.0 for p in closed)
    locked = sum(p.notional_sol or 0.0 for p in open_pos)
    equity = starting_capital_sol + realized
    cash = max(0.0, equity - locked)

    token_exposure = sum(
        p.notional_sol or 0.0
        for p in open_pos
        if token_address and p.token_address == token_address
    )

    today = datetime.now(timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    daily = sum(
        p.realized_pnl_sol or 0.0
        for p in closed
        if p.exit_time and p.exit_time >= today
    )

    return PortfolioState(
        equity_sol=equity,
        cash_sol=cash,
        total_exposure_sol=locked,
        token_exposure_sol=token_exposure,
        daily_realized_pnl_sol=daily,
        open_positions=len(open_pos),
    )
# The copy-trading book's starting capital, in SOL.
#
# Was a hardcoded 10.0, which made every percentage limit in the risk and
# sizing engines describe a portfolio ten times the real one: a "2% of
# equity" position was sized against 10 SOL the account did not have.
# Now configuration, so the limits and the account agree.
#
# Read through a function, not bound at import, because `settings` is
# reloaded by tests that need a different book size — a module-level
# binding would capture whichever value existed at first import.
def paper_starting_capital_sol() -> float:
    from app.core.config import settings as _s

    return _s.COPY_CAPITAL_SOL
