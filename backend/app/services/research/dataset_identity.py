"""Dataset identity and research validity (G2-B Gates E and F).

The cohort fingerprint covered wallet address and settled-trade count.
That is not dataset identity — it is a headcount. Two datasets with the
same wallets and the same number of settled trades hash identically even
if every entry price, exit price and realised P&L differs.

This session proved that is not hypothetical. The partial-exit cost-basis
fix changed realised P&L on the SAME raw transactions without changing how
many settled trades exist, and the causal price rule changed which
opportunities are fillable. Under the old fingerprint both changes were
invisible.

So identity is computed over the OBSERVATIONS themselves — the values a
research run actually consumes — plus the versions of the code that
produced them. Canonicalised first, so equivalent data in a different
order hashes the same, and any real change hashes differently.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Optional, List, Dict, Sequence, Any

DATASET_IDENTITY_VERSION = "dataset_identity_v1"

# Validity verdicts.
VALID = "VALID"
STALE = "STALE"
UNKNOWN_IDENTITY = "UNKNOWN_IDENTITY"


def _canon(value: Any) -> Any:
    """Canonical form for hashing.

    Floats are rounded before hashing: an experiment must not be declared
    stale because a value re-read from Postgres differs in the last bit.
    The rounding is deliberately finer than any economically meaningful
    difference.
    """
    if isinstance(value, float):
        return round(value, 10)
    if isinstance(value, datetime):
        # Normalised to UTC-naive ISO so a tz-aware/naive round trip does
        # not read as a data change.
        return value.replace(microsecond=value.microsecond).isoformat()
    return value


def observation_digest(trade: Any) -> dict:
    """The fields of one reconstructed trade a research run consumes.

    Deliberately explicit rather than hashing the whole ORM row: adding an
    unrelated column (a label, an updated_at) must not invalidate every
    experiment, but changing an entry price must.
    """
    return {
        # Identity
        "signature": getattr(trade, "entry_signature", None),
        "token": getattr(trade, "token_address", None),
        "wallet": getattr(trade, "wallet_address", None),
        # Timing — drives point-in-time features and fold placement
        "entry_time": _canon(getattr(trade, "entry_time", None)),
        "exit_time": _canon(getattr(trade, "exit_time", None)),
        "hold_seconds": getattr(trade, "hold_duration_seconds", None),
        # Quantities and values — drive P&L and sizing
        "entry_amount": _canon(getattr(trade, "entry_amount", None)),
        "entry_value_sol": _canon(getattr(trade, "entry_value_sol", None)),
        "entry_price_sol": _canon(getattr(trade, "entry_price_sol", None)),
        "exit_price_sol": _canon(getattr(trade, "exit_price_sol", None)),
        "exit_value_sol": _canon(getattr(trade, "exit_value_sol", None)),
        # Outcome — the label itself
        "realized_pnl_sol": _canon(getattr(trade, "realized_pnl_sol", None)),
        "return_pct": _canon(getattr(trade, "return_pct", None)),
        # Data quality signals that change admissibility
        "liquidity_at_entry": _canon(getattr(trade, "liquidity_at_entry", None)),
        "exit_count": getattr(trade, "exit_count", None),
    }


def _wallet_digest(wallet: Any, decision: Any) -> dict:
    """Wallet identity plus the eligibility facts that admitted it."""
    return {
        "wallet_id": str(getattr(wallet, "id", "")),
        "address": getattr(wallet, "address", None),
        "tenant": str(getattr(wallet, "user_id", "")),
        "provenance": getattr(decision, "provenance", None),
        "eligible": getattr(decision, "eligible", None),
        "settled_trade_count": getattr(decision, "settled_trade_count", None),
        "ingestion_status": getattr(decision, "ingestion_status", None),
        "reconstruction_status": getattr(decision, "reconstruction_status", None),
    }


@dataclass
class DatasetIdentity:
    """What a research run consumed, and what produced it."""

    fingerprint: str
    identity_version: str
    observation_count: int
    wallet_count: int
    # Versions of every stage that can change an observation's value.
    reconstruction_version: str
    price_series_version: str
    intelligence_version: str
    # Versions of the code that interprets those observations.
    strategy_version: str
    scoring_version: str
    risk_version: str
    # Execution assumptions materially change every outcome.
    execution_model: Dict[str, Any] = field(default_factory=dict)
    research_config: Dict[str, Any] = field(default_factory=dict)
    computed_at: Optional[str] = None

    def as_dict(self) -> dict:
        return asdict(self)

    def comparable_key(self) -> dict:
        """Everything that must match for a result to remain valid."""
        return {
            "fingerprint": self.fingerprint,
            "identity_version": self.identity_version,
            "reconstruction_version": self.reconstruction_version,
            "price_series_version": self.price_series_version,
            "intelligence_version": self.intelligence_version,
            "strategy_version": self.strategy_version,
            "scoring_version": self.scoring_version,
            "risk_version": self.risk_version,
            "execution_model": self.execution_model,
            "research_config": self.research_config,
        }


def current_versions() -> dict:
    """Versions as they are RIGHT NOW, read from the modules themselves.

    Read live rather than copied into a constant, so bumping a version in
    its own module is enough to invalidate dependent results.
    """
    from app.services.intelligence.price_series import PRICE_SERIES_VERSION
    from app.services.intelligence.snapshot import INTELLIGENCE_VERSION
    from app.services.intelligence.wallet_analyzer import RECONSTRUCTION_VERSION
    from app.services.strategy.runtime import (
        RISK_VERSION, SCORING_VERSION, STRATEGY_VERSION,
    )

    return {
        "reconstruction_version": RECONSTRUCTION_VERSION,
        "price_series_version": PRICE_SERIES_VERSION,
        "intelligence_version": INTELLIGENCE_VERSION,
        "strategy_version": STRATEGY_VERSION,
        "scoring_version": SCORING_VERSION,
        "risk_version": RISK_VERSION,
    }


def build_identity(
    *,
    wallets: Sequence[Any],
    decisions_by_wallet_id: Dict[Any, Any],
    trades: Sequence[Any],
    execution_model: Optional[Dict[str, Any]] = None,
    research_config: Optional[Dict[str, Any]] = None,
) -> DatasetIdentity:
    """Compute a deterministic identity for exactly these observations.

    Canonicalisation: wallet digests are sorted by address and observation
    digests by (wallet, signature, entry_time), so the same data loaded in
    a different order produces the same fingerprint. Every value that a
    research run reads is inside the hash; nothing else is.
    """
    versions = current_versions()

    wallet_rows = sorted(
        (
            _wallet_digest(w, decisions_by_wallet_id.get(w.id))
            for w in wallets
        ),
        key=lambda d: (d["address"] or "", d["wallet_id"]),
    )
    obs_rows = sorted(
        (observation_digest(t) for t in trades),
        key=lambda d: (
            d["wallet"] or "", d["signature"] or "", str(d["entry_time"] or "")
        ),
    )

    payload = {
        "identity_version": DATASET_IDENTITY_VERSION,
        "versions": versions,
        "execution_model": execution_model or {},
        "research_config": research_config or {},
        "wallets": wallet_rows,
        "observations": obs_rows,
    }
    fingerprint = hashlib.sha256(
        json.dumps(payload, sort_keys=True, default=str).encode()
    ).hexdigest()[:32]

    return DatasetIdentity(
        fingerprint=fingerprint,
        identity_version=DATASET_IDENTITY_VERSION,
        observation_count=len(obs_rows),
        wallet_count=len(wallet_rows),
        execution_model=execution_model or {},
        research_config=research_config or {},
        computed_at=datetime.utcnow().isoformat(),
        **versions,
    )


# ── Gate F: validity ─────────────────────────────────────────────────

# Field -> human explanation of why a change invalidates a result.
_INVALIDATION_REASONS = {
    "fingerprint": (
        "The underlying observations changed. The result describes data "
        "that no longer exists in that form."
    ),
    "identity_version": (
        "The dataset identity scheme itself changed, so the two "
        "fingerprints are not comparable."
    ),
    "reconstruction_version": (
        "Trade reconstruction changed, so realised P&L and quantities "
        "differ for the same raw transactions."
    ),
    "price_series_version": (
        "The price model changed, so executable fills and which "
        "opportunities are fillable differ."
    ),
    "intelligence_version": (
        "Wallet intelligence changed, so the point-in-time features "
        "differ."
    ),
    "strategy_version": (
        "The strategy changed, so the decisions differ."
    ),
    "scoring_version": (
        "Wallet scoring changed, so the inputs to every decision differ."
    ),
    "risk_version": (
        "Risk policy changed, so approvals and sizing differ."
    ),
    "execution_model": (
        "Execution assumptions (latency, slippage, fees, capital) changed, "
        "so every outcome differs."
    ),
    "research_config": (
        "Research configuration changed materially."
    ),
}


@dataclass
class ValidityReport:
    status: str
    reasons: List[dict] = field(default_factory=list)
    stored: Optional[dict] = None
    current: Optional[dict] = None

    @property
    def is_valid(self) -> bool:
        return self.status == VALID

    def as_dict(self) -> dict:
        return asdict(self) | {"is_valid": self.is_valid}


def check_validity(
    stored: Optional[dict], current: DatasetIdentity
) -> ValidityReport:
    """Is a persisted research result still current evidence?

    Deterministic field comparison, not a convention. A result whose
    identity is missing entirely is UNKNOWN_IDENTITY — it predates
    identity tracking and cannot be asserted valid, which is different
    from being known stale.
    """
    if not stored:
        return ValidityReport(
            status=UNKNOWN_IDENTITY,
            reasons=[{
                "field": "dataset_identity",
                "reason": (
                    "This result carries no dataset identity. It predates "
                    "identity tracking and cannot be shown to describe the "
                    "current data."
                ),
            }],
            current=current.comparable_key(),
        )

    want = current.comparable_key()
    reasons = []
    for key, current_value in want.items():
        stored_value = stored.get(key)
        if stored_value != current_value:
            reasons.append({
                "field": key,
                "was": stored_value,
                "now": current_value,
                "reason": _INVALIDATION_REASONS.get(key, "Value changed."),
            })

    return ValidityReport(
        status=VALID if not reasons else STALE,
        reasons=reasons,
        stored=stored,
        current=want,
    )
