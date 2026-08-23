"""Trading control API routes (§76-§78, §105-§107).

All control state is persisted server-side via the runtime state service,
so a browser refresh or process restart reflects real state.
"""

from __future__ import annotations

import uuid
from typing import Optional, List

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import require_execution_token
from app.core.database import get_db
from app.core.logging import safe_error
from app.services.scope import SINGLE_TENANT_USER_ID
from app.models.position import UserPosition, PaperPosition, TradeIntent, ExecutionState
from app.models.decision import Decision, Signal
from app.services.runtime import state as runtime

router = APIRouter()

# ── THE GATE IS ON RISK-TAKING, NOT ON EVERY WRITE ──────────────────
#
# _STOPPING_IS_NOT_GATED
#
# `require_execution_token` protects actions that can START or WIDEN
# exposure. It is deliberately absent from the actions that REDUCE it:
#
#     ungated   pause · emergency-stop · cancel-pending
#     gated     resume · emergency-stop/clear · mode · execution-wallet/*
#
# The failure modes are not symmetric, and that asymmetry decides it.
# An unauthenticated STOP costs missed trades. An unreachable stop costs
# an uncontrolled trading bot holding a funded signing key — and the
# moment you most need the kill switch is the moment a misconfigured or
# rotated token is least likely to be at hand. A safety control that can
# refuse its operator is not a safety control.
#
# The exposure is real and bounded: anyone who can reach this port can
# halt trading. They cannot resume it, change the mode, or touch a
# wallet — every one of those is still gated — so the worst an attacker
# achieves is denial of trading, and recovery needs the token.
#
# This mirrors the rule the exit path already follows: nothing that can
# stop you buying may stop you selling. It is also the shape of
# `runtime/state.py`, where `can_open_new_trades` is strictly stronger
# than `execution_enabled`.

# Tenant identity comes from the shared scope context, never a local
# constant (G2-B Gate J). Aliased here for existing call sites.
DEFAULT_USER_ID = SINGLE_TENANT_USER_ID
class TradingModeResponse(BaseModel):
    mode: str
    is_paused: bool
    emergency_stop: bool
    emergency_stopped_at: Optional[str] = None
    emergency_stop_reason: Optional[str] = None
    can_open_new_trades: bool
    blocking_reasons: List[str]
    execution_enabled: bool
    execution_blocking_reasons: List[str]
    previous_mode: Optional[str] = None
    last_mode_change_at: Optional[str] = None


class SetTradingModeRequest(BaseModel):
    mode: str  # OFF, PAPER, SHADOW, LIVE
    confirm: bool = False  # Required for LIVE


class EmergencyStopRequest(BaseModel):
    close_positions: bool = False
    reason: Optional[str] = None


@router.get("/mode", response_model=TradingModeResponse)
async def get_trading_mode(db: AsyncSession = Depends(get_db)):
    """Get current authoritative trading state."""
    state = await runtime.get_state(db, DEFAULT_USER_ID)
    return TradingModeResponse(**runtime.state_to_dict(state))


@router.post("/mode", response_model=TradingModeResponse, dependencies=[Depends(require_execution_token)])
async def set_trading_mode(
    req: SetTradingModeRequest,
    db: AsyncSession = Depends(get_db),
):
    """Change trading mode. LIVE requires explicit confirmation (§76)."""
    if req.mode not in runtime.VALID_MODES:
        raise HTTPException(
            400, f"Invalid mode. Must be one of: {list(runtime.VALID_MODES)}"
        )

    if req.mode == "LIVE" and not req.confirm:
        raise HTTPException(
            400,
            "Enabling LIVE trading requires explicit confirmation. "
            "Set confirm=true to proceed.",
        )

    # LIVE is gated behind the execution architecture being ready (§109).
    # Until a reviewed secure signer exists, refuse honestly rather than
    # pretending the mode is armed. The condition is the same structural
    # fact the execution gate consults, so this route and the pipeline
    # cannot disagree about whether LIVE is reachable.
    if req.mode in runtime.SIGNING_MODES and not runtime.live_execution_supported():
        raise HTTPException(
            409,
            "LIVE trading is unavailable: no reviewed secure signer is "
            "configured, and historical/paper/shadow validation has not been "
            "completed. See spec §109 and §120. Use PAPER or SHADOW.",
        )

    try:
        state = await runtime.set_trading_mode(db, DEFAULT_USER_ID, req.mode)
    except PermissionError as e:
        raise HTTPException(409, safe_error(e))
    except ValueError as e:
        raise HTTPException(400, safe_error(e))

    return TradingModeResponse(**runtime.state_to_dict(state))


