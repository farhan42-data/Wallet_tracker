"""Backtest API routes (§49-§58) — wired to database."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional, List

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import settings
from app.api.auth import require_execution_token
from app.core.database import get_db
from app.models.backtest import BacktestRun, BacktestTrade, BacktestMetrics
from app.services.worker import jobs

router = APIRouter()


class BacktestRequest(BaseModel):
    wallet_addresses: List[str]
    date_range_start: datetime
    date_range_end: datetime
    # §19: units are explicit. Supply SOL directly, or USD plus a rate.
    initial_capital_sol: Optional[float] = Field(None, gt=0)
    initial_capital_usd: Optional[float] = Field(None, gt=0)
    sol_usd_rate: Optional[float] = Field(None, gt=0)
    copy_mode: str = "intelligent"  # perfect, naive_delayed, intelligent, conservative, adversarial
    latency_seconds: float = Field(2.0, ge=0)
    slippage_bps: int = Field(100, ge=0)
    fee_bps: int = Field(30, ge=0)
    name: Optional[str] = None


class BacktestListResponse(BaseModel):
    backtests: List[dict]
    total: int


@router.post(
    "", status_code=201,
    dependencies=[Depends(require_execution_token)],
)
async def create_backtest(
    req: BacktestRequest,
    background: BackgroundTasks,
    db: AsyncSession = Depends(get_db),
):
    """Run a new backtest.

    Per §58: saves full configuration for reproducibility.
    Per §57: includes data quality scoring.
    """
    valid_modes = ["perfect", "naive_delayed", "intelligent", "conservative", "adversarial"]
    if req.copy_mode not in valid_modes:
        raise HTTPException(400, f"Invalid copy_mode. Must be one of: {valid_modes}")

    if req.date_range_end <= req.date_range_start:
        raise HTTPException(400, "date_range_end must be after date_range_start")

    # §19/§4: never let USD silently become SOL. The engine ledger is
    # SOL-denominated; a USD figure requires an explicit rate.
    if req.initial_capital_sol is not None:
        capital_sol = req.initial_capital_sol
        capital_usd = req.initial_capital_usd
        rate = req.sol_usd_rate
    elif req.initial_capital_usd is not None:
        rate = req.sol_usd_rate or settings.SOL_USD_REFERENCE_RATE
        capital_sol = req.initial_capital_usd / rate
        capital_usd = req.initial_capital_usd
    else:
        raise HTTPException(
            400,
            "Provide initial_capital_sol, or initial_capital_usd with a "
            "sol_usd_rate. Capital units are never inferred.",
        )

    # Create backtest record
    run = BacktestRun(
        user_id=uuid.UUID("00000000-0000-0000-0000-000000000001"),
        name=req.name or f"Backtest {datetime.utcnow().strftime('%Y-%m-%d %H:%M')}",
        wallet_addresses=req.wallet_addresses,
        date_range_start=req.date_range_start,
        date_range_end=req.date_range_end,
        initial_capital_sol=capital_sol,
        initial_capital_usd=capital_usd,
        sol_usd_rate_at_run=rate,
        copy_mode=req.copy_mode,
        latency_seconds=req.latency_seconds,
        slippage_bps=req.slippage_bps,
        fee_bps=req.fee_bps,
        status="queued",
        config_snapshot={
            "wallet_addresses": req.wallet_addresses,
            "copy_mode": req.copy_mode,
            "initial_capital_sol": capital_sol,
            "initial_capital_usd": capital_usd,
            "sol_usd_rate": rate,
            "latency_seconds": req.latency_seconds,
            "slippage_bps": req.slippage_bps,
            "fee_bps": req.fee_bps,
        },
    )
    db.add(run)
    await db.flush()
    await db.refresh(run)

    background.add_task(jobs.run_backtest_job, run.id, True)

    return {
        "id": str(run.id),
        "status": "queued",
        "message": (
            "Backtest queued. It replays persisted historical trades against "
            "real observed price prints, then runs all counterfactual "
            "scenarios for comparison. Poll GET /api/backtests/{id}."
        ),
        "config": req.model_dump(mode="json"),
    }


@router.get("", response_model=BacktestListResponse)
async def list_backtests(
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    """List completed and running backtests."""
    result = await db.execute(
        select(BacktestRun)
        .order_by(BacktestRun.created_at.desc())
        .limit(limit)
    )
    runs = result.scalars().all()

    count = (await db.execute(
        select(func.count()).select_from(BacktestRun)
    )).scalar() or 0

    return BacktestListResponse(
        backtests=[
            {
                "id": str(r.id),
                "name": r.name,
                "status": r.status,
                "copy_mode": r.copy_mode,
                "wallet_addresses": r.wallet_addresses,
                "initial_capital_usd": r.initial_capital_usd,
                "date_range_start": r.date_range_start.isoformat() if r.date_range_start else None,
                "date_range_end": r.date_range_end.isoformat() if r.date_range_end else None,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in runs
        ],
        total=count,
    )


@router.get("/{backtest_id}")
async def get_backtest_result(
    backtest_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Get detailed backtest results — metrics, trades, curves."""
    try:
        bid = uuid.UUID(backtest_id)
    except ValueError:
        raise HTTPException(400, "Invalid backtest ID format")

    result = await db.execute(
        select(BacktestRun).where(BacktestRun.id == bid)
    )
    run = result.scalar_one_or_none()
    if not run:
        raise HTTPException(404, "Backtest not found")

    # Get metrics
    metrics_result = await db.execute(
        select(BacktestMetrics).where(BacktestMetrics.backtest_run_id == bid)
    )
    metrics = metrics_result.scalar_one_or_none()

    details = run.data_quality_details or {}

    # §17: a caller must never infer state from absent fields.
    if run.status in ("queued", "running"):
        return {
            "id": str(run.id),
            "name": run.name,
            "status": run.status,
            "config": run.config_snapshot,
            "metrics": None,
            "error": None,
            "progress": {
                "stage": details.get("stage", run.status.upper()),
                "progress_pct": details.get("progress_pct"),
                "processed_trades": details.get("processed_trades"),
                "total_trades": details.get("total_trades"),
            },
            "created_at": run.created_at.isoformat() if run.created_at else None,
        }

    if run.status == "failed":
        return {
            "id": str(run.id),
            "name": run.name,
            "status": "failed",
            "config": run.config_snapshot,
            "metrics": None,
            "error": details.get("error") or "Backtest failed without a recorded reason.",
            "created_at": run.created_at.isoformat() if run.created_at else None,
        }

    return {
        "id": str(run.id),
        "name": run.name,
        "status": run.status,
        "config": run.config_snapshot,
        "error": None,
        "engine": (run.config_snapshot or {}).get("engine"),
        "portfolio": (run.config_snapshot or {}).get("portfolio"),
        "data_quality_score": run.data_quality_score,
        "data_quality_details": details,
        "initial_capital_sol": run.initial_capital_sol,
        "initial_capital_usd": run.initial_capital_usd,
        "sol_usd_rate": run.sol_usd_rate_at_run,
        "equity_curve": None,
        "metrics": {
            "total_return_pct": metrics.total_return_pct,
            "net_pnl": metrics.net_pnl,
            "win_rate": metrics.win_rate,
            "total_source_trades": metrics.total_source_trades,
            "copied_trades": metrics.copied_trades,
            "skipped_trades": metrics.skipped_trades,
            "max_drawdown_pct": metrics.max_drawdown_pct,
            "profit_factor": metrics.profit_factor,
            "expectancy": metrics.expectancy,
            "avg_entry_deviation_pct": metrics.avg_entry_deviation_pct,
            "avg_execution_drag_pct": metrics.avg_execution_drag_pct,
            "final_capital_sol": metrics.final_capital,
            "avg_slippage_bps": metrics.avg_slippage_bps,
            "avg_detection_latency_ms": metrics.avg_detection_latency_ms,
            "failed_trade_rate": metrics.failed_trade_rate,
        } if metrics else None,
        "equity_curve_points": (metrics.equity_curve or []) if metrics else [],
        "created_at": run.created_at.isoformat() if run.created_at else None,
    }


