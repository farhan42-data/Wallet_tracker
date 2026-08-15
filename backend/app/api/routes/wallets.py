"""Wallet management API routes — wired to Supabase PostgreSQL."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional, List

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.core.database import get_db
from app.models.wallet import TrackedWallet, WalletProfile, WalletMetrics, WalletStatus
from app.models.transaction import WalletTrade
from app.services.worker import jobs
from app.services.runtime.manager import runtime_manager

router = APIRouter()

# Hardcoded user ID until auth is wired up (first user bootstrap)
DEFAULT_USER_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")


# ── Request/Response Schemas ────────────────────────────────────────


class AddWalletRequest(BaseModel):
    address: str = Field(..., min_length=32, max_length=44, description="Solana wallet address")
    label: Optional[str] = Field(None, max_length=128)


class WalletResponse(BaseModel):
    id: str
    address: str
    label: Optional[str]
    status: str
    is_active: bool
    history_ingested: bool
    total_transactions: int
    skill_score: Optional[float]
    win_rate: Optional[float]
    total_pnl_sol: Optional[float]
    created_at: str


class WalletDetailResponse(BaseModel):
    wallet: WalletResponse
    metrics: Optional[dict]
    profile: Optional[dict]
    recent_trades: List[dict]
    survivorship: Optional[dict] = None
    analysis_note: Optional[str] = None


class WalletListResponse(BaseModel):
    wallets: List[WalletResponse]
    total: int


class UpdateStatusRequest(BaseModel):
    status: str


# ── Helpers ─────────────────────────────────────────────────────────


def _wallet_to_response(w: TrackedWallet) -> WalletResponse:
    """Map a TrackedWallet ORM object to the API response."""
    metrics = w.metrics
    return WalletResponse(
        id=str(w.id),
        address=w.address,
        label=w.label,
        status=w.status.value if isinstance(w.status, WalletStatus) else w.status,
        is_active=w.is_active,
        history_ingested=w.history_ingested,
        total_transactions=w.total_transactions,
        skill_score=metrics.skill_score if metrics else None,
        win_rate=metrics.win_rate if metrics else None,
        total_pnl_sol=metrics.total_pnl_sol if metrics else None,
        created_at=w.created_at.isoformat() if w.created_at else datetime.now(timezone.utc).isoformat(),
    )


# ── Endpoints ───────────────────────────────────────────────────────


@router.get("", response_model=WalletListResponse)
async def list_tracked_wallets(
    status: Optional[str] = Query(None, description="Filter by status"),
    limit: int = Query(20, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """List all tracked wallets for the user."""
    query = (
        select(TrackedWallet)
        .options(selectinload(TrackedWallet.metrics))
        .where(TrackedWallet.user_id == DEFAULT_USER_ID)
        .order_by(TrackedWallet.created_at.desc())
    )

    if status:
        try:
            ws = WalletStatus(status)
            query = query.where(TrackedWallet.status == ws)
        except ValueError:
            raise HTTPException(400, f"Invalid status: {status}")

    # Total count
    count_q = (
        select(func.count())
        .select_from(TrackedWallet)
        .where(TrackedWallet.user_id == DEFAULT_USER_ID)
    )
    if status:
        count_q = count_q.where(TrackedWallet.status == WalletStatus(status))
    total = (await db.execute(count_q)).scalar() or 0

    # Paginated results
    query = query.offset(offset).limit(limit)
    result = await db.execute(query)
    wallets = result.scalars().all()

    return WalletListResponse(
        wallets=[_wallet_to_response(w) for w in wallets],
        total=total,
    )


@router.post("", response_model=WalletResponse, status_code=201)
async def add_tracked_wallet(
    req: AddWalletRequest,
    db: AsyncSession = Depends(get_db),
):
    """Add a new wallet to track.

    Validates the address, creates the wallet record,
    and sets status to INGESTING for historical data pull.
    """
    address = req.address.strip()
    if len(address) < 32 or len(address) > 44:
        raise HTTPException(400, "Invalid Solana address format")

    # Check for duplicate
    existing = await db.execute(
        select(TrackedWallet).where(
            TrackedWallet.user_id == DEFAULT_USER_ID,
            TrackedWallet.address == address,
        )
    )
    if existing.scalar_one_or_none():
        raise HTTPException(409, f"Wallet {address} is already being tracked")

    # Ensure default user exists
    from app.models.user import User
    user_check = await db.execute(select(User).where(User.id == DEFAULT_USER_ID))
    if not user_check.scalar_one_or_none():
        default_user = User(
            id=DEFAULT_USER_ID,
            email="default@wallet-autopilot.local",
            is_active=True,
        )
        db.add(default_user)
        await db.flush()

    # Create wallet
    wallet = TrackedWallet(
        user_id=DEFAULT_USER_ID,
        address=address,
        label=req.label,
        status=WalletStatus.INGESTING,
        is_active=True,
        history_ingested=False,
        total_transactions=0,
    )
    db.add(wallet)
    await db.flush()
    await db.refresh(wallet)

    # Create empty metrics row
    metrics = WalletMetrics(wallet_id=wallet.id)
    db.add(metrics)
    await db.flush()

    return _wallet_to_response(wallet)


@router.get("/{wallet_id}", response_model=WalletDetailResponse)
async def get_wallet_detail(
    wallet_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Get detailed wallet analysis — metrics, profile, DNA, trades."""
    try:
        wid = uuid.UUID(wallet_id)
    except ValueError:
        raise HTTPException(400, "Invalid wallet ID format")

    result = await db.execute(
        select(TrackedWallet)
        .options(
            selectinload(TrackedWallet.metrics),
            selectinload(TrackedWallet.profile),
        )
        .where(
            TrackedWallet.id == wid,
            TrackedWallet.user_id == DEFAULT_USER_ID,
        )
    )
    wallet = result.scalar_one_or_none()
    if not wallet:
        raise HTTPException(404, "Wallet not found")

    # Metrics dict
    metrics_dict = None
    if wallet.metrics:
        m = wallet.metrics
        metrics_dict = {
            "total_trades": m.total_trades,
            "winning_trades": m.winning_trades,
            "losing_trades": m.losing_trades,
            "win_rate": m.win_rate,
            "total_pnl_sol": m.total_pnl_sol,
            "total_pnl_usd": m.total_pnl_usd,
            "avg_trade_pnl_pct": m.avg_trade_pnl_pct,
            "expectancy": m.expectancy,
            "profit_factor": m.profit_factor,
            "max_drawdown_pct": m.max_drawdown_pct,
            "skill_score": m.skill_score,
            "period_start": m.period_start.isoformat() if m.period_start else None,
            "period_end": m.period_end.isoformat() if m.period_end else None,
        }

    # Profile dict
    profile_dict = None
    if wallet.profile:
        p = wallet.profile
        profile_dict = {
            "typical_entry_mcap_usd": p.typical_entry_mcap_usd,
            "typical_entry_liquidity_usd": p.typical_entry_liquidity_usd,
            "typical_token_age_minutes": p.typical_token_age_minutes,
            "avg_position_size_sol": p.avg_position_size_sol,
            "median_hold_duration_seconds": p.median_hold_duration_seconds,
            "scales_in": p.scales_in,
            "scales_out": p.scales_out,
            "strategy_tags": p.strategy_tags,
            "behavioral_dna": p.behavioral_dna,
        }

    # Recent trades (last 20)
    trades_result = await db.execute(
        select(WalletTrade)
        .where(WalletTrade.wallet_id == wid)
        .order_by(WalletTrade.entry_time.desc())
        .limit(20)
    )
    trades = trades_result.scalars().all()
    recent_trades = [
        {
            "id": str(t.id),
            "token_address": t.token_address,
            "token_symbol": t.token_symbol,
            "side": t.side,
            "entry_value_sol": t.entry_value_sol,
            "exit_value_sol": t.exit_value_sol,
            "realized_pnl_sol": t.realized_pnl_sol,
            "return_pct": t.return_pct,
            "is_open": t.is_open,
            "entry_time": t.entry_time.isoformat() if t.entry_time else None,
            "exit_time": t.exit_time.isoformat() if t.exit_time else None,
        }
        for t in trades
    ]

    # Survivorship assessment is stored inside behavioural DNA; surface it at
    # the top level so a caller cannot miss a HIGH/SEVERE bias warning (§9).
    survivorship = None
    analysis_note = None
    if wallet.profile and wallet.profile.behavioral_dna:
        dna = wallet.profile.behavioral_dna
        survivorship = dna.get("survivorship")
        analysis_note = dna.get("analysis_note")

    return WalletDetailResponse(
        wallet=_wallet_to_response(wallet),
        metrics=metrics_dict,
        profile=profile_dict,
        recent_trades=recent_trades,
        survivorship=survivorship,
        analysis_note=analysis_note,
    )