@router.post("/pause", response_model=TradingModeResponse)
async def pause_trading(db: AsyncSession = Depends(get_db)):
    """Pause all automated trading — persisted backend state.

    UNGATED, deliberately. See `_STOPPING_IS_NOT_GATED` above.
    """
    state = await runtime.pause_trading(db, DEFAULT_USER_ID)
    return TradingModeResponse(**runtime.state_to_dict(state))


@router.post("/resume", response_model=TradingModeResponse, dependencies=[Depends(require_execution_token)])
async def resume_trading(db: AsyncSession = Depends(get_db)):
    """Resume automated trading. Refuses while emergency stop is active."""
    try:
        state = await runtime.resume_trading(db, DEFAULT_USER_ID)
    except PermissionError as e:
        raise HTTPException(409, safe_error(e))
    return TradingModeResponse(**runtime.state_to_dict(state))


@router.post("/emergency-stop")
async def emergency_stop(
    req: EmergencyStopRequest,
    db: AsyncSession = Depends(get_db),
):
    """Emergency stop — highest priority, blocks all new entries (§78, §107).

    UNGATED, deliberately. See `_STOPPING_IS_NOT_GATED` above. This is
    the kill switch; it is the last endpoint that should ever be able to
    refuse its operator.


    Never falsely reports positions as closed. Position closure requires a
    working execution path and blockchain confirmation; while execution is
    unavailable, this is reported honestly.
    """
    state = await runtime.emergency_stop(db, DEFAULT_USER_ID, reason=req.reason)

    # Cancel any pending (non-terminal) trade intents.
    pending = await db.execute(
        select(TradeIntent).where(
            TradeIntent.user_id == DEFAULT_USER_ID,
            TradeIntent.state.in_([
                ExecutionState.DETECTED,
                ExecutionState.ANALYZING,
                ExecutionState.APPROVED,
            ]),
        )
    )
    cancelled = 0
    for intent in pending.scalars().all():
        intent.state = ExecutionState.REJECTED
        intent.is_stale = True
        cancelled += 1

    # Count positions that remain open — we must not claim these are closed.
    open_count = (await db.execute(
        select(func.count()).select_from(UserPosition).where(
            UserPosition.user_id == DEFAULT_USER_ID,
            UserPosition.is_open == True,
        )
    )).scalar() or 0

    await db.flush()

    close_report = None
    if req.close_positions:
        if open_count == 0:
            close_report = {
                "requested": True,
                "status": "NOTHING_TO_CLOSE",
                "message": "No open positions.",
            }
        else:
            # Honest failure — there is no live execution path yet (§78).
            close_report = {
                "requested": True,
                "status": "COULD_NOT_CONFIRM",
                "positions_still_open": open_count,
                "message": (
                    "Emergency close could not be confirmed: no execution "
                    "service is configured. These positions remain OPEN. "
                    "Close them manually."
                ),
            }

    return {
        "status": "EMERGENCY_STOP_ACTIVATED",
        "new_entries": "BLOCKED",
        "state": runtime.state_to_dict(state),
        "pending_intents_cancelled": cancelled,
        "open_positions": open_count,
        "close_positions": close_report,
        "message": "Trading disabled. No new trades will be created.",
    }


@router.post("/emergency-stop/clear", response_model=TradingModeResponse, dependencies=[Depends(require_execution_token)])
async def clear_emergency_stop(db: AsyncSession = Depends(get_db)):
    """Clear an emergency stop. Mode stays OFF until deliberately re-enabled."""
    state = await runtime.clear_emergency_stop(db, DEFAULT_USER_ID)
    return TradingModeResponse(**runtime.state_to_dict(state))


@router.post("/cancel-pending")
async def cancel_pending_orders(db: AsyncSession = Depends(get_db)):
    """Cancel all pending trade intents that have not been submitted.

    UNGATED, deliberately. See `_STOPPING_IS_NOT_GATED` above. Cancelling
    an intent that has not been broadcast removes exposure and can never
    create it.
    """
    pending = await db.execute(
        select(TradeIntent).where(
            TradeIntent.user_id == DEFAULT_USER_ID,
            TradeIntent.state.in_([
                ExecutionState.DETECTED,
                ExecutionState.ANALYZING,
                ExecutionState.APPROVED,
            ]),
        )
    )
    intents = pending.scalars().all()
    for intent in intents:
        intent.state = ExecutionState.REJECTED
        intent.is_stale = True

    await db.flush()

    return {
        "status": "CANCELLED",
        "cancelled": len(intents),
        "message": (
            f"{len(intents)} pending intent(s) cancelled."
            if intents else "No pending intents to cancel."
        ),
    }


