"""Authoritative trading runtime state service (§105, §106, §107).

This module is the single source of truth for whether the system is
allowed to open new trades. The frontend does not hold state — it reads
and writes through here, so a browser refresh or process restart always
reflects reality.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional, List, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.system import SystemRuntimeState, SystemEvent, AuditLog
from app.models.user import User

VALID_MODES = ("OFF", "PAPER", "SHADOW", "LIVE")

# Modes in which the system may create new trade intents at all.
TRADING_MODES = ("PAPER", "SHADOW", "LIVE")


async def _ensure_user(db: AsyncSession, user_id: uuid.UUID) -> None:
    """Create the bootstrap user row if it does not exist yet."""
    existing = await db.execute(select(User.id).where(User.id == user_id))
    if existing.scalar_one_or_none() is None:
        db.add(
            User(
                id=user_id,
                email="default@wallet-autopilot.local",
                is_active=True,
            )
        )
        await db.flush()


async def get_state(db: AsyncSession, user_id: uuid.UUID) -> SystemRuntimeState:
    """Fetch the runtime state, creating a safe default (OFF) if absent."""
    result = await db.execute(
        select(SystemRuntimeState).where(SystemRuntimeState.user_id == user_id)
    )
    state = result.scalar_one_or_none()

    if state is None:
        await _ensure_user(db, user_id)
        state = SystemRuntimeState(
            user_id=user_id,
            trading_mode="OFF",
            is_paused=False,
            emergency_stop_active=False,
        )
        db.add(state)
        await db.flush()
        await db.refresh(state)

    return state


async def _log(
    db: AsyncSession,
    user_id: uuid.UUID,
    action: str,
    message: str,
    severity: str = "INFO",
    details: Optional[dict] = None,
) -> None:
    """Write both an operator-visible event and an immutable audit record."""
    db.add(
        SystemEvent(
            event_type=action,
            severity=severity,
            source="runtime_state",
            message=message,
            details=details,
        )
    )
    db.add(
        AuditLog(
            user_id=user_id,
            action=action,
            entity_type="system_runtime_state",
            entity_id=str(user_id),
            details=details,
        )
    )


async def set_trading_mode(
    db: AsyncSession,
    user_id: uuid.UUID,
    mode: str,
) -> SystemRuntimeState:
    """Change the trading mode. Caller is responsible for LIVE confirmation."""
    if mode not in VALID_MODES:
        raise ValueError(f"Invalid mode '{mode}'. Must be one of: {list(VALID_MODES)}")

    state = await get_state(db, user_id)

    # An active emergency stop blocks re-arming into a trading mode (§107).
    if state.emergency_stop_active and mode in TRADING_MODES:
        raise PermissionError(
            "Emergency stop is active. Clear the emergency stop before "
            "re-enabling trading."
        )

    previous = state.trading_mode
    state.previous_trading_mode = previous
    state.trading_mode = mode
    state.last_mode_change_at = datetime.now(timezone.utc)

    await _log(
        db,
        user_id,
        action="TRADING_MODE_CHANGED",
        message=f"Trading mode changed {previous} -> {mode}",
        severity="WARNING" if mode == "LIVE" else "INFO",
        details={"from": previous, "to": mode},
    )
    await db.flush()
    return state


async def pause_trading(db: AsyncSession, user_id: uuid.UUID) -> SystemRuntimeState:
    """Pause new automated entries without changing the configured mode."""
    state = await get_state(db, user_id)
    state.is_paused = True
    await _log(
        db, user_id,
        action="TRADING_PAUSED",
        message="Trading paused — no new automated entries will be created.",
        severity="WARNING",
    )
    await db.flush()
    return state


async def resume_trading(db: AsyncSession, user_id: uuid.UUID) -> SystemRuntimeState:
    """Resume automated entries. Refuses while an emergency stop is active."""
    state = await get_state(db, user_id)

    if state.emergency_stop_active:
        raise PermissionError(
            "Emergency stop is active. Clear the emergency stop before resuming."
        )

    state.is_paused = False
    await _log(
        db, user_id,
        action="TRADING_RESUMED",
        message="Trading resumed.",
    )
    await db.flush()
    return state


async def emergency_stop(
    db: AsyncSession,
    user_id: uuid.UUID,
    reason: Optional[str] = None,
) -> SystemRuntimeState:
    """Emergency stop — highest priority (§78, §107).

    Immediately forces mode to OFF and blocks all new entries. This does
    NOT close existing positions; closing is a separate operation that must
    only report success after blockchain confirmation.
    """
    state = await get_state(db, user_id)

    previous = state.trading_mode
    state.previous_trading_mode = previous
    state.trading_mode = "OFF"
    state.is_paused = True
    state.emergency_stop_active = True
    state.emergency_stopped_at = datetime.now(timezone.utc)
    state.emergency_stop_reason = reason or "Manual emergency stop from dashboard"

    await _log(
        db, user_id,
        action="EMERGENCY_STOP",
        message=f"EMERGENCY STOP activated (was {previous}). New entries blocked.",
        severity="CRITICAL",
        details={"previous_mode": previous, "reason": state.emergency_stop_reason},
    )
    await db.flush()
    return state


async def clear_emergency_stop(
    db: AsyncSession,
    user_id: uuid.UUID,
) -> SystemRuntimeState:
    """Clear an emergency stop. Mode stays OFF — re-arming is deliberate."""
    state = await get_state(db, user_id)
    state.emergency_stop_active = False
    state.emergency_stopped_at = None
    state.emergency_stop_reason = None
    state.is_paused = False
    # Deliberately leaves trading_mode at OFF.

    await _log(
        db, user_id,
        action="EMERGENCY_STOP_CLEARED",
        message="Emergency stop cleared. Trading mode remains OFF until re-enabled.",
        severity="WARNING",
    )
    await db.flush()
    return state


def can_open_new_trades(state: SystemRuntimeState) -> Tuple[bool, List[str]]:
    """Deterministic gate: may the system create a new trade intent?

    Returns (allowed, blocking_reasons). Fail closed — any doubt is a block.
    """
    reasons: List[str] = []

    if state.emergency_stop_active:
        reasons.append("Emergency stop is active")
    if state.is_paused:
        reasons.append("Trading is paused")
    if state.trading_mode == "OFF":
        reasons.append("Trading mode is OFF")
    elif state.trading_mode not in TRADING_MODES:
        reasons.append(f"Unknown trading mode '{state.trading_mode}'")

    return (len(reasons) == 0, reasons)


def state_to_dict(state: SystemRuntimeState) -> dict:
    """Serialize runtime state for API responses."""
    allowed, reasons = can_open_new_trades(state)
    return {
        "mode": state.trading_mode,
        "is_paused": state.is_paused,
        "emergency_stop": state.emergency_stop_active,
        "emergency_stopped_at": (
            state.emergency_stopped_at.isoformat()
            if state.emergency_stopped_at else None
        ),
        "emergency_stop_reason": state.emergency_stop_reason,
        "can_open_new_trades": allowed,
        "blocking_reasons": reasons,
        "previous_mode": state.previous_trading_mode,
        "last_mode_change_at": (
            state.last_mode_change_at.isoformat()
            if state.last_mode_change_at else None
        ),
    }
