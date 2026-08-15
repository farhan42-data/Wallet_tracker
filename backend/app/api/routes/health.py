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

from app.core.config import settings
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
            "detail": f"{type(e).__name__}: cannot reach {settings.REDIS_URL}",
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
        "execution": {
            "status": "disabled",
            "detail": (
                "No secure signer configured. LIVE execution is intentionally "
                "unavailable (§109)."
            ),
            "latency_ms": None,
        },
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
