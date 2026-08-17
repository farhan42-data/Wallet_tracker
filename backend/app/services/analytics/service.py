"""Analytics service (Phase D).

**Analytics READS the truth. It never invents or recomputes a portfolio.**

    PortfolioSimulator → persisted BacktestMetrics / PaperPosition
                       → this service
                       → API → UI

Every metric here is derived from persisted records. When a metric cannot
be computed, this returns `None` together with `data_available: false` and
an `unavailable_reason` — never a fabricated zero.
"""

from __future__ import annotations

import statistics
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict, Any, Sequence

from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.backtest import BacktestRun, BacktestTrade, BacktestMetrics
from app.models.decision import Signal, Decision, RiskEvent
from app.models.position import PaperOrder, PaperPosition
from app.models.wallet import TrackedWallet, WalletMetrics, WalletScoreSnapshot

# Tenant scope comes from the shared context, not a local constant
# (G2-B Gate J). Kept as a module alias only for backward compatibility
# with callers that have not been migrated; new code must take a ctx.
from app.services.scope import (
    SINGLE_TENANT_USER_ID, TenantContext, admissible_wallets, scope_note,
    wallet_filters,
)

DEFAULT_USER_ID = SINGLE_TENANT_USER_ID


def _no_data(reason: str, **extra) -> dict:
    """A uniform 'we genuinely have nothing' response (§18, Rule 4)."""
    return {"data_available": False, "unavailable_reason": reason, **extra}


def _pct(part: int, whole: int) -> Optional[float]:
    return round(part / whole * 100.0, 4) if whole else None


def _percentile(values: Sequence[float], p: float) -> Optional[float]:
    """Nearest-rank percentile. None when there is nothing to rank."""
    vals = sorted(v for v in values if v is not None)
    if not vals:
        return None
    k = max(0, min(len(vals) - 1, int(round(p / 100.0 * (len(vals) - 1)))))
    return round(vals[k], 4)


# ── Paper portfolio ─────────────────────────────────────────────────


async def paper_overview(
    db: AsyncSession,
    starting_capital_sol: float = 10.0,
    ctx: Optional[TenantContext] = None,
) -> dict:
    """Live paper-trading portfolio, from persisted positions (§5)."""
    positions = (await db.execute(
        select(PaperPosition).where(PaperPosition.user_id == (
            ctx or TenantContext.single_tenant()
        ).user_id)
    )).scalars().all()

    if not positions:
        return _no_data(
            "No paper positions exist yet. Positions appear once a monitored "
            "wallet trades in PAPER mode.",
            source="paper",
        )

    closed = [p for p in positions if not p.is_open]
    open_pos = [p for p in positions if p.is_open]

    realized = sum(p.realized_pnl_sol or 0.0 for p in closed)
    returns = [p.return_pct for p in closed if p.return_pct is not None]
    wins = [p for p in closed if (p.realized_pnl_sol or 0) > 0]
    losses = [p for p in closed if (p.realized_pnl_sol or 0) <= 0]

    gross_win = sum(p.realized_pnl_sol for p in wins) if wins else 0.0
    gross_loss = abs(sum(p.realized_pnl_sol for p in losses)) if losses else 0.0

    # Unrealised is UNKNOWN unless every open position carries a mark (§5).
    marked = [p for p in open_pos if p.unrealized_pnl_sol is not None]
    unmarked = len(open_pos) - len(marked)
    unrealized = sum(p.unrealized_pnl_sol for p in marked) if marked else None
    if unmarked:
        unrealized = None

    # Drawdown over the realised equity path.
    equity = starting_capital_sol
    peak = equity
    max_dd = 0.0
    for p in sorted(closed, key=lambda x: x.exit_time or x.entry_time):
        equity += p.realized_pnl_sol or 0.0
        peak = max(peak, equity)
        if peak > 0:
            max_dd = max(max_dd, (peak - equity) / peak * 100.0)

    fees = sum(
        (p.entry_fees_sol or 0.0) + (p.exit_fees_sol or 0.0) for p in positions
    )

    return {
        "data_available": True,
        "source": "paper",
        "initial_capital_sol": starting_capital_sol,
        "equity_sol": round(starting_capital_sol + realized, 8),
        "realized_pnl_sol": round(realized, 8),
        "unrealized_pnl_sol": unrealized,
        "unrealized_available": unrealized is not None,
        "unmarked_open_positions": unmarked,
        "unrealized_note": (
            f"{unmarked} open position(s) have no reliable mark price. "
            f"Unrealised P&L is UNKNOWN, not zero."
            if unmarked else None
        ),
        "return_pct": round(realized / starting_capital_sol * 100.0, 4)
        if starting_capital_sol else None,
        "closed_trades": len(closed),
        "open_trades": len(open_pos),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": _pct(len(wins), len(closed)),
        "loss_rate": _pct(len(losses), len(closed)),
        "profit_factor": (
            round(gross_win / gross_loss, 4) if gross_loss > 0
            else (999.0 if gross_win > 0 else None)
        ),
        "expectancy_pct": round(statistics.mean(returns), 4) if returns else None,
        "avg_trade_return_pct": round(statistics.mean(returns), 4) if returns else None,
        "median_trade_return_pct": round(statistics.median(returns), 4) if returns else None,
        "max_drawdown_pct": round(max_dd, 4),
        "total_fees_sol": round(fees, 8),
        "sample_size": len(closed),
        "sample_warning": (
            f"Only {len(closed)} closed trade(s) — too few to be statistically "
            f"meaningful." if len(closed) < 30 else None
        ),
    }


