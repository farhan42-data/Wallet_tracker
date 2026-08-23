"""Scientific validation API (Phase E).

Temporal out-of-sample evaluation: walk-forward folds with purging,
embargo and wallet holdout, scored point-in-time against an expanding
historical information set. Results are persisted as reproducible
experiments with pinned fold geometry.

No parameter is fitted here. The scoring system is rule-based, so a fold's
"training" window is an information set, not a fitted model.

No endpoint fabricates a statistic: an inadequate sample returns
`INSUFFICIENT_SAMPLE` with the observation count and the reason.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import List, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import require_execution_token
from app.core.database import get_db
from app.models.wallet import ResearchExperiment
from app.services.validation.runner import ValidationConfig, run_walk_forward

router = APIRouter()


class WalkForwardRequest(BaseModel):
    wallet_addresses: List[str] = Field(default_factory=list)
    n_folds: int = Field(4, ge=1, le=20)
    test_fraction: float = Field(0.2, gt=0, lt=1)
    embargo_hold_multiple: float = Field(1.0, ge=0)
    holdout_wallets: List[str] = Field(default_factory=list)
    initial_capital_sol: float = Field(10.0, gt=0)
    latency_seconds: float = Field(2.0, ge=0)
    slippage_bps: int = Field(100, ge=0)
    fee_bps: int = Field(30, ge=0)
    seed: int = 20260816
    min_train_observations: int = Field(20, ge=1)
    min_test_observations: int = Field(10, ge=1)
    # Supply both to reproduce an existing experiment exactly. Omit them
    # and the runner pins the span from the data once, then persists it.
    span_start: Optional[datetime] = None
    span_end: Optional[datetime] = None


@router.post(
    "/walk-forward",
    dependencies=[Depends(require_execution_token)],
)
async def create_walk_forward(
    req: WalkForwardRequest,
    db: AsyncSession = Depends(get_db),
):
    """Run walk-forward validation and persist the experiment.

    Runs synchronously: validation replays already-persisted trades, so it
    is fast and its result is needed immediately.
    """
    cfg = ValidationConfig(**req.model_dump())
    return await run_walk_forward(db, cfg)


async def _load(db: AsyncSession, experiment_id: str) -> ResearchExperiment:
    try:
        eid = uuid.UUID(experiment_id)
    except ValueError:
        raise HTTPException(400, "experiment_id must be a UUID")
    exp = (await db.execute(
        select(ResearchExperiment).where(ResearchExperiment.id == eid)
    )).scalar_one_or_none()
    if exp is None:
        raise HTTPException(404, f"Validation experiment {experiment_id} not found")
    return exp


@router.get("")
async def list_validations(
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    """Previous validation experiments, newest first."""
    rows = (await db.execute(
        select(ResearchExperiment)
        .where(ResearchExperiment.experiment_key.like("walkforward:%"))
        .order_by(ResearchExperiment.created_at.desc())
        .limit(limit)
    )).scalars().all()

    return {
        "experiments": [
            {
                "id": str(r.id),
                "name": r.name,
                "created_at": r.created_at.isoformat() if r.created_at else None,
                "wallet_cohort": r.wallet_cohort,
                "verdict": (r.out_of_sample_result or {}).get("verdict", {}).get("verdict"),
                "conclusion": r.conclusion,
                "strategy_version": r.strategy_version,
            }
            for r in rows
        ],
        "total": len(rows),
    }


@router.get("/{experiment_id}")
async def get_validation(experiment_id: str, db: AsyncSession = Depends(get_db)):
    exp = await _load(db, experiment_id)
    oos = exp.out_of_sample_result or {}
    return {
        "id": str(exp.id),
        "name": exp.name,
        "hypothesis": exp.hypothesis,
        "created_at": exp.created_at.isoformat() if exp.created_at else None,
        "wallet_cohort": exp.wallet_cohort,
        "config": exp.scoring_weights,
        "execution_assumptions": exp.execution_assumptions,
        "strategy_version": exp.strategy_version,
        "verdict": oos.get("verdict"),
        "comparison": oos.get("comparison"),
        "diagnostics": oos.get("diagnostics"),
        "wallet_holdout": oos.get("wallet_holdout"),
        "conclusion": exp.conclusion,
    }


@router.get("/{experiment_id}/holdout")
async def get_holdout(experiment_id: str, db: AsyncSession = Depends(get_db)):
    """Cross-wallet generalisation result, or why it is not testable."""
    exp = await _load(db, experiment_id)
    holdout = (exp.out_of_sample_result or {}).get("wallet_holdout")
    if holdout is None:
        raise HTTPException(
            404,
            "This experiment predates cross-wallet holdout execution and "
            "carries no holdout result.",
        )
    return {"experiment_id": str(exp.id), "wallet_holdout": holdout}


@router.get("/{experiment_id}/folds")
async def get_folds(experiment_id: str, db: AsyncSession = Depends(get_db)):
    exp = await _load(db, experiment_id)
    folds = (exp.out_of_sample_result or {}).get("folds") or []
    return {
        "experiment_id": str(exp.id),
        "folds": folds,
        "total_folds": len(folds),
        "usable_folds": sum(1 for f in folds if f.get("usable")),
    }


@router.get("/{experiment_id}/comparison")
async def get_comparison(experiment_id: str, db: AsyncSession = Depends(get_db)):
    exp = await _load(db, experiment_id)
    oos = exp.out_of_sample_result or {}
    return {
        "experiment_id": str(exp.id),
        "comparison": oos.get("comparison"),
        "verdict": oos.get("verdict"),
        "accounting_note": (
            "Every strategy was evaluated through the same PortfolioSimulator "
            "with identical capital, limits and sizing. Only decision, "
            "latency, price, slippage and fee assumptions differ."
        ),
    }


@router.get("/{experiment_id}/tails")
async def get_tails(experiment_id: str, db: AsyncSession = Depends(get_db)):
    exp = await _load(db, experiment_id)
    return {
        "experiment_id": str(exp.id),
        "tail_capture": (exp.out_of_sample_result or {}).get("tail_capture"),
        "interpretation_note": (
            "Tail slices are computed over a small out-of-sample pool. A low "
            "capture ratio here is directionally consistent with the "
            "tail-loss hypothesis, but the sample is insufficient to "
            "establish replication."
        ),
    }


@router.get("/{experiment_id}/distribution")
async def get_distribution(experiment_id: str, db: AsyncSession = Depends(get_db)):
    exp = await _load(db, experiment_id)
    return {
        "experiment_id": str(exp.id),
        "distributions": (exp.out_of_sample_result or {}).get("distributions"),
    }
