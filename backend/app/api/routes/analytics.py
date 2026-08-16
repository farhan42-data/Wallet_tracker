"""Analytics API (Phase D).

Thin HTTP wrappers over `services.analytics.service`. Analytics reads
persisted results — it never recomputes a portfolio (§23).

Every endpoint returns `data_available: false` with an
`unavailable_reason` when a metric genuinely cannot be computed. No
endpoint fabricates a zero.
"""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.services.analytics import service as analytics

router = APIRouter()


async def _resolve_backtest(db: AsyncSession, backtest_id: Optional[str]) -> uuid.UUID:
    """Explicit id, else the most recent completed run."""
    if backtest_id:
        try:
            return uuid.UUID(backtest_id)
        except ValueError:
            raise HTTPException(400, "backtest_id must be a UUID")
    run = await analytics.latest_completed_backtest(db)
    if run is None:
        raise HTTPException(
            404,
            "No completed backtest exists. Run one from the Research page, or "
            "pass an explicit backtest_id.",
        )
    return run.id


@router.get("/overview")
async def overview(db: AsyncSession = Depends(get_db)):
    """Paper portfolio plus the latest completed backtest."""
    return await analytics.analytics_overview(db)


@router.get("/performance")
async def performance(
    backtest_id: Optional[str] = Query(None),
    source: str = Query("backtest", description="backtest | paper"),
    db: AsyncSession = Depends(get_db),
):
    """Headline performance from persisted ledger results."""
    if source == "paper":
        return await analytics.paper_overview(db)
    bid = await _resolve_backtest(db, backtest_id)
    return await analytics.backtest_performance(db, bid)


@router.get("/attribution")
async def attribution(
    backtest_id: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Where performance came from, via the scenario ladder."""
    bid = await _resolve_backtest(db, backtest_id)
    return await analytics.attribution(db, bid)


@router.get("/filter")
async def filter_effect(
    backtest_id: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Did the intelligent filter help or hurt?"""
    bid = await _resolve_backtest(db, backtest_id)
    return await analytics.filter_analysis(db, bid)


@router.get("/tail")
async def tail(
    backtest_id: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """Fat-tail concentration of P&L."""
    bid = await _resolve_backtest(db, backtest_id)
    return await analytics.tail_analysis(db, bid)


@router.get("/decisions")
async def decisions(db: AsyncSession = Depends(get_db)):
    """Decision distribution and realised outcome per decision type."""
    return await analytics.decision_analytics(db)


@router.get("/latency")
async def latency(db: AsyncSession = Depends(get_db)):
    """Measured stage latency. Stages without observations return null."""
    return await analytics.latency_analytics(db)


@router.get("/wallets")
async def wallets(db: AsyncSession = Depends(get_db)):
    """Per-wallet scores and point-in-time recent-form ladder."""
    return await analytics.wallet_analytics(db)


@router.get("/backtest/{backtest_id}")
async def backtest_detail(backtest_id: str, db: AsyncSession = Depends(get_db)):
    """Everything about one backtest, assembled from persisted records."""
    bid = await _resolve_backtest(db, backtest_id)
    return {
        "performance": await analytics.backtest_performance(db, bid),
        "attribution": await analytics.attribution(db, bid),
        "filter": await analytics.filter_analysis(db, bid),
        "tail": await analytics.tail_analysis(db, bid),
    }
