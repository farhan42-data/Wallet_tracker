"""Walk-forward validation runner (E5, E9, E10).

Orchestrates out-of-sample evaluation using the EXISTING engines:

    build_snapshot        point-in-time wallet intelligence (leakage safe)
    StrategyRuntime       the one decision path
    simulate_trade        price discovery
    PortfolioSimulator    the only accounting engine

No production weight or threshold is modified here. This module measures;
it does not tune.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional, List, Dict, Sequence, Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models.transaction import WalletTrade
from app.models.wallet import ResearchExperiment, TrackedWallet
from app.services.intelligence.price_series import build_price_series
from app.services.intelligence.snapshot import build_snapshot, INTELLIGENCE_VERSION
from app.services.replay.backtest_engine import (
    ALL_MODES, MODE_INTELLIGENT, MODE_NAIVE,
    BacktestConfig, _run_portfolio, simulate_trade,
)
from app.services.strategy.runtime import STRATEGY_VERSION
from app.services.research.cohort import freeze_cohort, load_cohort_wallets
from app.services.wallets.provenance import counts_as_evidence
from app.services.validation.splits import (
    Observation, SplitConfig, build_walk_forward_folds, split_wallets_for_holdout,
    is_real_wallet_address,
)
from app.services.validation.statistics import (
    INSUFFICIENT, bootstrap_ci, ev_distribution, overall_verdict,
    probability_superior, tail_capture,
)

logger = get_logger(__name__)

VALIDATION_VERSION = "validation_v1"


@dataclass
class ValidationConfig:
    """Fully captured so a run is reproducible."""

    wallet_addresses: List[str] = field(default_factory=list)
    n_folds: int = 4
    test_fraction: float = 0.2
    embargo_hold_multiple: float = 1.0
    holdout_wallets: List[str] = field(default_factory=list)
    initial_capital_sol: float = 10.0
    latency_seconds: float = 2.0
    slippage_bps: int = 100
    fee_bps: int = 30
    seed: int = 20260816
    min_train_observations: int = 20
    min_test_observations: int = 10
    # Pinned fold geometry. Supplied explicitly to reproduce an existing
    # experiment; when absent the runner pins them from the data ONCE, at
    # the moment of the run, and persists them so a rerun is identical.
    span_start: Optional[datetime] = None
    span_end: Optional[datetime] = None

    def as_dict(self) -> dict:
        return {
            "wallet_addresses": sorted(self.wallet_addresses),
            "n_folds": self.n_folds,
            "test_fraction": self.test_fraction,
            "embargo_hold_multiple": self.embargo_hold_multiple,
            "holdout_wallets": sorted(self.holdout_wallets),
            "initial_capital_sol": self.initial_capital_sol,
            "latency_seconds": self.latency_seconds,
            "slippage_bps": self.slippage_bps,
            "fee_bps": self.fee_bps,
            "seed": self.seed,
            "min_train_observations": self.min_train_observations,
            "min_test_observations": self.min_test_observations,
            "span_start": self.span_start.isoformat() if self.span_start else None,
            "span_end": self.span_end.isoformat() if self.span_end else None,
            "validation_version": VALIDATION_VERSION,
            "strategy_version": STRATEGY_VERSION,
            "intelligence_version": INTELLIGENCE_VERSION,
        }


def _cfg_for(mode: str, vc: ValidationConfig) -> BacktestConfig:
    return BacktestConfig(
        copy_mode=mode,
        latency_seconds=vc.latency_seconds,
        slippage_bps=vc.slippage_bps,
        fee_bps=vc.fee_bps,
        initial_capital_sol=vc.initial_capital_sol,
    )


async def _evaluate(
    db: AsyncSession,
    test_trades: Sequence[WalletTrade],
    history_by_wallet: Dict[uuid.UUID, List[WalletTrade]],
    training_cutoff: datetime,
    mode: str,
    vc: ValidationConfig,
) -> dict:
    """Evaluate one strategy on one fold's test window.

    Wallet intelligence is rebuilt AS OF each trade's entry, from that
    wallet's own prior completed trades only — and additionally clamped to
    the training cutoff, so nothing after the cutoff can inform a decision
    (E5).
    """
    if not test_trades:
        return {"mode": mode, "status": INSUFFICIENT, "reason": "No test trades."}

    tokens = sorted({t.token_address for t in test_trades})
    series_map = await build_price_series(db, tokens)
    cfg = _cfg_for(mode, vc)

    sims = []
    decisions = []
    for t in test_trades:
        history = history_by_wallet.get(t.wallet_id, [])
        # Double guard: as-of the trade, AND never past the training cutoff.
        as_of = min(t.entry_time, training_cutoff) if training_cutoff else t.entry_time
        snapshot = build_snapshot(t.wallet_address, history, as_of=as_of)

        sim = simulate_trade(t, series_map.get(t.token_address), cfg, snapshot)
        sims.append(sim)
        decisions.append({
            "trade_id": str(t.id),
            "wallet": t.wallet_address,
            "score_as_of_timestamp": as_of.isoformat(),
            "training_cutoff": training_cutoff.isoformat() if training_cutoff else None,
            "overall_score": snapshot.overall_score,
            "recent_5": (snapshot.horizon_ladder or {}).get("5"),
            "recent_10": (snapshot.horizon_ladder or {}).get("10"),
            "recent_15": (snapshot.horizon_ladder or {}).get("15"),
            "recent_25": (snapshot.horizon_ladder or {}).get("25"),
            "recent_50": (snapshot.horizon_ladder or {}).get("50"),
            "all_time": (snapshot.horizon_ladder or {}).get("all"),
            "confidence": snapshot.long_term_confidence,
            "trend": snapshot.trend,
            "decision": sim.decision,
        })

    # The only accounting engine (E9).
    portfolio = _run_portfolio(sims, cfg)
    pm = portfolio.metrics()

    settled = [s for s in sims if s.replica_pnl_sol is not None]
    returns = [s.replica_return_pct for s in settled if s.replica_return_pct is not None]
    pnls = {
        f"{s.token_address}:{s.source_entry_time.isoformat()}": s.replica_pnl_sol
        for s in settled
    }
    copied_ids = [
        f"{s.token_address}:{s.source_entry_time.isoformat()}"
        for s in sims if s.decision == "COPY" and s.replica_pnl_sol is not None
    ]

    copied_count = sum(1 for s in sims if s.decision == "COPY")

    # A strategy that took no position has NO return — it does not have a
    # return of zero. Reporting 0.0% would fabricate a flat result and make
    # a do-nothing filter look like it broke even against losing baselines.
    if copied_count == 0:
        return {
            "mode": mode,
            "status": "NO_TRADES",
            "reason": (
                f"The strategy declined all {len(test_trades)} test "
                f"opportunities in this fold, so it has no out-of-sample "
                f"return. This is abstention, not break-even."
            ),
            "test_trades": len(test_trades),
            "copied": 0,
            "funded": 0,
            "oos_return_pct": None,
            "oos_pnl_sol": None,
            "win_rate": None,
            "profit_factor": None,
            "expectancy_pct": None,
            "max_drawdown_pct": None,
            "fees_sol": None,
            "returns": [],
            "pnl_by_opportunity": {},
            "copied_opportunity_ids": [],
            "decisions": decisions,
            "engine": "PORTFOLIO_SIMULATOR",
        }

    return {
        "mode": mode,
        "status": "OK",
        "test_trades": len(test_trades),
        "copied": copied_count,
        "funded": pm["closed_positions"],
        "oos_return_pct": pm["total_return_pct"],
        "oos_pnl_sol": pm["realized_pnl_sol"],
        "win_rate": pm["win_rate"],
        "profit_factor": pm["profit_factor"],
        "expectancy_pct": pm["expectancy_pct"],
        "max_drawdown_pct": pm["max_drawdown_pct"],
        "fees_sol": pm["fees_sol"],
        "rejected_entries": pm["rejected_entries"],
        "returns": returns,
        "pnl_by_opportunity": pnls,
        "copied_opportunity_ids": copied_ids,
        "decisions": decisions,
        "engine": "PORTFOLIO_SIMULATOR",
    }


async def _run_wallet_holdout(
    db: AsyncSession,
    wallets: Sequence[Any],
    history_by_wallet: Dict[uuid.UUID, List[WalletTrade]],
    vc: ValidationConfig,
) -> dict:
    """Cross-wallet generalisation (E4) — executed, or declared untestable.

    Each rotation withholds a wallet entirely, evaluates the strategy on
    that wallet's trades, and derives every input from the held-out
    wallet's OWN prior history, point-in-time. The held-out wallet never
    contributes to anything shared across rotations.

    Note on what this can and cannot show: the current scoring system is
    RULE-BASED — no parameter is fitted from the training wallets. So this
    measures whether a fixed rule transfers to wallets it has not been
    inspected on. It is not a test of fitted-parameter generalisation,
    because there are no fitted parameters yet. If thresholds are ever
    optimised, they must be learned inside the training wallets only, and
    this rotation becomes the test of that.
    """
    eligible = []
    ineligible = []
    synthetic = []
    for w in wallets:
        # Seeded test fixtures are not evidence. Provenance is the
        # authority, so an explicitly-marked fixture is excluded even when
        # its address is structurally valid (G1 §4).
        if not counts_as_evidence(w.address, getattr(w, "wallet_type", None)):
            synthetic.append(w.address)
            continue
        settled = [
            t for t in history_by_wallet.get(w.id, [])
            if t.entry_time and t.exit_time
        ]
        if len(settled) >= vc.min_test_observations:
            eligible.append(w)
        else:
            ineligible.append({
                "wallet": w.address,
                "settled_trades": len(settled),
                "required": vc.min_test_observations,
            })

    # Cross-wallet validation needs at least one wallet to train the
    # information set on AND a different one to be held out.
    if len(eligible) < 2:
        return {
            "status": "NOT_TESTABLE",
            "executed_rotations": 0,
            "reason": (
                f"Cross-wallet validation requires at least 2 wallets with "
                f"{vc.min_test_observations}+ settled trades; "
                f"{len(eligible)} qualify out of {len(wallets)} tracked. "
                f"A holdout result cannot be produced from a single wallet "
                f"and none is fabricated."
            ),
            "eligible_wallets": sorted(w.address for w in eligible),
            "ineligible_wallets": ineligible,
            "excluded_synthetic_wallets": sorted(synthetic),
            "rotations": [],
        }

    addresses = sorted(w.address for w in eligible)
    rotations = split_wallets_for_holdout(addresses)
    by_address = {w.address: w for w in eligible}

    executed = []
    for train_w, hold_w in rotations:
        held = hold_w[0]
        wallet = by_address[held]
        test_trades = [
            t for t in history_by_wallet.get(wallet.id, [])
            if t.entry_time and t.exit_time
        ]
        if not test_trades:
            continue

        # The cutoff is the held-out wallet's own first trade: nothing
        # from its future informs the evaluation, and the training
        # wallets contribute no fitted quantity.
        cutoff = min(t.entry_time for t in test_trades)
        strategies = {}
        for mode in (MODE_NAIVE, MODE_INTELLIGENT):
            res = await _evaluate(
                db, test_trades, history_by_wallet, cutoff, mode, vc
            )
            strategies[mode] = {
                k: v for k, v in res.items()
                if k not in ("returns", "pnl_by_opportunity",
                             "copied_opportunity_ids", "decisions")
            }
        executed.append({
            "train_wallets": train_w,
            "holdout_wallet": held,
            "test_trades": len(test_trades),
            "strategies": strategies,
        })

    return {
        "status": "EXECUTED" if executed else "NOT_TESTABLE",
        "executed_rotations": len(executed),
        "reason": (
            f"{len(executed)} rotation(s) executed over {len(addresses)} "
            f"eligible wallets."
            if executed else
            "No rotation produced evaluable trades."
        ),
        "eligible_wallets": addresses,
        "ineligible_wallets": ineligible,
        "excluded_synthetic_wallets": sorted(synthetic),
        "scoring_note": (
            "Scoring is rule-based; no parameter is fitted from the "
            "training wallets. This measures transfer of a fixed rule, "
            "not fitted-parameter generalisation."
        ),
        "rotations": executed,
    }


async def run_walk_forward(
    db: AsyncSession,
    vc: ValidationConfig,
) -> dict:
    """Full Phase E validation run. Measurement only — nothing is tuned."""
    experiment_id = uuid.uuid4()
    started = datetime.now(timezone.utc)

    # ── Frozen cohort (G2 §6) ───────────────────────────────────────
    # Previously this loaded every TrackedWallet row unfiltered, so seeded
    # fixtures entered the walk-forward folds: Phase E ran on 350
    # observations where the provenance-filtered research pass saw 290 —
    # a 60-trade gap that was exactly two fixture wallets. The population
    # is now decided once, by the authoritative eligibility service, and
    # frozen for the life of the experiment.
    cohort = await freeze_cohort(
        db,
        addresses=vc.wallet_addresses or None,
        # Execution assumptions are part of dataset identity: change the
        # latency or slippage and every outcome differs (Gate F).
        execution_model={
            "latency_seconds": vc.latency_seconds,
            "slippage_bps": vc.slippage_bps,
            "fee_bps": vc.fee_bps,
            "initial_capital_sol": vc.initial_capital_sol,
        },
        research_config={
            "n_folds": vc.n_folds,
            "test_fraction": vc.test_fraction,
            "embargo_hold_multiple": vc.embargo_hold_multiple,
            "min_train_observations": vc.min_train_observations,
            "min_test_observations": vc.min_test_observations,
            "seed": vc.seed,
        },
    )
    wallets = await load_cohort_wallets(db, cohort)

    if not wallets:
        return {
            "experiment_id": str(experiment_id),
            "status": INSUFFICIENT,
            "reason": (
                "No wallet is eligible for research. See the cohort manifest "
                "for the exclusion reason of every candidate."
            ),
            "cohort": cohort.as_dict(),
            "config": vc.as_dict(),
        }

    history_by_wallet: Dict[uuid.UUID, List[WalletTrade]] = {}
    all_trades: List[WalletTrade] = []
    for w in wallets:
        rows = list((await db.execute(
            select(WalletTrade)
            .where(WalletTrade.wallet_id == w.id)
            .order_by(WalletTrade.entry_time.asc())
        )).scalars().all())
        history_by_wallet[w.id] = rows
        all_trades.extend(rows)

    trade_by_id = {str(t.id): t for t in all_trades}
    observations = [
        Observation(
            trade_id=str(t.id),
            wallet_address=t.wallet_address,
            entry_time=t.entry_time,
            exit_time=t.exit_time,
            token_address=t.token_address,
        )
        for t in all_trades if t.entry_time
    ]

    # ── Pin the geometry (E1) ───────────────────────────────────────
    # An experiment's fold boundaries are fixed at creation and persisted.
    # Ingesting more history later must not silently redraw the folds of a
    # run that has already been reported. Reruns pass the same span back in
    # and get byte-identical folds.
    if observations:
        span_start = vc.span_start or min(o.entry_time for o in observations)
        span_end = vc.span_end or max(
            (o.exit_time or o.entry_time) for o in observations
        )
    else:
        span_start, span_end = vc.span_start, vc.span_end
    vc.span_start, vc.span_end = span_start, span_end

    split_cfg = SplitConfig(
        n_folds=vc.n_folds,
        test_fraction=vc.test_fraction,
        embargo_hold_multiple=vc.embargo_hold_multiple,
        holdout_wallets=vc.holdout_wallets,
        min_train_observations=vc.min_train_observations,
        min_test_observations=vc.min_test_observations,
        span_start=span_start,
        span_end=span_end,
    )
    folds, diagnostics = build_walk_forward_folds(observations, split_cfg)

    fold_results: List[dict] = []
    naive_returns: List[float] = []
    intel_returns: List[float] = []
    baseline_pnls: Dict[str, float] = {}
    intel_copied: List[str] = []

    for fold in folds:
        usable = (
            len(fold.train_ids) >= vc.min_train_observations
            and len(fold.test_ids) >= vc.min_test_observations
        )
        entry = {
            **fold.as_dict(),
            "usable": usable,
            "unusable_reason": None if usable else (
                f"train={len(fold.train_ids)} (need {vc.min_train_observations}), "
                f"test={len(fold.test_ids)} (need {vc.min_test_observations})"
            ),
            "strategies": {},
        }

        if usable:
            test_trades = [trade_by_id[i] for i in fold.test_ids if i in trade_by_id]
            for mode in ALL_MODES:
                res = await _evaluate(
                    db, test_trades, history_by_wallet, fold.train_end, mode, vc
                )
                # Keep the payload small; detail lives in the fold endpoint.
                entry["strategies"][mode] = {
                    k: v for k, v in res.items()
                    if k not in ("returns", "pnl_by_opportunity",
                                 "copied_opportunity_ids", "decisions")
                }
                if mode == MODE_NAIVE and res.get("status") == "OK":
                    naive_returns.extend(res["returns"])
                    baseline_pnls.update(res["pnl_by_opportunity"])
                    entry["oos_return_pct"] = res["oos_return_pct"]
                if mode == MODE_INTELLIGENT and res.get("status") == "OK":
                    intel_returns.extend(res["returns"])
                    intel_copied.extend(res["copied_opportunity_ids"])
                    entry["sample_decisions"] = res["decisions"][:5]

        fold_results.append(entry)

    # ── Aggregate statistics (E6, E7, E8) ───────────────────────────
    distributions = {
        "naive_delayed": ev_distribution(naive_returns),
        "intelligent": ev_distribution(intel_returns),
    }
    tails = tail_capture(baseline_pnls, intel_copied)
    comparison = probability_superior(intel_returns, naive_returns, seed=vc.seed)
    verdict = overall_verdict(fold_results, comparison)

    # ── Wallet holdout — executed, or honestly declared untestable (E4) ──
    addresses = sorted({w.address for w in wallets})
    holdout = await _run_wallet_holdout(
        db, wallets, history_by_wallet, vc
    )

    result = {
        "experiment_id": str(experiment_id),
        "status": "OK" if folds else INSUFFICIENT,
        "started_at": started.isoformat(),
        "finished_at": datetime.now(timezone.utc).isoformat(),
        "config": vc.as_dict(),
        "cohort": cohort.as_dict(),
        "diagnostics": diagnostics,
        "folds": fold_results,
        "distributions": distributions,
        "tail_capture": tails,
        "comparison": comparison,
        "verdict": verdict,
        "bootstrap": {
            "naive_delayed": bootstrap_ci(naive_returns, seed=vc.seed),
            "intelligent": bootstrap_ci(intel_returns, seed=vc.seed),
        },
        "wallet_holdout": holdout,
        "accounting_engine": "PORTFOLIO_SIMULATOR",
        "note": (
            "Measurement only. No production scoring weight or filter "
            "threshold was modified by this run."
        ),
    }

    # ── Persist for reproducibility ─────────────────────────────────
    db.add(ResearchExperiment(
        id=experiment_id,
        experiment_key=f"walkforward:{VALIDATION_VERSION}",
        name=f"Walk-forward {started:%Y-%m-%d %H:%M}",
        hypothesis=(
            "The intelligent wallet filter improves risk-adjusted return "
            "out-of-sample relative to naive delayed copying."
        ),
        wallet_cohort=addresses,
        date_range_start=min((o.entry_time for o in observations), default=None),
        date_range_end=max(
            (o.exit_time or o.entry_time for o in observations), default=None
        ),
        features=["overall_score", "recent_form", "trend", "confidence"],
        scoring_weights=vc.as_dict(),
        strategy_version=STRATEGY_VERSION,
        execution_assumptions={
            "latency_seconds": vc.latency_seconds,
            "slippage_bps": vc.slippage_bps,
            "fee_bps": vc.fee_bps,
        },
        out_of_sample_result={
            "verdict": verdict,
            "comparison": comparison,
            "distributions": distributions,
            "tail_capture": tails,
            "folds": [
                {k: v for k, v in f.items() if k != "exclusions"}
                for f in fold_results
            ],
            "diagnostics": diagnostics,
            "cohort": cohort.as_dict(),
            "wallet_holdout": holdout,
            "bootstrap": result["bootstrap"],
        },
        conclusion=verdict.get("reason"),
    ))
    await db.flush()

    logger.info(
        "Walk-forward complete",
        experiment=str(experiment_id),
        folds=len(folds),
        verdict=verdict.get("verdict"),
    )
    return result
