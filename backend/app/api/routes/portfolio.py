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

    # ── Counters. USER-SCOPED, and the position count follows the MODE ──
    #
    # Two defects lived in this one statement.
    #
    # 1. `open_positions` counted `user_positions` unconditionally. That
    #    is the LIVE ledger. In PAPER mode — the only mode that has ever
    #    produced a position here — it is empty by definition, so the
    #    Overview reported "Open Positions 0" while the Trading page
    #    listed eleven and Live Activity thirteen. Nothing was wrong with
    #    the positions; the dashboard was reading the wrong book.
    #    Both counts are returned now, and `open_positions` is the one
    #    belonging to the mode actually in force.
    #
    # 2. `today_copies`, `today_skips` and `risk_events_today` had no
    #    user filter while the wallet counts did, so one row on the same
    #    card was scoped and the next was not. Every counter is scoped
    #    now. Decisions carry `user_id` directly; risk events reach it
    #    through their decision.
    #
    # `wallets_monitoring` is new and deliberate. `is_active` is a
    # soft-delete flag, not a statement about monitoring: five wallets
    # are active while four are MONITORING, so "Active Wallets 5"
    # overstated what the listener is actually watching.
    counts = (await db.execute(
        text("""
            SELECT
              (SELECT count(*) FROM tracked_wallets WHERE user_id = :uid)                         AS wallets_total,
              (SELECT count(*) FROM tracked_wallets WHERE user_id = :uid AND is_active)           AS wallets_active,
              (SELECT count(*) FROM tracked_wallets WHERE user_id = :uid
                                                      AND status = 'MONITORING')                  AS wallets_monitoring,
              (SELECT count(*) FROM user_positions  WHERE user_id = :uid AND is_open)             AS live_open_positions,
              (SELECT count(*) FROM paper_positions WHERE user_id = :uid AND is_open)             AS paper_open_positions,
              (SELECT count(*) FROM decisions       WHERE user_id = :uid
                                                      AND outcome = 'COPY' AND created_at >= :t)  AS today_copies,
              (SELECT count(*) FROM decisions       WHERE user_id = :uid
                                                      AND outcome = 'SKIP' AND created_at >= :t)  AS today_skips,
              (SELECT count(*) FROM risk_events WHERE user_id = :uid
                                                  AND created_at >= :t)                           AS risk_events_today,
              (SELECT count(*) FROM signals s
                 WHERE s.detected_at >= :t
                   AND EXISTS (SELECT 1 FROM tracked_wallets w
                                WHERE w.id = s.wallet_id AND w.user_id = :uid))                   AS today_signals
        """),
        {"uid": DEFAULT_USER_ID, "t": today_start},
    )).mappings().one()

    state = await runtime.get_state(db, DEFAULT_USER_ID)

    # ── Real P&L, per ledger ────────────────────────────────────────
    #
    # This block used to be five hardcoded nulls with a note saying
    # portfolio value could not be computed. That was honest at the
    # time — there was no execution wallet and no mark-to-market — and
    # it is no longer true: `services/portfolio/pnl.py` computes
    # realised P&L from settled positions and unrealised P&L from
    # router exit quotes.
    #
    # Nulls have NOT been replaced with zeros. They now appear only
    # where a figure is genuinely unknown — an open position with no
    # quotable route — and each carries its reason.
    from app.services.portfolio.pnl import copy_trading_summary

    pnl = await copy_trading_summary(db, DEFAULT_USER_ID)
    paper, live = pnl["paper"], pnl["live"]

    # The ledger the user is actually operating decides which figures
    # head the dashboard. Both are always returned in full below, so
    # nothing is hidden — this only chooses what "the" number means
    # under the current mode.
    primary = live if state.trading_mode == "LIVE" else paper

    return {
        # ── Headline, in SOL, from the ledger in play ───────────────
        "ledger": primary["ledger"],
        "realized_pnl_sol": primary["realized_pnl_sol"],
        "unrealized_pnl_sol": primary["unrealized_pnl_sol"],
        "total_pnl_sol": primary["total_pnl_sol"],
        "invested_sol": primary["invested_sol"],
        "portfolio_value_sol": primary["marked_value_sol"],
        "win_rate": primary["win_rate"],
        "unmarked_positions": primary["unmarked_positions"],
        "pnl_notes": primary["notes"],

        # Both ledgers, always, never summed.
        "pnl": pnl,

        # ── USD is still a SEPARATE, WEAKER claim ───────────────────
        #
        # SOL_USD_REFERENCE_RATE is a configured constant, not a price
        # feed. Converting through it and presenting the result as a
        # dollar P&L would dress a guess as a measurement, so the USD
        # fields stay null and say why.
        "total_equity_usd": None,
        "daily_pnl_usd": None,
        "total_pnl_usd": None,
        "drawdown_pct": None,
        "exposure_pct": None,
        "equity_available": False,
        "equity_unavailable_reason": (
            "P&L is reported in SOL. USD conversion needs a live price "
            "oracle; SOL_USD_REFERENCE_RATE is a configured constant, "
            "not a feed, so a USD figure would be a guess presented as "
            "a measurement."
        ),
        # The count for the ledger in force, so this agrees with the
        # Trading page instead of contradicting it. Both are also
        # returned by name, because "0 open" means something very
        # different when it is the LIVE book that is empty.
        "open_positions": (
            counts["live_open_positions"] if state.trading_mode == "LIVE"
            else counts["paper_open_positions"]
        ),
        "open_positions_ledger": primary["ledger"],
        "paper_open_positions": counts["paper_open_positions"],
        "live_open_positions": counts["live_open_positions"],
        "today_signals": counts["today_signals"],
        "today_trades": counts["today_copies"],
        "today_copies": counts["today_copies"],
        "today_skips": counts["today_skips"],
        "tracked_wallets": counts["wallets_total"],
        "active_wallets": counts["wallets_active"],
        # What the listener is actually subscribed to. `active_wallets`
        # counts the soft-delete flag and is the larger, weaker number.
        "monitoring_wallets": counts["wallets_monitoring"],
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