# ── Backtest analytics ──────────────────────────────────────────────


async def latest_completed_backtest(db: AsyncSession) -> Optional[BacktestRun]:
    return (await db.execute(
        select(BacktestRun)
        .where(BacktestRun.status == "completed")
        .order_by(BacktestRun.created_at.desc())
        .limit(1)
    )).scalar_one_or_none()


async def backtest_performance(db: AsyncSession, backtest_id: uuid.UUID) -> dict:
    """Headline performance, read straight from persisted BacktestMetrics."""
    run = (await db.execute(
        select(BacktestRun).where(BacktestRun.id == backtest_id)
    )).scalar_one_or_none()
    if run is None:
        return _no_data(f"Backtest {backtest_id} not found.")
    if run.status != "completed":
        return _no_data(
            f"Backtest is '{run.status}', so no metrics exist yet.",
            status=run.status,
        )

    m = (await db.execute(
        select(BacktestMetrics).where(BacktestMetrics.backtest_run_id == backtest_id)
    )).scalar_one_or_none()
    if m is None:
        return _no_data("Backtest completed but stored no metrics row.")

    cfg = run.config_snapshot or {}
    portfolio = cfg.get("portfolio") or {}

    return {
        "data_available": True,
        "source": "backtest",
        "backtest_id": str(run.id),
        "name": run.name,
        "engine": cfg.get("engine"),
        "initial_capital_sol": run.initial_capital_sol,
        "final_capital_sol": m.final_capital,
        "realized_pnl_sol": m.net_pnl,
        "return_pct": m.total_return_pct,
        "total_source_trades": m.total_source_trades,
        "copied_trades": m.copied_trades,
        "skipped_trades": m.skipped_trades,
        "funded_positions": portfolio.get("closed_positions"),
        "open_positions": portfolio.get("open_positions"),
        "win_rate": m.win_rate,
        "profit_factor": m.profit_factor,
        "expectancy_pct": m.expectancy,
        "avg_trade_return_pct": m.avg_trade_return_pct,
        "median_trade_return_pct": m.median_trade_return_pct,
        "max_drawdown_pct": m.max_drawdown_pct,
        "total_fees_sol": portfolio.get("fees_sol"),
        "avg_slippage_bps": m.avg_slippage_bps,
        "avg_entry_deviation_pct": m.avg_entry_deviation_pct,
        "avg_execution_drag_pct": m.avg_execution_drag_pct,
        "rejected_entries": portfolio.get("rejected_entries"),
        "equity_curve": m.equity_curve or [],
        "data_quality_score": run.data_quality_score,
        "data_quality_details": run.data_quality_details or {},
        # Unrealised is not modelled during a backtest — stated, not zeroed.
        "unrealized_pnl_sol": None,
        "unrealized_available": False,
        "unrealized_note": (
            "Backtest mark-to-market is not implemented. Open positions are "
            "excluded from equity rather than valued at zero."
        ),
    }