@router.get("/positions")
async def get_open_positions(db: AsyncSession = Depends(get_db)):
    """Open positions.

    §7: this used to read `UserPosition` while the paper executor wrote
    `PaperPosition`, so a real paper fill still showed "Open Positions (0)".
    PAPER is the only mode that can produce positions today, so this reads
    the table that is actually written.
    """
    positions = (await db.execute(
        select(PaperPosition)
        .where(
            PaperPosition.user_id == DEFAULT_USER_ID,
            PaperPosition.is_open == True,
        )
        .order_by(PaperPosition.entry_time.desc())
    )).scalars().all()

    return {
        "positions": [
            {
                "id": str(p.id),
                "mode": "PAPER",
                "token_address": p.token_address,
                "token_symbol": p.token_symbol,
                "source_wallet_address": p.source_wallet_address,
                "entry_price_sol": p.entry_price_sol,
                "quantity": p.quantity,
                "notional_sol": p.notional_sol,
                "entry_fees_sol": p.entry_fees_sol,
                # UNKNOWN rather than 0 when there is no reliable mark (§66).
                "unrealized_pnl_sol": p.unrealized_pnl_sol,
                "mark_price_sol": p.mark_price_sol,
                "mark_quality": p.mark_quality or "UNKNOWN",
                "wallet_score_at_entry": p.wallet_score_at_entry,
                "strategy_version": p.strategy_version,
                "entry_time": p.entry_time.isoformat() if p.entry_time else None,
            }
            for p in positions
        ],
        "total": len(positions),
    }


@router.get("/history")
async def get_trade_history(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """Get closed trade history."""
    trades = (await db.execute(
        select(PaperPosition)
        .where(
            PaperPosition.user_id == DEFAULT_USER_ID,
            PaperPosition.is_open == False,
        )
        .order_by(PaperPosition.exit_time.desc())
        .offset(offset)
        .limit(limit)
    )).scalars().all()

    total = (await db.execute(
        select(func.count()).select_from(PaperPosition).where(
            PaperPosition.user_id == DEFAULT_USER_ID,
            PaperPosition.is_open == False,
        )
    )).scalar() or 0

    return {
        "trades": [
            {
                "id": str(t.id),
                "mode": "PAPER",
                "token_address": t.token_address,
                "token_symbol": t.token_symbol,
                "entry_price_sol": t.entry_price_sol,
                "exit_price_sol": t.exit_price_sol,
                "notional_sol": t.notional_sol,
                "realized_pnl_sol": t.realized_pnl_sol,
                "return_pct": t.return_pct,
                "exit_reason": t.exit_reason,
                "hold_duration_seconds": t.hold_duration_seconds,
                "entry_time": t.entry_time.isoformat() if t.entry_time else None,
                "exit_time": t.exit_time.isoformat() if t.exit_time else None,
            }
            for t in trades
        ],
        "total": total,
    }


@router.get("/decisions")
async def get_recent_decisions(
    limit: int = Query(50, ge=1, le=200),
    db: AsyncSession = Depends(get_db),
):
    """Get recent COPY/SKIP decisions with their source signal context."""
    result = await db.execute(
        select(Decision, Signal)
        .join(Signal, Decision.signal_id == Signal.id)
        .order_by(Decision.created_at.desc())
        .limit(limit)
    )
    rows = result.all()

    return {
        "decisions": [
            {
                "id": str(d.id),
                "signal_id": str(d.signal_id),
                "wallet_address": s.wallet_address,
                "token_address": s.token_address,
                "token_symbol": s.token_symbol,
                "side": s.side,
                "outcome": d.outcome.value if hasattr(d.outcome, "value") else d.outcome,
                "copy_score": d.copy_score,
                "wallet_skill_score": d.wallet_skill_score,
                "entry_deviation_pct": s.entry_deviation_pct,
                "reasons": d.reasons,
                "risk_verdict": d.risk_verdict.value if d.risk_verdict else None,
                "created_at": d.created_at.isoformat() if d.created_at else None,
            }
            for d, s in rows
        ],
        "total": len(rows),
    }
