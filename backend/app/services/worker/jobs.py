"""Background job runner (§103).

Ingestion and backtests take far longer than an HTTP request should, so
they run as background tasks with status tracked in the database. Job state
lives in `system_events` + the entity's own status column, so progress
survives a process restart and is visible in the dashboard.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone
from typing import Optional, Dict, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

# Resolved at CALL time via the module, never bound at import. An
# import-time binding captures whichever engine existed when this
# module was first imported, so a test that swaps the engine gets
# ignored and its writes land in the wrong database.
import app.core.database as _database
from app.core.logging import get_logger, safe_error
from app.models.wallet import TrackedWallet, WalletStatus
from app.models.backtest import BacktestRun
from app.models.system import SystemEvent
from app.services.ingestion.ingest import ingest_wallet_history
from app.services.intelligence.pipeline import analyze_wallet
from app.services.replay.backtest_engine import (
    BacktestConfig,
    run_backtest,
    run_scenario_comparison,
)

logger = get_logger(__name__)

# In-process view of running jobs. The database remains the source of truth;
# this only prevents duplicate concurrent work in one process.
_running: Dict[str, str] = {}


# Cancellation requests. A job checks this between units of work so a
# wallet being removed cannot keep ingesting into a deleted registry entry.
_cancelled: set = set()


def job_status(key: str) -> Optional[str]:
    return _running.get(key)


def request_cancel(key: str) -> None:
    """Ask a running job to stop at its next checkpoint."""
    _cancelled.add(key)


def is_cancelled(key: str) -> bool:
    return key in _cancelled


def clear_cancel(key: str) -> None:
    _cancelled.discard(key)


async def _log(db: AsyncSession, event_type: str, message: str,
               severity: str = "INFO", details: Optional[dict] = None) -> None:
    db.add(SystemEvent(
        event_type=event_type, severity=severity,
        source="worker", message=message, details=details,
    ))
    await db.flush()


async def run_wallet_pipeline_job(
    wallet_id: uuid.UUID,
    max_transactions: int = 1000,
) -> Dict[str, Any]:
    """Full Milestone A pipeline for one wallet (§117).

    ingest → reconstruct → metrics → skill score → DNA, all persisted.
    """
    key = f"wallet:{wallet_id}"
    if _running.get(key) == "RUNNING":
        return {"status": "ALREADY_RUNNING", "wallet_id": str(wallet_id)}
    _running[key] = "RUNNING"

    try:
        async with _database.async_session_factory() as db:
            wallet = (await db.execute(
                select(TrackedWallet).where(TrackedWallet.id == wallet_id)
            )).scalar_one_or_none()

            if wallet is None:
                _running[key] = "FAILED"
                return {"status": "NOT_FOUND", "wallet_id": str(wallet_id)}

            wallet.status = WalletStatus.INGESTING
            await db.commit()

        # Ingestion — its own transaction so partial progress is durable.
        async with _database.async_session_factory() as db:
            wallet = (await db.execute(
                select(TrackedWallet).where(TrackedWallet.id == wallet_id)
            )).scalar_one()

            await _log(db, "INGEST_STARTED",
                       f"Ingestion started for {wallet.address[:12]}…")
            ingestion = await ingest_wallet_history(
                db, wallet, max_transactions=max_transactions
            )
            await db.commit()

        if ingestion.errors:
            _running[key] = "FAILED"
            return {
                "status": "INGEST_FAILED",
                "ingestion": ingestion.as_dict(),
            }

        # Analysis.
        async with _database.async_session_factory() as db:
            wallet = (await db.execute(
                select(TrackedWallet).where(TrackedWallet.id == wallet_id)
            )).scalar_one()

            from app.models.system import SystemEvent
            from app.services.wallets.status import (
                analysis_note, status_after_ingestion,
            )

            analysis = await analyze_wallet(db, wallet)
            # ONE definition, shared with ingestion/worker.py.
            wallet.status = status_after_ingestion(
                analysis.trades_reconstructed
            )
            db.add(SystemEvent(
                event_type="WALLET_INGESTION_COMPLETE",
                severity="INFO",
                source="wallet_jobs",
                message=analysis_note(analysis.trades_reconstructed),
                details={
                    "wallet_address": wallet.address,
                    "trades_reconstructed": analysis.trades_reconstructed,
                    "status": wallet.status.value,
                },
            ))
            await db.commit()

        # Same rule as the durable ingestion worker: nudge the reconciler
        # after the commit, never inside the transaction. Latency hint
        # only — the periodic pass is what guarantees convergence.
        from app.services.runtime.reconciler import request_reconcile

        request_reconcile()

        _running[key] = "COMPLETED"
        logger.info(
            "Wallet pipeline complete",
            wallet_id=str(wallet_id),
            trades=analysis.trades_reconstructed,
            skill=analysis.skill_score,
        )
        return {
            "status": "COMPLETED",
            "ingestion": ingestion.as_dict(),
            "analysis": analysis.as_dict(),
        }

    except Exception as e:
        _running[key] = "FAILED"
        logger.error("Wallet pipeline failed", wallet_id=str(wallet_id), error=str(e))
        try:
            async with _database.async_session_factory() as db:
                w = (await db.execute(
                    select(TrackedWallet).where(TrackedWallet.id == wallet_id)
                )).scalar_one_or_none()
                if w:
                    w.status = WalletStatus.ERROR
                await _log(db, "WALLET_PIPELINE_FAILED",
                           f"Pipeline failed: {safe_error(e)}", "CRITICAL",
                           {"error": safe_error(e)})
                await db.commit()
        except Exception:
            pass
        return {"status": "FAILED", "error": safe_error(e)}


async def run_backtest_job(
    backtest_id: uuid.UUID,
    with_comparison: bool = True,
) -> Dict[str, Any]:
    """Execute a queued backtest (§103)."""
    key = f"backtest:{backtest_id}"
    if _running.get(key) == "RUNNING":
        return {"status": "ALREADY_RUNNING"}
    _running[key] = "RUNNING"

    try:
        async with _database.async_session_factory() as db:
            run = (await db.execute(
                select(BacktestRun).where(BacktestRun.id == backtest_id)
            )).scalar_one_or_none()

            if run is None:
                _running[key] = "FAILED"
                return {"status": "NOT_FOUND"}

            run.status = "running"
            await db.commit()

        async with _database.async_session_factory() as db:
            run = (await db.execute(
                select(BacktestRun).where(BacktestRun.id == backtest_id)
            )).scalar_one()

            cfg = BacktestConfig(
                copy_mode=run.copy_mode,
                latency_seconds=run.latency_seconds,
                slippage_bps=run.slippage_bps,
                fee_bps=run.fee_bps,
                initial_capital_sol=run.initial_capital_sol,
            )

            try:
                summary = await run_backtest(db, run, cfg)
                # Persist ledger facts + engine label (§40) alongside config.
                run.config_snapshot = {
                    **(run.config_snapshot or {}),
                    "engine": summary.get("engine"),
                    "portfolio": summary.get("portfolio"),
                }
                if with_comparison:
                    summary["comparison"] = await run_scenario_comparison(db, run, cfg)
                    run.config_snapshot = {
                        **(run.config_snapshot or {}),
                        "comparison": summary["comparison"],
                    }
                await db.commit()
            except ValueError as e:
                run.status = "failed"
                run.data_quality_details = {"error": str(e)}
                await _log(db, "BACKTEST_FAILED", str(e), "WARNING")
                await db.commit()
                _running[key] = "FAILED"
                return {"status": "FAILED", "error": str(e)}

        _running[key] = "COMPLETED"
        return {"status": "COMPLETED", "summary": summary}

    except Exception as e:
        _running[key] = "FAILED"
        logger.error("Backtest failed", backtest_id=str(backtest_id), error=str(e))
        try:
            async with _database.async_session_factory() as db:
                r = (await db.execute(
                    select(BacktestRun).where(BacktestRun.id == backtest_id)
                )).scalar_one_or_none()
                if r:
                    r.status = "failed"
                    r.data_quality_details = {"error": str(e)}
                await db.commit()
        except Exception:
            pass
        return {"status": "FAILED", "error": safe_error(e)}
