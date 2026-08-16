"""The single authority on research eligibility (G2 §2).

Before this module every research subsystem decided for itself whether a
wallet "looked usable", and they disagreed. The Phase E walk-forward ran
on 350 observations while Phase F ran on 290 — the 60-trade gap was two
seeded fixtures whose trades the validation runner never filtered out.

So there is exactly one function that answers "may this wallet's data
enter research", it returns its reasoning, and every subsystem calls it.

A wallet is never silently included or silently excluded: every decision
carries the full list of checks that failed, and every check names the
observed value against the requirement.
"""

from __future__ import annotations

from dataclasses import dataclass, field, asdict
from datetime import datetime
from typing import Optional, List, Dict, Sequence, Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.transaction import WalletTrade
from app.models.wallet import TrackedWallet
from app.services.wallets.provenance import (
    effective_type, is_valid_solana_address, REAL,
)
from app.services.wallets.status import data_quality_tier, QUALIFYING_TIERS

# ── Exclusion reasons. Stable strings; the UI and the cohort manifest
# both quote them, so they are part of the contract.
INVALID_ADDRESS = "INVALID_ADDRESS"
TEST_FIXTURE = "TEST_FIXTURE"
NOT_ACTIVE = "REMOVED_FROM_TRACKING"
WRONG_OWNER = "OWNED_BY_ANOTHER_USER"
INGESTION_INCOMPLETE = "HISTORICAL_DATA_INCOMPLETE"
INGESTION_FAILED = "INGESTION_FAILED"
RECONSTRUCTION_INCOMPLETE = "TRADE_RECONSTRUCTION_INCOMPLETE"
INSUFFICIENT_HISTORY = "INSUFFICIENT_SETTLED_TRADES"

ELIGIBLE = "ELIGIBLE"
EXCLUDED = "EXCLUDED"

# A wallet needs this many SETTLED (closed, priced) trades before its
# history can support point-in-time features and a fold split.
MIN_SETTLED_TRADES = 15


@dataclass
class EligibilityDecision:
    """Why a wallet is or is not admissible, in full."""

    wallet_id: str
    wallet_address: str
    eligible: bool
    status: str
    reason: Optional[str]
    reasons: List[str] = field(default_factory=list)

    settled_trade_count: Optional[int] = None
    open_trade_count: Optional[int] = None
    unresolved_trade_count: Optional[int] = None
    raw_transaction_count: Optional[int] = None
    data_quality: str = "UNKNOWN"
    history_start: Optional[str] = None
    history_end: Optional[str] = None
    ingestion_status: str = "UNKNOWN"
    reconstruction_status: str = "UNKNOWN"
    provenance: str = "UNKNOWN"
    is_active: Optional[bool] = None
    owner_user_id: Optional[str] = None
    checks: List[dict] = field(default_factory=list)
    evaluated_at: Optional[str] = None

    def check(self, name: str, passed: bool, observed: Any,
              requirement: str) -> None:
        self.checks.append({
            "check": name,
            "passed": passed,
            "observed": observed,
            "requirement": requirement,
        })

    def as_dict(self) -> dict:
        return asdict(self)


@dataclass
class TradeCounts:
    """Reconstruction reconciliation for one wallet (G2 §5)."""

    raw_transactions: int = 0
    reconstructed_trades: int = 0
    settled: int = 0
    open_positions: int = 0
    unresolved: int = 0
    history_start: Optional[datetime] = None
    history_end: Optional[datetime] = None

    def as_dict(self) -> dict:
        d = asdict(self)
        d["history_start"] = (
            self.history_start.isoformat() if self.history_start else None
        )
        d["history_end"] = (
            self.history_end.isoformat() if self.history_end else None
        )
        d["reconciles"] = self.reconciles
        return d

    @property
    def reconciles(self) -> bool:
        """Every reconstructed trade must land in exactly one bucket."""
        return (
            self.settled + self.open_positions + self.unresolved
            == self.reconstructed_trades
        )