@router.get("/{backtest_id}/trades")
async def get_backtest_trades(
    backtest_id: str,
    limit: int = Query(100, ge=1, le=500),
    offset: int = Query(0, ge=0),
    db: AsyncSession = Depends(get_db),
):
    """Get individual trades from a backtest."""
    try:
        bid = uuid.UUID(backtest_id)
    except ValueError:
        raise HTTPException(400, "Invalid backtest ID format")

    # Verify backtest exists
    run_check = await db.execute(
        select(BacktestRun.id).where(BacktestRun.id == bid)
    )
    if not run_check.scalar_one_or_none():
        raise HTTPException(404, "Backtest not found")

    result = await db.execute(
        select(BacktestTrade)
        .where(BacktestTrade.backtest_run_id == bid)
        .order_by(BacktestTrade.source_entry_time.asc())
        .offset(offset)
        .limit(limit)
    )
    trades = result.scalars().all()

    total = (await db.execute(
        select(func.count()).select_from(BacktestTrade)
        .where(BacktestTrade.backtest_run_id == bid)
    )).scalar() or 0

    return {
        "trades": [
            {
                "id": str(t.id),
                "token_address": t.token_address,
                "token_symbol": t.token_symbol,
                "source_entry_price": t.source_entry_price,
                "source_exit_price": t.source_exit_price,
                "simulated_entry_price": t.simulated_entry_price,
                "simulated_exit_price": t.simulated_exit_price,
                "source_return_pct": t.source_return_pct,
                "simulated_return_pct": t.simulated_return_pct,
                "decision": t.decision,
                "source_entry_time": t.source_entry_time.isoformat() if t.source_entry_time else None,
            }
            for t in trades
        ],
        "total": total,
    }


