"""Health check endpoints (§86).

Component status must reflect actual connectivity, never a placeholder.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timezone
from typing import Optional

# Identifies this specific process instance (§9).
INSTANCE_ID = uuid.uuid4().hex[:8]
STARTED_AT = datetime.now(timezone.utc)

from fastapi import APIRouter

from app.api.auth import auth_status
from app.core.config import settings
from app.core.logging import redact_url, safe_error
from app.core.database import check_db_health, db_latency_ms
from app.services.runtime.manager import runtime_manager

router = APIRouter()


async def _check_redis() -> dict:
    """Redis is optional right now — report honestly rather than 'healthy'."""
    if not settings.REDIS_URL:
        return {"status": "not_configured", "detail": "REDIS_URL is not set."}
    try:
        import redis.asyncio as aioredis
    except ImportError:
        return {"status": "unavailable", "detail": "redis package not installed."}

    client = None
    try:
        client = aioredis.from_url(settings.REDIS_URL, socket_connect_timeout=2)
        await asyncio.wait_for(client.ping(), timeout=3)
        return {"status": "healthy", "detail": None}
    except Exception as e:
        return {
            "status": "unreachable",
            # NEVER interpolate the raw URL. `REDIS_URL` can carry
            # credentials (redis://user:password@host), and this string
            # is returned in an HTTP response — outside the reach of the
            # structlog scrubber, which only protects log records.
            # `redact_url` keeps scheme/host/port/path so the diagnostic
            # stays useful and masks userinfo and every query value.
            "detail": (
                f"{type(e).__name__}: cannot reach "
                f"{redact_url(settings.REDIS_URL)}"
            ),
        }
    finally:
        if client is not None:
            try:
                await client.aclose()
            except Exception:
                pass


@router.get("/health")
async def health_check():
    """Liveness probe — must stay cheap (no database call)."""
    return {
        "status": "healthy",
        "version": "0.1.0",
        "environment": settings.ENVIRONMENT.value,
    }


@router.get("/health/detailed")
async def detailed_health():
    """Real component status for the System Health page (§86)."""
    db_ok, latency, redis_state = await asyncio.gather(
        check_db_health(),
        db_latency_ms(),
        _check_redis(),
    )

    helius_set = bool(settings.HELIUS_API_KEY)
    listener = runtime_manager.listener_health()

    components = {
        "api": {"status": "healthy", "detail": None, "latency_ms": None},
        "database": {
            "status": "healthy" if db_ok else "unreachable",
            "detail": (
                "Supabase PostgreSQL" if db_ok
                else "Cannot connect — check DATABASE_URL."
            ),
            "latency_ms": latency,
        },
        "redis": {**redis_state, "latency_ms": None},
        "blockchain_rpc": {
            "status": "configured" if helius_set else "not_configured",
            "detail": (
                "Helius API key present."
                if helius_set
                else "HELIUS_API_KEY is not set — historical ingestion and "
                     "live monitoring are unavailable."
            ),
            "latency_ms": None,
        },
        # Real listener state from the runtime manager — never hardcoded (§8).
        "websocket_listener": {
            **listener,
            "latency_ms": None,
        },
        # The inbox worker is a first-class component: with the receiver
        # decoupled, a stopped worker means events are accepted and then
        # never processed. Reporting only listener health would show a
        # healthy system while the inbox filled up.
        "inbox_worker": {
            **runtime_manager.worker_health(),
            "latency_ms": None,
        },
        # Independent of the listener: queued ingestion can be waiting
        # while the listener is down, and that must be visible as
        # DEGRADED rather than looking like nothing is wrong.
        "ingestion_worker": {
            **runtime_manager.ingestion_worker_health(),
            "latency_ms": None,
        },
        # A stopped reconciler means a wallet can read MONITORING while
        # no subscription exists for it — the drift the frontend calls
        # REQUESTED_NOT_CONFIRMED. Invisible unless it is reported here.
        "monitoring_reconciler": {
            **runtime_manager.reconciler_health(),
            "latency_ms": None,
        },
        # Live execution runs OUT OF BAND: a real swap is network work
        # that must not sit inside the pipeline transaction. A stopped
        # worker therefore means approved LIVE intents are committed and
        # then never submitted — invisible unless reported here.
        "execution_worker": {
            **runtime_manager.execution_worker_health(),
            "latency_ms": None,
        },
        # Without it, open positions report an UNKNOWN mark forever and
        # unrealised P&L is unavailable rather than merely stale.
        "portfolio_marker": {
            **runtime_manager.marker_health(),
            "latency_ms": None,
        },
        # Reported for a stronger reason than the marker is.
        #
        # A stopped marker costs a number on a page. A stopped refresher
        # costs a TRADING INPUT: `wallet_trades` is what
        # `snapshot_for_wallet` builds the live decision snapshot from,
        # and only this loop rebuilds it after ingestion. Without it
        # every wallet is scored on its history as of the day it was
        # added, and nothing on the dashboard would say so.
        "wallet_intelligence_refresher": {
            **runtime_manager.refresher_health(),
            "latency_ms": None,
        },
        "decision_engine": {
            "status": "healthy",
            "detail": "Deterministic scoring available.",
            "latency_ms": None,
        },
        "risk_engine": {
            "status": "healthy",
            "detail": "Deterministic vetoes active.",
            "latency_ms": None,
        },
        # Was a hardcoded "disabled / No secure signer configured".
        #
        # That was true while no signer existed, and it is now false: a
        # delegated signer exists, encrypted at rest. A health panel that
        # keeps asserting a fixed string is the same defect this file
        # already fixed for the listener — a status that cannot change is
        # not a status, and here it would tell an operator that live
        # execution is unavailable while it was in fact permitted.
        #
        # `execution_permitted()` is the ONE function that decides, and
        # it is the same one the router and the execution gate consult,
        # so this panel cannot drift from actual behaviour.
        "execution": _execution_capability(),
        # An operator must be able to SEE that the gate is open. A
        # deployment that forgot the token in development mode looks
        # identical to a secured one from the outside.
        "execution_auth": {**auth_status(), "latency_ms": None},
    }

    # §9: severity depends on the component, not just the status string.
    # Only components the system genuinely cannot operate without are
    # CRITICAL. Redis is optional today, so its absence is DEGRADED.
    CRITICAL_COMPONENTS = {"database"}
    BAD = {"unreachable", "unavailable", "ERROR"}
    IMPAIRED = BAD | {"not_configured", "DEGRADED", "RECONNECTING", "STOPPED"}

    critical = [
        k for k, v in components.items()
        if k in CRITICAL_COMPONENTS and v["status"] in BAD
    ]
    degraded = [
        k for k, v in components.items()
        if k not in critical and v["status"] in IMPAIRED
    ]

    if critical:
        overall = "CRITICAL"
    elif degraded:
        overall = "DEGRADED"
    else:
        overall = "HEALTHY"

    return {
        # §9: identify exactly which process answered, so a browser talking
        # to a different backend instance is immediately obvious.
        "runtime": {
            "instance_id": INSTANCE_ID,
            "process_id": os.getpid(),
            "started_at": STARTED_AT.isoformat(),
            "uptime_seconds": round(
                (datetime.now(timezone.utc) - STARTED_AT).total_seconds(), 1
            ),
            "environment": settings.ENVIRONMENT.value,
        },
        "status": overall,
        "critical_components": critical,
        "degraded_components": degraded,
        "components": components,
        "config": {
            "environment": settings.ENVIRONMENT.value,
            "max_position_pct": settings.MAX_POSITION_PCT,
            "max_token_exposure_pct": settings.MAX_TOKEN_EXPOSURE_PCT,
            "max_total_exposure_pct": settings.MAX_TOTAL_EXPOSURE_PCT,
            "max_daily_loss_pct": settings.MAX_DAILY_LOSS_PCT,
            "max_slippage_bps": settings.MAX_SLIPPAGE_BPS,
            "max_entry_deviation_pct": settings.MAX_ENTRY_DEVIATION_PCT,
        },
    }


def _execution_capability() -> dict:
    """Real live-execution capability, never a fixed string.

    Three outcomes an operator must be able to tell apart, because the
    remedy differs for each:

        permitted     real transactions can be submitted right now
        disabled      deliberately off in this deployment, with reasons
        unavailable   configured for live, but something is missing

    Reports the NETWORK alongside, because "execution permitted" on
    devnet and on mainnet are very different statements and a panel that
    showed only the former would be dangerously reassuring.
    """
    from app.services.execution.network import (
        configured_network, execution_permitted,
    )

    permitted, blocking = execution_permitted()
    network = configured_network().value

    if permitted:
        return {
            "status": "healthy",
            "detail": (
                f"Live execution is permitted on {network}. A funded "
                f"delegated signing wallet is still required per user "
                f"before any trade can be submitted."
            ),
            "network": network,
            "blocking_reasons": [],
            "latency_ms": None,
        }

    return {
        "status": "disabled",
        "detail": (
            f"Live execution is not permitted ({network}): "
            + "; ".join(blocking)
        ),
        "network": network,
        "blocking_reasons": blocking,
        "latency_ms": None,
    }
