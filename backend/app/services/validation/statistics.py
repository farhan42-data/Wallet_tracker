"""Validation statistics: EV distribution, tail capture, bootstrap (E6-E8).

Every function here refuses to manufacture confidence. When the sample is
too small to support a statistic, it returns `INSUFFICIENT_SAMPLE` with the
count rather than a number that would read as evidence.

Bootstrap resampling is seeded, so a validation run is reproducible.
"""

from __future__ import annotations

import math
import random
import statistics
from dataclasses import dataclass, field
from typing import Optional, List, Dict, Sequence, Tuple

BOOTSTRAP_SEED = 20260816
BOOTSTRAP_ITERATIONS = 2000

# Below this, a distribution statistic is not interpretable.
MIN_DISTRIBUTION_SAMPLE = 20
# Below this, a bootstrap interval is meaningless.
MIN_BOOTSTRAP_SAMPLE = 10
# Below this, a superiority claim cannot be made at all.
MIN_COMPARISON_SAMPLE = 30

INSUFFICIENT = "INSUFFICIENT_SAMPLE"


def _pctl(sorted_vals: Sequence[float], p: float) -> float:
    k = max(0, min(len(sorted_vals) - 1, int(round(p / 100.0 * (len(sorted_vals) - 1)))))
    return sorted_vals[k]


def ev_distribution(returns: Sequence[float]) -> dict:
    """Full return distribution, not a single expectancy number (E6)."""
    vals = [r for r in returns if r is not None]
    n = len(vals)

    if n == 0:
        return {
            "status": INSUFFICIENT, "sample_size": 0,
            "reason": "No settled trades — no distribution exists.",
        }
    if n < MIN_DISTRIBUTION_SAMPLE:
        # Report what exists, but refuse to dress it as a distribution.
        return {
            "status": INSUFFICIENT,
            "sample_size": n,
            "reason": (
                f"{n} settled trade(s); at least {MIN_DISTRIBUTION_SAMPLE} are "
                f"needed before distribution shape (skew, kurtosis, tail "
                f"quantiles) is meaningful."
            ),
            "mean": round(statistics.mean(vals), 6),
            "median": round(statistics.median(vals), 6),
            "min": round(min(vals), 6),
            "max": round(max(vals), 6),
        }

    s = sorted(vals)
    mean = statistics.mean(vals)
    sd = statistics.pstdev(vals)

    # Standardised moments. Zero variance makes them undefined, not zero.
    skew = kurt = None
    if sd > 0:
        skew = sum(((v - mean) / sd) ** 3 for v in vals) / n
        kurt = sum(((v - mean) / sd) ** 4 for v in vals) / n - 3.0

    wins = [v for v in vals if v > 0]
    losses = [v for v in vals if v <= 0]

    return {
        "status": "OK",
        "sample_size": n,
        "mean": round(mean, 6),
        "median": round(statistics.median(vals), 6),
        "std_dev": round(sd, 6),
        "skewness": round(skew, 6) if skew is not None else None,
        "excess_kurtosis": round(kurt, 6) if kurt is not None else None,
        "p1": round(_pctl(s, 1), 6),
        "p5": round(_pctl(s, 5), 6),
        "p10": round(_pctl(s, 10), 6),
        "p25": round(_pctl(s, 25), 6),
        "p50": round(_pctl(s, 50), 6),
        "p75": round(_pctl(s, 75), 6),
        "p90": round(_pctl(s, 90), 6),
        "p95": round(_pctl(s, 95), 6),
        "p99": round(_pctl(s, 99), 6),
        "probability_of_loss": round(len(losses) / n, 6),
        "avg_winning_trade": round(statistics.mean(wins), 6) if wins else None,
        "avg_losing_trade": round(statistics.mean(losses), 6) if losses else None,
        # Conditional expectations — the shape that matters for fat tails.
        "conditional_expected_gain": round(statistics.mean(wins), 6) if wins else None,
        "conditional_expected_loss": round(statistics.mean(losses), 6) if losses else None,
        "shape_note": (
            "Median below mean indicates right-skew: a few large winners "
            "carry the result."
            if statistics.median(vals) < mean else None
        ),
    }