@router.get("/{backtest_id}/comparison")
async def get_backtest_comparison(
    backtest_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Compare source vs perfect vs naive vs intelligent copy results."""
    try:
        bid = uuid.UUID(backtest_id)
    except ValueError:
        raise HTTPException(400, "Invalid backtest ID format")

    run = (await db.execute(
        select(BacktestRun).where(BacktestRun.id == bid)
    )).scalar_one_or_none()
    if not run:
        raise HTTPException(404, "Backtest not found")

    # §32: the scenario comparison is computed during the run and stored in
    # config_snapshot. Return it rather than a stub of nulls.
    stored = (run.config_snapshot or {}).get("comparison")
    if not stored:
        if run.status in ("queued", "running"):
            return {
                "backtest_id": str(bid),
                "status": run.status,
                "strategies": None,
                "message": "Comparison is produced when the run completes.",
            }
        return {
            "backtest_id": str(bid),
            "status": run.status,
            "strategies": None,
            "message": (
                "No comparison was stored for this run. It may predate "
                "scenario comparison, or the run failed before completing."
            ),
        }

    headline = stored.get("headline") or {}
    accounting = stored.get("accounting") or {}
    cohort = stored.get("cohort_results") or {}

    strategies = {}
    for name, head in headline.items():
        acc = accounting.get(name, {})
        strategies[name] = {
            "return_pct": head.get("total_return_pct"),
            "final_capital_sol": head.get("final_capital_sol"),
            "trades": acc.get("total_source_trades"),
            "copied": acc.get("copied"),
            "skipped": acc.get("skipped"),
            "settled": acc.get("settled"),
            "unsettled": acc.get("unsettled"),
            "missing_data": acc.get("missing_data"),
            "cohort_return_pct": (cohort.get(name) or {}).get("return_pct"),
            "cohort_win_rate": (cohort.get(name) or {}).get("win_rate"),
            "cohort_max_drawdown_pct": (cohort.get(name) or {}).get("max_drawdown_pct"),
            # Ledger figures — the authoritative accounting (ISSUE-10).
            "funded_positions": head.get("funded_positions"),
            "rejected_entries": head.get("rejected_entries"),
            "fees_sol": head.get("fees_sol"),
            "max_drawdown_pct": head.get("max_drawdown_pct"),
            "win_rate": head.get("win_rate"),
            "profit_factor": head.get("profit_factor"),
            "is_theoretical_bound": name == "perfect",
        }

    return {
        "backtest_id": str(bid),
        "status": run.status,
        # Accounting engine used, so results are never compared across
        # methodologies (§40).
        "engine": stored.get("engine"),
        "strategies": strategies,
        "common_cohort_size": stored.get("common_cohort_size"),
        "cohort_limitation": stored.get("cohort_limitation"),
        "skip_analysis": stored.get("skip_analysis"),
        "interpretation": stored.get("interpretation"),
        "headline_warning": stored.get("headline_warning"),
    }
