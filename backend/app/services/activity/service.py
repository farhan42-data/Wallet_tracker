"""Activity assembly service (ISSUE-04).

Plain functions with plain parameters so they are callable from tests and
workers, not only from an HTTP request. The route is a thin wrapper.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.decision import Signal, Decision, RiskEvent
from app.models.position import TradeIntent, PaperOrder, PaperPosition
from app.models.transaction import WalletTransaction


def _semantics_for(signal, decision, order, position) -> dict:
    """Explicit spot semantics for one event (gate §2, §13).

    A source SELL is a MIRROR EXIT of inventory we already hold — never an
    independent short signal. The API states this rather than leaving the
    reader to infer it from a bare "SELL / PAPER_FILLED" row.
    """
    if signal.side == "BUY":
        return {
            "source_event": "SOURCE_BUY",
            "action": "COPY_ENTRY" if order else "NO_ACTION",
            "action_label": "PAPER BUY" if order else "NO ACTION",
            "exit_reason": None,
            "position_closed": None,
            "is_short": False,
        }

    # SELL
    closed = bool(position and not position.is_open)
    return {
        "source_event": "SOURCE_SELL",
        "action": "MIRROR_EXIT" if order else "NO_ACTION",
        "action_label": "MIRROR EXIT" if order else "NO POSITION HELD",
        "exit_reason": (position.exit_reason or "SOURCE_SOLD") if closed else (
            "SOURCE_SOLD" if order else None
        ),
        "position_closed": closed if order else False,
        # Spot-only: a sell never opens a short. Stated explicitly so the
        # UI cannot imply otherwise.
        "is_short": False,
    }


def _status_for(
    signal: Signal,
    decision: Optional[Decision],
    order: Optional[PaperOrder],
) -> str:
    """The furthest stage this event actually reached.

    Explicit states rather than an inferred success (Rule 4). SELL events
    get exit-specific statuses so they are never mistaken for entries.
    """
    if signal.side == "SELL":
        if order is not None:
            return "MIRROR_EXIT_FILLED"
        # We held nothing, so nothing happened — and no short was opened.
        return "NO_POSITION_HELD"

    if order is not None:
        return "PAPER_FILLED"
    if decision is None:
        return "AWAITING_DECISION"

    outcome = decision.outcome.value if hasattr(decision.outcome, "value") else decision.outcome
    if decision.risk_verdict is not None:
        verdict = (
            decision.risk_verdict.value
            if hasattr(decision.risk_verdict, "value")
            else decision.risk_verdict
        )
        if verdict == "REJECT" and outcome == "COPY":
            return "RISK_REJECTED"
    if outcome == "SKIP":
        return "SKIPPED"
    if outcome == "WATCH":
        return "WATCHING"
    if outcome == "COPY":
        # Decided to copy but no fill exists — say so rather than imply success.
        return "COPY_NOT_FILLED"
    return "UNKNOWN"


async def fetch_activity(
    db: AsyncSession,
    limit: int = 100,
    cursor: Optional[str] = None,
    wallet: Optional[str] = None,
    decision: Optional[str] = None,
    side: Optional[str] = None,
    since: Optional[datetime] = None,
) -> dict:
    """Real pipeline activity, newest first.

    Each row is one detected event traced through every stage it reached.
    """
    q = select(Signal).order_by(Signal.detected_at.desc())

    if wallet:
        q = q.where(Signal.wallet_address == wallet)
    if side:
        q = q.where(Signal.side == side.upper())
    if since:
        q = q.where(Signal.detected_at >= since)
    if cursor:
        try:
            q = q.where(Signal.detected_at < datetime.fromisoformat(cursor))
        except ValueError:
            raise ValueError("cursor must be an ISO 8601 timestamp")

    signals = (await db.execute(q.limit(limit))).scalars().all()

    if not signals:
        return {
            "events": [],
            "total_returned": 0,
            "next_cursor": None,
            # Distinguish "nothing happened" from "we failed to look".
            "status": "NO_DATA",
            "message": (
                "No wallet events have been detected yet. Events appear once a "
                "monitored wallet trades, or when a test fixture is injected."
            ),
        }

    signal_ids = [s.id for s in signals]

    # Batch every downstream stage — one query each, not per-signal.
    decisions = {
        d.signal_id: d
        for d in (await db.execute(
            select(Decision).where(Decision.signal_id.in_(signal_ids))
        )).scalars().all()
    }

    decision_ids = [d.id for d in decisions.values()]
    risk_events: Dict[uuid.UUID, RiskEvent] = {}
    intents: Dict[uuid.UUID, TradeIntent] = {}
    if decision_ids:
        for r in (await db.execute(
            select(RiskEvent).where(RiskEvent.decision_id.in_(decision_ids))
        )).scalars().all():
            risk_events[r.decision_id] = r
        for t in (await db.execute(
            select(TradeIntent).where(TradeIntent.decision_id.in_(decision_ids))
        )).scalars().all():
            intents[t.decision_id] = t

    signatures = [s.transaction_signature for s in signals]
    orders = {
        o.source_signature: o
        for o in (await db.execute(
            select(PaperOrder).where(PaperOrder.source_signature.in_(signatures))
        )).scalars().all()
    }

    position_ids = [o.position_id for o in orders.values() if o.position_id]
    positions = {
        p.id: p
        for p in (await db.execute(
            select(PaperPosition).where(PaperPosition.id.in_(position_ids))
        )).scalars().all()
    } if position_ids else {}

    txs = {
        t.signature: t
        for t in (await db.execute(
            select(WalletTransaction).where(
                WalletTransaction.signature.in_(signatures)
            )
        )).scalars().all()
    }

    events: List[Dict[str, Any]] = []
    for s in signals:
        d = decisions.get(s.id)
        r = risk_events.get(d.id) if d else None
        intent = intents.get(d.id) if d else None
        order = orders.get(s.transaction_signature)
        pos = positions.get(order.position_id) if order and order.position_id else None
        tx = txs.get(s.transaction_signature)

        outcome = None
        if d is not None:
            outcome = d.outcome.value if hasattr(d.outcome, "value") else d.outcome

        if decision and outcome != decision.upper():
            continue

        risk_verdict = None
        if d is not None and d.risk_verdict is not None:
            risk_verdict = (
                d.risk_verdict.value
                if hasattr(d.risk_verdict, "value")
                else d.risk_verdict
            )

        events.append({
            # Correlation id for tracing a single event across stages (ISSUE-21).
            "event_id": str(s.id),
            "timestamp": s.detected_at.isoformat() if s.detected_at else None,
            "block_time": s.source_block_time.isoformat() if s.source_block_time else None,
            "wallet": s.wallet_address,
            "signature": s.transaction_signature,
            "token": s.token_address,
            "token_symbol": s.token_symbol,
            "side": s.side,

            "source_price_sol": s.source_entry_price_sol,
            "source_quantity": s.source_quantity,
            "entry_deviation_pct": s.entry_deviation_pct,
            "value_sol": tx.value_sol if tx else None,
            "dex": tx.dex if tx else None,

            # Intelligence as of the decision. null means it was not computed,
            # not that the wallet scored zero.
            "wallet_score": d.wallet_skill_score if d else None,
            "copy_score": d.copy_score if d else None,
            "confidence": d.confidence if d else None,

            "decision": outcome,
            "decision_reasons": (d.reasons if d else None),
            "risk_verdict": risk_verdict,
            "risk_reasons": (d.risk_reasons if d else None),
            "risk_event_id": str(r.id) if r else None,

            "trade_intent": {
                "id": str(intent.id),
                "state": intent.state.value if hasattr(intent.state, "value") else intent.state,
                "amount_sol": intent.amount_sol,
            } if intent else None,

            "paper_execution": {
                "order_id": str(order.id),
                "side": order.side,
                "fill_price_sol": order.fill_price_sol,
                "observed_price_sol": order.observed_price_sol,
                "quantity": order.quantity,
                "notional_sol": order.notional_sol,
                "fees_sol": order.fees_sol,
                "price_quality": order.price_quality,
            } if order else None,

            "position": {
                "id": str(pos.id),
                "is_open": pos.is_open,
                "entry_price_sol": pos.entry_price_sol,
                "exit_price_sol": pos.exit_price_sol,
                "realized_pnl_sol": pos.realized_pnl_sol,
                "return_pct": pos.return_pct,
                "exit_reason": pos.exit_reason,
                # UNKNOWN, never 0, when there is no reliable mark.
                "unrealized_pnl_sol": pos.unrealized_pnl_sol,
                "mark_quality": pos.mark_quality or "UNKNOWN",
            } if pos else None,

            # Real measured latency from the event's own timestamps.
            "detection_latency_ms": s.detection_latency_ms,
            "decision_latency_ms": d.decision_latency_ms if d else None,

            **_semantics_for(s, d, order, pos),
            "status": _status_for(s, d, order),
        })

    return {
        "events": events,
        "total_returned": len(events),
        "next_cursor": (
            signals[-1].detected_at.isoformat() if signals else None
        ),
        "status": "OK",
    }


async def fetch_summary(db: AsyncSession) -> dict:
    """Counts by stage, for the Live Activity header."""
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)

    signals_total = (await db.execute(
        select(func.count()).select_from(Signal)
    )).scalar() or 0
    signals_today = (await db.execute(
        select(func.count()).select_from(Signal).where(Signal.detected_at >= today)
    )).scalar() or 0
    decisions_total = (await db.execute(
        select(func.count()).select_from(Decision)
    )).scalar() or 0
    orders_total = (await db.execute(
        select(func.count()).select_from(PaperOrder)
    )).scalar() or 0
    open_positions = (await db.execute(
        select(func.count()).select_from(PaperPosition)
        .where(PaperPosition.is_open == True)
    )).scalar() or 0

    return {
        "signals_total": signals_total,
        "signals_today": signals_today,
        "decisions_total": decisions_total,
        "paper_orders_total": orders_total,
        "open_positions": open_positions,
        "status": "OK" if signals_total else "NO_DATA",
    }
