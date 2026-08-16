"""Phase F research orchestration (F17, F18, F21).

Reuses the Phase E split machinery so the folds, purging and embargo are
the ones already proven leakage-free — Phase F does not invent a second
notion of out-of-sample.

The run is reproducible: same configuration and same data produce the same
result, and the production scoring configuration is fingerprinted before
and after to prove nothing was mutated (F16).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Optional, List, Dict, Sequence, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models.transaction import WalletTrade
from app.models.wallet import ResearchExperiment, TrackedWallet
from app.services.intelligence.price_series import build_price_series
from app.services.intelligence.snapshot import INTELLIGENCE_VERSION
from app.services.replay.backtest_engine import (
    BacktestConfig, MODE_INTELLIGENT, simulate_trade,
)
from app.services.strategy.runtime import STRATEGY_VERSION
from app.services.validation.splits import (
    SplitConfig, build_walk_forward_folds, is_real_wallet_address,
    Observation as SplitObservation,
)
from app.services.research.cohort import freeze_cohort, load_cohort_wallets
from app.services.wallets.provenance import counts_as_evidence
from app.services.research.analysis import (
    bucket_analysis, mutual_information, spearman, tail_profile,
)
from app.services.research.archetypes import derive_archetypes
from app.services.research.confounds import run_confound_analysis
from app.services.research.config import (
    FeatureSpec, RESEARCH_SCORING_CONFIG, RESEARCH_SEED, RESEARCH_VERSION,
    assert_production_untouched, production_fingerprint,
)
from app.services.research.diagnosis import (
    classify_rejections, test_filter_hurt_hypotheses,
)
from app.services.research.features import (
    FEATURE_CATALOG, NUMERIC_FEATURES, build_observations,
)
from app.services.research.models import (
    constant_baseline, logistic_tail_classifier, ridge_regression,
    score_threshold_model,
)
from app.services.research.targets import (
    TargetConfig, apply_tail_labels, build_executable_targets,
    fit_tail_thresholds,
)

logger = get_logger(__name__)

INSUFFICIENT = "INSUFFICIENT_SAMPLE"

# Features carried into the models. Kept short on purpose: with a few
# hundred observations, a wide model fits noise.
MODEL_FEATURES = [
    "overall_score",
    "recent_form",
    "confidence",
    "prior_win_rate",
    "prior_median_return_pct",
    "trades_per_day",
]

# Features examined univariately in the report.
HEADLINE_FEATURES = [
    "overall_score", "long_term_skill", "recent_form",
    "recent_5", "recent_10", "recent_15", "recent_25", "recent_50",
    "confidence", "closed_ratio", "survivorship_penalty",
    "completed_trade_count", "prior_win_rate", "prior_expectancy_pct",
    "prior_median_return_pct", "prior_mean_return_pct",
    "prior_profit_factor", "prior_max_drawdown_pct",
    "prior_return_stdev_pct", "prior_tail_contribution_pct",
    "prior_median_hold_seconds", "prior_median_position_sol",
    "position_size_percentile", "trades_per_day", "trades_last_7d",
    "token_concentration_pct", "prior_trades_same_token",
    "source_position_sol", "seconds_since_previous_trade",
    "trade_sequence_number", "liquidity_at_entry",
]


@dataclass
class ResearchConfig:
    """Fully captured so a run is reproducible (F21)."""

    wallet_addresses: List[str] = field(default_factory=list)
    n_folds: int = 4
    test_fraction: float = 0.2
    embargo_hold_multiple: float = 1.0
    min_train_observations: int = 20
    min_test_observations: int = 10
    latency_seconds: float = 2.0
    slippage_bps: int = 100
    fee_bps: int = 30
    initial_capital_sol: float = 10.0
    seed: int = RESEARCH_SEED
    # Robustness sweep (F15).
    robustness_latencies: List[float] = field(
        default_factory=lambda: [0.5, 2.0, 5.0]
    )
    robustness_slippage_bps: List[int] = field(
        default_factory=lambda: [50, 100, 300]
    )
    span_start: Optional[datetime] = None
    span_end: Optional[datetime] = None

    def as_dict(self) -> dict:
        d = asdict(self)
        d["span_start"] = self.span_start.isoformat() if self.span_start else None
        d["span_end"] = self.span_end.isoformat() if self.span_end else None
        d["wallet_addresses"] = sorted(self.wallet_addresses)
        d["research_version"] = RESEARCH_VERSION
        d["strategy_version"] = STRATEGY_VERSION
        d["intelligence_version"] = INTELLIGENCE_VERSION
        d["research_scoring_config"] = RESEARCH_SCORING_CONFIG.as_dict()
        return d


def _target_cfg(rc: ResearchConfig) -> TargetConfig:
    return TargetConfig(
        latency_seconds=rc.latency_seconds,
        slippage_bps=rc.slippage_bps,
        fee_bps=rc.fee_bps,
        initial_capital_sol=rc.initial_capital_sol,
    )


def _filter_decisions(
    trades: Sequence[WalletTrade],
    series_map: Dict[str, Any],
    rc: ResearchConfig,
    snapshots_by_id: Dict[str, Any],
) -> Dict[str, bool]:
    """What the CURRENT production filter decides for each opportunity.

    Recorded so the failure analysis can ask what those rejections cost.
    The filter is only observed here — never modified.
    """
    cfg = BacktestConfig(
        copy_mode=MODE_INTELLIGENT,
        latency_seconds=rc.latency_seconds,
        slippage_bps=rc.slippage_bps,
        fee_bps=rc.fee_bps,
        initial_capital_sol=rc.initial_capital_sol,
    )
    out: Dict[str, bool] = {}
    for t in trades:
        sim = simulate_trade(
            t, series_map.get(t.token_address), cfg, snapshots_by_id.get(str(t.id))
        )
        out[str(t.id)] = sim.decision == "COPY"
    return out


async def run_research(db: AsyncSession, rc: ResearchConfig) -> dict:
    """Full Phase F discovery pass. Measurement only."""
    experiment_id = uuid.uuid4()
    started = datetime.now(timezone.utc)
    prod_before = production_fingerprint()

    # ── Frozen cohort (G2 §6) ───────────────────────────────────────
    # The population is decided once by the authoritative eligibility
    # service and frozen, so a wallet added or re-ingested mid-experiment
    # cannot change the result.
    cohort = await freeze_cohort(
        db,
        addresses=rc.wallet_addresses or None,
        execution_model={
            "latency_seconds": rc.latency_seconds,
            "slippage_bps": rc.slippage_bps,
            "fee_bps": rc.fee_bps,
            "initial_capital_sol": rc.initial_capital_sol,
        },
        research_config={
            "n_folds": rc.n_folds,
            "test_fraction": rc.test_fraction,
            "embargo_hold_multiple": rc.embargo_hold_multiple,
            "min_train_observations": rc.min_train_observations,
            "min_test_observations": rc.min_test_observations,
            "seed": rc.seed,
        },
    )
    real = await load_cohort_wallets(db, cohort)
    synthetic = sorted(
        e["wallet_address"] for e in cohort.excluded
        if e["reason"] == "TEST_FIXTURE"
    )
    if not real:
        return {
            "experiment_id": str(experiment_id),
            "status": INSUFFICIENT,
            "reason": (
                "No wallet is eligible for research. Every candidate and its "
                "exclusion reason is listed in the cohort manifest."
            ),
            "excluded_synthetic_wallets": synthetic,
            "cohort": cohort.as_dict(),
            "config": rc.as_dict(),
        }

    history_by_wallet: Dict[uuid.UUID, List[WalletTrade]] = {}
    all_trades: List[WalletTrade] = []
    for w in real:
        rows = list((await db.execute(
            select(WalletTrade)
            .where(WalletTrade.wallet_id == w.id)
            .order_by(WalletTrade.entry_time.asc())
        )).scalars().all())
        history_by_wallet[w.id] = rows
        all_trades.extend(rows)

    trades = [t for t in all_trades if t.entry_time]
    if not trades:
        return {
            "experiment_id": str(experiment_id),
            "status": INSUFFICIENT,
            "reason": "No trades with an entry time.",
            "config": rc.as_dict(),
        }

    # ── F1/F2: point-in-time features ───────────────────────────────
    observations = build_observations(trades, history_by_wallet)
    obs_by_id = {o.observation_id: o for o in observations}

    # ── F3: executable targets from the single accounting engine ────
    tokens = sorted({t.token_address for t in trades})
    series_map = await build_price_series(db, tokens)
    targets = build_executable_targets(trades, series_map, _target_cfg(rc))
    for oid, tgt in targets.items():
        if oid in obs_by_id:
            obs_by_id[oid].target.update(tgt)

    # What the current filter decides (diagnosis input only).
    from app.services.intelligence.snapshot import build_snapshot
    snapshots = {
        str(t.id): build_snapshot(
            t.wallet_address,
            [h for h in history_by_wallet.get(t.wallet_id, [])
             if h.entry_time and h.entry_time < t.entry_time],
            as_of=t.entry_time,
        )
        for t in trades
    }
    decisions = _filter_decisions(trades, series_map, rc, snapshots)

    # ── Folds from the Phase E machinery ────────────────────────────
    span_start = rc.span_start or min(o.entry_time for o in observations)
    span_end = rc.span_end or max(
        (o.source_exit_time or o.entry_time) for o in observations
    )
    rc.span_start, rc.span_end = span_start, span_end

    split_obs = [
        SplitObservation(
            trade_id=o.observation_id,
            wallet_address=o.wallet_address,
            entry_time=o.entry_time,
            exit_time=o.source_exit_time,
            token_address=o.token_mint,
        )
        for o in observations
    ]
    folds, split_diag = build_walk_forward_folds(
        split_obs,
        SplitConfig(
            n_folds=rc.n_folds,
            test_fraction=rc.test_fraction,
            embargo_hold_multiple=rc.embargo_hold_multiple,
            min_train_observations=rc.min_train_observations,
            min_test_observations=rc.min_test_observations,
            span_start=span_start,
            span_end=span_end,
        ),
    )

    def row_of(oid: str) -> Optional[dict]:
        o = obs_by_id.get(oid)
        if o is None:
            return None
        return {
            "observation_id": o.observation_id,
            "wallet_address": o.wallet_address,
            "entry_time": o.entry_time.isoformat(),
            "features": o.features,
            "target": dict(o.target),
            "copied": decisions.get(oid, False),
        }

    # ── F4: tail labels fitted per fold on TRAIN only ───────────────
    fold_reports: List[dict] = []
    labelled_test_rows: List[dict] = []
    model_results: List[dict] = []

    for fold in folds:
        train_rows = [r for r in (row_of(i) for i in fold.train_ids) if r]
        test_rows = [r for r in (row_of(i) for i in fold.test_ids) if r]

        train_returns = [
            r["target"].get("executable_return_pct") for r in train_rows
        ]
        thresholds = fit_tail_thresholds(
            [v for v in train_returns if v is not None],
            RESEARCH_SCORING_CONFIG.tail_percentiles,
        )
        for r in test_rows:
            r["target"].update(
                apply_tail_labels(
                    r["target"].get("executable_return_pct"), thresholds
                )
            )
        # Training rows get labels too, but from their OWN distribution,
        # so a model can be fitted without seeing test outcomes.
        for r in train_rows:
            r["target"].update(
                apply_tail_labels(
                    r["target"].get("executable_return_pct"), thresholds
                )
            )

        labelled_test_rows.extend(test_rows)

        ytr = [
            r["target"]["executable_return_pct"] for r in train_rows
            if r["target"].get("executable_return_pct") is not None
        ]
        yte = [
            r["target"]["executable_return_pct"] for r in test_rows
            if r["target"].get("executable_return_pct") is not None
        ]

        fold_models = {
            "constant_baseline": constant_baseline(ytr, yte),
            "score_threshold": score_threshold_model(train_rows, test_rows),
            "ridge_regression": ridge_regression(
                train_rows, test_rows, MODEL_FEATURES
            ),
            "logistic_tail_classifier": logistic_tail_classifier(
                train_rows, test_rows, MODEL_FEATURES
            ),
        }
        model_results.append({"fold": fold.index, "models": fold_models})

        fold_reports.append({
            "fold": fold.index,
            "train_n": len(train_rows),
            "test_n": len(test_rows),
            "train_end": fold.train_end.isoformat(),
            "test_start": fold.test_start.isoformat(),
            "test_end": fold.test_end.isoformat(),
            "embargo_seconds": fold.embargo_seconds,
            "tail_thresholds": thresholds.as_dict(),
            "test_tail_counts": {
                k: sum(1 for r in test_rows if r["target"].get(k))
                for k in ("is_top_1pct", "is_top_5pct",
                          "is_top_10pct", "is_top_20pct")
            },
        })

    # ── F5/F6/F7: analysis on OOS-labelled test rows ────────────────
    features_report = []
    for feat in HEADLINE_FEATURES:
        xs = [r["features"].get(feat) for r in labelled_test_rows]
        ys = [
            r["target"].get("executable_return_pct")
            for r in labelled_test_rows
        ]
        features_report.append({
            "feature": feat,
            "availability": next(
                (f.availability for f in FEATURE_CATALOG if f.name == feat),
                "AVAILABLE",
            ),
            "spearman": spearman(xs, ys, seed=rc.seed),
            "mutual_information": mutual_information(xs, ys),
            "buckets": bucket_analysis(labelled_test_rows, feat),
            "tail_profile": tail_profile(labelled_test_rows, feat),
            "oos_status": "OUT_OF_SAMPLE",
        })

    # ── Confound check: is a pooled correlation real? ───────────────
    confounds = run_confound_analysis(
        labelled_test_rows, features_report, seed=rc.seed
    )

    # ── F9/F10: filter diagnosis ────────────────────────────────────
    rejection = classify_rejections(labelled_test_rows)
    hypotheses = test_filter_hurt_hypotheses(labelled_test_rows)

    # ── F8: archetypes ──────────────────────────────────────────────
    archetypes = derive_archetypes(labelled_test_rows)

    # ── F15: robustness across execution assumptions ────────────────
    robustness = await _robustness(db, trades, series_map, rc)

    # ── F18: data sufficiency, stated plainly ───────────────────────
    sufficiency = _data_sufficiency(labelled_test_rows, folds)

    prod_after = assert_production_untouched(prod_before)

    result = {
        "experiment_id": str(experiment_id),
        "status": "OK" if folds else INSUFFICIENT,
        "started_at": started.isoformat(),
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "config": rc.as_dict(),
        "cohort": cohort.as_dict(),
        "dataset": {
            "observations": len(observations),
            "wallets": sorted(w.address for w in real),
            "excluded_synthetic_wallets": synthetic,
            "date_range_start": span_start.isoformat(),
            "date_range_end": span_end.isoformat(),
            "funded_observations": sum(
                1 for o in observations if o.target.get("funded")
            ),
            "settled_observations": sum(
                1 for o in observations
                if o.target.get("executable_return_pct") is not None
            ),
            "feature_catalog": [f.as_dict() for f in FEATURE_CATALOG],
            "unavailable_features": [
                f.name for f in FEATURE_CATALOG if f.availability == "UNAVAILABLE"
            ],
        },
        "split_diagnostics": split_diag,
        "folds": fold_reports,
        "features": features_report,
        "confounds": confounds,
        "filter_failures": rejection,
        "hypotheses": hypotheses,
        "wallet_archetypes": archetypes,
        "models": model_results,
        "robustness": robustness,
        "data_sufficiency": sufficiency,
        "production_scoring_fingerprint": {
            "before": prod_before,
            "after": prod_after,
            "unchanged": prod_before == prod_after,
        },
        "accounting_engine": "PORTFOLIO_SIMULATOR",
        "note": (
            "Discovery only. No production weight, threshold, risk limit or "
            "execution path was modified by this run."
        ),
    }

    db.add(ResearchExperiment(
        id=experiment_id,
        experiment_key=f"phasef:{RESEARCH_VERSION}",
        name=f"Tail research {started:%Y-%m-%d %H:%M}",
        hypothesis=(
            "Wallet, trade and execution characteristics observable before "
            "entry predict executable copy-trading outcome and tail "
            "membership."
        ),
        wallet_cohort=sorted(w.address for w in real),
        date_range_start=span_start,
        date_range_end=span_end,
        features=list(HEADLINE_FEATURES),
        scoring_weights=rc.as_dict(),
        strategy_version=STRATEGY_VERSION,
        execution_assumptions=_target_cfg(rc).as_dict(),
        out_of_sample_result=result,
        conclusion=sufficiency.get("headline"),
    ))
    await db.flush()

    logger.info(
        "Phase F research complete",
        experiment=str(experiment_id),
        observations=len(observations),
        test_rows=len(labelled_test_rows),
    )
    return result


async def _robustness(
    db: AsyncSession,
    trades: Sequence[WalletTrade],
    series_map: Dict[str, Any],
    rc: ResearchConfig,
) -> dict:
    """Does anything survive different execution assumptions? (F15)"""
    sweeps = []
    for lat in rc.robustness_latencies:
        for slip in rc.robustness_slippage_bps:
            cfg = TargetConfig(
                latency_seconds=lat,
                slippage_bps=slip,
                fee_bps=rc.fee_bps,
                initial_capital_sol=rc.initial_capital_sol,
            )
            tgt = build_executable_targets(trades, series_map, cfg)
            rets = [
                v["executable_return_pct"] for v in tgt.values()
                if v.get("executable_return_pct") is not None
            ]
            pnls = [
                v["executable_pnl_sol"] for v in tgt.values()
                if v.get("executable_pnl_sol") is not None
            ]
            sweeps.append({
                "assumptions": cfg.as_dict(),
                "label": cfg.label(),
                "settled": len(rets),
                "mean_return_pct": (
                    round(sum(rets) / len(rets), 4) if rets else None
                ),
                "total_pnl_sol": round(sum(pnls), 6) if pnls else None,
                "positive_share_pct": (
                    round(sum(1 for r in rets if r > 0) / len(rets) * 100.0, 2)
                    if rets else None
                ),
            })

    valid = [s for s in sweeps if s["total_pnl_sol"] is not None]
    signs = {s["total_pnl_sol"] > 0 for s in valid}
    return {
        "status": "OK" if valid else INSUFFICIENT,
        "sweeps": sweeps,
        "sign_stable": len(signs) == 1,
        "interpretation": (
            "sign_stable is true when total P&L keeps the same sign across "
            "every latency and slippage assumption tested. A finding that "
            "flips sign is an artefact of one assumption, not an edge."
        ),
    }


def _data_sufficiency(rows: Sequence[dict], folds: Sequence[Any]) -> dict:
    """State plainly whether there is enough data to conclude (F18)."""
    settled = [
        r for r in rows
        if r["target"].get("executable_return_pct") is not None
    ]
    tails = sum(1 for r in settled if r["target"].get("is_top_10pct"))

    # A rough requirement: to estimate a top-decile effect you want on the
    # order of 30 tail events, i.e. ~300 settled out-of-sample outcomes.
    required = 300
    enough = len(settled) >= required

    return {
        "status": "OK",
        "current_settled_oos_observations": len(settled),
        "current_tail_observations": tails,
        "required_sample_estimate": required,
        "sufficient_to_optimise_production_filter": enough,
        "headline": (
            f"{len(settled)} settled out-of-sample observations and {tails} "
            f"top-decile events. "
            + (
                "Sufficient to begin filter optimisation."
                if enough else
                f"Approximately {required} settled out-of-sample observations "
                f"(~30 tail events) are needed before optimising the "
                f"production filter. Not sufficient."
            )
        ),
        "confidence_limitation": (
            "Fat-tailed outcomes make small samples especially misleading: "
            "a single extreme trade can dominate every aggregate. Findings "
            "below the required sample are directional at best."
        ),
        "usable_folds": len(folds),
    }