async def attribution(db: AsyncSession, backtest_id: uuid.UUID) -> dict:
    """Where performance came from, using the scenario ladder (§6).

    Each step is a difference between two scenarios that share identical
    portfolio accounting, so the gap isolates one effect:

        PERFECT        theoretical source opportunity (no cost, no delay)
        - NAIVE        → latency + execution costs
        NAIVE
        - INTELLIGENT  → selection/filter effect
    """
    run = (await db.execute(
        select(BacktestRun).where(BacktestRun.id == backtest_id)
    )).scalar_one_or_none()
    if run is None:
        return _no_data(f"Backtest {backtest_id} not found.")

    comparison = (run.config_snapshot or {}).get("comparison") or {}
    headline = comparison.get("headline") or {}
    if not headline:
        return _no_data(
            "No scenario comparison was stored for this run, so attribution "
            "cannot be derived. Re-run the backtest to produce one."
        )

    def ret(mode):
        return (headline.get(mode) or {}).get("total_return_pct")

    def pnl(mode):
        return (headline.get(mode) or {}).get("realized_pnl_sol")

    def fees(mode):
        return (headline.get(mode) or {}).get("fees_sol")

    perfect, naive = ret("perfect"), ret("naive_delayed")
    intelligent, conservative = ret("intelligent"), ret("conservative")
    adversarial = ret("adversarial")

    steps = []
    if perfect is not None:
        steps.append({
            "step": "source_edge",
            "label": "Source-wallet edge (theoretical)",
            "return_pct": perfect,
            "pnl_sol": pnl("perfect"),
            "note": "PERFECT scenario — zero latency, slippage and fees. "
                    "NOT ACHIEVABLE.",
            "is_theoretical": True,
        })
    if perfect is not None and naive is not None:
        steps.append({
            "step": "latency_and_execution",
            "label": "Latency + execution costs",
            "return_pct": round(naive - perfect, 4),
            "pnl_sol": (
                round((pnl("naive_delayed") or 0) - (pnl("perfect") or 0), 8)
                if pnl("naive_delayed") is not None and pnl("perfect") is not None
                else None
            ),
            "note": "PERFECT → NAIVE_DELAYED. Identical portfolio rules, so "
                    "the gap is delay plus execution friction.",
            "is_theoretical": False,
        })
    if naive is not None and intelligent is not None:
        steps.append({
            "step": "selection_effect",
            "label": "Selection / filter effect",
            "return_pct": round(intelligent - naive, 4),
            "pnl_sol": (
                round((pnl("intelligent") or 0) - (pnl("naive_delayed") or 0), 8)
                if pnl("intelligent") is not None and pnl("naive_delayed") is not None
                else None
            ),
            "note": "NAIVE_DELAYED → INTELLIGENT. Negative means the filter "
                    "destroyed value.",
            "is_theoretical": False,
        })

    return {
        "data_available": True,
        "backtest_id": str(run.id),
        "engine": comparison.get("engine"),
        "steps": steps,
        "final_executable_return_pct": intelligent if intelligent is not None else naive,
        "scenarios": {
            "perfect": {"return_pct": perfect, "fees_sol": fees("perfect"),
                        "is_theoretical_bound": True},
            "naive_delayed": {"return_pct": naive, "fees_sol": fees("naive_delayed")},
            "intelligent": {"return_pct": intelligent, "fees_sol": fees("intelligent")},
            "conservative": {"return_pct": conservative, "fees_sol": fees("conservative")},
            "adversarial": {"return_pct": adversarial, "fees_sol": fees("adversarial")},
        },
        "methodology": (
            "Each step is the difference between two scenarios that share "
            "identical portfolio accounting (same PortfolioSimulator, limits "
            "and sizing), so the gap isolates a single effect."
        ),
        "headline_warning": comparison.get("headline_warning"),
    }


