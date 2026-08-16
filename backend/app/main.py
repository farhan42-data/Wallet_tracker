"""FastAPI application entry point."""

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import settings
from app.core.logging import setup_logging, get_logger
from app.api.routes import (
    health, wallets, trading, backtests, portfolio, activity, analytics,
    research,
    validation,
)
from app.services.runtime.manager import runtime_manager

logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application startup and shutdown (§62).

    Startup brings up the runtime services and subscribes every wallet that
    is marked MONITORING, so the database status and the live subscriptions
    cannot diverge. Shutdown stops them cleanly.
    """
    setup_logging()
    logger.info(
        "Starting Wallet Autopilot",
        environment=settings.ENVIRONMENT.value,
    )

    try:
        await runtime_manager.startup()
    except Exception as e:
        # A listener failure must not prevent the API from serving; the
        # health endpoint reports the degraded state instead.
        logger.error("Runtime services failed to start", error=str(e))

    yield

    try:
        await runtime_manager.shutdown()
    except Exception as e:
        logger.error("Runtime shutdown error", error=str(e))
    logger.info("Shutting down Wallet Autopilot")


app = FastAPI(
    title=settings.APP_NAME,
    description="Intelligent wallet replication system for Solana",
    version="0.1.0",
    lifespan=lifespan,
)

# CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Routes
app.include_router(health.router, prefix="/api", tags=["health"])
app.include_router(wallets.router, prefix="/api/wallets", tags=["wallets"])
app.include_router(trading.router, prefix="/api/trading", tags=["trading"])
app.include_router(backtests.router, prefix="/api/backtests", tags=["backtests"])
app.include_router(portfolio.router, prefix="/api/portfolio", tags=["portfolio"])
app.include_router(activity.router, prefix="/api/activity", tags=["activity"])
app.include_router(analytics.router, prefix="/api/analytics", tags=["analytics"])
app.include_router(validation.router, prefix="/api/validation", tags=["validation"])
app.include_router(research.router, prefix="/api/research", tags=["research"])
