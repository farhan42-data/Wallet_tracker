"""Recency weighting and skill-trend detection (§2, §5).

Recency weighting uses **exponential decay on trade age**, with a
configurable half-life. Age is measured in completed trades rather than
wall-clock time, because a wallet that traded 40 times last week and a
wallet that traded 40 times last year have both produced 40 observations —
what decays is how many trades ago the evidence is, not how many days.
(A time-based half-life is also provided for callers that want it.)

Trend detection uses a **Welch-style standardised difference** between the
recent window and the long-run baseline, not eyeballing a list of numbers.
That gives a reproducible rule that accounts for both effect size and
sample noise, so a wallet is not called IMPROVING on the strength of three
lucky trades.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from statistics import mean, pstdev
from typing import Optional, List, Sequence, Dict

from app.services.intelligence.horizons import CompletedTrade, HorizonMetrics

# Defaults — overridable via settings so they can be tuned and validated,
# never silently hardcoded (§2).
DEFAULT_HALF_LIFE_TRADES = 20.0
DEFAULT_HALF_LIFE_DAYS = 30.0

# Minimum observations before a trend claim is permitted at all.
MIN_TREND_RECENT = 5
MIN_TREND_BASELINE = 15

# |z| thresholds for the trend verdict. Chosen so a call requires a
# difference roughly one standard error out — deliberately conservative
# rather than reactive.
TREND_Z_THRESHOLD = 1.0

TREND_IMPROVING = "IMPROVING"
TREND_STABLE = "STABLE"
TREND_DETERIORATING = "DETERIORATING"
TREND_INSUFFICIENT = "INSUFFICIENT_DATA"


def trade_age_weights(
    n: int, half_life_trades: float = DEFAULT_HALF_LIFE_TRADES
) -> List[float]:
    """Exponential decay weights for `n` trades, oldest first.

    The most recent trade has weight 1.0; a trade `half_life_trades` older
    has weight 0.5. Returned oldest-first to match chronological ordering.
    """
    if n <= 0:
        return []
    if half_life_trades <= 0:
        return [1.0] * n

    lam = math.log(2.0) / half_life_trades
    # age 0 = most recent (last element)
    return [math.exp(-lam * (n - 1 - i)) for i in range(n)]


def time_decay_weights(
    trades: Sequence[CompletedTrade],
    as_of: datetime,
    half_life_days: float = DEFAULT_HALF_LIFE_DAYS,
) -> List[float]:
    """Exponential decay weights based on wall-clock age at `as_of`."""
    if not trades:
        return []
    if half_life_days <= 0:
        return [1.0] * len(trades)

    lam = math.log(2.0) / half_life_days
    weights = []
    for t in trades:
        age_days = max(0.0, (as_of - t.exit_time).total_seconds() / 86400.0)
        weights.append(math.exp(-lam * age_days))
    return weights


def recency_weighted_mean(
    values: Sequence[float], half_life_trades: float = DEFAULT_HALF_LIFE_TRADES
) -> Optional[float]:
    """Weighted mean of chronologically ordered values, recent weighted more."""
    if not values:
        return None
    w = trade_age_weights(len(values), half_life_trades)
    total_w = sum(w)
    if total_w <= 0:
        return None
    return sum(v * wi for v, wi in zip(values, w)) / total_w


def recency_weighted_win_rate(
    trades: Sequence[CompletedTrade],
    half_life_trades: float = DEFAULT_HALF_LIFE_TRADES,
) -> Optional[float]:
    """Win rate with recent outcomes weighted more heavily, as a percentage."""
    if not trades:
        return None
    w = trade_age_weights(len(trades), half_life_trades)
    total_w = sum(w)
    if total_w <= 0:
        return None
    won = sum(wi for t, wi in zip(trades, w) if t.is_win)
    return round(won / total_w * 100.0, 4)


@dataclass
class TrendAssessment:
    """Is this wallet improving, stable, or deteriorating? (§5)"""

    trend: str
    z_score: Optional[float] = None
    recent_mean_return: Optional[float] = None
    baseline_mean_return: Optional[float] = None
    delta: Optional[float] = None
    recent_n: int = 0
    baseline_n: int = 0
    horizon_scores: Dict[str, Optional[float]] = None
    explanation: str = ""

    def as_dict(self) -> dict:
        return {
            "trend": self.trend,
            "z_score": self.z_score,
            "recent_mean_return": self.recent_mean_return,
            "baseline_mean_return": self.baseline_mean_return,
            "delta": self.delta,
            "recent_n": self.recent_n,
            "baseline_n": self.baseline_n,
            "horizon_scores": self.horizon_scores or {},
            "explanation": self.explanation,
        }


def detect_trend(
    trades: Sequence[CompletedTrade],
    recent_window: int = 10,
    z_threshold: float = TREND_Z_THRESHOLD,
) -> TrendAssessment:
    """Compare recent form against the wallet's own long-run baseline.

    The comparison is a standardised difference of mean returns:

        z = (recent_mean - baseline_mean) / SE

    where SE combines the standard error of both samples (Welch form). This
    is reproducible and noise-aware: a large jump on a tiny sample yields a
    small z and therefore no claim.

    The baseline deliberately *excludes* the recent window, so the two
    samples are independent rather than overlapping.
    """
    ordered = sorted(trades, key=lambda t: t.exit_time)
    n = len(ordered)

    recent = ordered[-recent_window:] if n >= recent_window else ordered
    baseline = ordered[:-recent_window] if n > recent_window else []

    assessment = TrendAssessment(
        trend=TREND_INSUFFICIENT,
        recent_n=len(recent),
        baseline_n=len(baseline),
    )

    if len(recent) < MIN_TREND_RECENT or len(baseline) < MIN_TREND_BASELINE:
        assessment.explanation = (
            f"Need at least {MIN_TREND_RECENT} recent and "
            f"{MIN_TREND_BASELINE} prior completed trades to judge a trend; "
            f"have {len(recent)} and {len(baseline)}."
        )
        return assessment

    r_returns = [t.return_pct for t in recent]
    b_returns = [t.return_pct for t in baseline]

    r_mean, b_mean = mean(r_returns), mean(b_returns)
    r_sd, b_sd = pstdev(r_returns), pstdev(b_returns)

    se = math.sqrt((r_sd ** 2) / len(r_returns) + (b_sd ** 2) / len(b_returns))

    assessment.recent_mean_return = round(r_mean, 4)
    assessment.baseline_mean_return = round(b_mean, 4)
    assessment.delta = round(r_mean - b_mean, 4)

    if se == 0:
        # Zero variance in both samples: only a difference in means matters.
        if r_mean > b_mean:
            assessment.trend = TREND_IMPROVING
        elif r_mean < b_mean:
            assessment.trend = TREND_DETERIORATING
        else:
            assessment.trend = TREND_STABLE
        assessment.z_score = None
        assessment.explanation = (
            "Both samples have zero variance; compared means directly."
        )
        return assessment

    z = (r_mean - b_mean) / se
    assessment.z_score = round(z, 4)

    if z >= z_threshold:
        assessment.trend = TREND_IMPROVING
        assessment.explanation = (
            f"Recent {len(recent)} trades average {r_mean:+.2f}% versus "
            f"{b_mean:+.2f}% across the prior {len(baseline)} "
            f"(z={z:+.2f}); the improvement exceeds sampling noise."
        )
    elif z <= -z_threshold:
        assessment.trend = TREND_DETERIORATING
        assessment.explanation = (
            f"Recent {len(recent)} trades average {r_mean:+.2f}% versus "
            f"{b_mean:+.2f}% across the prior {len(baseline)} "
            f"(z={z:+.2f}); the decline exceeds sampling noise."
        )
    else:
        assessment.trend = TREND_STABLE
        assessment.explanation = (
            f"Recent {len(recent)} trades average {r_mean:+.2f}% versus "
            f"{b_mean:+.2f}% (z={z:+.2f}) — within normal variation."
        )

    return assessment


def horizon_score_ladder(
    horizons: Dict[str, HorizonMetrics]
) -> Dict[str, Optional[float]]:
    """Expectancy across each horizon, for the dashboard ladder (§21)."""
    return {
        k: (v.expectancy_pct if v.is_sufficient else None)
        for k, v in horizons.items()
    }