async def filter_analysis(db: AsyncSession, backtest_id: uuid.UUID) -> dict:
    """Did the intelligent filter help or hurt? (§7, §8)"""
    run = (await db.execute(
        select(BacktestRun).where(BacktestRun.id == backtest_id)
    )).scalar_one_or_none()
    if run is None:
        return _no_data(f"Backtest {backtest_id} not found.")

    comparison = (run.config_snapshot or {}).get("comparison") or {}
    headline = comparison.get("headline") or {}
    skip = comparison.get("skip_analysis") or {}

    if not headline:
        return _no_data("No scenario comparison stored for this run.")

    naive = headline.get("naive_delayed") or {}
    intel = headline.get("intelligent") or {}
    if not naive or not intel:
        return _no_data(
            "Both NAIVE_DELAYED and INTELLIGENT scenarios are required to "
            "judge the filter; at least one is missing."
        )

    n_ret = naive.get("total_return_pct")
    i_ret = intel.get("total_return_pct")
    benefit_pct = (
        round(i_ret - n_ret, 4) if n_ret is not None and i_ret is not None else None
    )

    verdict = "UNKNOWN"
    if benefit_pct is not None:
        verdict = (
            "FILTER_HELPED" if benefit_pct > 0
            else "FILTER_HURT" if benefit_pct < 0
            else "NEUTRAL"
        )

    sk = skip.get("intelligent") or {}

    return {
        "data_available": True,
        "backtest_id": str(run.id),
        "verdict": verdict,
        "benefit_pct": benefit_pct,
        "comparison": {
            "naive_delayed": {
                "return_pct": n_ret,
                "pnl_sol": naive.get("realized_pnl_sol"),
                "funded_positions": naive.get("funded_positions"),
                "win_rate": naive.get("win_rate"),
                "profit_factor": naive.get("profit_factor"),
                "max_drawdown_pct": naive.get("max_drawdown_pct"),
                "fees_sol": naive.get("fees_sol"),
            },
            "intelligent": {
                "return_pct": i_ret,
                "pnl_sol": intel.get("realized_pnl_sol"),
                "funded_positions": intel.get("funded_positions"),
                "win_rate": intel.get("win_rate"),
                "profit_factor": intel.get("profit_factor"),
                "max_drawdown_pct": intel.get("max_drawdown_pct"),
                "fees_sol": intel.get("fees_sol"),
            },
        },
        "skip_value": {
            "skipped_and_settled_by_baseline": sk.get("skipped_and_settled_by_baseline"),
            "baseline_pnl_on_skipped_sol": sk.get("baseline_pnl_on_skipped_sol"),
            "baseline_win_rate_on_skipped": sk.get("baseline_win_rate_on_skipped"),
            "avoided_loss_sol": sk.get("avoided_loss_sol"),
            "forgone_profit_sol": sk.get("forgone_profit_sol"),
            "net_benefit_sol": sk.get("net_benefit_sol"),
            "explanation": sk.get("explanation"),
        } if sk else None,
        "identical_rules_note": (
            "Both scenarios ran through the same PortfolioSimulator with the "
            "same starting capital, limits, sizing, fees and slippage model. "
            "The only difference is filtering."
        ),
        "warning": (
            "Win rate alone does not judge a filter — a higher win rate that "
            "removes the largest winners is worse. See tail analysis."
        ),
    }


async def tail_analysis(db: AsyncSession, backtest_id: uuid.UUID) -> dict:
    """Fat-tail concentration (§9). Memecoin P&L is dominated by few trades."""
    trades = (await db.execute(
        select(BacktestTrade).where(
            BacktestTrade.backtest_run_id == backtest_id,
            BacktestTrade.simulated_pnl.isnot(None),
        )
    )).scalars().all()

    if not trades:
        return _no_data(
            "No settled simulated trades for this backtest, so tail "
            "concentration cannot be measured."
        )

    pnls = sorted((t.simulated_pnl for t in trades), reverse=True)
    returns = [t.simulated_return_pct for t in trades if t.simulated_return_pct is not None]
    n = len(pnls)
    total = sum(pnls)
    gross_profit = sum(p for p in pnls if p > 0)

    def top_contribution(pct: float) -> Optional[float]:
        k = max(1, int(round(n * pct / 100.0)))
        top = sum(pnls[:k])
        if gross_profit <= 0:
            return None
        return round(top / gross_profit * 100.0, 4)

    return {
        "data_available": True,
        "backtest_id": str(backtest_id),
        "settled_trades": n,
        "total_pnl_sol": round(total, 8),
        "gross_profit_sol": round(gross_profit, 8),
        "largest_winner_sol": round(max(pnls), 8),
        "largest_loser_sol": round(min(pnls), 8),
        "mean_return_pct": round(statistics.mean(returns), 4) if returns else None,
        "median_return_pct": round(statistics.median(returns), 4) if returns else None,
        "top_1pct_contribution": top_contribution(1),
        "top_5pct_contribution": top_contribution(5),
        "top_10pct_contribution": top_contribution(10),
        "largest_winner_share_pct": (
            round(max(pnls) / gross_profit * 100.0, 4) if gross_profit > 0 else None
        ),
        "concentration_note": (
            "A high top-5% contribution means the result depends on a handful "
            "of trades. A filter that raises win rate while removing those "
            "trades destroys expectancy."
        ),
        "sample_warning": (
            f"Only {n} settled trade(s); tail statistics need many more to be "
            f"reliable." if n < 30 else None
        ),
    }