async def count_trades(db: AsyncSession, wallet_id) -> TradeCounts:
    """Classify a wallet's reconstructed trades into disjoint buckets.

    - settled: closed AND priced, so it has a realised outcome
    - open: no exit yet — a live position, not a zero-P&L trade
    - unresolved: closed but without the price data to value it

    Keeping these separate is what stops an unresolved trade from being
    silently counted as a settled one worth 0.
    """
    from app.models.transaction import WalletTransaction

    rows = (await db.execute(
        select(
            WalletTrade.exit_time,
            WalletTrade.return_pct,
            WalletTrade.entry_time,
        ).where(WalletTrade.wallet_id == wallet_id)
    )).all()

    counts = TradeCounts(reconstructed_trades=len(rows))
    entries = []
    for exit_time, return_pct, entry_time in rows:
        if entry_time:
            entries.append(entry_time)
        if exit_time is None:
            counts.open_positions += 1
        elif return_pct is None:
            counts.unresolved += 1
        else:
            counts.settled += 1

    if entries:
        counts.history_start = min(entries)
        counts.history_end = max(entries)

    counts.raw_transactions = (await db.execute(
        select(func.count()).select_from(WalletTransaction)
        .where(WalletTransaction.wallet_id == wallet_id)
    )).scalar() or 0

    return counts


def _ingestion_status(wallet: TrackedWallet, counts: TradeCounts) -> str:
    if getattr(wallet, "last_ingestion_error", None):
        return "FAILED"
    if wallet.history_ingested:
        return "COMPLETE"
    if counts.raw_transactions or counts.reconstructed_trades:
        return "PARTIAL"
    return "NEVER_RUN"


def _reconstruction_status(counts: TradeCounts) -> str:
    if counts.reconstructed_trades == 0:
        return "NONE"
    if not counts.reconciles:
        return "INCONSISTENT"
    return "COMPLETE"


async def evaluate_wallet(
    db: AsyncSession,
    wallet: TrackedWallet,
    *,
    expected_user_id=None,
    min_settled_trades: int = MIN_SETTLED_TRADES,
) -> EligibilityDecision:
    """The authoritative eligibility decision for one wallet.

    Every check is recorded with its observed value, so a caller can show
    an operator exactly why a wallet did or did not qualify.
    """
    counts = await count_trades(db, wallet.id)
    provenance = effective_type(wallet.address, getattr(wallet, "wallet_type", None))
    ingestion = _ingestion_status(wallet, counts)
    reconstruction = _reconstruction_status(counts)

    d = EligibilityDecision(
        wallet_id=str(wallet.id),
        wallet_address=wallet.address,
        eligible=False,
        status=EXCLUDED,
        reason=None,
        settled_trade_count=counts.settled,
        open_trade_count=counts.open_positions,
        unresolved_trade_count=counts.unresolved,
        raw_transaction_count=counts.raw_transactions,
        data_quality=data_quality_tier(counts.settled),
        history_start=(
            counts.history_start.isoformat() if counts.history_start else None
        ),
        history_end=(
            counts.history_end.isoformat() if counts.history_end else None
        ),
        ingestion_status=ingestion,
        reconstruction_status=reconstruction,
        provenance=provenance,
        is_active=wallet.is_active,
        owner_user_id=str(wallet.user_id),
        evaluated_at=datetime.utcnow().isoformat(),
    )

    # ── The checks, in the order an operator would ask them ──
    valid_address = is_valid_solana_address(wallet.address)
    d.check("valid_solana_address", valid_address, wallet.address,
            "base58 decoding to exactly 32 bytes")
    if not valid_address:
        d.reasons.append(INVALID_ADDRESS)

    is_real = provenance == REAL
    d.check("provenance_is_real", is_real, provenance, "REAL")
    if not is_real:
        d.reasons.append(TEST_FIXTURE)

    d.check("active_tracking", bool(wallet.is_active), wallet.is_active, True)
    if not wallet.is_active:
        d.reasons.append(NOT_ACTIVE)

    if expected_user_id is not None:
        owned = str(wallet.user_id) == str(expected_user_id)
        d.check("owned_by_expected_user", owned, str(wallet.user_id),
                str(expected_user_id))
        if not owned:
            d.reasons.append(WRONG_OWNER)

    d.check("ingestion_complete", ingestion == "COMPLETE", ingestion, "COMPLETE")
    if ingestion == "FAILED":
        d.reasons.append(INGESTION_FAILED)
    elif ingestion != "COMPLETE":
        d.reasons.append(INGESTION_INCOMPLETE)

    recon_ok = reconstruction == "COMPLETE"
    d.check("reconstruction_reconciles", recon_ok, reconstruction, "COMPLETE")
    if not recon_ok:
        d.reasons.append(RECONSTRUCTION_INCOMPLETE)

    enough = counts.settled >= min_settled_trades
    d.check("minimum_settled_trades", enough, counts.settled,
            f">= {min_settled_trades}")
    if not enough:
        d.reasons.append(INSUFFICIENT_HISTORY)

    d.eligible = not d.reasons
    d.status = ELIGIBLE if d.eligible else EXCLUDED
    d.reason = None if d.eligible else d.reasons[0]
    return d


