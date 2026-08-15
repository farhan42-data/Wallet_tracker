"""Live Activity API (ISSUE-04, Phase 1 §35).

Thin HTTP wrapper over `services.activity.service`. All assembly logic
lives in the service so it is testable without an HTTP layer.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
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
        raise HTTPException(400, str(e))


@router.get("/summary")
async def activity_summary(db: AsyncSession = Depends(get_db)):
    """Counts by stage, for the Live Activity header."""
    return await fetch_summary(db)
