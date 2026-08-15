"""Common-cohort strategy comparison (§15).

The methodology bug this fixes: comparing strategies by headline return
when each settled a different number of trades. A strategy that copies 5
trades and one that copies 140 are not comparable — the difference in
return may be entirely a difference in exposure.

The fix is a **common cohort**: the set of opportunities that *every*
strategy could actually have acted on and resolved. Strategies are then
compared on identical opportunities, which is the only way to answer:

    On the exact same opportunities, did intelligent filtering help?

Full per-strategy accounting (eligible / copied / skipped / settled /
unsettled / missing data) is reported alongside, so the cohort restriction
is never hidden.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from statistics import median
from typing import Optional, List, Dict, Sequence, Set

from app.models.transaction import DataQuality


@dataclass
class StrategyAccounting:
    """Full trade accounting for one strategy (§15)."""

    strategy: str
    total_source_trades: int = 0
    eligible: int = 0          # had usable price data
    copied: int = 0
    skipped: int = 0
    settled: int = 0           # copied AND resolved to a P&L
    unsettled: int = 0         # copied but never resolved
    missing_data: int = 0

    def as_dict(self) -> dict:
        return {
            "strategy": self.strategy,
            "total_source_trades": self.total_source_trades,
            "eligible": self.eligible,
            "copied": self.copied,
            "skipped": self.skipped,
            "settled": self.settled,
            "unsettled": self.unsettled,
            "missing_data": self.missing_data,
        }


@dataclass
class CohortResult:
    """One strategy's performance on the common cohort."""

    strategy: str
    cohort_size: int = 0
    acted_on: int = 0
    return_pct: Optional[float] = None
    total_pnl_sol: float = 0.0
    win_rate: Optional[float] = None
    expectancy_pct: Optional[float] = None
    profit_factor: Optional[float] = None
    max_drawdown_pct: Optional[float] = None
    avg_execution_drag_pct: Optional[float] = None
    avg_entry_deviation_pct: Optional[float] = None

    def as_dict(self) -> dict:
        return {
            "strategy": self.strategy,
            "cohort_size": self.cohort_size,
            "acted_on": self.acted_on,
            "return_pct": self.return_pct,
            "total_pnl_sol": self.total_pnl_sol,
            "win_rate": self.win_rate,
            "expectancy_pct": self.expectancy_pct,
            "profit_factor": self.profit_factor,
            "max_drawdown_pct": self.max_drawdown_pct,
            "avg_execution_drag_pct": self.avg_execution_drag_pct,
            "avg_entry_deviation_pct": self.avg_entry_deviation_pct,
        }


def trade_key(sim) -> str:
    """Stable identity for a source opportunity across strategy runs."""
    return f"{sim.token_address}:{sim.source_entry_time.isoformat()}"


def build_accounting(strategy: str, sims: Sequence) -> StrategyAccounting:
    """Full accounting for one strategy's simulated trades."""
    acc = StrategyAccounting(strategy=strategy, total_source_trades=len(sims))
    for s in sims:
        missing = s.entry_quality == DataQuality.MISSING
        if missing:
            acc.missing_data += 1
        else:
            acc.eligible += 1

        if s.decision == "COPY":
            acc.copied += 1
            if s.replica_pnl_sol is not None:
                acc.settled += 1
            else:
                acc.unsettled += 1
        else:
            acc.skipped += 1
    return acc


def find_common_cohort(runs: Dict[str, Sequence]) -> Set[str]:
    """Opportunities every strategy resolved to a realised P&L.

    Only trades that *all* strategies both copied and settled qualify.
    This is intentionally strict: it is the only subset on which a
    like-for-like comparison is defensible.
    """
    if not runs:
        return set()

    settled_sets = []
    for _strategy, sims in runs.items():
        settled_sets.append({
            trade_key(s) for s in sims
            if s.decision == "COPY" and s.replica_pnl_sol is not None
        })

    cohort = settled_sets[0]
    for s in settled_sets[1:]:
        cohort &= s
    return cohort


