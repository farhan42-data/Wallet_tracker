"""Wallet management API routes — wired to Supabase PostgreSQL."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional, List

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select, func, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.exc import ProgrammingError

from app.core.logging import get_logger
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.api.auth import require_execution_token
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

logger = get_logger(__name__)
router = APIRouter()

# ── EVERY MUTATING ROUTE HERE REQUIRES THE EXECUTION TOKEN ──────────
#
# This file was left open when the gate was introduced, because the gate
# was scoped to "execution and trading-mode routes" and a wallet
# registry did not look like one. That was an oversight, not a decision.
#
# `DELETE /{wallet_id}?purge=true` is the reason it matters most.
# Migration 0012 made the purge cascade, so it destroys trades, signals,
# decisions, score snapshots AND the `event_observations` /
# `processing_attempts` forensic history — irreversibly, for a wallet
# whose data is the evidence base every execution decision was made
# from. `POST /maintenance/non-evidence/remove?purge=true` does it in
# bulk. Gating `POST /trading/pause` while leaving those two open put
# the strongest control on the weakest action.
#
# The reads stay open, exactly as `api/auth.py` describes: the dashboard
# polls them, they return no secrets, and they change nothing.
#
# Ingestion is gated for a second reason beyond destruction — it spends
# money. Each run pulls history through Helius against a metered quota,
# so an open endpoint is an open invoice.

#: Matches the default of POST /{id}/ingest, so adding a wallet and
#: triggering ingestion by hand behave identically.
DEFAULT_INGEST_LIMIT = 1000

# Hardcoded user ID until auth is wired up (first user bootstrap)
# Tenant identity comes from the shared scope context, never a local
# constant (G2-B Gate J). Aliased here for existing call sites.
DEFAULT_USER_ID = SINGLE_TENANT_USER_ID
# ── Request/Response Schemas ────────────────────────────────────────


class AddWalletRequest(BaseModel):
    # 32-44 spans both address formats: a base58 Solana key is 32-44
    # characters and an EVM address is exactly 42. The real check is
    # `validate_address(address, active_chain())` in the handler, which
    # knows which format this deployment actually accepts — this bound
    # only rejects input that could not be either.
    address: str = Field(
        ..., min_length=32, max_length=44,
        description="Wallet address on the active chain (Solana base58, or EVM 0x…)",
    )
    label: Optional[str] = Field(None, max_length=128)

    #: Watch for NEW trades starting now, instead of after the history
    #: backfill finishes.
    #:
    #: WHAT THIS ACTUALLY CHANGES, AND WHAT IT DOES NOT
    #:
    #: The listener subscribes exactly those wallets whose status is
    #: MONITORING, and the reconciler converges on that every 30s. A new
    #: wallet is created INGESTING, and `status_after_ingestion()`
    #: promotes it to MONITORING when the backfill completes — so future
    #: trades ARE picked up automatically either way. The only question
    #: is whether the gap between "added" and "watched" is zero or the
    #: length of the backfill, which for a busy wallet is minutes.
    #:
    #: Setting this true starts the subscription immediately and lets
    #: history load in parallel. Ingestion still runs and still finishes;
    #: nothing is skipped.
    #:
    #: The trade-off is real and belongs to the user: a wallet monitored
    #: before its history is analysed has no score yet, so the decision
    #: engine returns WATCH rather than COPY for its early trades — the
    #: system sees them and records them, but will not copy on evidence
    #: it does not have. Waiting means the first copyable trade may be
    #: missed; not waiting means the first few trades are observed but
    #: not acted on. Neither is wrong.
    monitor_immediately: bool = Field(
        False,
        description=(
            "Subscribe to this wallet's new trades immediately, with "
            "history loading in parallel. Default waits for the "
            "historical backfill to finish first."
        ),
    )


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
    #: A DURABLE ingestion job exists that is owed work. Retained under
    #: its original name because it is additive to existing clients, but
    #: it now means something checkable rather than "a task object was
    #: appended to an in-memory list" (P0-7).
    ingestion_started: Optional[bool] = None
    #: True only when THIS request created the job. False when an active
    #: job already existed — the request was still honoured.
    ingestion_job_created: Optional[bool] = None
    #: CREATED / ALREADY_ACTIVE / NOT_ELIGIBLE.
    ingestion_request: Optional[str] = None
    #: Durable job state: NO_JOB / PENDING / PROCESSING / RETRYABLE /
    #: COMPLETED / FAILED / POISONED / CANCELLED.
    ingestion_state: Optional[str] = None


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


async def _live_transaction_counts(db: AsyncSession, wallet_ids) -> dict:
    """CURRENT stored transaction count per wallet.

    `tracked_wallets.total_transactions` is a COUNT(*) snapshot written
    by historical ingestion and never updated afterwards. The live
    pipeline inserts `wallet_transactions` rows without touching it, so
    the dashboard's TXS column drifts further from reality with every
    live event — one wallet displayed 525 against 774 stored rows,
    because 525 was the count at the last ingestion.

    ONE grouped aggregate for the whole page, never a COUNT per wallet:
    the list endpoint renders every tracked wallet and polls on an
    interval, so an N+1 here would be a query per row per poll.
    """
    if not wallet_ids:
        return {}
    from app.models.transaction import WalletTransaction

    rows = (await db.execute(
        select(WalletTransaction.wallet_id, func.count())
        .where(WalletTransaction.wallet_id.in_(list(wallet_ids)))
        .group_by(WalletTransaction.wallet_id)
    )).all()
    return {wid: n for wid, n in rows}


def _wallet_to_response(
    w: TrackedWallet, states: Optional[WalletStates] = None,
    live_transactions: Optional[int] = None,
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
        total_transactions=(
            live_transactions if live_transactions is not None
            else w.total_transactions
        ),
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


async def _start_ingestion(db: AsyncSession, wallet, *, requested_by: str):
    """THE single place ingestion work is requested (P0-7).

    Creation, reactivation and POST /{id}/ingest all call this. Three
    subtly different scheduling branches is exactly how the reactivation
    defect survived a fix that claimed to cover it.

    Durable and database-authoritative: a crash immediately after the
    response leaves a PENDING row that any worker rediscovers. The
    wallet's `status` is NOT used as proof that work exists.
    """
    from app.services.ingestion.queue import IngestionRequest, request_ingestion

    if not settings.HELIUS_API_KEY:
        # No provider capability. Say so durably rather than labelling
        # the wallet INGESTING for work that cannot run.
        wallet.status = WalletStatus.ERROR
        wallet.last_ingestion_error = (
            "HELIUS_API_KEY is not configured, so historical ingestion "
            "cannot start."
        )
        return IngestionRequest(
            outcome="NOT_ELIGIBLE",
            reason=(
                "Historical ingestion is unavailable: no blockchain data "
                "provider is configured."
            ),
        )

    try:
        request = await request_ingestion(
            db, wallet_id=wallet.id, wallet_address=wallet.address,
            requested_by=requested_by, max_transactions=DEFAULT_INGEST_LIMIT,
        )
    except ProgrammingError as exc:
        if not _is_missing_ingestion_jobs(exc):
            raise
        # The durable queue does not exist on this database. Say so
        # truthfully rather than labelling the wallet INGESTING for work
        # that cannot even be recorded, let alone run.
        logger.warning(
            "ingestion_jobs is absent; ingestion cannot be requested",
            hint="apply migration 0013 to this database",
        )
        wallet.status = WalletStatus.ERROR
        wallet.last_ingestion_error = (
            "Durable ingestion is unavailable on this database "
            "(migration 0013 has not been applied)."
        )
        from app.services.ingestion.queue import IngestionRequest

        return IngestionRequest(
            outcome="NOT_ELIGIBLE",
            reason=(
                "Historical ingestion is unavailable: the durable job "
                "queue is not present on this database."
            ),
        )
    if request.accepted:
        # NEVER DEMOTE A WATCHED WALLET.
        #
        # This assignment is right for the normal case — ingestion was
        # accepted, so INGESTING is the truth — but it must not pull a
        # MONITORING wallet back out of the listener's subscription set.
        # Two callers reach here with one already monitoring: adding a
        # wallet with `monitor_immediately`, and re-running ingestion on
        # a wallet that has been watched for weeks. In both, silently
        # setting INGESTING would unsubscribe it at the next reconciler
        # pass and stop detecting its trades — the exact failure the
        # status/subscription invariant exists to prevent.
        #
        # Ingestion state is tracked by the job row, not by this column,
        # so nothing is lost by leaving the status alone here.
        if wallet.status != WalletStatus.MONITORING:
            wallet.status = WalletStatus.INGESTING
        wallet.last_ingestion_error = None
    return request


def _apply_ingestion_outcome(response, request) -> None:
    """Report what durably happened, not what was hoped for."""
    response.ingestion_job_created = request.outcome == "CREATED"
    response.ingestion_request = request.outcome
    response.ingestion_state = request.state or "NO_JOB"
    # Retained for the existing field name, now with a defensible
    # meaning: a durable job exists that is owed work.
    response.ingestion_started = request.accepted


def _is_missing_ingestion_jobs(exc: Exception) -> bool:
    """Is this specifically "the ingestion_jobs table does not exist"?

    Narrow on purpose. A blanket `except ProgrammingError` here would
    swallow genuine query defects — a typo, a renamed column — and turn
    them into a silently empty result, which is exactly the class of
    bug that hides for months.
    """
    text_ = str(exc)
    return "ingestion_jobs" in text_ and (
        "does not exist" in text_ or "UndefinedTable" in text_
    )


async def _durable_job_states(db: AsyncSession, wallet_ids) -> dict:
    """Ingestion state per wallet, from the DURABLE job row.

    This replaces `jobs.job_status(f"wallet:{id}")`, which read a
    process-local dict: a restart made a PENDING job vanish from the API,
    and two application instances disagreed because each had its own
    `_running`. The database is the authority.

    Mapped to the vocabulary `derive_states` already speaks, so the UI's
    existing chips keep working: PENDING -> QUEUED, PROCESSING/RETRYABLE
    -> RUNNING (a retry is still owed work).
    """
    if not wallet_ids:
        return {}

    # `ingestion_jobs` arrives in migration 0013. A deployment whose
    # database predates it must still be able to LIST ITS WALLETS: the
    # wallet list is the core product surface, and per-wallet ingestion
    # job state is enrichment on top of it.
    #
    # This is not defensive padding — it is a reproduced outage. The
    # runtime database was two revisions behind the repository, this
    # query raised UndefinedTableError, `GET /api/wallets` returned 500,
    # and the dashboard rendered "Cannot reach the backend" while the
    # backend was in fact healthy and answering /api/health.
    #
    # The catch is deliberately NARROW — only "this relation does not
    # exist". Any other ProgrammingError is a real defect and must still
    # surface. Drift is reported by /api/health/detailed rather than
    # silently absorbed.
    try:
        # SAVEPOINT, not just a try/except. PostgreSQL ABORTS the whole
        # transaction on UndefinedTable, so catching the Python exception
        # is not enough — every later statement in the same transaction
        # then fails with InFailedSQLTransactionError. Reproduced: the
        # list endpoint still 500'd, now on the transaction counts query
        # that runs after this one.
        async with db.begin_nested():
            rows = (await db.execute(text("""
                SELECT DISTINCT ON (wallet_id) wallet_id, state
                  FROM ingestion_jobs
                 WHERE wallet_id = ANY(:ids)
                 ORDER BY wallet_id,
                          (state IN ('PENDING','PROCESSING','RETRYABLE')) DESC,
                          created_at DESC
            """), {"ids": list(wallet_ids)})).mappings().all()
    except ProgrammingError as exc:
        if not _is_missing_ingestion_jobs(exc):
            raise
        logger.warning(
            "ingestion_jobs is absent; wallet ingestion state degraded",
            hint="apply migration 0013 to this database",
        )
        return {}

    mapping = {
        "PENDING": "QUEUED",
        "PROCESSING": "RUNNING",
        "RETRYABLE": "RUNNING",
    }
    return {
        r["wallet_id"]: mapping.get(r["state"])
        for r in rows if mapping.get(r["state"])
    }


async def _states_for(
    db: AsyncSession, wallets: List[TrackedWallet]
) -> dict:
    counts = await _settled_counts(db, [w.id for w in wallets])
    job_states = await _durable_job_states(db, [w.id for w in wallets])
    subs, available = _live_subscriptions()
    return {
        w.id: derive_states(
            w,
            settled_trades=counts.get(w.id, 0) if w.history_ingested or w.total_transactions else None,
            subscribed_addresses=subs,
            listener_available=available,
            job_status=job_states.get(w.id),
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
    live_counts = await _live_transaction_counts(db, [w.id for w in wallets])
    responses = [
        _wallet_to_response(w, states.get(w.id), live_counts.get(w.id))
        for w in wallets
    ]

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


@router.post(
    "", response_model=WalletResponse, status_code=201,
    dependencies=[Depends(require_execution_token)],
)
async def add_tracked_wallet(
    req: AddWalletRequest,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """Add a new wallet to track.

    Validates the address, creates the wallet record,
    and sets status to INGESTING for historical data pull.
    """
    address = (req.address or "").strip()

    # Structural validation with a usable error, not "invalid format".
    # Validated against the ACTIVE chain, not against Solana.
    #
    # This is the gate that stops an address being stored which cannot
    # exist where the listener is watching. Without it a base58 address
    # accepted on an EVM deployment becomes a topic filter made of
    # nonsense: the node accepts it, matches nothing, and the listener
    # reports CONNECTED forever.
    from app.services.blockchain.chains import active_chain, validate_address

    chain = active_chain()
    ok, error = validate_address(address, chain)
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
        existing.last_ingestion_error = None
        await db.flush()
        # SAME authoritative path as creation and manual ingestion. This
        # branch used to return here having set status=INGESTING and
        # scheduled nothing, which is the defect P0-7 exists to remove.
        request = await _start_ingestion(
            db, existing, requested_by="WALLET_REACTIVATED"
        )
        await db.flush()
        states = await _states_for(db, [existing])
        response = _wallet_to_response(existing, states.get(existing.id))
        _apply_ingestion_outcome(response, request)
        return response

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
    # MONITORING is what the listener subscribes, so choosing it here is
    # what makes "watch from now" mean anything. Ingestion is started
    # either way immediately below — this only decides whether the
    # subscription waits for it.
    wallet = TrackedWallet(
        user_id=DEFAULT_USER_ID,
        address=address,
        label=req.label,
        status=(
            WalletStatus.MONITORING if req.monitor_immediately
            else WalletStatus.INGESTING
        ),
        # Recorded from what was actually validated, never assumed.
        chain=chain.value,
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

    # ── Actually START ingestion (P0-7) ─────────────────────────────
    #
    # The wallet used to be created with status=INGESTING and nothing
    # was ever enqueued, so it sat in INGESTING forever: the only
    # `background.add_task` lived in the separate POST /{id}/ingest
    # route, which the frontend never called. The status was a label for
    # work that had not been scheduled.
    #
    # Status is now set from what actually happened. Without a provider
    # key no ingestion can run, and saying INGESTING would be the same
    # lie in a new place.
    request = await _start_ingestion(
        db, wallet, requested_by="WALLET_CREATED"
    )
    await db.flush()

    states = await _states_for(db, [wallet])
    response = _wallet_to_response(wallet, states.get(wallet.id))
    _apply_ingestion_outcome(response, request)
    return response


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


@router.post(
    "/{wallet_id}/ingest",
    dependencies=[Depends(require_execution_token)],
)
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

    # Same authoritative service as creation and reactivation. The old
    # `jobs.job_status()` check read a process-local dict, so it could
    # not see a job owned by another process — the database decides now.
    from app.services.ingestion.queue import request_ingestion

    if not settings.HELIUS_API_KEY:
        raise HTTPException(
            503,
            "HELIUS_API_KEY is not configured. Historical ingestion "
            "requires a blockchain data provider.",
        )

    request = await request_ingestion(
        db, wallet_id=wallet.id, wallet_address=wallet.address,
        requested_by="MANUAL_REQUEST", max_transactions=max_transactions,
    )
    if request.outcome == "ALREADY_ACTIVE":
        return {
            "message": "Ingestion is already queued or running.",
            "wallet_id": str(wid),
            "status": "ALREADY_RUNNING",
            "ingestion_state": request.state,
            "job_id": request.job_id,
        }
    if request.outcome == "NOT_ELIGIBLE":
        raise HTTPException(409, request.reason or "Ingestion not eligible.")

    wallet.status = WalletStatus.INGESTING
    await db.flush()

    return {
        "message": (
            "Pipeline started: ingestion → reconstruction → analysis. "
            "Poll this wallet's detail endpoint for results."
        ),
        "wallet_id": str(wid),
        "status": "STARTED",
        "max_transactions": max_transactions,
    }


@router.get("/{wallet_id}/holdings")
async def get_wallet_holdings(
    wallet_id: str,
    db: AsyncSession = Depends(get_db),
):
    """What this tracked wallet HOLDS, from the chain and from our books.

    The dashboard could say what a monitored wallet had traded and not
    what it currently owns. Both are returned here, separately, because
    they answer different questions and can legitimately disagree:

      `chain`     token accounts read live from mainnet. What the wallet
                  demonstrably owns right now. Cannot be stale, but says
                  nothing about entry price or profit.

      `positions` open trades reconstructed from parsed swaps. Carries
                  entry price, size and cost — the things the chain does
                  not record — but only sees swaps we could decode, so
                  it can miss a transfer in, an airdrop, or a venue the
                  parser does not handle.

    They are NOT reconciled into one number. A single "holdings" figure
    that silently preferred one source would be wrong in a way nobody
    could see; two labelled sources let a reader spot the disagreement,
    which is itself the useful signal.
    """
    try:
        wid = uuid.UUID(wallet_id)
    except ValueError:
        raise HTTPException(400, "Invalid wallet ID format")

    wallet = (await db.execute(
        select(TrackedWallet).where(TrackedWallet.id == wid)
    )).scalar_one_or_none()
    if wallet is None:
        raise HTTPException(404, "Wallet not found")

    from app.services.wallets.holdings import fetch_holdings

    chain = await fetch_holdings(wallet.address)

    open_rows = (await db.execute(
        select(WalletTrade)
        .where(WalletTrade.wallet_id == wid, WalletTrade.is_open == True)
        .order_by(WalletTrade.entry_time.desc())
        .limit(100)
    )).scalars().all()

    closed_rows = (await db.execute(
        select(WalletTrade)
        .where(WalletTrade.wallet_id == wid, WalletTrade.is_open == False)
        .order_by(WalletTrade.exit_time.desc())
        .limit(25)
    )).scalars().all()

    closed_total = (await db.execute(
        select(func.count()).select_from(WalletTrade)
        .where(WalletTrade.wallet_id == wid, WalletTrade.is_open == False)
    )).scalar() or 0

    # Which reconstructed positions the chain still shows a balance for.
    # A position we think is open but which the wallet no longer holds
    # means the exit was missed — worth surfacing rather than hiding.
    held_mints = {t.mint for t in chain.tokens}

    # One resolve for everything on this panel: what the wallet holds on
    # chain, what we think it holds, and what it recently closed.
    from app.services.tokens.metadata import resolve_tokens

    symbols = await resolve_tokens(db, [
        *(t.mint for t in chain.tokens),
        *(t.token_address for t in open_rows),
        *(t.token_address for t in closed_rows),
    ])

    def _sym(mint, stored=None):
        return (symbols.get(mint) or {}).get("symbol") or stored

    def _icon(mint):
        return (symbols.get(mint) or {}).get("icon")

    return {
        "wallet_id": str(wallet.id),
        "address": wallet.address,
        "status": (
            wallet.status.value
            if isinstance(wallet.status, WalletStatus) else wallet.status
        ),
        "chain": {
            **chain.as_dict(),
            "tokens": [
                {**t.as_dict(), "symbol": _sym(t.mint), "icon": _icon(t.mint)}
                for t in chain.tokens
            ],
        },
        "open_positions": [
            {
                "token_address": t.token_address,
                "token_symbol": _sym(t.token_address, t.token_symbol),
                "token_icon": _icon(t.token_address),
                "entry_time": (
                    t.entry_time.isoformat() if t.entry_time else None
                ),
                "entry_price_sol": t.entry_price_sol,
                "entry_amount": t.entry_amount,
                "entry_value_sol": t.entry_value_sol,
                "market_cap_at_entry": t.market_cap_at_entry,
                # Whether the chain agrees this is still held. None when
                # the chain read failed — absence of evidence, not
                # evidence of absence.
                "still_held_on_chain": (
                    None if chain.error else t.token_address in held_mints
                ),
            }
            for t in open_rows
        ],
        "open_count": len(open_rows),
        "recent_closed": [
            {
                "token_address": t.token_address,
                "token_symbol": _sym(t.token_address, t.token_symbol),
                "token_icon": _icon(t.token_address),
                "entry_time": (
                    t.entry_time.isoformat() if t.entry_time else None
                ),
                "exit_time": t.exit_time.isoformat() if t.exit_time else None,
                "entry_value_sol": t.entry_value_sol,
                "exit_value_sol": t.exit_value_sol,
                "realized_pnl_sol": t.realized_pnl_sol,
                "return_pct": t.return_pct,
                "hold_duration_seconds": t.hold_duration_seconds,
            }
            for t in closed_rows
        ],
        "closed_total": closed_total,
    }


@router.get("/{wallet_id}/job")
async def get_wallet_job_status(
    wallet_id: str, db: AsyncSession = Depends(get_db)
):
    """DURABLE ingestion job state for this wallet.

    Was `jobs.job_status(...) or "IDLE"` — a process-local dict, so a
    restart reported IDLE for a job that was genuinely PENDING, and two
    instances disagreed. `job_status` is retained in the payload for
    existing clients and now carries the durable state.

    `last_error` is written through `safe_error()` at its source, so it
    is safe to surface; no raw provider exception reaches this response.
    """
    from app.services.ingestion.queue import latest_job_for_wallet

    try:
        wid = uuid.UUID(wallet_id)
    except ValueError:
        raise HTTPException(400, "Invalid wallet ID format")

    try:
        # Savepoint for the same reason as `_durable_job_states`.
        async with db.begin_nested():
            job = await latest_job_for_wallet(db, wid)
    except ProgrammingError as exc:
        if not _is_missing_ingestion_jobs(exc):
            raise
        return {
            "wallet_id": str(wid),
            "job_status": "UNAVAILABLE",
            "ingestion_state": "UNAVAILABLE",
            "job_id": None,
            "detail": (
                "Durable ingestion jobs are not available on this "
                "database (migration 0013 has not been applied)."
            ),
        }
    if job is None:
        return {
            "wallet_id": str(wid),
            "job_status": "NO_JOB",
            "ingestion_state": "NO_JOB",
            "job_id": None,
        }
    return {
        "wallet_id": str(wid),
        "job_status": job["state"],
        "ingestion_state": job["state"],
        "job_id": str(job["id"]),
        "attempts": job["attempts"],
        "max_attempts": job["max_attempts"],
        "next_attempt_at": (
            job["next_attempt_at"].isoformat()
            if job["next_attempt_at"] else None
        ),
        "terminal_reason": job["terminal_reason"],
        "last_error": job["last_error"],
    }


@router.patch(
    "/{wallet_id}/status",
    dependencies=[Depends(require_execution_token)],
)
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


@router.delete(
    "/{wallet_id}",
    dependencies=[Depends(require_execution_token)],
)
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


@router.delete(
    "/maintenance/orphans/{wallet_id}",
    dependencies=[Depends(require_execution_token)],
)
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


@router.post(
    "/maintenance/non-evidence/remove",
    dependencies=[Depends(require_execution_token)],
)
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