async def evaluate_population(
    db: AsyncSession,
    *,
    addresses: Optional[Sequence[str]] = None,
    expected_user_id=None,
    min_settled_trades: int = MIN_SETTLED_TRADES,
) -> List[EligibilityDecision]:
    """Evaluate every candidate wallet in the registry.

    Deliberately evaluates the WHOLE registry rather than a pre-filtered
    subset: a wallet that is excluded still has to be reported with its
    reason, otherwise exclusions become invisible again.
    """
    stmt = select(TrackedWallet)
    if addresses:
        stmt = stmt.where(TrackedWallet.address.in_(list(addresses)))
    wallets = (await db.execute(stmt)).scalars().all()

    return [
        await evaluate_wallet(
            db, w,
            expected_user_id=expected_user_id,
            min_settled_trades=min_settled_trades,
        )
        for w in sorted(wallets, key=lambda x: x.address)
    ]


async def eligible_wallets(
    db: AsyncSession,
    *,
    addresses: Optional[Sequence[str]] = None,
    expected_user_id=None,
    min_settled_trades: int = MIN_SETTLED_TRADES,
) -> tuple:
    """(eligible TrackedWallets, all decisions).

    The single entry point research subsystems should use. Returning the
    decisions alongside the wallets means a caller cannot take the wallets
    without also being handed the exclusions.
    """
    decisions = await evaluate_population(
        db, addresses=addresses, expected_user_id=expected_user_id,
        min_settled_trades=min_settled_trades,
    )
    ok_ids = {d.wallet_id for d in decisions if d.eligible}
    if not ok_ids:
        return [], decisions

    wallets = (await db.execute(
        select(TrackedWallet).where(
            TrackedWallet.id.in_([__import__("uuid").UUID(i) for i in ok_ids])
        )
    )).scalars().all()
    return list(wallets), decisions


def summarise(decisions: Sequence[EligibilityDecision]) -> dict:
    """Population summary with no fabricated zeros."""
    by_reason: Dict[str, int] = {}
    for d in decisions:
        for r in d.reasons:
            by_reason[r] = by_reason.get(r, 0) + 1

    eligible = [d for d in decisions if d.eligible]
    tiers: Dict[str, int] = {}
    for d in eligible:
        tiers[d.data_quality] = tiers.get(d.data_quality, 0) + 1

    return {
        "total_wallets": len(decisions),
        "eligible": len(eligible),
        "excluded": len(decisions) - len(eligible),
        "exclusions_by_reason": by_reason,
        "eligible_tiers": tiers,
        "total_settled_trades": sum(
            d.settled_trade_count or 0 for d in eligible
        ),
        "min_settled_trades_required": MIN_SETTLED_TRADES,
        "note": (
            "A wallet is eligible only if every check passes. Exclusion "
            "reasons are cumulative — a wallet may fail several."
        ),
    }