def evaluate_on_cohort(
    strategy: str,
    sims: Sequence,
    cohort: Set[str],
    initial_capital_sol: float,
) -> CohortResult:
    """Evaluate one strategy restricted to the shared opportunity set."""
    result = CohortResult(strategy=strategy, cohort_size=len(cohort))
    if not cohort:
        return result

    selected = [s for s in sims if trade_key(s) in cohort]
    result.acted_on = len(selected)
    if not selected:
        return result

    selected.sort(key=lambda s: s.source_entry_time)

    pnls = [s.replica_pnl_sol for s in selected if s.replica_pnl_sol is not None]
    rets = [s.replica_return_pct for s in selected if s.replica_return_pct is not None]

    result.total_pnl_sol = round(sum(pnls), 8)
    if initial_capital_sol > 0:
        result.return_pct = round(sum(pnls) / initial_capital_sol * 100.0, 4)

    wins = [p for p in pnls if p > 0]
    losses = [p for p in pnls if p <= 0]
    if pnls:
        result.win_rate = round(len(wins) / len(pnls) * 100.0, 4)

    gross_win = sum(wins)
    gross_loss = abs(sum(losses))
    if gross_loss > 0:
        result.profit_factor = round(gross_win / gross_loss, 4)
    elif gross_win > 0:
        result.profit_factor = 999.0

    if rets:
        result.expectancy_pct = round(sum(rets) / len(rets), 4)

    # Drawdown over the shared, chronologically ordered cohort.
    equity = initial_capital_sol
    peak = equity
    worst = 0.0
    for p in pnls:
        equity += p
        peak = max(peak, equity)
        if peak > 0:
            worst = max(worst, (peak - equity) / peak * 100.0)
    result.max_drawdown_pct = round(worst, 4)

    drags = [s.execution_drag_pct for s in selected if s.execution_drag_pct is not None]
    devs = [s.entry_deviation_pct for s in selected if s.entry_deviation_pct is not None]
    if drags:
        result.avg_execution_drag_pct = round(sum(drags) / len(drags), 4)
    if devs:
        result.avg_entry_deviation_pct = round(sum(devs) / len(devs), 4)

    return result


@dataclass
class SkipValue:
    """Did filtering actually help? (§15)

    The common cohort cannot answer this: it contains only opportunities
    every strategy took, where the filter by construction had no effect.
    The filter's value lives entirely in the trades it *declined*.

    So we ask the counterfactual directly: of the trades this strategy
    skipped, what did the unfiltered baseline earn on them?
    """

    strategy: str
    baseline: str
    skipped_and_settled_by_baseline: int = 0
    baseline_pnl_on_skipped_sol: float = 0.0
    baseline_win_rate_on_skipped: Optional[float] = None
    avoided_loss_sol: float = 0.0
    forgone_profit_sol: float = 0.0
    net_benefit_sol: float = 0.0
    verdict: str = "UNKNOWN"
    explanation: str = ""

    def as_dict(self) -> dict:
        return {
            "strategy": self.strategy,
            "baseline": self.baseline,
            "skipped_and_settled_by_baseline": self.skipped_and_settled_by_baseline,
            "baseline_pnl_on_skipped_sol": self.baseline_pnl_on_skipped_sol,
            "baseline_win_rate_on_skipped": self.baseline_win_rate_on_skipped,
            "avoided_loss_sol": self.avoided_loss_sol,
            "forgone_profit_sol": self.forgone_profit_sol,
            "net_benefit_sol": self.net_benefit_sol,
            "verdict": self.verdict,
            "explanation": self.explanation,
        }


