"""Statistical confidence for wallet metrics (§6).

The problem this solves: 9 wins from 10 trades must not outrank 70 wins
from 100 trades. Point estimates alone cannot express that; interval
estimates can.

Methods and why each was chosen:

- **Wilson score interval** for win rate. Unlike the normal approximation,
  it stays inside [0,1] and behaves sensibly at small n and extreme
  proportions (0/5, 10/10), which is exactly the regime memecoin wallets
  live in.

- **Beta-Binomial posterior** with a Jeffreys prior, Beta(0.5, 0.5), for
  shrunken win probability. Jeffreys is the standard non-informative
  choice for a binomial proportion; it pulls a 10/10 record toward a
  believable value instead of asserting 100%.

- **Bootstrap percentile interval** for mean return, because per-trade
  returns on memecoins are violently non-normal (occasional +900%), so a
  t-interval would be misleading.

All intervals are two-sided at the configured level. We consistently score
off the **lower bound**, so a claim is only as strong as its weakest
defensible reading.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from typing import Optional, List, Sequence, Tuple

# z for a two-sided 95% interval.
Z_95 = 1.959963985
DEFAULT_BOOTSTRAP_ITERATIONS = 2000
# Fixed seed so confidence numbers are reproducible run-to-run (§58).
BOOTSTRAP_SEED = 20260815


def wilson_interval(
    successes: int, n: int, z: float = Z_95
) -> Tuple[float, float, float]:
    """Wilson score interval for a binomial proportion.

    Returns (lower, centre, upper), each in [0,1]. With n=0 returns the
    fully uninformative (0.0, 0.5, 1.0).
    """
    if n <= 0:
        return (0.0, 0.5, 1.0)

    successes = max(0, min(successes, n))
    p = successes / n
    z2 = z * z
    denom = 1.0 + z2 / n
    centre = (p + z2 / (2 * n)) / denom
    margin = (z / denom) * math.sqrt(p * (1 - p) / n + z2 / (4 * n * n))

    return (max(0.0, centre - margin), centre, min(1.0, centre + margin))


def beta_binomial_mean(
    successes: int, n: int, prior_a: float = 0.5, prior_b: float = 0.5
) -> float:
    """Posterior mean win probability under a Beta prior.

    Jeffreys prior Beta(0.5, 0.5) by default. A 10/10 record returns ~0.955
    rather than 1.0 — honest about what ten observations can establish.
    """
    if n < 0:
        return prior_a / (prior_a + prior_b)
    successes = max(0, min(successes, n))
    return (successes + prior_a) / (n + prior_a + prior_b)


def bootstrap_mean_interval(
    values: Sequence[float],
    iterations: int = DEFAULT_BOOTSTRAP_ITERATIONS,
    alpha: float = 0.05,
    seed: int = BOOTSTRAP_SEED,
) -> Tuple[Optional[float], Optional[float], Optional[float]]:
    """Percentile bootstrap interval for the mean.

    Returns (lower, point, upper), or (None, None, None) when there is too
    little data to resample meaningfully.
    """
    data = [v for v in values if v is not None]
    n = len(data)
    if n == 0:
        return (None, None, None)
    point = sum(data) / n
    if n < 3:
        # Resampling 1-2 points expresses no real uncertainty.
        return (None, point, None)

    rng = random.Random(seed)
    means: List[float] = []
    for _ in range(iterations):
        total = 0.0
        for _ in range(n):
            total += data[rng.randrange(n)]
        means.append(total / n)
    means.sort()

    lo_idx = int((alpha / 2) * iterations)
    hi_idx = min(iterations - 1, int((1 - alpha / 2) * iterations))
    return (means[lo_idx], point, means[hi_idx])


def sample_size_confidence(n: int, target: int = 50) -> float:
    """Confidence contribution from sample size alone, 0-100.

    Uses n/(n+k) saturating growth rather than a linear ramp, so early
    trades add a lot and later ones add progressively less. k is chosen so
    that n == target yields ~50.
    """
    if n <= 0:
        return 0.0
    k = max(1, target)
    return round(100.0 * n / (n + k), 4)


@dataclass
class ConfidenceAssessment:
    """How much the evidence supports the point estimate (§6)."""

    sample_size: int
    confidence_score: float                 # 0-100
    win_rate_point: Optional[float] = None  # observed, %
    win_rate_lower: Optional[float] = None  # Wilson lower bound, %
    win_rate_upper: Optional[float] = None
    win_rate_shrunk: Optional[float] = None  # Beta-Binomial posterior, %
    mean_return_point: Optional[float] = None
    mean_return_lower: Optional[float] = None
    mean_return_upper: Optional[float] = None
    interval_width_pct: Optional[float] = None
    is_reliable: bool = False
    note: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "sample_size": self.sample_size,
            "confidence_score": self.confidence_score,
            "win_rate_point": self.win_rate_point,
            "win_rate_lower": self.win_rate_lower,
            "win_rate_upper": self.win_rate_upper,
            "win_rate_shrunk": self.win_rate_shrunk,
            "mean_return_point": self.mean_return_point,
            "mean_return_lower": self.mean_return_lower,
            "mean_return_upper": self.mean_return_upper,
            "interval_width_pct": self.interval_width_pct,
            "is_reliable": self.is_reliable,
            "note": self.note,
        }


def assess_confidence(
    wins: int,
    n: int,
    returns: Sequence[float] = (),
    reliable_threshold: int = 30,
) -> ConfidenceAssessment:
    """Combine interval width and sample size into a 0-100 confidence.

    Two things reduce confidence: few observations, and a wide interval
    around the win rate. Both are folded in, weighted equally.
    """
    if n <= 0:
        return ConfidenceAssessment(
            sample_size=0,
            confidence_score=0.0,
            is_reliable=False,
            note="No completed trades — nothing can be inferred.",
        )

    lo, _, hi = wilson_interval(wins, n)
    width = hi - lo

    # A narrow interval is informative; a full-width one is not.
    interval_confidence = max(0.0, (1.0 - width)) * 100.0
    size_confidence = sample_size_confidence(n)
    score = round(0.5 * interval_confidence + 0.5 * size_confidence, 2)

    r_lo, r_point, r_hi = bootstrap_mean_interval(returns)

    note = None
    if n < 10:
        note = (
            f"Only {n} completed trade(s). Treat these figures as indicative, "
            f"not established."
        )
    elif n < reliable_threshold:
        note = (
            f"{n} completed trades is a small sample; the win rate could "
            f"plausibly be anywhere from {lo * 100:.0f}% to {hi * 100:.0f}%."
        )

    return ConfidenceAssessment(
        sample_size=n,
        confidence_score=score,
        win_rate_point=round(wins / n * 100.0, 4),
        win_rate_lower=round(lo * 100.0, 4),
        win_rate_upper=round(hi * 100.0, 4),
        win_rate_shrunk=round(beta_binomial_mean(wins, n) * 100.0, 4),
        mean_return_point=round(r_point, 4) if r_point is not None else None,
        mean_return_lower=round(r_lo, 4) if r_lo is not None else None,
        mean_return_upper=round(r_hi, 4) if r_hi is not None else None,
        interval_width_pct=round(width * 100.0, 4),
        is_reliable=n >= reliable_threshold,
        note=note,
    )
