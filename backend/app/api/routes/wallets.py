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
from app.services.scope import SINGLE_TENANT_USER_ID
from app.models.wallet import TrackedWallet, WalletProfile, WalletMetrics, WalletStatus
from app.models.transaction import WalletTrade
from app.services.worker import jobs
from app.services.runtime.manager import runtime_manager
from app.services.wallets.lifecycle import (
    find_non_evidence_wallets, find_orphaned_wallets, purge_wallet_data,
    remove_from_tracking,
)
from app.services.wallets.provenance import (
    NON_EVIDENCE_TYPES, REAL, effective_type, validate_new_address,
)
from app.services.wallets.status import (
    QUALIFYING_TIERS, WalletStates, derive_states,
)

router = APIRouter()

# Hardcoded user ID until auth is wired up (first user bootstrap)
# Tenant identity comes from the shared scope context, never a local
# constant (G2-B Gate J). Aliased here for existing call sites.
DEFAULT_USER_ID = SINGLE_TENANT_USER_ID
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
    # Metrics describe the SOURCE wallet's own history, not our copy of
    # it. The names say so, because a bare "P&L" on this screen was being
    # read as our own (§6).
    source_skill_score: Optional[float]
    source_win_rate: Optional[float]
    source_pnl_sol: Optional[float]
    # The six independent states (§5).
    states: dict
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
    counts: dict = Field(default_factory=dict)
    note: Optional[str] = None


class UpdateStatusRequest(BaseModel):
    status: str


# ── Helpers ─────────────────────────────────────────────────────────


def _wallet_to_response(
    w: TrackedWallet, states: Optional[WalletStates] = None
) -> WalletResponse:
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
        # A metrics row exists from the moment a wallet is created, with
        # total_pnl_sol defaulting to 0.0. Reporting that as a P&L of zero
        # asserts a measurement that was never made, so metrics derived
        # from no trades are returned as null (§7).
        source_skill_score=(
            metrics.skill_score if (metrics and metrics.total_trades) else None
        ),
        source_win_rate=(
            metrics.win_rate if (metrics and metrics.total_trades) else None
        ),
        source_pnl_sol=(
            metrics.total_pnl_sol if (metrics and metrics.total_trades) else None
        ),
        states=(states.as_dict() if states else {}),
        created_at=w.created_at.isoformat() if w.created_at else datetime.now(timezone.utc).isoformat(),
    )


async def _settled_counts(db: AsyncSession, wallet_ids) -> dict:
    """Settled (closed) trades per wallet — the basis of the quality tier."""
    if not wallet_ids:
        return {}
    rows = (await db.execute(
        select(WalletTrade.wallet_id, func.count())
        .where(
            WalletTrade.wallet_id.in_(list(wallet_ids)),
            WalletTrade.exit_time.isnot(None),
        )
        .group_by(WalletTrade.wallet_id)
    )).all()
    return {wid: n for wid, n in rows}


def _live_subscriptions() -> tuple:
    """(subscribed_addresses, listener_available) — the real state.

    Monitoring is reported from what the listener actually holds, so the
    database intending MONITORING while nothing is subscribed shows up
    rather than being papered over.
    """
    listener = getattr(runtime_manager, "listener", None)
    if listener is None:
        return set(), False
    return set(getattr(listener, "subscribed_wallets", []) or []), True


async def _states_for(
    db: AsyncSession, wallets: List[TrackedWallet]
) -> dict:
    counts = await _settled_counts(db, [w.id for w in wallets])
    subs, available = _live_subscriptions()
    return {
        w.id: derive_states(
            w,
            settled_trades=counts.get(w.id, 0) if w.history_ingested or w.total_transactions else None,
            subscribed_addresses=subs,
            listener_available=available,
            job_status=jobs.job_status(f"wallet:{w.id}"),
        )
        for w in wallets
    }


# ── Endpoints ───────────────────────────────────────────────────────