def analyze_skip_value(
    strategy: str,
    filtered_sims: Sequence,
    baseline: str,
    baseline_sims: Sequence,
) -> SkipValue:
    """Evaluate what a filtering strategy avoided by skipping (§15).

    Positive `net_benefit_sol` means the skipped trades would, on balance,
    have lost money — the filter earned its keep. Negative means it
    declined trades that would have been profitable.
    """
    result = SkipValue(strategy=strategy, baseline=baseline)

    skipped_keys = {
        trade_key(s) for s in filtered_sims if s.decision != "COPY"
    }
    if not skipped_keys:
        result.verdict = "NO_SKIPS"
        result.explanation = f"'{strategy}' skipped nothing; no filtering to assess."
        return result

    outcomes = [
        s.replica_pnl_sol
        for s in baseline_sims
        if trade_key(s) in skipped_keys
        and s.decision == "COPY"
        and s.replica_pnl_sol is not None
    ]

    result.skipped_and_settled_by_baseline = len(outcomes)
    if not outcomes:
        result.verdict = "UNRESOLVED"
        result.explanation = (
            f"'{strategy}' skipped {len(skipped_keys)} opportunity(ies), but "
            f"none of them were settled by '{baseline}' either, so the value "
            f"of skipping cannot be measured from this data."
        )
        return result

    gains = [p for p in outcomes if p > 0]
    losses = [p for p in outcomes if p <= 0]

    result.baseline_pnl_on_skipped_sol = round(sum(outcomes), 8)
    result.baseline_win_rate_on_skipped = round(len(gains) / len(outcomes) * 100.0, 4)
    result.forgone_profit_sol = round(sum(gains), 8)
    result.avoided_loss_sol = round(abs(sum(losses)), 8)
    result.net_benefit_sol = round(-sum(outcomes), 8)

    if result.net_benefit_sol > 0:
        result.verdict = "FILTER_HELPED"
        result.explanation = (
            f"'{strategy}' skipped {len(skipped_keys)} opportunity(ies); "
            f"'{baseline}' settled {len(outcomes)} of them for "
            f"{result.baseline_pnl_on_skipped_sol:+.4f} SOL. Declining them "
            f"was worth {result.net_benefit_sol:+.4f} SOL."
        )
    elif result.net_benefit_sol < 0:
        result.verdict = "FILTER_HURT"
        result.explanation = (
            f"'{strategy}' skipped {len(skipped_keys)} opportunity(ies); "
            f"'{baseline}' settled {len(outcomes)} of them for "
            f"{result.baseline_pnl_on_skipped_sol:+.4f} SOL. Filtering cost "
            f"{abs(result.net_benefit_sol):.4f} SOL in forgone profit."
        )
    else:
        result.verdict = "NEUTRAL"
        result.explanation = "Skipped trades netted zero for the baseline."

    if len(outcomes) < 10:
        result.explanation += (
            f" Only {len(outcomes)} settled outcome(s) — directional at best."
        )

    return result


def compare_strategies(
    runs: Dict[str, Sequence],
    initial_capital_sol: float,
) -> dict:
    """Full comparison: per-strategy accounting plus common-cohort results.

    `runs` maps strategy name to its list of SimulatedTrade objects, all
    produced from the same source trades.
    """
    accounting = {
        name: build_accounting(name, sims).as_dict()
        for name, sims in runs.items()
    }

    cohort = find_common_cohort(runs)
    cohort_results = {
        name: evaluate_on_cohort(name, sims, cohort, initial_capital_sol).as_dict()
        for name, sims in runs.items()
    }

    # Guard against drawing conclusions from a tiny shared sample.
    interpretation: Optional[str] = None
    if len(cohort) == 0:
        interpretation = (
            "No opportunity was copied and settled by every strategy, so no "
            "like-for-like comparison is possible. The headline returns below "
            "are NOT comparable — they rest on different trade sets."
        )
    elif len(cohort) < 10:
        interpretation = (
            f"The common cohort contains only {len(cohort)} opportunity(ies). "
            f"That is too small to conclude which strategy is better; treat "
            f"the comparison as directional at most."
        )
    else:
        best = max(
            (r for r in cohort_results.values() if r["return_pct"] is not None),
            key=lambda r: r["return_pct"],
            default=None,
        )
        if best:
            interpretation = (
                f"On the {len(cohort)} opportunities every strategy both "
                f"copied and settled, '{best['strategy']}' produced the best "
                f"return ({best['return_pct']:+.2f}%). This is a like-for-like "
                f"comparison; headline returns across all trades are not."
            )

    # The cohort cannot measure filtering, so evaluate skips directly.
    # `naive_delayed` is the natural unfiltered baseline at the same latency.
    skip_analysis: Dict[str, dict] = {}
    baseline_name = "naive_delayed" if "naive_delayed" in runs else None
    if baseline_name:
        for name, sims in runs.items():
            if name == baseline_name:
                continue
            if any(s.decision != "COPY" for s in sims):
                skip_analysis[name] = analyze_skip_value(
                    name, sims, baseline_name, runs[baseline_name]
                ).as_dict()

    return {
        "accounting": accounting,
        "common_cohort_size": len(cohort),
        "cohort_results": cohort_results,
        "interpretation": interpretation,
        "cohort_limitation": (
            "The common cohort contains only opportunities every strategy "
            "took, so it cannot measure the value of filtering — on those "
            "trades a filter did nothing by construction. See skip_analysis "
            "for whether declining trades actually helped."
        ),
        "skip_analysis": skip_analysis,
    }
