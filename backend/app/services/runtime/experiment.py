"""Explicit target selection for a bounded live-ingestion experiment.

Gate H must subscribe exactly ONE wallet. Normal operation subscribes
every MONITORING wallet, which is correct for production and wrong for a
controlled first contact with a live provider: seventeen wallets are
currently MONITORING, fourteen of them FIXTURE or synthetic.

The alternative — deactivating sixteen rows in Supabase — would mutate
production configuration to run an experiment, and would have to be
undone afterwards. This instead adds an explicit, opt-in runtime
restriction that mutates nothing.

Default behaviour is unchanged: with no target configured, the caller
subscribes MONITORING wallets exactly as before. The experiment must be
asked for, and it fails closed on anything ambiguous.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional, Sequence

from app.core.config import settings
from app.core.logging import get_logger
from app.services.wallets.provenance import effective_type

logger = get_logger(__name__)

#: base58 alphabet — Solana addresses exclude 0, O, I and l.
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


class ExperimentTargetError(RuntimeError):
    """The configured experiment target is not usable. Fail closed."""


@dataclass(frozen=True)
class WalletCandidate:
    """What the database already knows about a wallet."""

    address: str
    wallet_type: Optional[str]
    is_active: bool
    status: str


def is_valid_solana_address(address: str) -> bool:
    """Structurally valid base58 decoding to 32 bytes."""
    if not address or not (32 <= len(address) <= 44):
        return False
    if set(address) - set(_B58):
        return False
    value = 0
    for char in address:
        value = value * 58 + _B58.index(char)
    return 31 <= (value.bit_length() + 7) // 8 <= 32


def configured_targets() -> List[str]:
    """Addresses named by the experiment configuration, if any.

    Empty means "not an experiment" — the caller keeps its normal
    behaviour. This is the only thing that turns the restriction on.
    """
    raw = getattr(settings, "LIVE_EXPERIMENT_WALLETS", None) or ""
    return [part.strip() for part in raw.split(",") if part.strip()]


def experiment_requested() -> bool:
    return bool(configured_targets())


def resolve_targets(candidates: Sequence[WalletCandidate]) -> List[str]:
    """The wallets a bounded experiment may subscribe.

    `candidates` is what the database returned. Every rejection is a
    refusal to run, never a silent fallback to "subscribe everything" —
    the failure mode this exists to prevent.
    """
    targets = configured_targets()
    if not targets:
        raise ExperimentTargetError(
            "resolve_targets called with no experiment configured"
        )

    allow_multiple = bool(getattr(settings, "LIVE_EXPERIMENT_ALLOW_MULTIPLE", False))
    if len(targets) > 1 and not allow_multiple:
        raise ExperimentTargetError(
            f"{len(targets)} experiment targets configured but multiple "
            "targets were not explicitly requested. A Gate H run subscribes "
            "exactly one wallet; set LIVE_EXPERIMENT_ALLOW_MULTIPLE=true to "
            "override deliberately."
        )

    by_address = {c.address: c for c in candidates}
    resolved: List[str] = []

    for address in targets:
        if not is_valid_solana_address(address):
            raise ExperimentTargetError(
                f"Experiment target {address[:8]}… is not a structurally "
                "valid Solana address."
            )

        candidate = by_address.get(address)
        if candidate is None:
            raise ExperimentTargetError(
                f"Experiment target {address[:8]}… is not a tracked wallet."
            )
        if not candidate.is_active:
            raise ExperimentTargetError(
                f"Experiment target {address[:8]}… is not active."
            )
        if candidate.status != "MONITORING":
            raise ExperimentTargetError(
                f"Experiment target {address[:8]}… is {candidate.status}, "
                "not MONITORING."
            )

        # A fixture cannot supply real-world evidence, so it must not be
        # the subject of the experiment that exists to obtain it.
        if effective_type(address, candidate.wallet_type) != "REAL":
            raise ExperimentTargetError(
                f"Experiment target {address[:8]}… is not a REAL wallet "
                f"(type={candidate.wallet_type}). Gate H evidence cannot "
                "come from a fixture."
            )

        resolved.append(address)

    if not resolved:
        raise ExperimentTargetError("No usable experiment target resolved.")

    logger.warning(
        "LIVE EXPERIMENT MODE — subscription restricted",
        target_count=len(resolved),
        targets=[a[:8] + "…" for a in resolved],
    )
    return resolved