def tail_capture(
    baseline_pnls: Dict[str, float],
    strategy_copied_ids: Sequence[str],
    top_pct: float = 10.0,
) -> dict:
    """How much of the profitable tail a strategy actually captured (E7).

    `baseline_pnls` maps opportunity id → P&L the unfiltered baseline made.
    `strategy_copied_ids` are the opportunities the strategy funded.

    This answers the question that matters for a fat-tailed strategy: of
    the handful of trades that produced the profit, how many did the filter
    take?
    """
    if not baseline_pnls:
        return {
            "status": INSUFFICIENT, "sample_size": 0,
            "reason": "The baseline settled no trades, so there is no tail "
                      "to capture.",
        }

    ordered = sorted(baseline_pnls.items(), key=lambda kv: kv[1], reverse=True)
    n = len(ordered)
    copied = set(strategy_copied_ids)

    def slice_stats(pct: float) -> dict:
        k = max(1, int(round(n * pct / 100.0)))
        top = ordered[:k]
        top_pnl = sum(v for _, v in top)
        captured = [tid for tid, _ in top if tid in copied]
        captured_pnl = sum(v for tid, v in top if tid in copied)
        return {
            "opportunities": k,
            "captured": len(captured),
            "skipped": k - len(captured),
            "available_pnl_sol": round(top_pnl, 8),
            "captured_pnl_sol": round(captured_pnl, 8),
            "capture_ratio_pct": (
                round(captured_pnl / top_pnl * 100.0, 4) if top_pnl > 0 else None
            ),
        }

    gross_profit = sum(v for _, v in ordered if v > 0)
    total = sum(v for _, v in ordered)

    result = {
        "status": "OK",
        "sample_size": n,
        "largest_winner_sol": round(ordered[0][1], 8),
        "largest_loser_sol": round(ordered[-1][1], 8),
        "total_baseline_pnl_sol": round(total, 8),
        "gross_profit_sol": round(gross_profit, 8),
        "top_1pct": slice_stats(1),
        "top_5pct": slice_stats(5),
        "top_10pct": slice_stats(10),
        "top_20pct": slice_stats(20),
        "bottom_10pct": {
            **slice_stats(100),
            "note": "See bottom_slice for the worst decile.",
        },
    }

    # Worst decile, computed from the other end.
    k = max(1, int(round(n * 10 / 100.0)))
    bottom = ordered[-k:]
    result["bottom_slice"] = {
        "opportunities": k,
        "captured": len([tid for tid, _ in bottom if tid in copied]),
        "avoided": k - len([tid for tid, _ in bottom if tid in copied]),
        "available_pnl_sol": round(sum(v for _, v in bottom), 8),
    }

    headline = result["top_10pct"]
    result["tail_capture_ratio_pct"] = headline["capture_ratio_pct"]
    result["interpretation"] = (
        f"The strategy captured {headline['captured']} of the "
        f"{headline['opportunities']} most profitable opportunities "
        f"({headline['capture_ratio_pct']}% of their P&L)."
        if headline["capture_ratio_pct"] is not None
        else "The top decile produced no profit, so capture is undefined."
    )
    if n < MIN_DISTRIBUTION_SAMPLE:
        result["sample_warning"] = (
            f"Only {n} baseline opportunities — tail statistics are indicative "
            f"at best."
        )
    return result


def bootstrap_ci(
    values: Sequence[float],
    statistic=statistics.mean,
    iterations: int = BOOTSTRAP_ITERATIONS,
    alpha: float = 0.05,
    seed: int = BOOTSTRAP_SEED,
) -> dict:
    """Seeded percentile bootstrap interval (E8). Reproducible by design."""
    vals = [v for v in values if v is not None]
    n = len(vals)

    if n < MIN_BOOTSTRAP_SAMPLE:
        return {
            "status": INSUFFICIENT,
            "sample_size": n,
            "point_estimate": round(statistic(vals), 6) if vals else None,
            "ci_low": None, "ci_high": None,
            "reason": (
                f"{n} observation(s); at least {MIN_BOOTSTRAP_SAMPLE} are "
                f"needed for a bootstrap interval to mean anything."
            ),
        }

    rng = random.Random(seed)
    stats_out: List[float] = []
    for _ in range(iterations):
        sample = [vals[rng.randrange(n)] for _ in range(n)]
        try:
            stats_out.append(statistic(sample))
        except statistics.StatisticsError:
            continue

    if not stats_out:
        return {
            "status": INSUFFICIENT, "sample_size": n,
            "point_estimate": None, "ci_low": None, "ci_high": None,
            "reason": "Resampling produced no computable statistic.",
        }

    stats_out.sort()
    lo = stats_out[int((alpha / 2) * len(stats_out))]
    hi = stats_out[min(len(stats_out) - 1, int((1 - alpha / 2) * len(stats_out)))]

    return {
        "status": "OK",
        "sample_size": n,
        "point_estimate": round(statistic(vals), 6),
        "ci_low": round(lo, 6),
        "ci_high": round(hi, 6),
        "ci_width": round(hi - lo, 6),
        "iterations": iterations,
        "seed": seed,
        "includes_zero": lo <= 0 <= hi,
    }