@router.get("", response_model=WalletListResponse)
async def list_tracked_wallets(
    status: Optional[str] = Query(None, description="Filter by status"),
    provenance: Optional[str] = Query(
        None, description="REAL | FIXTURE | SYNTHETIC | DEMO"
    ),
    include_removed: bool = Query(
        False, description="Include wallets removed from tracking"
    ),
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """List tracked wallets.

    Removed wallets are EXCLUDED by default. They were previously
    returned regardless of `is_active`, so a wallet that had been removed
    stayed on screen and looked as though deletion had failed (§3).
    """
    base = [TrackedWallet.user_id == DEFAULT_USER_ID]
    if not include_removed:
        base.append(TrackedWallet.is_active == True)  # noqa: E712

    if status:
        try:
            base.append(TrackedWallet.status == WalletStatus(status))
        except ValueError:
            raise HTTPException(400, f"Invalid status: {status}")

    query = (
        select(TrackedWallet)
        .options(selectinload(TrackedWallet.metrics))
        .where(*base)
        .order_by(TrackedWallet.created_at.desc())
    )

    total = (await db.execute(
        select(func.count()).select_from(TrackedWallet).where(*base)
    )).scalar() or 0

    wallets = list((await db.execute(
        query.offset(offset).limit(limit)
    )).scalars().all())

    # Provenance filter is applied in Python so the structural rule stays
    # in one place rather than being duplicated as SQL.
    if provenance:
        wallets = [
            w for w in wallets
            if effective_type(w.address, w.wallet_type) == provenance.upper()
        ]

    states = await _states_for(db, wallets)
    responses = [_wallet_to_response(w, states.get(w.id)) for w in wallets]

    real = [r for r in responses if r.states.get("provenance") == REAL]
    qualified = [
        r for r in real if r.states.get("data_quality") in QUALIFYING_TIERS
    ]
    tiers: dict = {}
    for r in real:
        t = r.states.get("data_quality", "UNKNOWN")
        tiers[t] = tiers.get(t, 0) + 1

    return WalletListResponse(
        wallets=responses,
        total=total,
        counts={
            "returned": len(responses),
            "real_wallets": len(real),
            "non_evidence_wallets": len(responses) - len(real),
            "qualified_wallets": len(qualified),
            "tiers": tiers,
        },
        note=(
            "Counts exclude wallets whose provenance is not REAL. Quality "
            "tiers describe how much settled history exists, not how "
            "profitable a wallet is."
        ),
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
    address = (req.address or "").strip()

    # Structural validation with a usable error, not "invalid format".
    ok, error = validate_new_address(address)
    if not ok:
        raise HTTPException(400, error)

    # A previously-removed wallet is reactivated rather than duplicated.
    existing = (await db.execute(
        select(TrackedWallet).where(
            TrackedWallet.user_id == DEFAULT_USER_ID,
            TrackedWallet.address == address,
        )
    )).scalar_one_or_none()
    if existing is not None:
        if existing.is_active:
            raise HTTPException(
                409, f"Wallet {address} is already being tracked"
            )
        existing.is_active = True
        existing.status = WalletStatus.INGESTING
        existing.last_ingestion_error = None
        await db.flush()
        states = await _states_for(db, [existing])
        return _wallet_to_response(existing, states.get(existing.id))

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
        # Classified structurally at creation so provenance is never
        # inferred from a label later.
        wallet_type=effective_type(address, None),
    )
    db.add(wallet)
    await db.flush()
    await db.refresh(wallet)

    # Create empty metrics row
    metrics = WalletMetrics(wallet_id=wallet.id)
    db.add(metrics)
    await db.flush()

    states = await _states_for(db, [wallet])
    return _wallet_to_response(wallet, states.get(wallet.id))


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

    _st = await _states_for(db, [wallet])
    return WalletDetailResponse(
        wallet=_wallet_to_response(wallet, _st.get(wallet.id)),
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


async def _load_wallet(db: AsyncSession, wallet_id: str) -> TrackedWallet:
    try:
        wid = uuid.UUID(wallet_id)
    except ValueError:
        raise HTTPException(400, "Invalid wallet ID format")
    wallet = (await db.execute(
        select(TrackedWallet).where(
            TrackedWallet.id == wid,
            TrackedWallet.user_id == DEFAULT_USER_ID,
        )
    )).scalar_one_or_none()
    if not wallet:
        raise HTTPException(404, "Wallet not found")
    return wallet


@router.delete("/{wallet_id}")
async def remove_wallet(
    wallet_id: str,
    purge: bool = Query(
        False,
        description=(
            "False: stop tracking, KEEP historical trades and research "
            "data. True: irreversibly delete the wallet and every record "
            "referencing it."
        ),
    ),
    db: AsyncSession = Depends(get_db),
):
    """Remove a wallet from tracking, or purge it entirely.

    The default retains history: removing a wallet from the active
    registry should not destroy the research evidence it produced. A purge
    is a separate, explicit choice because every foreign key onto
    tracked_wallets cascades.
    """
    wallet = await _load_wallet(db, wallet_id)

    if purge:
        result = await purge_wallet_data(db, wallet)
    else:
        result = await remove_from_tracking(db, wallet)

    if not result.ok:
        # A failed unsubscribe must not report success — the wallet would
        # vanish from the UI while still feeding the pipeline.
        raise HTTPException(
            409,
            {
                "message": "Wallet was NOT removed.",
                "reason": (
                    result.warnings[0] if result.warnings
                    else "The live subscription could not be confirmed closed."
                ),
                "steps": result.steps,
            },
        )

    return {
        "message": (
            "Wallet data purged." if purge
            else "Wallet removed from tracking; history retained."
        ),
        **result.as_dict(),
    }


@router.get("/maintenance/non-evidence")
async def list_non_evidence_wallets(db: AsyncSession = Depends(get_db)):
    """Tracked wallets whose provenance is not REAL (§4)."""
    wallets = await find_non_evidence_wallets(db)
    return {
        "wallets": [
            {
                "id": str(w.id),
                "address": w.address,
                "label": w.label,
                "provenance": effective_type(w.address, w.wallet_type),
                "is_active": w.is_active,
                "status": getattr(w.status, "value", w.status),
                "total_transactions": w.total_transactions,
                "owned_by_this_user": str(w.user_id) == str(DEFAULT_USER_ID),
            }
            for w in wallets
        ],
        "total": len(wallets),
        "note": (
            "Classified structurally: a Solana public key is base58 and "
            "decodes to exactly 32 bytes. These addresses cannot be keys, "
            "so their trades are not evidence and are excluded from every "
            "research and analytics population."
        ),
    }


@router.get("/maintenance/orphans")
async def list_orphaned_wallets(db: AsyncSession = Depends(get_db)):
    """Registry rows owned by another user id (§3, §4).

    Invisible to every user-scoped endpoint, so they cannot be removed
    from the UI — yet still able to hold a live subscription and still
    visible to services that query the table without a user filter.
    """
    wallets = await find_orphaned_wallets(db, DEFAULT_USER_ID)
    subs, listener_up = _live_subscriptions()
    return {
        "wallets": [
            {
                "id": str(w.id),
                "address": w.address,
                "owner_user_id": str(w.user_id),
                "provenance": effective_type(w.address, w.wallet_type),
                "is_active": w.is_active,
                "status": getattr(w.status, "value", w.status),
                "holds_live_subscription": (
                    w.address in subs if listener_up else None
                ),
            }
            for w in wallets
        ],
        "total": len(wallets),
        "note": (
            "These rows are unreachable by the user-scoped wallet API. "
            "Remove them through the maintenance endpoints."
        ),
    }


@router.delete("/maintenance/orphans/{wallet_id}")
async def remove_orphan(
    wallet_id: str,
    purge: bool = Query(False),
    db: AsyncSession = Depends(get_db),
):
    """Remove a registry row regardless of which user owns it."""
    try:
        wid = uuid.UUID(wallet_id)
    except ValueError:
        raise HTTPException(400, "Invalid wallet ID format")
    wallet = (await db.execute(
        select(TrackedWallet).where(TrackedWallet.id == wid)
    )).scalar_one_or_none()
    if not wallet:
        raise HTTPException(404, "Wallet not found")

    result = (
        await purge_wallet_data(db, wallet) if purge
        else await remove_from_tracking(db, wallet)
    )
    if not result.ok:
        raise HTTPException(409, {
            "message": "Wallet was NOT removed.",
            "steps": result.steps,
        })
    return result.as_dict()


@router.post("/maintenance/non-evidence/remove")
async def remove_non_evidence_wallets(
    purge: bool = Query(False, description="Also delete their data"),
    db: AsyncSession = Depends(get_db),
):
    """Remove every non-REAL wallet from tracking (§4)."""
    wallets = await find_non_evidence_wallets(db)
    results = []
    for w in wallets:
        if not w.is_active and not purge:
            results.append({
                "address": w.address, "operation": "SKIPPED",
                "ok": True, "steps": [{
                    "step": "inspect", "status": "ALREADY_REMOVED", "detail": "",
                }],
            })
            continue
        r = (
            await purge_wallet_data(db, w) if purge
            else await remove_from_tracking(db, w)
        )
        results.append(r.as_dict())

    failed = [r for r in results if not r["ok"]]
    return {
        "processed": len(results),
        "succeeded": len(results) - len(failed),
        "failed": len(failed),
        "results": results,
    }
