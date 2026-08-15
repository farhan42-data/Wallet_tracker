"""Current-setup scoring from the wallet's own history (§8).

Separates *wallet quality* from *trade quality*. A skilled wallet can take
a trade that looks nothing like the trades it is skilled at.

Approach: for each setup feature (liquidity, market cap, token age,
position size), split the wallet's completed trades into those that
succeeded and those that failed, then ask how much more the current trade
resembles the winners than the losers. Resemblance is measured on a
log scale, because these quantities span orders of magnitude — the
difference between $1K and $10K liquidity matters far more than between
$501K and $510K.

The score is evidence-driven: with no history for a feature, that feature
contributes nothing rather than a made-up default. If no feature has
usable evidence the result is `None`, and callers must not treat that as
a passing score.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from statistics import median
from typing import Optional, List, Dict, Sequence

from app.services.intelligence.horizons import CompletedTrade

# A feature needs this many winners and losers before it can discriminate.
MIN_PER_CLASS = 3

FEATURES = ("liquidity_at_entry", "market_cap_at_entry", "token_age_minutes",
            "entry_value_sol")


@dataclass
class FeatureEvidence:
    """What the wallet's history says about one setup dimension."""

    feature: str
    winner_median: Optional[float] = None
    loser_median: Optional[float] = None
    current_value: Optional[float] = None
    similarity: Optional[float] = None   # 0-1, higher = more like winners
    discriminative: bool = False
    note: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "feature": self.feature,
            "winner_median": self.winner_median,
            "loser_median": self.loser_median,
            "current_value": self.current_value,
            "similarity": self.similarity,
            "discriminative": self.discriminative,
            "note": self.note,
        }


@dataclass
class SetupScore:
    """How much the current trade resembles this wallet's winners (§8)."""

    score: Optional[float] = None          # 0-100, None when no evidence
    features: List[FeatureEvidence] = field(default_factory=list)
    evidence_count: int = 0
    reasons: List[str] = field(default_factory=list)
    note: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "score": self.score,
            "evidence_count": self.evidence_count,
            "features": [f.as_dict() for f in self.features],
            "reasons": self.reasons,
            "note": self.note,
        }


def _log_distance(value: float, reference: float) -> float:
    """Distance on a log scale, guarding non-positive inputs."""
    v = max(value, 1e-12)
    r = max(reference, 1e-12)
    return abs(math.log10(v) - math.log10(r))


def _feature_similarity(
    current: float, winner_med: float, loser_med: float
) -> float:
    """How much more `current` resembles winners than losers, in [0,1].

    1.0 means it sits exactly at the winners' median; 0.0 means exactly at
    the losers'. Values between interpolate on log distance.
    """
    d_win = _log_distance(current, winner_med)
    d_lose = _log_distance(current, loser_med)
    total = d_win + d_lose
    if total <= 1e-12:
        # Winners and losers are indistinguishable on this feature.
        return 0.5
    return max(0.0, min(1.0, d_lose / total))


def _extract(trade: CompletedTrade, feature: str) -> Optional[float]:
    value = getattr(trade, feature, None)
    if value is None:
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def score_setup(
    history: Sequence[CompletedTrade],
    current: Dict[str, Optional[float]],
) -> SetupScore:
    """Score a prospective trade against the wallet's historical setups.

    `history` must already be point-in-time filtered (§13) — only trades
    whose outcome was known before the decision instant.
    `current` maps feature name to the prospective trade's value.
    """
    result = SetupScore()

    winners = [t for t in history if t.is_win]
    losers = [t for t in history if not t.is_win]

    if len(winners) < MIN_PER_CLASS or len(losers) < MIN_PER_CLASS:
        result.note = (
            f"Not enough resolved outcomes to learn this wallet's winning "
            f"setups ({len(winners)} winner(s), {len(losers)} loser(s); "
            f"need {MIN_PER_CLASS} of each). Setup score unavailable."
        )
        return result

    similarities: List[float] = []

    for feature in FEATURES:
        ev = FeatureEvidence(feature=feature)
        ev.current_value = current.get(feature)

        win_vals = [v for v in (_extract(t, feature) for t in winners) if v is not None]
        lose_vals = [v for v in (_extract(t, feature) for t in losers) if v is not None]

        if len(win_vals) < MIN_PER_CLASS or len(lose_vals) < MIN_PER_CLASS:
            ev.note = "Insufficient historical values for this feature."
            result.features.append(ev)
            continue

        ev.winner_median = round(median(win_vals), 8)
        ev.loser_median = round(median(lose_vals), 8)

        # If winners and losers look the same, the feature says nothing.
        separation = _log_distance(ev.winner_median, ev.loser_median)
        ev.discriminative = separation >= 0.1  # ~25% apart on a log scale

        if ev.current_value is None:
            ev.note = "No value supplied for the current trade."
            result.features.append(ev)
            continue

        if not ev.discriminative:
            ev.note = (
                "Winners and losers are indistinguishable on this feature; "
                "it carries no signal for this wallet."
            )
            result.features.append(ev)
            continue

        ev.similarity = round(
            _feature_similarity(ev.current_value, ev.winner_median, ev.loser_median), 4
        )
        similarities.append(ev.similarity)
        result.features.append(ev)

        direction = "resembles" if ev.similarity >= 0.5 else "differs from"
        result.reasons.append(
            f"{feature}: {ev.current_value:.4g} {direction} this wallet's "
            f"winning setups (winners ~{ev.winner_median:.4g}, "
            f"losers ~{ev.loser_median:.4g})."
        )

    result.evidence_count = len(similarities)

    if not similarities:
        result.note = (
            "No setup feature had both discriminative history and a current "
            "value. Setup score unavailable — do not treat this as passing."
        )
        return result

    result.score = round(sum(similarities) / len(similarities) * 100.0, 2)
    return result


def setup_features_from_trade(trade: CompletedTrade) -> Dict[str, Optional[float]]:
    """Extract the feature vector for a historical trade, for backtesting."""
    return {f: _extract(trade, f) for f in FEATURES}