# ── Decisions, latency, wallets ─────────────────────────────────────


async def decision_analytics(db: AsyncSession) -> dict:
    """Decision distribution and realised outcome per decision type (§10)."""
    rows = (await db.execute(
        select(Decision, Signal).join(Signal, Decision.signal_id == Signal.id)
    )).all()

    if not rows:
        return _no_data("No decisions have been recorded yet.")

    orders = {
        o.source_signature: o
        for o in (await db.execute(select(PaperOrder))).scalars().all()
    }
    positions = {
        p.id: p for p in (await db.execute(select(PaperPosition))).scalars().all()
    }

    buckets: Dict[str, dict] = {}
    for d, s in rows:
        outcome = d.outcome.value if hasattr(d.outcome, "value") else str(d.outcome)
        verdict = (
            d.risk_verdict.value if d.risk_verdict is not None
            and hasattr(d.risk_verdict, "value") else d.risk_verdict
        )
        key = "RISK_REJECTED" if (outcome == "COPY" and verdict == "REJECT") else outcome

        b = buckets.setdefault(key, {"count": 0, "pnls": [], "returns": []})
        b["count"] += 1

        order = orders.get(s.transaction_signature)
        if order and order.position_id:
            pos = positions.get(order.position_id)
            if pos and not pos.is_open and pos.realized_pnl_sol is not None:
                b["pnls"].append(pos.realized_pnl_sol)
                if pos.return_pct is not None:
                    b["returns"].append(pos.return_pct)

    total = sum(b["count"] for b in buckets.values())
    out = {}
    for key, b in buckets.items():
        wins = [p for p in b["pnls"] if p > 0]
        out[key] = {
            "count": b["count"],
            "percentage": _pct(b["count"], total),
            "settled_trades": len(b["pnls"]),
            "realized_pnl_sol": round(sum(b["pnls"]), 8) if b["pnls"] else None,
            "avg_return_pct": round(statistics.mean(b["returns"]), 4) if b["returns"] else None,
            "median_return_pct": round(statistics.median(b["returns"]), 4) if b["returns"] else None,
            "win_rate": _pct(len(wins), len(b["pnls"])) if b["pnls"] else None,
            "note": (
                "No settled outcome for this bucket — P&L is UNKNOWN, not zero."
                if not b["pnls"] else None
            ),
        }

    return {"data_available": True, "total_decisions": total, "by_decision": out}


