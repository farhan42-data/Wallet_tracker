"""Composite wallet scoring (§3, §4, §7, §9).

Combines, for a single instant in time:

    long-term skill + recent form + trend + confidence + setup quality
      - survivorship / outlier penalties
    = overall wallet score

Design rules:

- **No single window decides anything** (§9). Recent form is itself a blend
  of several horizons, and it is only one input to the overall score.
- **Weights are data, not literals.** They live in `ScoringWeights` so they
  can be varied, persisted with a backtest, and validated out-of-sample.
  The defaults below are *starting points*, not validated optima — §7 and
  §12 require them to be tested before being trusted.
- **Confidence scales claims, it does not create them.** A high recent form
  on a thin sample is pulled toward the long-term estimate rather than
  taken at face value (§6).
- **Missing evidence is never a passing grade.** Absent components are
  dropped and the remaining weights renormalised; if too little is known,
  the score is `None`.
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Optional, List, Dict, Sequence

from app.services.intelligence.horizons import (
    CompletedTrade,
    OpenPosition,
    MultiHorizonProfile,
    build_multi_horizon_profile,
    completed_before,
)
from app.services.intelligence.confidence import (
    ConfidenceAssessment,
    assess_confidence,
)
from app.services.intelligence.recency import (
    DEFAULT_HALF_LIFE_TRADES,
    TrendAssessment,
    detect_trend,
    recency_weighted_mean,
    recency_weighted_win_rate,
    horizon_score_ladder,
    TREND_IMPROVING,
    TREND_DETERIORATING,
    TREND_INSUFFICIENT,
)
from app.services.intelligence.setup_similarity import SetupScore, score_setup


@dataclass
class ScoringWeights:
    """Configurable weights (§7). Defaults are unvalidated starting points."""

    # Recent-form blend across horizons (§3). Shorter windows react faster
    # but are noisier, so weight decreases with window length only mildly.
    recent_form_windows: Dict[str, float] = field(
        default_factory=lambda: {"10": 0.35, "15": 0.25, "25": 0.20, "50": 0.20}
    )

    # Overall composite (§7).
    w_long_term: float = 0.35
    w_recent_form: float = 0.30
    w_setup: float = 0.25
    w_trend: float = 0.10

    # Penalties.
    outlier_penalty_max: float = 15.0      # points removed at full dependence
    survivorship_penalty_max: float = 25.0  # points removed at 0 closed ratio

    # Trend adjustment, in points.
    trend_bonus: float = 8.0

    recency_half_life_trades: float = DEFAULT_HALF_LIFE_TRADES
    min_trades_for_score: int = 5

    def as_dict(self) -> dict:
        return asdict(self)


def _normalise_expectancy(expectancy_pct: Optional[float]) -> Optional[float]:
    """Map a per-trade expectancy in % to a 0-100 scale.

    Anchors: -20% -> 0, 0% -> 40, +25% -> 80, +50%+ -> 100. Chosen so that
    merely breaking even does not look like skill, while realistic memecoin
    edges are distinguishable rather than all saturating at 100.
    """
    if expectancy_pct is None:
        return None
    e = expectancy_pct
    if e <= -20:
        return 0.0
    if e >= 50:
        return 100.0
    if e <= 0:
        return round((e + 20) / 20 * 40, 4)          # -20..0  -> 0..40
    if e <= 25:
        return round(40 + (e / 25) * 40, 4)          # 0..25   -> 40..80
    return round(80 + ((e - 25) / 25) * 20, 4)       # 25..50  -> 80..100


@dataclass
class WalletScore:
    """Full scoring output at one instant (§7, §10)."""

    as_of: Optional[datetime]
    overall_score: Optional[float] = None
    long_term_skill: Optional[float] = None
    recent_form: Optional[float] = None
    setup_score: Optional[float] = None
    trend: str = TREND_INSUFFICIENT

    recent_confidence: Optional[float] = None
    long_term_confidence: Optional[float] = None

    completed_trades: int = 0
    open_positions: int = 0
    closed_ratio: Optional[float] = None

    outlier_penalty: float = 0.0
    survivorship_penalty: float = 0.0
    trend_adjustment: float = 0.0

    horizon_ladder: Dict[str, Optional[float]] = field(default_factory=dict)
    reasons: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    profile: Optional[MultiHorizonProfile] = None
    trend_detail: Optional[TrendAssessment] = None
    recent_confidence_detail: Optional[ConfidenceAssessment] = None
    long_term_confidence_detail: Optional[ConfidenceAssessment] = None
    setup_detail: Optional[SetupScore] = None
    weights: Optional[ScoringWeights] = None

    def as_dict(self) -> dict:
        return {
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "overall_score": self.overall_score,
            "long_term_skill": self.long_term_skill,
            "recent_form": self.recent_form,
            "setup_score": self.setup_score,
            "trend": self.trend,
            "recent_confidence": self.recent_confidence,
            "long_term_confidence": self.long_term_confidence,
            "completed_trades": self.completed_trades,
            "open_positions": self.open_positions,
            "closed_ratio": self.closed_ratio,
            "penalties": {
                "outlier": self.outlier_penalty,
                "survivorship": self.survivorship_penalty,
                "trend_adjustment": self.trend_adjustment,
            },
            "horizon_ladder": self.horizon_ladder,
            "reasons": self.reasons,
            "warnings": self.warnings,
            "detail": {
                "profile": self.profile.as_dict() if self.profile else None,
                "trend": self.trend_detail.as_dict() if self.trend_detail else None,
                "recent_confidence": (
                    self.recent_confidence_detail.as_dict()
                    if self.recent_confidence_detail else None
                ),
                "long_term_confidence": (
                    self.long_term_confidence_detail.as_dict()
                    if self.long_term_confidence_detail else None
                ),
                "setup": self.setup_detail.as_dict() if self.setup_detail else None,
            },
            "weights": self.weights.as_dict() if self.weights else None,
        }


def compute_recent_form(
    profile: MultiHorizonProfile, weights: ScoringWeights
) -> Optional[float]:
    """Blend several short horizons into one recent-form score (§3).

    Windows without a sufficient sample are dropped and the remaining
    weights renormalised, so a young wallet is not scored against windows
    it has not filled.
    """
    total_w = 0.0
    acc = 0.0
    for window, w in weights.recent_form_windows.items():
        h = profile.get(window)
        if h is None or not h.is_sufficient:
            continue
        normalised = _normalise_expectancy(h.expectancy_pct)
        if normalised is None:
            continue
        acc += normalised * w
        total_w += w

    if total_w <= 0:
        return None
    return round(acc / total_w, 2)


def compute_long_term_skill(
    profile: MultiHorizonProfile, weights: ScoringWeights
) -> Optional[float]:
    """Long-run skill from all validated history (§4)."""
    all_h = profile.get("all")
    if all_h is None or not all_h.is_sufficient:
        return None
    return _normalise_expectancy(all_h.expectancy_pct)


def score_wallet(
    trades: Sequence[CompletedTrade],
    positions: Sequence[OpenPosition] = (),
    as_of: Optional[datetime] = None,
    current_setup: Optional[Dict[str, Optional[float]]] = None,
    weights: Optional[ScoringWeights] = None,
) -> WalletScore:
    """Score a wallet as it would have been scored at `as_of` (§7, §13).

    Every input is filtered to information available at `as_of`; nothing
    that happened afterwards can influence the result.
    """
    w = weights or ScoringWeights()
    known = completed_before(trades, as_of)

    profile = build_multi_horizon_profile(trades, positions, as_of)
    score = WalletScore(
        as_of=as_of,
        profile=profile,
        weights=w,
        completed_trades=profile.completed_count,
        open_positions=profile.open_count,
    )
    score.horizon_ladder = horizon_score_ladder(profile.horizons)

    total_positions = profile.completed_count + profile.open_count
    if total_positions > 0:
        score.closed_ratio = round(profile.completed_count / total_positions, 4)

    if profile.completed_count < w.min_trades_for_score:
        score.warnings.append(
            f"Only {profile.completed_count} completed trade(s) known at this "
            f"point; a minimum of {w.min_trades_for_score} is required before "
            f"any score is produced."
        )
        return score

    # ── Components ──────────────────────────────────────────────────
    score.long_term_skill = compute_long_term_skill(profile, w)
    score.recent_form = compute_recent_form(profile, w)

    all_h = profile.get("all")
    score.long_term_confidence_detail = assess_confidence(
        wins=all_h.wins, n=all_h.sample_size,
        returns=[t.return_pct for t in known],
    )
    score.long_term_confidence = score.long_term_confidence_detail.confidence_score

    recent_slice = known[-10:]
    score.recent_confidence_detail = assess_confidence(
        wins=sum(1 for t in recent_slice if t.is_win),
        n=len(recent_slice),
        returns=[t.return_pct for t in recent_slice],
    )
    score.recent_confidence = score.recent_confidence_detail.confidence_score

    score.trend_detail = detect_trend(known)
    score.trend = score.trend_detail.trend

    if current_setup:
        score.setup_detail = score_setup(known, current_setup)
        score.setup_score = score.setup_detail.score

    # ── Shrink recent form toward long-term when the sample is thin ──
    # A blazing last-10 on low confidence should not dominate (§6, §9).
    effective_recent = score.recent_form
    if (
        score.recent_form is not None
        and score.long_term_skill is not None
        and score.recent_confidence is not None
    ):
        k = score.recent_confidence / 100.0
        effective_recent = round(
            k * score.recent_form + (1 - k) * score.long_term_skill, 2
        )
        if abs(effective_recent - score.recent_form) >= 1.0:
            score.reasons.append(
                f"Recent form {score.recent_form:.0f} shrunk to "
                f"{effective_recent:.0f} toward the long-term estimate, "
                f"because recent confidence is only "
                f"{score.recent_confidence:.0f}/100."
            )

    # ── Weighted composite over available components ────────────────
    parts = [
        (score.long_term_skill, w.w_long_term, "long-term skill"),
        (effective_recent, w.w_recent_form, "recent form"),
        (score.setup_score, w.w_setup, "setup quality"),
    ]
    acc = 0.0
    total_w = 0.0
    for value, weight, _label in parts:
        if value is None:
            continue
        acc += value * weight
        total_w += weight

    if total_w <= 0:
        score.warnings.append(
            "No scoring component had sufficient evidence; no score produced."
        )
        return score

    base = acc / total_w

    # ── Trend adjustment ────────────────────────────────────────────
    if score.trend == TREND_IMPROVING:
        score.trend_adjustment = w.trend_bonus
        score.reasons.append(score.trend_detail.explanation)
    elif score.trend == TREND_DETERIORATING:
        score.trend_adjustment = -w.trend_bonus
        score.warnings.append(score.trend_detail.explanation)

    # ── Penalties ───────────────────────────────────────────────────
    if all_h and all_h.outlier_dependence is not None:
        score.outlier_penalty = round(
            all_h.outlier_dependence * w.outlier_penalty_max, 2
        )
        if all_h.outlier_dependence >= 0.5:
            score.warnings.append(
                f"{all_h.outlier_dependence:.0%} of gross profit comes from a "
                f"single trade — the record depends heavily on one outcome."
            )

    if score.closed_ratio is not None and score.closed_ratio < 1.0:
        score.survivorship_penalty = round(
            (1.0 - score.closed_ratio) * w.survivorship_penalty_max, 2
        )
        if score.closed_ratio < 0.5:
            score.warnings.append(
                f"Only {score.closed_ratio:.0%} of positions were ever closed; "
                f"{profile.open_count} remain open and unresolved, so completed-"
                f"trade statistics overstate performance."
            )

    final = base + score.trend_adjustment - score.outlier_penalty - score.survivorship_penalty
    score.overall_score = round(max(0.0, min(100.0, final)), 2)

    if score.long_term_skill is not None:
        score.reasons.append(
            f"Long-term skill {score.long_term_skill:.0f}/100 over "
            f"{all_h.sample_size} completed trades "
            f"(confidence {score.long_term_confidence:.0f}/100)."
        )
    if score.setup_score is not None:
        score.reasons.append(
            f"Current setup scores {score.setup_score:.0f}/100 against this "
            f"wallet's own winning setups."
        )
    elif current_setup and score.setup_detail and score.setup_detail.note:
        score.warnings.append(score.setup_detail.note)

    return score
