"""Frozen research cohorts (G2 §6).

An experiment's population must be fixed at the moment it starts. If a
wallet is added, removed, re-ingested or re-scored afterwards, the
experiment's result must not change — otherwise a reported number cannot
be reproduced, and "the numbers moved" becomes indistinguishable from "the
code changed".

So every experiment records a MANIFEST: which wallets were included, which
were excluded and why, and the eligibility snapshot for each at that
instant. The manifest is persisted with the experiment and is what a rerun
replays against.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Optional, List, Dict, Sequence, Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.wallet import TrackedWallet
from app.services.wallets.eligibility import (
    EligibilityDecision, MIN_SETTLED_TRADES, evaluate_population, summarise,
)

COHORT_VERSION = "cohort_v1"


@dataclass
class CohortManifest:
    """The frozen population of one experiment."""

    cohort_version: str
    frozen_at: str
    min_settled_trades: int
    included: List[dict] = field(default_factory=list)
    excluded: List[dict] = field(default_factory=list)
    summary: dict = field(default_factory=dict)
    fingerprint: str = ""

    @property
    def addresses(self) -> List[str]:
        return [w["wallet_address"] for w in self.included]

    @property
    def wallet_ids(self) -> List[str]:
        return [w["wallet_id"] for w in self.included]

    def as_dict(self) -> dict:
        return asdict(self)


def _fingerprint(included: Sequence[dict], min_settled: int) -> str:
    """Stable hash of the population.

    Covers the wallet set AND each wallet's settled-trade count, so a
    cohort whose underlying data changed does not silently pass as the
    same population.
    """
    payload = json.dumps(
        {
            "min_settled_trades": min_settled,
            "wallets": sorted(
                (w["wallet_address"], w["settled_trade_count"])
                for w in included
            ),
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def _entry(d: EligibilityDecision) -> dict:
    """One manifest row — the eligibility snapshot, not a live lookup."""
    return {
        "wallet_id": d.wallet_id,
        "wallet_address": d.wallet_address,
        "eligible": d.eligible,
        "status": d.status,
        "reason": d.reason,
        "reasons": list(d.reasons),
        "settled_trade_count": d.settled_trade_count,
        "open_trade_count": d.open_trade_count,
        "unresolved_trade_count": d.unresolved_trade_count,
        "data_quality": d.data_quality,
        "history_start": d.history_start,
        "history_end": d.history_end,
        "ingestion_status": d.ingestion_status,
        "reconstruction_status": d.reconstruction_status,
        "provenance": d.provenance,
        "snapshot_at": d.evaluated_at,
    }


async def freeze_cohort(
    db: AsyncSession,
    *,
    addresses: Optional[Sequence[str]] = None,
    expected_user_id=None,
    min_settled_trades: int = MIN_SETTLED_TRADES,
) -> CohortManifest:
    """Evaluate the registry once and freeze the result.

    Called at the START of an experiment. Everything downstream works from
    the returned manifest rather than re-querying TrackedWallet, so a
    concurrent wallet addition cannot change a running experiment.
    """
    decisions = await evaluate_population(
        db,
        addresses=addresses,
        expected_user_id=expected_user_id,
        min_settled_trades=min_settled_trades,
    )

    included = [_entry(d) for d in decisions if d.eligible]
    excluded = [_entry(d) for d in decisions if not d.eligible]

    return CohortManifest(
        cohort_version=COHORT_VERSION,
        frozen_at=datetime.now(timezone.utc).isoformat(),
        min_settled_trades=min_settled_trades,
        included=included,
        excluded=excluded,
        summary=summarise(decisions),
        fingerprint=_fingerprint(included, min_settled_trades),
    )


async def load_cohort_wallets(
    db: AsyncSession, manifest: CohortManifest
) -> List[TrackedWallet]:
    """Load exactly the wallets the manifest froze — no more, no less.

    Looked up by id rather than re-running eligibility, because the whole
    point is that the population cannot drift after freezing.
    """
    import uuid as _uuid
    from sqlalchemy import select

    ids = [_uuid.UUID(i) for i in manifest.wallet_ids]
    if not ids:
        return []
    rows = (await db.execute(
        select(TrackedWallet).where(TrackedWallet.id.in_(ids))
    )).scalars().all()

    found = {str(w.id) for w in rows}
    missing = [i for i in manifest.wallet_ids if i not in found]
    if missing:
        # A purged wallet makes the experiment unreproducible. Say so
        # rather than quietly running on a smaller population.
        raise ValueError(
            f"Cohort {manifest.fingerprint} references {len(missing)} wallet(s) "
            f"that no longer exist: {missing}. The experiment cannot be "
            f"reproduced against the current database."
        )
    return list(rows)


def manifest_from_dict(payload: dict) -> CohortManifest:
    """Rehydrate a persisted manifest."""
    return CohortManifest(
        cohort_version=payload.get("cohort_version", COHORT_VERSION),
        frozen_at=payload.get("frozen_at", ""),
        min_settled_trades=payload.get("min_settled_trades", MIN_SETTLED_TRADES),
        included=payload.get("included", []),
        excluded=payload.get("excluded", []),
        summary=payload.get("summary", {}),
        fingerprint=payload.get("fingerprint", ""),
    )