async def latency_analytics(db: AsyncSession) -> dict:
    """Real measured latency (§11, G2-B Gate I).

    Per-stage percentiles come from `pipeline_traces`, where each boundary
    was stamped with a monotonic clock as it happened. Nothing here is
    derived by subtracting one total from another, and the configured
    latency ASSUMPTION used by backtests is reported separately so the two
    can never be confused.
    """
    from app.models.trace import PipelineTrace
    from app.services.observability.trace import STAGES, percentiles

    traces = (await db.execute(select(PipelineTrace))).scalars().all()

    measured_stages = []
    for name in STAGES:
        values = [
            getattr(t, f"{name}_ms") for t in traces
            if getattr(t, f"{name}_ms", None) is not None
            # A borrowed duration is not an independent measurement and
            # must not be presented as one (G2-B item 3).
            and getattr(t, f"{name}_status", None) in ("COMPLETED", "FAILED")
        ]
        entry = {"stage": name, **percentiles(values)}
        if name == "risk":
            entry["independently_measured"] = False
            entry["measurement_status"] = "COMBINED_WITH_DECISION"
            entry["note"] = (
                "Risk is evaluated inside the shared strategy call; its "
                "independent duration is not measurable without changing "
                "strategy architecture. Any duration recorded for this "
                "stage is decision's, not risk's."
            )
        else:
            entry["independently_measured"] = True
        if name == "persist":
            entry["scope"] = "RAW_TRANSACTION_EVIDENCE_ONLY"
            entry["note"] = (
                "Measures persistence of raw transaction evidence. The "
                "trace row itself is written after the measured pipeline "
                "ends and is not included here."
            )
        measured_stages.append(entry)

    end_to_end = percentiles(
        [t.end_to_end_ms for t in traces if t.end_to_end_ms is not None]
    )
    unaccounted = percentiles(
        [t.unaccounted_ms for t in traces if t.unaccounted_ms is not None]
    )

    measured = {
        "source": "pipeline_traces",
        "traces": len(traces),
        "stages": measured_stages,
        "end_to_end_ms": end_to_end,
        "unaccounted_ms": unaccounted,
        "measurement": "MONOTONIC_CLOCK_AT_STAGE_BOUNDARIES",
        "note": (
            "unaccounted_ms is wall time inside a run that no stage "
            "claimed — orchestration and un-instrumented waits."
        ),
    }
    if not traces:
        measured["data_available"] = False
        measured["unavailable_reason"] = (
            "No events have been processed since tracing was introduced, so "
            "no stage boundary has ever been measured."
        )

    legacy = await _legacy_latency(db)
    legacy["measured_stages"] = measured
    legacy["configured_assumption"] = {
        "note": (
            "Backtests apply a CONFIGURED latency assumption. It is an "
            "input to simulation, not a measurement of this system."
        ),
    }
    return legacy


async def _legacy_latency(db: AsyncSession) -> dict:
    """Signal/decision latencies recorded before per-stage tracing."""
    signals = (await db.execute(select(Signal))).scalars().all()
    decisions = (await db.execute(select(Decision))).scalars().all()

    detection = [s.detection_latency_ms for s in signals if s.detection_latency_ms is not None]
    decision_ms = [d.decision_latency_ms for d in decisions if d.decision_latency_ms is not None]

    def stage(name, values, note=None):
        if not values:
            return {
                "stage": name, "observations": 0,
                "p50": None, "p95": None, "p99": None, "mean": None, "max": None,
                "data_available": False,
                "unavailable_reason": note or f"No {name} observations recorded.",
            }
        return {
            "stage": name,
            "observations": len(values),
            "p50": _percentile(values, 50),
            "p95": _percentile(values, 95),
            "p99": _percentile(values, 99),
            "mean": round(statistics.mean(values), 4),
            "max": round(max(values), 4),
            "data_available": True,
            "sample_warning": (
                f"Only {len(values)} observation(s)." if len(values) < 20 else None
            ),
        }

    stages = [
        stage("detection_to_signal_ms", detection),
        stage("decision_ms", decision_ms),
        stage(
            "transaction_fetch_ms", [],
            "Per-stage fetch/parse timings are measured in the live pipeline "
            "but not yet persisted per event. Not inferred from other values.",
        ),
        stage(
            "risk_ms", [],
            "Risk evaluation timing is not yet persisted per decision.",
        ),
        stage(
            "paper_execution_ms", [],
            "Paper fill timing is not yet persisted per order.",
        ),
    ]

    return {
        "data_available": any(s["data_available"] for s in stages),
        "stages": stages,
        "note": (
            "All figures are measured from persisted timestamps. Stages "
            "without observations report null rather than an assumed value."
        ),
    }