@router.post("/{wallet_id}/ingest")
async def trigger_ingestion(
    wallet_id: str,
    background: BackgroundTasks,
    max_transactions: int = Query(1000, ge=100, le=10000),
    db: AsyncSession = Depends(get_db),
):
    """Run the full Milestone A pipeline for a wallet (§117).

    ingest → reconstruct trades → metrics → skill score → behavioural DNA.
    Runs in the background; poll GET /api/wallets/{id} for progress.
    """
    if not settings.HELIUS_API_KEY:
        raise HTTPException(
            503,
            "HELIUS_API_KEY is not configured. Historical ingestion requires "
            "a blockchain data provider.",
        )

    try:
        wid = uuid.UUID(wallet_id)
    except ValueError:
        raise HTTPException(400, "Invalid wallet ID format")

    result = await db.execute(
        select(TrackedWallet).where(
            TrackedWallet.id == wid,
            TrackedWallet.user_id == DEFAULT_USER_ID,
        )
    )
    wallet = result.scalar_one_or_none()
    if not wallet:
        raise HTTPException(404, "Wallet not found")

    if jobs.job_status(f"wallet:{wid}") == "RUNNING":
        return {
            "message": "Pipeline already running for this wallet.",
            "wallet_id": str(wid),
            "status": "ALREADY_RUNNING",
        }

    wallet.status = WalletStatus.INGESTING
    await db.flush()

    background.add_task(jobs.run_wallet_pipeline_job, wid, max_transactions)

    return {
        "message": (
            "Pipeline started: ingestion → reconstruction → analysis. "
            "Poll this wallet's detail endpoint for results."
        ),
        "wallet_id": str(wid),
        "status": "STARTED",
        "max_transactions": max_transactions,
    }


