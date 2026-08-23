"""Phase F research API (F19).

Discovery endpoints over persisted research experiments. No endpoint
fabricates a value: an inadequate sample returns INSUFFICIENT_SAMPLE with
the count and the reason.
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
from app.services.research.cohort import freeze_cohort
from app.services.research.config import RESEARCH_VERSION
from app.services.research.dataset_identity import (
    DATASET_IDENTITY_VERSION, check_validity, current_versions,
)
from app.services.wallets.eligibility import (
    MIN_SETTLED_TRADES, evaluate_population, summarise,
)
from app.services.research.runner import ResearchConfig, run_research

router = APIRouter()


class ResearchRequest(BaseModel):
    wallet_addresses: List[str] = Field(default_factory=list)
    n_folds: int = Field(4, ge=1, le=20)
    test_fraction: float = Field(0.2, gt=0, lt=1)
    embargo_hold_multiple: float = Field(1.0, ge=0)
    min_train_observations: int = Field(20, ge=1)
    min_test_observations: int = Field(10, ge=1)
    latency_seconds: float = Field(2.0, ge=0)
    slippage_bps: int = Field(100, ge=0)
    fee_bps: int = Field(30, ge=0)
    initial_capital_sol: float = Field(10.0, gt=0)
    seed: int = 20260816
    span_start: Optional[datetime] = None
    span_end: Optional[datetime] = None


@router.get("/population")
async def get_research_population(
    min_settled_trades: int = Query(MIN_SETTLED_TRADES, ge=1),
    db: AsyncSession = Depends(get_db),
):
    """The current research population, with every exclusion explained.

    This is the authoritative view: the same eligibility service every
    experiment uses. Nothing here is a fabricated zero — a value that has
    not been measured is null or UNKNOWN.
    """
    decisions = await evaluate_population(
        db, min_settled_trades=min_settled_trades
    )
    return {
        "wallets": [d.as_dict() for d in decisions],
        "summary": summarise(decisions),
        "note": (
            "Eligibility is decided by one service shared by every research "
            "subsystem. A wallet is never silently included or excluded."
        ),
    }


@router.get("/population/preview-cohort")
async def preview_cohort(
    min_settled_trades: int = Query(MIN_SETTLED_TRADES, ge=1),
    db: AsyncSession = Depends(get_db),
):
    """Freeze a cohort without running an experiment, to inspect it."""
    cohort = await freeze_cohort(db, min_settled_trades=min_settled_trades)
    return cohort.as_dict()


@router.post(
    "/run",
    dependencies=[Depends(require_execution_token)],
)
async def create_research(
    req: ResearchRequest,
    db: AsyncSession = Depends(get_db),
):
    """Run a full Phase F discovery pass and persist it."""
    return await run_research(db, ResearchConfig(**req.model_dump()))


async def _load(db: AsyncSession, experiment_id: str) -> ResearchExperiment:
    try:
        eid = uuid.UUID(experiment_id)
    except ValueError:
        raise HTTPException(400, "experiment_id must be a UUID")
    exp = (await db.execute(
        select(ResearchExperiment).where(ResearchExperiment.id == eid)
    )).scalar_one_or_none()
    if exp is None:
        raise HTTPException(404, f"Research experiment {experiment_id} not found")
    return exp


async def _validity_for(db: AsyncSession, payload: dict) -> dict:
    """Is this stored result still current evidence? (G2-B Gate F)"""
    from app.services.research.cohort import freeze_cohort

    stored = ((payload.get("cohort") or {}).get("identity")) or None
    stored_key = None
    if stored:
        stored_key = {
            k: stored.get(k) for k in (
                "fingerprint", "identity_version", "reconstruction_version",
                "price_series_version", "intelligence_version",
                "strategy_version", "scoring_version", "risk_version",
                "execution_model", "research_config",
            )
        }

    if not stored_key:
        # No identity at all: the result predates identity tracking. That
        # is decidable without touching the database.
        from app.services.research.dataset_identity import (
            UNKNOWN_IDENTITY, ValidityReport,
        )
        return ValidityReport(
            status=UNKNOWN_IDENTITY,
            reasons=[{
                "field": "dataset_identity",
                "reason": (
                    "This result carries no dataset identity. It predates "
                    "identity tracking and cannot be shown to describe the "
                    "current data."
                ),
            }],
        ).as_dict()

    # Fast path: versions are free to compare and any mismatch is already
    # decisive. Rebuilding the dataset fingerprint means loading every
    # observation, which is far too expensive for a UI read and pointless
    # when a version has already changed.
    if stored_key:
        version_fields = (
            "identity_version", "reconstruction_version",
            "price_series_version", "intelligence_version",
            "strategy_version", "scoring_version", "risk_version",
        )
        live = current_versions()
        live["identity_version"] = DATASET_IDENTITY_VERSION
        mismatched = [
            f for f in version_fields if stored_key.get(f) != live.get(f)
        ]
        if mismatched:
            from app.services.research.dataset_identity import (
                _INVALIDATION_REASONS, STALE, ValidityReport,
            )
            return ValidityReport(
                status=STALE,
                reasons=[{
                    "field": f,
                    "was": stored_key.get(f),
                    "now": live.get(f),
                    "reason": _INVALIDATION_REASONS.get(f, "Value changed."),
                } for f in mismatched],
                stored=stored_key,
                current=live,
            ).as_dict()

    cfg = payload.get("config") or {}
    current = await freeze_cohort(
        db,
        execution_model={
            "latency_seconds": cfg.get("latency_seconds"),
            "slippage_bps": cfg.get("slippage_bps"),
            "fee_bps": cfg.get("fee_bps"),
            "initial_capital_sol": cfg.get("initial_capital_sol"),
        },
        research_config={
            k: cfg.get(k) for k in (
                "n_folds", "test_fraction", "embargo_hold_multiple",
                "min_train_observations", "min_test_observations", "seed",
            )
        },
    )
    from app.services.research.dataset_identity import DatasetIdentity

    report = check_validity(
        stored_key, DatasetIdentity(**current.identity)
    )
    return report.as_dict()


def _section(exp: ResearchExperiment, key: str):
    payload = exp.out_of_sample_result or {}
    if key not in payload:
        raise HTTPException(
            404,
            f"This experiment carries no '{key}' section. It may predate "
            f"the current research version ({RESEARCH_VERSION}).",
        )
    return payload[key]


@router.get("")
async def list_research(
    limit: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
):
    rows = (await db.execute(
        select(ResearchExperiment)
        .where(ResearchExperiment.experiment_key.like("phasef:%"))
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
                "conclusion": r.conclusion,
            }
            for r in rows
        ],
        "total": len(rows),
    }


@router.get("/{experiment_id}")
async def get_research(experiment_id: str, db: AsyncSession = Depends(get_db)):
    exp = await _load(db, experiment_id)
    payload = exp.out_of_sample_result or {}
    return {
        "id": str(exp.id),
        "name": exp.name,
        "hypothesis": exp.hypothesis,
        "created_at": exp.created_at.isoformat() if exp.created_at else None,
        "config": payload.get("config"),
        "dataset": payload.get("dataset"),
        "split_diagnostics": payload.get("split_diagnostics"),
        "folds": payload.get("folds"),
        "data_sufficiency": payload.get("data_sufficiency"),
        "production_scoring_fingerprint": payload.get(
            "production_scoring_fingerprint"
        ),
        "accounting_engine": payload.get("accounting_engine"),
        "conclusion": exp.conclusion,
        # Gate F: a persisted result is only current evidence while its
        # dataset and versions still match. Computed at read time so a
        # result cannot go stale silently between runs.
        "validity": await _validity_for(db, payload),
    }


@router.get("/{experiment_id}/features")
async def get_features(experiment_id: str, db: AsyncSession = Depends(get_db)):
    exp = await _load(db, experiment_id)
    return {
        "experiment_id": str(exp.id),
        "features": _section(exp, "features"),
        "confounds": _section(exp, "confounds"),
        "note": (
            "Every result is computed on out-of-sample test rows with tail "
            "labels fitted on training data only."
        ),
    }


@router.get("/{experiment_id}/tails")
async def get_tails(experiment_id: str, db: AsyncSession = Depends(get_db)):
    exp = await _load(db, experiment_id)
    payload = exp.out_of_sample_result or {}
    return {
        "experiment_id": str(exp.id),
        "folds": payload.get("folds"),
        "tail_profiles": [
            {"feature": f["feature"], "tail_profile": f.get("tail_profile")}
            for f in payload.get("features", [])
        ],
        "note": (
            "Tail thresholds are fitted per fold on training outcomes and "
            "applied unchanged to that fold's test window."
        ),
    }


@router.get("/{experiment_id}/filter-failures")
async def get_filter_failures(
    experiment_id: str, db: AsyncSession = Depends(get_db)
):
    exp = await _load(db, experiment_id)
    return {
        "experiment_id": str(exp.id),
        "filter_failures": _section(exp, "filter_failures"),
        "hypotheses": _section(exp, "hypotheses"),
    }


@router.get("/{experiment_id}/wallet-archetypes")
async def get_archetypes(experiment_id: str, db: AsyncSession = Depends(get_db)):
    exp = await _load(db, experiment_id)
    return {
        "experiment_id": str(exp.id),
        "wallet_archetypes": _section(exp, "wallet_archetypes"),
    }


@router.get("/{experiment_id}/models")
async def get_models(experiment_id: str, db: AsyncSession = Depends(get_db)):
    exp = await _load(db, experiment_id)
    return {
        "experiment_id": str(exp.id),
        "models": _section(exp, "models"),
        "robustness": _section(exp, "robustness"),
        "note": (
            "Every fitted quantity — scaler, coefficients and thresholds — "
            "was computed on training rows only."
        ),
    }


@router.get("/{experiment_id}/report")
async def get_report(experiment_id: str, db: AsyncSession = Depends(get_db)):
    """The twelve F17 questions, answered from persisted results only."""
    exp = await _load(db, experiment_id)
    payload = exp.out_of_sample_result or {}
    from app.services.research.report import build_report

    return {
        "experiment_id": str(exp.id),
        "report": build_report(payload),
    }
