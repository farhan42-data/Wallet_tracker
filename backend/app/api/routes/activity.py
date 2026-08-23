"""Live Activity API (ISSUE-04, Phase 1 §35).

Thin HTTP wrapper over `services.activity.service`. All assembly logic
lives in the service so it is testable without an HTTP layer.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.logging import safe_error
from app.services.activity.service import fetch_activity, fetch_summary

router = APIRouter()


@router.get("")
async def get_activity(
    limit: int = Query(100, ge=1, le=500),
    cursor: Optional[str] = Query(None, description="ISO timestamp; returns older events"),
    wallet: Optional[str] = Query(None),
    decision: Optional[str] = Query(None, description="COPY / WATCH / SKIP"),
    side: Optional[str] = Query(None, description="BUY / SELL"),
    since: Optional[datetime] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Real pipeline activity, newest first."""
    try:
        return await fetch_activity(
            db, limit=limit, cursor=cursor, wallet=wallet,
            decision=decision, side=side, since=since,
        )
    except ValueError as e:
        raise HTTPException(400, safe_error(e))


@router.get("/summary")
async def activity_summary(db: AsyncSession = Depends(get_db)):
    """Counts by stage, for the Live Activity header."""
    return await fetch_summary(db)


# ── Event tracing (G2-B Gates I and L) ──────────────────────────────

@router.get("/trace/{correlation_id}")
async def get_event_trace(
    correlation_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Reconstruct one event's full journey from its correlation id.

    Answers "why did this source event produce this decision" by returning
    the measured stage timings alongside every record the event created.
    A value that was never measured is null with a reason — never zero.
    """
    from app.models.decision import Decision, RiskEvent, Signal
    from app.models.position import PaperOrder, PaperPosition, TradeIntent
    from app.models.trace import PipelineTrace
    from app.services.observability.trace import STAGES

    trace = (await db.execute(
        select(PipelineTrace).where(
            PipelineTrace.correlation_id == correlation_id
        )
    )).scalar_one_or_none()

    if trace is None:
        raise HTTPException(
            404,
            f"No trace for correlation_id {correlation_id}. Either the id is "
            f"wrong or the event was processed before tracing existed.",
        )

    async def rows(model):
        return list((await db.execute(
            select(model).where(model.correlation_id == correlation_id)
        )).scalars().all())

    signals = await rows(Signal)
    decisions = await rows(Decision)
    risk_events = await rows(RiskEvent)
    intents = await rows(TradeIntent)
    orders = await rows(PaperOrder)
    positions = await rows(PaperPosition)

    stages = {}
    for name in STAGES:
        started = getattr(trace, f"{name}_started_at", None)
        completed = getattr(trace, f"{name}_completed_at", None)
        status = getattr(trace, f"{name}_status", None) or "NOT_REACHED"
        duration = getattr(trace, f"{name}_ms", None)
        note = getattr(trace, f"{name}_note", None)

        # A duration is only independently measured when this stage was
        # timed on its own. `risk` borrows decision's, and a skipped stage
        # has none at all.
        independently_measured = status in ("COMPLETED", "FAILED")

        if duration is None:
            unavailable_reason = (
                note or (
                    "This stage did not run for this event."
                    if status in ("NOT_REACHED", "SKIPPED")
                    else "No duration was recorded for this stage."
                )
            )
        elif not independently_measured:
            unavailable_reason = (
                note
                or "The duration shown is borrowed from another stage."
            )
        else:
            unavailable_reason = None

        stages[name] = {
            "started_at": started.isoformat() if started else None,
            "completed_at": completed.isoformat() if completed else None,
            "duration_ms": duration,
            "status": status,
            "independently_measured": independently_measured,
            "note": note,
            "unavailable_reason": unavailable_reason,
        }

    return {
        "correlation_id": trace.correlation_id,
        # Deliberately distinct identifiers.
        "source_signature": trace.source_signature,
        "wallet_address": trace.wallet_address,
        "event_source": trace.event_source,
        "event_received_at": (
            trace.event_received_at.isoformat()
            if trace.event_received_at else None
        ),
        "finished_at": trace.finished_at.isoformat() if trace.finished_at else None,
        "outcome_stage": trace.outcome_stage,
        # Monotonic duration — same clock as the stage durations.
        "end_to_end_ms": trace.end_to_end_ms,
        # Wall-clock span, chronology only. Never used in arithmetic.
        "wall_clock_span_ms": getattr(trace, "wall_clock_span_ms", None),
        "unaccounted_ms": trace.unaccounted_ms,
        "clock_model": {
            "durations": "MONOTONIC",
            "timestamps": "WALL_CLOCK",
            "note": (
                "end_to_end_ms and every stage duration come from a "
                "monotonic clock. wall_clock_span_ms is reported separately "
                "for chronology and is never used in duration arithmetic."
            ),
        },
        "stages": stages,
        "records": {
            "signals": [str(x.id) for x in signals],
            "decisions": [
                {"id": str(x.id), "outcome": getattr(x.outcome, "value", str(x.outcome))}
                for x in decisions
            ],
            "risk_events": [str(x.id) for x in risk_events],
            "trade_intents": [str(x.id) for x in intents],
            "paper_orders": [str(x.id) for x in orders],
            "paper_positions": [str(x.id) for x in positions],
        },
        "note": (
            "Stage timings are measured with a monotonic clock at real "
            "stage boundaries. They are not derived from a configured "
            "latency assumption."
        ),
    }


@router.get("/traces")
async def list_event_traces(
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    """Recent traces, newest first."""
    from app.models.trace import PipelineTrace

    rows = (await db.execute(
        select(PipelineTrace)
        .order_by(PipelineTrace.event_received_at.desc().nullslast())
        .limit(limit)
    )).scalars().all()

    return {
        "traces": [
            {
                "correlation_id": t.correlation_id,
                "source_signature": t.source_signature,
                "wallet_address": t.wallet_address,
                "event_source": t.event_source,
                "outcome_stage": t.outcome_stage,
                "end_to_end_ms": t.end_to_end_ms,
                "event_received_at": (
                    t.event_received_at.isoformat()
                    if t.event_received_at else None
                ),
            }
            for t in rows
        ],
        "total": len(rows),
    }
