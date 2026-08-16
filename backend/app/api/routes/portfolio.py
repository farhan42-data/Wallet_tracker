"""Portfolio and analytics API routes — wired to database."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone, timedelta

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import select, func, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.services.scope import SINGLE_TENANT_USER_ID
from app.models.wallet import TrackedWallet
from app.models.position import UserPosition
from app.models.decision import Decision, RiskEvent
from app.models.system import PortfolioSnapshot
from app.services.runtime import state as runtime

router = APIRouter()

# Tenant identity comes from the shared scope context, never a local
# constant (G2-B Gate J). Aliased here for existing call sites.
DEFAULT_USER_ID = SINGLE_TENANT_USER_ID
PERIOD_MAP = {
    "1d": timedelta(days=1),
    "7d": timedelta(days=7),
    "30d": timedelta(days=30),
    "90d": timedelta(days=90),
    "all": timedelta(days=3650),
}


@router.get("/overview")
async def get_portfolio_overview(
    db: AsyncSession = Depends(get_db),
):
    """Main dashboard overview data.

    All counters are gathered in a single round trip — the database is
    remote, so six sequential COUNTs would cost six network latencies.
    """
    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    counts = (await db.execute(
        text("""
            SELECT
              (SELECT count(*) FROM tracked_wallets WHERE user_id = :uid)                        AS wallets_total,
              (SELECT count(*) FROM tracked_wallets WHERE user_id = :uid AND is_active)          AS wallets_active,
              (SELECT count(*) FROM user_positions  WHERE user_id = :uid AND is_open)            AS open_positions,
              (SELECT count(*) FROM decisions       WHERE outcome = 'COPY' AND created_at >= :t) AS today_copies,
              (SELECT count(*) FROM decisions       WHERE outcome = 'SKIP' AND created_at >= :t) AS today_skips,
              (SELECT count(*) FROM risk_events     WHERE created_at >= :t)                      AS risk_events_today,
              (SELECT count(*) FROM signals         WHERE detected_at >= :t)                     AS today_signals
        """),
        {"uid": DEFAULT_USER_ID, "t": today_start},
    )).mappings().one()

    state = await runtime.get_state(db, DEFAULT_USER_ID)

    return {
        # Equity/P&L require an execution wallet balance feed, which is not
        # configured. Reported as null rather than a fabricated 0.00 (§93).
        "total_equity_usd": None,
        "daily_pnl_usd": None,
        "total_pnl_usd": None,
        "drawdown_pct": None,
        "exposure_pct": None,
        "equity_available": False,
        "equity_unavailable_reason": (
            "No execution wallet connected — portfolio value cannot be computed."
        ),
        "open_positions": counts["open_positions"],
        "today_signals": counts["today_signals"],
        "today_trades": counts["today_copies"],
        "today_copies": counts["today_copies"],
        "today_skips": counts["today_skips"],
        "tracked_wallets": counts["wallets_total"],
        "active_wallets": counts["wallets_active"],
        "risk_events_today": counts["risk_events_today"],
        "system_status": "ONLINE",
        "trading_mode": state.trading_mode,
        "is_paused": state.is_paused,
        "emergency_stop": state.emergency_stop_active,
    }


@router.get("/snapshots")
async def get_portfolio_snapshots(
    period: str = Query("7d", description="1d, 7d, 30d, 90d, all"),
    db: AsyncSession = Depends(get_db),
):
    """Get portfolio equity snapshots for charting."""
    delta = PERIOD_MAP.get(period, timedelta(days=7))
    since = datetime.now(timezone.utc) - delta

    result = await db.execute(
        select(PortfolioSnapshot)
        .where(
            PortfolioSnapshot.user_id == DEFAULT_USER_ID,
            PortfolioSnapshot.timestamp >= since,
        )
        .order_by(PortfolioSnapshot.timestamp.asc())
    )
    snapshots = result.scalars().all()

    return {
        "snapshots": [
            {
                "timestamp": s.timestamp.isoformat(),
                "total_equity_usd": s.total_equity_usd,
                "unrealized_pnl_usd": s.unrealized_pnl_usd,
                "realized_pnl_usd": s.realized_pnl_usd,
                "daily_pnl_usd": s.daily_pnl_usd,
                "drawdown_pct": s.drawdown_pct,
                "exposure_pct": s.exposure_pct,
                "open_positions": s.open_positions,
            }
            for s in snapshots
        ],
        "period": period,
    }


@router.get("/performance", deprecated=True)
async def get_performance_attribution():
    """REMOVED — this returned fabricated zeros.

    It reported source_edge/execution_drag/latency_drag/fee_drag as 0.0
    regardless of the data, which is exactly the "turn UNKNOWN into zero"
    failure the project forbids. Real attribution, computed from persisted
    ledger results, now lives at GET /api/analytics/attribution.
    """
    raise HTTPException(
        410,
        "This endpoint returned fabricated zero values and has been removed. "
        "Use GET /api/analytics/attribution, which computes attribution from "
        "persisted PortfolioSimulator results.",
    )


@router.get("/risk")
async def get_risk_overview(
    db: AsyncSession = Depends(get_db),
):
    """Current risk exposure overview."""
    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)

    risk_events_today = (await db.execute(
        select(func.count()).select_from(RiskEvent)
        .where(RiskEvent.created_at >= today_start)
    )).scalar() or 0

    # Exposure requires a valued portfolio. Without an execution wallet or
    # marks, these are UNKNOWN — reporting 0.0% would imply "no risk", which
    # is the most dangerous possible fabrication.
    return {
        "total_exposure_pct": None,
        "max_position_pct": None,
        "daily_loss_pct": None,
        "positions_at_risk": None,
        "exposure_available": False,
        "unavailable_reason": (
            "Exposure cannot be computed: no execution wallet is connected "
            "and open positions have no reliable mark price."
        ),
        "risk_events_today": risk_events_today,
        "limits": {
            "max_position_pct": settings.MAX_POSITION_PCT,
            "max_token_exposure_pct": settings.MAX_TOKEN_EXPOSURE_PCT,
            "max_total_exposure_pct": settings.MAX_TOTAL_EXPOSURE_PCT,
            "max_daily_loss_pct": settings.MAX_DAILY_LOSS_PCT,
        },
    }
