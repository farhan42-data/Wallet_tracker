"""Research configuration — deliberately separate from production (F11, F16).

Nothing in this module may be imported by the production decision path.
Phase F is discovery: it must be impossible for a research experiment to
change how a live or paper decision is made, even accidentally.

The separation is enforced two ways:

1. `RESEARCH_SCORING_CONFIG` is a distinct object from the production
   `ScoringWeights`. Research code never mutates the production one.
2. `assert_production_untouched()` fingerprints the production config and
   is asserted before and after every research run.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, asdict
from typing import Optional, List, Dict

RESEARCH_VERSION = "research_v1"

# Seed for every stochastic step in Phase F (F21).
RESEARCH_SEED = 20260816


@dataclass
class ResearchScoringConfig:
    """Candidate settings explored during research only.

    These are NOT applied to any live, paper or production decision. They
    exist so a research experiment can ask "what if the threshold were X"
    without touching the deployed rule.
    """

    name: str = "research_default"
    # Mirrors the production gate so research can measure it, not change it.
    min_wallet_score: float = 50.0
    skip_deteriorating: bool = False
    # Research-only knobs.
    tail_percentiles: List[float] = field(
        default_factory=lambda: [0.99, 0.95, 0.90, 0.80]
    )
    min_bucket_samples: int = 8
    min_model_train_samples: int = 30
    min_correlation_samples: int = 20

    def as_dict(self) -> dict:
        return asdict(self)


RESEARCH_SCORING_CONFIG = ResearchScoringConfig()


def production_fingerprint() -> str:
    """Stable hash of the production scoring configuration.

    Imported lazily so this module has no import-time dependency on the
    production path.
    """
    from app.services.intelligence.scoring import ScoringWeights

    weights = ScoringWeights()
    payload = json.dumps(
        {k: v for k, v in sorted(vars(weights).items())},
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def assert_production_untouched(before: str) -> str:
    """Raise if a research run altered production scoring (F16).

    Returns the current fingerprint so callers can record it.
    """
    after = production_fingerprint()
    if after != before:
        raise RuntimeError(
            "Research run modified the production scoring configuration "
            f"({before} -> {after}). Phase F must not change production."
        )
    return after


# ── Feature availability (F2) ───────────────────────────────────────
# Declared, not guessed. A feature listed UNAVAILABLE is never emitted as
# a number — it is reported as missing with the reason.

AVAILABLE = "AVAILABLE"
PARTIAL = "PARTIAL"
UNAVAILABLE = "UNAVAILABLE"


@dataclass
class FeatureSpec:
    name: str
    source: str
    availability: str
    note: str = ""

    def as_dict(self) -> dict:
        return asdict(self)