@router.get("/{wallet_id}/job")
async def get_wallet_job_status(wallet_id: str):
    """In-process status of this wallet's pipeline job."""
    try:
        wid = uuid.UUID(wallet_id)
    except ValueError:
        raise HTTPException(400, "Invalid wallet ID format")
    return {
        "wallet_id": str(wid),
        "job_status": jobs.job_status(f"wallet:{wid}") or "IDLE",
    }


@router.patch("/{wallet_id}/status")
async def update_wallet_status(
    wallet_id: str,
    req: UpdateStatusRequest,
    db: AsyncSession = Depends(get_db),
):
    """Update wallet monitoring status (MONITORING/PAPER/LIVE/DISABLED)."""
    valid_statuses = ["MONITORING", "PAPER", "LIVE", "DISABLED"]
    if req.status not in valid_statuses:
        raise HTTPException(400, f"Invalid status. Must be one of: {valid_statuses}")

    try:
        wid = uuid.UUID(wallet_id)
    except ValueError:
        raise HTTPException(400, "Invalid wallet ID format")

    result = await db.execute(
        select(TrackedWallet).where(
            TrackedWallet.id == wid,
            TrackedWallet.user_id == DEFAULT_USER_ID,
        )
    )
    wallet = result.scalar_one_or_none()
    if not wallet:
        raise HTTPException(404, "Wallet not found")

    wallet.status = WalletStatus(req.status)
    await db.flush()

    # A status of MONITORING must mean a live subscription actually exists,
    # not merely a database label (§3, §61).
    subscription = "unchanged"
    if req.status == "MONITORING":
        ok = await runtime_manager.register_wallet(wallet.address)
        subscription = "subscribed" if ok else "listener_unavailable"
    else:
        ok = await runtime_manager.unregister_wallet(wallet.address)
        subscription = "unsubscribed" if ok else "listener_unavailable"

    listener = runtime_manager.listener_health()

    return {
        "message": f"Status updated to {req.status}",
        "wallet_id": str(wid),
        "subscription": subscription,
        "listener_status": listener["status"],
        "subscribed_wallet_count": listener["subscribed_wallet_count"],
        "warning": (
            "Listener is not running, so this wallet is NOT being monitored "
            "despite its status."
            if subscription == "listener_unavailable" else None
        ),
    }


@router.delete("/{wallet_id}")
async def remove_wallet(
    wallet_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Remove a tracked wallet (soft delete — sets is_active=False)."""
    try:
        wid = uuid.UUID(wallet_id)
    except ValueError:
        raise HTTPException(400, "Invalid wallet ID format")

    result = await db.execute(
        select(TrackedWallet).where(
            TrackedWallet.id == wid,
            TrackedWallet.user_id == DEFAULT_USER_ID,
        )
    )
    wallet = result.scalar_one_or_none()
    if not wallet:
        raise HTTPException(404, "Wallet not found")

    wallet.is_active = False
    wallet.status = WalletStatus.DISABLED
    await db.flush()

    return {"message": "Wallet removed", "wallet_id": str(wid)}
