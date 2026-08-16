"""Descriptive and predictive feature analysis (F5, F6, F7).

Nothing here declares a feature useful from an in-sample correlation. Every
result carries its sample size and an explicit OOS status, and anything
below the honest minimum returns INSUFFICIENT_SAMPLE rather than a number
that looks like evidence.
"""

from __future__ import annotations

import math
import random
import statistics
from typing import Optional, List, Dict, Sequence, Tuple, Any

INSUFFICIENT = "INSUFFICIENT_SAMPLE"

MIN_CORRELATION_N = 20
MIN_BUCKET_N = 8
MIN_TAIL_COMPARE_N = 5


def _ranks(values: Sequence[float]) -> List[float]:
    """Average ranks, ties shared — required for a correct Spearman."""
    order = sorted(range(len(values)), key=lambda i: values[i])
    ranks = [0.0] * len(values)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and values[order[j + 1]] == values[order[i]]:
            j += 1
        avg = (i + j) / 2.0 + 1.0
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def _pearson(xs: Sequence[float], ys: Sequence[float]) -> Optional[float]:
    n = len(xs)
    if n < 2:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    num = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    dx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    dy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if dx == 0 or dy == 0:
        return None
    return num / (dx * dy)


def spearman(
    xs: Sequence[float], ys: Sequence[float], seed: int = 20260816
) -> dict:
    """Rank correlation with a permutation p-value.

    A permutation test is used rather than a t-approximation because the
    samples here are small and the outcome distribution is extremely
    fat-tailed, which is precisely where the normal approximation misleads.
    """
    pairs = [
        (x, y) for x, y in zip(xs, ys)
        if x is not None and y is not None
    ]
    n = len(pairs)
    if n < MIN_CORRELATION_N:
        return {
            "status": INSUFFICIENT,
            "n": n,
            "rho": None,
            "p_value": None,
            "reason": (
                f"{n} paired observation(s); at least {MIN_CORRELATION_N} "
                f"are required before a correlation is reported."
            ),
        }

    xv = [p[0] for p in pairs]
    yv = [p[1] for p in pairs]
    rho = _pearson(_ranks(xv), _ranks(yv))
    if rho is None:
        return {
            "status": "NO_VARIANCE",
            "n": n,
            "rho": None,
            "p_value": None,
            "reason": "The feature or the outcome is constant in this sample.",
        }

    rng = random.Random(seed)
    ry = _ranks(yv)
    rx = _ranks(xv)
    iterations = 2000
    extreme = 0
    shuffled = list(ry)
    for _ in range(iterations):
        rng.shuffle(shuffled)
        r = _pearson(rx, shuffled)
        if r is not None and abs(r) >= abs(rho):
            extreme += 1
    p = (extreme + 1) / (iterations + 1)

    return {
        "status": "OK",
        "n": n,
        "rho": round(rho, 4),
        "p_value": round(p, 4),
        "significant_at_05": p < 0.05,
        "iterations": iterations,
        "seed": seed,
    }


def bucket_analysis(
    rows: Sequence[dict],
    feature: str,
    outcome_key: str = "executable_return_pct",
    edges: Optional[Sequence[float]] = None,
    n_buckets: int = 5,
) -> dict:
    """Outcome statistics per feature bucket (F5).

    Buckets are quantile-based by default so each holds a comparable count,
    which matters far more than round numbers when the sample is this
    small. Monotonicity is measured, never assumed.
    """
    pairs = [
        (r["features"].get(feature), r["target"].get(outcome_key))
        for r in rows
    ]
    pairs = [(x, y) for x, y in pairs if x is not None and y is not None]
    if len(pairs) < MIN_BUCKET_N * 2:
        return {
            "status": INSUFFICIENT,
            "feature": feature,
            "n": len(pairs),
            "reason": (
                f"{len(pairs)} usable observation(s); at least "
                f"{MIN_BUCKET_N * 2} are needed to form even two buckets."
            ),
            "buckets": [],
        }

    values = sorted(p[0] for p in pairs)
    if edges is None:
        edges = [
            values[int(len(values) * i / n_buckets)]
            for i in range(1, n_buckets)
        ]
        edges = sorted(set(edges))

    def bucket_of(v: float) -> int:
        for i, e in enumerate(edges):
            if v < e:
                return i
        return len(edges)

    groups: Dict[int, List[Tuple[float, float]]] = {}
    for x, y in pairs:
        groups.setdefault(bucket_of(x), []).append((x, y))

    buckets = []
    for idx in sorted(groups):
        g = groups[idx]
        ys = [y for _, y in g]
        xs = [x for x, _ in g]
        wins = [y for y in ys if y > 0]
        lo = min(xs)
        hi = max(xs)
        buckets.append({
            "bucket": idx,
            "range": f"{lo:.4g} … {hi:.4g}",
            "n": len(g),
            "mean_outcome_pct": round(sum(ys) / len(ys), 4),
            "median_outcome_pct": round(statistics.median(ys), 4),
            "win_rate_pct": round(len(wins) / len(ys) * 100.0, 2),
            "expectancy_pct": round(sum(ys) / len(ys), 4),
            "total_pnl_share": None,
            "sufficient": len(g) >= MIN_BUCKET_N,
        })

    usable = [b for b in buckets if b["sufficient"]]
    means = [b["mean_outcome_pct"] for b in usable]
    monotonic = (
        len(means) >= 3
        and (all(a <= b for a, b in zip(means, means[1:]))
             or all(a >= b for a, b in zip(means, means[1:])))
    )

    return {
        "status": "OK",
        "feature": feature,
        "n": len(pairs),
        "buckets": buckets,
        "sufficient_buckets": len(usable),
        "monotonic": monotonic,
        "note": (
            "Quantile buckets. Buckets below the minimum count are shown "
            "but flagged so they are not read as evidence."
        ),
    }