async def wallet_analytics(
    db: AsyncSession, ctx: Optional[TenantContext] = None
) -> dict:
    """Per-wallet intelligence, including recent-form ladder (§13, §14).

    Scope-bounded (G2-B Gate D). Operational analytics shows every wallet
    the tenant tracks, but each row states its provenance and research
    eligibility explicitly, and non-evidence wallets are excluded from the
    aggregate research figures rather than quietly counted.
    """
    from app.services.wallets.eligibility import evaluate_wallet

    ctx = ctx or TenantContext.single_tenant(include_non_evidence=True)

    wallets = (await db.execute(
        select(TrackedWallet).where(*wallet_filters(ctx))
    )).scalars().all()

    if not wallets:
        return _no_data(
            "No wallets are being tracked in this scope.",
            **scope_note(ctx, "tracked_wallets"),
        )

    eligibility = {
        w.id: await evaluate_wallet(db, w, expected_user_id=ctx.user_id)
        for w in wallets
    }

    out = []
    for w in wallets:
        m = (await db.execute(
            select(WalletMetrics).where(WalletMetrics.wallet_id == w.id)
        )).scalar_one_or_none()
        snap = (await db.execute(
            select(WalletScoreSnapshot)
            .where(WalletScoreSnapshot.wallet_id == w.id)
            .order_by(WalletScoreSnapshot.as_of.desc())
            .limit(1)
        )).scalar_one_or_none()

        elig = eligibility[w.id]
        ladder = (snap.horizon_ladder or {}) if snap else {}
        out.append({
            "wallet_address": w.address,
            "label": w.label,
            "status": w.status.value if hasattr(w.status, "value") else str(w.status),
            "overall_score": snap.overall_score if snap else None,
            "long_term_skill": snap.long_term_skill if snap else None,
            "recent_form": snap.recent_form if snap else None,
            # Point-in-time ladder — computed only from trades already closed
            # at the snapshot instant (leakage safe).
            "last_5": ladder.get("5"),
            "last_10": ladder.get("10"),
            "last_15": ladder.get("15"),
            "last_25": ladder.get("25"),
            "last_50": ladder.get("50"),
            "all_time": ladder.get("all"),
            "trend": snap.skill_trend if snap else None,
            "recent_confidence": snap.recent_confidence if snap else None,
            "long_term_confidence": snap.long_term_confidence if snap else None,
            "completed_trades": snap.completed_trades if snap else (
                m.total_trades if m else None
            ),
            "open_positions": snap.open_positions if snap else None,
            "closed_ratio": snap.closed_ratio if snap else None,
            "win_rate": m.win_rate if m else None,
            "expectancy": m.expectancy if m else None,
            "total_pnl_sol": m.total_pnl_sol if m else None,
            "max_drawdown_pct": m.max_drawdown_pct if m else None,
            "scored_at": snap.as_of.isoformat() if snap else None,
            "analysis_available": snap is not None,
            "unavailable_reason": (
                None if snap else
                "This wallet has not been analysed yet — run ingestion."
            ),
            # Explicit boundary reporting (G2-B §7): never hide an
            # excluded wallet, never count it as research evidence.
            "provenance": elig.provenance,
            "operational_status": (
                "ACTIVE" if w.is_active else "REMOVED_FROM_TRACKING"
            ),
            "research_eligible": elig.eligible,
            "eligibility_reason": elig.reason,
            "counts_as_research_evidence": elig.eligible,
            "settled_trades": elig.settled_trade_count,
        })

    out.sort(key=lambda x: (x["overall_score"] is None, -(x["overall_score"] or 0)))

    research_rows = [r for r in out if r["counts_as_research_evidence"]]
    return {
        "data_available": True,
        "wallets": out,
        "count": len(out),
        # Aggregates cover ONLY research-eligible wallets. The tracked
        # count and the research count are different populations and are
        # reported separately so they cannot be conflated.
        "research_population": {
            "tracked_wallets": len(out),
            "research_eligible_wallets": len(research_rows),
            "excluded_wallets": len(out) - len(research_rows),
            "total_settled_trades": sum(
                r["settled_trades"] or 0 for r in research_rows
            ),
        },
        **scope_note(ctx, "tracked_wallets + wallet_score_snapshots"),
    }


async def analytics_overview(db: AsyncSession) -> dict:
    """Top-level view combining paper and the latest backtest (§5)."""
    paper = await paper_overview(db)
    run = await latest_completed_backtest(db)

    backtest = None
    if run is not None:
        backtest = await backtest_performance(db, run.id)

    return {
        "paper": paper,
        "backtest": backtest or _no_data(
            "No completed backtest exists yet. Run one from the Research page."
        ),
        "generated_at": datetime.now(timezone.utc).isoformat(),
    }