def probability_superior(
    strategy_returns: Sequence[float],
    baseline_returns: Sequence[float],
    iterations: int = BOOTSTRAP_ITERATIONS,
    seed: int = BOOTSTRAP_SEED,
) -> dict:
    """P(strategy > baseline) by bootstrap (E8).

    Deliberately conservative: with overlapping intervals or a thin sample
    this returns INCONCLUSIVE rather than a superiority claim.
    """
    a = [v for v in strategy_returns if v is not None]
    b = [v for v in baseline_returns if v is not None]

    if len(a) < MIN_BOOTSTRAP_SAMPLE or len(b) < MIN_BOOTSTRAP_SAMPLE:
        return {
            "status": INSUFFICIENT,
            "strategy_n": len(a), "baseline_n": len(b),
            "probability_superior": None,
            "verdict": "INSUFFICIENT_SAMPLE",
            "reason": (
                f"Strategy has {len(a)} and baseline {len(b)} settled "
                f"observations; at least {MIN_BOOTSTRAP_SAMPLE} each are "
                f"required. No superiority claim is possible."
            ),
        }

    rng = random.Random(seed)
    wins = 0
    for _ in range(iterations):
        ma = statistics.mean(a[rng.randrange(len(a))] for _ in range(len(a)))
        mb = statistics.mean(b[rng.randrange(len(b))] for _ in range(len(b)))
        if ma > mb:
            wins += 1

    p = wins / iterations
    ci_a = bootstrap_ci(a, seed=seed)
    ci_b = bootstrap_ci(b, seed=seed)

    overlapping = (
        ci_a["status"] == "OK" and ci_b["status"] == "OK"
        and ci_a["ci_low"] <= ci_b["ci_high"] and ci_b["ci_low"] <= ci_a["ci_high"]
    )

    if len(a) < MIN_COMPARISON_SAMPLE or len(b) < MIN_COMPARISON_SAMPLE:
        verdict = "INCONCLUSIVE"
        reason = (
            f"Sample too small for a directional claim "
            f"({len(a)} vs {len(b)}; {MIN_COMPARISON_SAMPLE} needed)."
        )
    elif overlapping:
        verdict = "INCONCLUSIVE"
        reason = "The 95% confidence intervals overlap substantially."
    elif p >= 0.95:
        verdict = "STRATEGY_SUPERIOR"
        reason = f"P(strategy > baseline) = {p:.3f} with non-overlapping intervals."
    elif p <= 0.05:
        verdict = "BASELINE_SUPERIOR"
        reason = f"P(strategy > baseline) = {p:.3f} with non-overlapping intervals."
    else:
        verdict = "INCONCLUSIVE"
        reason = f"P(strategy > baseline) = {p:.3f} — not decisive."

    return {
        "status": "OK",
        "strategy_n": len(a), "baseline_n": len(b),
        "probability_superior": round(p, 6),
        "strategy_ci": ci_a, "baseline_ci": ci_b,
        "intervals_overlap": overlapping,
        "verdict": verdict,
        "reason": reason,
        "seed": seed,
    }


def overall_verdict(
    fold_results: Sequence[dict],
    comparison: dict,
    min_folds: int = 3,
) -> dict:
    """The Phase E verdict (E10). Never asserts more than the data supports."""
    usable = [f for f in fold_results if f.get("usable")]

    if not usable:
        return {
            "verdict": "INSUFFICIENT_SAMPLE",
            "reason": (
                "No fold met the minimum train/test observation counts, so "
                "there is no out-of-sample evidence at all."
            ),
            "usable_folds": 0,
        }

    if len(usable) < min_folds:
        return {
            "verdict": "INSUFFICIENT_SAMPLE",
            "reason": (
                f"Only {len(usable)} usable fold(s); at least {min_folds} are "
                f"needed before generalisation can be assessed. This is a "
                f"data-quantity limit, not a finding about the strategy."
            ),
            "usable_folds": len(usable),
        }

    comp_verdict = comparison.get("verdict")
    if comp_verdict == "INSUFFICIENT_SAMPLE":
        return {
            "verdict": "INSUFFICIENT_SAMPLE",
            "reason": comparison.get("reason"),
            "usable_folds": len(usable),
        }

    positive = sum(1 for f in usable if (f.get("oos_return_pct") or 0) > 0)
    consistency = positive / len(usable)

    if comp_verdict == "STRATEGY_SUPERIOR" and consistency >= 0.6:
        verdict, reason = "GENERALIZES", (
            f"Positive out-of-sample return in {positive}/{len(usable)} folds "
            f"and the strategy beat the baseline with non-overlapping intervals."
        )
    elif comp_verdict == "BASELINE_SUPERIOR":
        verdict, reason = "DOES_NOT_GENERALIZE", (
            f"The baseline outperformed out-of-sample with non-overlapping "
            f"intervals across {len(usable)} fold(s)."
        )
    else:
        verdict, reason = "INCONCLUSIVE", (
            f"Out-of-sample evidence across {len(usable)} fold(s) does not "
            f"separate the strategies: {comparison.get('reason')}"
        )

    return {
        "verdict": verdict,
        "reason": reason,
        "usable_folds": len(usable),
        "folds_positive": positive,
        "consistency": round(consistency, 4),
    }
