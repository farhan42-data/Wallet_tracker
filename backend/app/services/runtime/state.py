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

from app.core.config import settings
from app.models.system import SystemRuntimeState, SystemEvent, AuditLog
from app.models.user import User

VALID_MODES = ("OFF", "PAPER", "SHADOW", "LIVE")

# Modes in which the system may create new trade intents at all.
TRADING_MODES = ("PAPER", "SHADOW", "LIVE")

#: Modes that submit real blockchain transactions and therefore require a
#: reviewed secure signer. Named rather than inlined because three
#: separate places used to assert "LIVE is unavailable" in prose, each
#: enforcing it independently and none of them binding the others.
SIGNING_MODES = ("LIVE",)


def live_execution_supported() -> bool:
    """Does a reviewed secure signer exist? (§109, §120.)

    The single structural fact behind every "LIVE is unavailable" claim
    in the codebase. It is a function, not a message, so the execution
    gate and the HTTP route cannot drift apart: previously `POST
    /api/trading/mode` refused LIVE while the execution gate would have
    permitted a `trading_mode = 'LIVE'` row that reached the database by
    any other means — a migration, manual SQL, or a future writer.

    It used to `return False` unconditionally, which was the honest
    answer while no signer existed. A signer exists now
    (`execution/signer.py`, delegated keypair, AES-GCM at rest), so this
    became a real capability check — and it is still exactly one
    function, delegating to exactly one implementation.

    Answers FALSE unless every structural precondition holds:
    the deployment kill switch is open, a wrapping key is configured,
    and — on mainnet only — `EXECUTION_ALLOW_MAINNET` was set
    deliberately alongside `EXECUTION_NETWORK`.

    Deliberately says nothing about whether a funded signing WALLET
    exists. That is per-user state, not a deployment capability, and the
    execution worker refuses it with its own specific reason. Folding
    the two together would report "LIVE unsupported" for a system that
    supports it perfectly well and simply has no wallet yet.
    """
    from app.services.execution.router import live_execution_available

    allowed, _reasons = live_execution_available()
    return allowed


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


def execution_enabled(state: SystemRuntimeState) -> Tuple[bool, List[str]]:
    """May ANY execution-side mutation occur at all?

    Distinct from `can_open_new_trades`, which asks whether a NEW position
    may be opened. This asks the prior question: is the system executing
    anything.

    The distinction was missing, and the gap was real. `can_open_new_trades`
    was consulted only on the BUY branch, so a SELL under `TRADING_MODE=OFF`
    still created a Signal and — where an open paper position existed —
    inserted a PaperOrder and closed the position. Eleven such positions
    exist in production, so the path was live. Reproduced before this
    function existed.

    OFF means the system is not trading, in either direction. That is a
    configuration statement, not a risk judgement, so it is safe to make
    absolute here.

    EMERGENCY STOP and PAUSED are deliberately NOT here, and the omission
    is the point. Both already block OPENING through
    `can_open_new_trades`. Whether either should also block an EXIT is a
    risk-policy question — an exit is the risk-reducing direction, and
    trapping a position during an emergency may be worse than closing it.
    The product does not currently state an answer: there are
    emergency-stop routes and a cancel-pending route for unsubmitted
    intents, and nothing about exits.

    An earlier revision of this function did block exits under emergency
    stop. That was a policy decision made silently while fixing a safety
    bug, and it has been withdrawn. Gate H needs OFF to be absolute; it
    does not need emergency-stop semantics changed, so they are left
    exactly as they were, pending an explicit product decision.

    TRADING_ENABLED is the OUTER gate and is checked first. It is
    deployment configuration: it cannot be changed through the HTTP
    surface, so nothing that reaches the API can clear it. The database
    `trading_mode` selects the operational mode and is consulted only
    once the kill switch permits execution at all.

    That ordering closes a real contradiction. `.env` carried
    TRADING_MODE=OFF and TRADING_ENABLED=false while
    `system_runtime_state.trading_mode` said PAPER — which is what the
    dashboard displayed. This function consulted only the database, and
    `TRADING_ENABLED` was read in exactly one place in the application
    (`RiskContext`'s default) that the live path never reached, because
    `live.py` passed a hardcoded `trading_enabled=True`. Reproduced: a
    BUY under that combination wrote signals, decisions, risk_events,
    trade_intents, paper_orders AND paper_positions.

    Returns (allowed, blocking_reasons). Fail closed.
    """
    reasons: List[str] = []

    if not settings.TRADING_ENABLED:
        reasons.append(
            "TRADING_ENABLED is false (deployment execution kill switch)"
        )

    if state.trading_mode == "OFF":
        reasons.append("Trading mode is OFF")
    elif state.trading_mode not in VALID_MODES:
        # An unrecognised mode is not a licence to execute.
        reasons.append(f"Unknown trading mode '{state.trading_mode}'")
    elif state.trading_mode in SIGNING_MODES and not live_execution_supported():
        reasons.append(
            f"Trading mode is {state.trading_mode}, which submits real "
            f"transactions, and no reviewed secure signer is configured"
        )

    return (len(reasons) == 0, reasons)


def portfolio_mutation_allowed(
    state: SystemRuntimeState,
) -> Tuple[bool, List[str]]:
    """May execution mutate the SIMULATED PORTFOLIO?

    The line between PAPER and SHADOW (§105). Both produce real decisions
    against real observations; only PAPER keeps a book.

        PAPER   simulated execution -> paper_orders, paper_positions
        SHADOW  hypothetical execution -> decisions and intents only

    Both routed to `paper_executor`, so SHADOW wrote the same rows PAPER
    did and the two modes were indistinguishable in the database. An
    operator selecting SHADOW to watch the system decide without keeping
    a simulated position got a simulated position anyway.

    Strictly narrower than `execution_enabled`: anything that stops
    execution altogether also stops portfolio mutation.

    Returns (allowed, blocking_reasons). Fail closed.
    """
    allowed, reasons = execution_enabled(state)
    if not allowed:
        return (False, list(reasons))

    if state.trading_mode == "SHADOW":
        return (False, [
            "Trading mode is SHADOW: execution is hypothetical, so no "
            "simulated order or position is recorded"
        ])

    return (True, [])


def can_open_new_trades(state: SystemRuntimeState) -> Tuple[bool, List[str]]:
    """Deterministic gate: may the system create a new trade intent?

    Strictly stronger than `execution_enabled`: everything that blocks
    execution at all also blocks opening, plus the two controls that are
    specifically about not taking on NEW risk. Delegating rather than
    restating the outer conditions means the two answers cannot drift.

    Returns (allowed, blocking_reasons). Fail closed — any doubt is a block.
    """
    _, reasons = execution_enabled(state)
    reasons = list(reasons)

    if state.emergency_stop_active:
        reasons.append("Emergency stop is active")
    if state.is_paused:
        reasons.append("Trading is paused")

    return (len(reasons) == 0, reasons)


def state_to_dict(state: SystemRuntimeState) -> dict:
    """Serialize runtime state for API responses."""
    allowed, reasons = can_open_new_trades(state)
    exec_allowed, exec_reasons = execution_enabled(state)
    return {
        "mode": state.trading_mode,
        # Surfaced so the dashboard cannot show a mode that implies more
        # than the system will actually do. A row saying PAPER while the
        # deployment kill switch is closed must not read as "trading".
        "execution_enabled": exec_allowed,
        "execution_blocking_reasons": exec_reasons,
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