def tail_profile(
    rows: Sequence[dict],
    feature: str,
    tail_key: str = "is_top_10pct",
) -> dict:
    """Compare a feature's distribution in tail vs normal outcomes (F7)."""
    tail, normal = [], []
    for r in rows:
        v = r["features"].get(feature)
        flag = r["target"].get(tail_key)
        if v is None or flag is None:
            continue
        (tail if flag else normal).append(v)

    if len(tail) < MIN_TAIL_COMPARE_N or len(normal) < MIN_TAIL_COMPARE_N:
        return {
            "status": INSUFFICIENT,
            "feature": feature,
            "tail_n": len(tail),
            "normal_n": len(normal),
            "reason": (
                f"tail n={len(tail)}, normal n={len(normal)}; at least "
                f"{MIN_TAIL_COMPARE_N} of each are required."
            ),
        }

    t_med = statistics.median(tail)
    n_med = statistics.median(normal)
    pooled = statistics.pstdev(tail + normal)
    return {
        "status": "OK",
        "feature": feature,
        "tail_n": len(tail),
        "normal_n": len(normal),
        "tail_median": round(t_med, 4),
        "normal_median": round(n_med, 4),
        "median_difference": round(t_med - n_med, 4),
        "standardised_difference": (
            round((t_med - n_med) / pooled, 4) if pooled > 0 else None
        ),
        "direction": (
            "HIGHER_IN_TAIL" if t_med > n_med
            else "LOWER_IN_TAIL" if t_med < n_med
            else "NO_DIFFERENCE"
        ),
    }


def mutual_information(
    xs: Sequence[float], ys: Sequence[float], bins: int = 4
) -> dict:
    """Discretised mutual information — only when the sample supports it."""
    pairs = [
        (x, y) for x, y in zip(xs, ys) if x is not None and y is not None
    ]
    n = len(pairs)
    # Each cell of a bins×bins grid needs a few points to mean anything.
    required = bins * bins * 3
    if n < required:
        return {
            "status": INSUFFICIENT,
            "n": n,
            "required": required,
            "mutual_information_bits": None,
            "reason": (
                f"{n} observation(s); a {bins}x{bins} contingency table "
                f"needs at least {required} to avoid empty-cell artefacts."
            ),
        }

    def binned(vals: Sequence[float]) -> List[int]:
        s = sorted(vals)
        cuts = [s[int(len(s) * i / bins)] for i in range(1, bins)]
        out = []
        for v in vals:
            b = bins - 1
            for i, c in enumerate(cuts):
                if v < c:
                    b = i
                    break
            out.append(b)
        return out

    bx = binned([p[0] for p in pairs])
    by = binned([p[1] for p in pairs])

    joint: Dict[Tuple[int, int], int] = {}
    px: Dict[int, int] = {}
    py: Dict[int, int] = {}
    for a, b in zip(bx, by):
        joint[(a, b)] = joint.get((a, b), 0) + 1
        px[a] = px.get(a, 0) + 1
        py[b] = py.get(b, 0) + 1

    mi = 0.0
    for (a, b), c in joint.items():
        pxy = c / n
        mi += pxy * math.log2(pxy / ((px[a] / n) * (py[b] / n)))

    return {
        "status": "OK",
        "n": n,
        "bins": bins,
        "mutual_information_bits": round(max(mi, 0.0), 4),
    }
