"""Separated wallet states (G1 §5).

One `status` column was being asked to mean six different things at once,
so the UI could show MONITORING for a wallet whose history had never been
ingested and whose skill had never been computed. These are independent
facts and are reported independently.

Nothing here defaults an unknown to a comfortable value: a wallet that has
not been analysed reports NOT_ANALYSED, never a score of 0.
"""

from __future__ import annotations

from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from typing import Optional, Any

from app.services.wallets.provenance import effective_type

# ── Tracking: is this wallet in the active registry? ────────────────
TRACKING_ACTIVE = "ACTIVE"
TRACKING_REMOVED = "REMOVED"

# ── Ingestion: has its history been pulled? ─────────────────────────
INGEST_NEVER_RUN = "NEVER_RUN"
INGEST_QUEUED = "QUEUED"
INGEST_RUNNING = "RUNNING"
INGEST_COMPLETED = "COMPLETED"
INGEST_PARTIAL = "PARTIAL"
INGEST_FAILED = "FAILED"

# ── Analysis: has intelligence been computed? ───────────────────────
ANALYSIS_NOT_ANALYSED = "NOT_ANALYSED"
ANALYSIS_INSUFFICIENT_HISTORY = "INSUFFICIENT_HISTORY"
ANALYSIS_QUALIFIED = "QUALIFIED"

# ── Monitoring: is a live subscription actually open? ───────────────
MONITOR_NOT_MONITORED = "NOT_MONITORED"
MONITOR_CONNECTED = "CONNECTED"
MONITOR_REQUESTED = "REQUESTED_NOT_CONFIRMED"
MONITOR_LISTENER_DOWN = "LISTENER_UNAVAILABLE"

# ── Data quality tiers (§8), by settled executable trades ───────────
TIER_A, TIER_B, TIER_C, TIER_D = "TIER_A", "TIER_B", "TIER_C", "TIER_D"
TIER_UNKNOWN = "UNKNOWN"

# A wallet is "qualified" for research at Tier B or better.
QUALIFYING_TIERS = (TIER_A, TIER_B)


def data_quality_tier(settled_trades: Optional[int]) -> str:
    """Tier from settled trade count. Describes evidence, not profit."""
    if settled_trades is None:
        return TIER_UNKNOWN
    if settled_trades >= 50:
        return TIER_A
    if settled_trades >= 30:
        return TIER_B
    if settled_trades >= 15:
        return TIER_C
    return TIER_D


def analysis_status(
    settled_trades: Optional[int], has_metrics: bool
) -> str:
    """Whether this wallet has enough closed history to be analysed."""
    if settled_trades is None:
        return ANALYSIS_NOT_ANALYSED
    if settled_trades < 15:
        return ANALYSIS_INSUFFICIENT_HISTORY
    return ANALYSIS_QUALIFIED if has_metrics else ANALYSIS_NOT_ANALYSED


@dataclass
class WalletStates:
    """The six independent facts about a wallet."""

    tracking: str
    ingestion: str
    analysis: str
    monitoring: str
    data_quality: str
    provenance: str

    # Supporting counts so the UI never has to infer.
    total_transactions: Optional[int] = None
    settled_trades: Optional[int] = None
    last_ingestion_at: Optional[str] = None
    last_error: Optional[str] = None
    counts_as_evidence: bool = False

    def as_dict(self) -> dict:
        return asdict(self)


def derive_states(
    wallet: Any,
    *,
    settled_trades: Optional[int] = None,
    subscribed_addresses: Optional[set] = None,
    listener_available: bool = True,
    job_status: Optional[str] = None,
) -> WalletStates:
    """Compute the six states from real evidence.

    `subscribed_addresses` is the listener's ACTUAL subscription set — the
    monitoring state reflects what is really open, not what the database
    intends. Those two diverging is the exact bug this separation exists
    to surface.
    """
    provenance = effective_type(wallet.address, getattr(wallet, "wallet_type", None))

    tracking = TRACKING_ACTIVE if wallet.is_active else TRACKING_REMOVED

    # ── Ingestion ──
    if job_status == "RUNNING":
        ingestion = INGEST_RUNNING
    elif job_status == "QUEUED":
        ingestion = INGEST_QUEUED
    elif getattr(wallet, "last_ingestion_error", None):
        ingestion = INGEST_FAILED
    elif wallet.history_ingested:
        ingestion = INGEST_COMPLETED
    elif (wallet.total_transactions or 0) > 0:
        # Rows exist but the run never reported completion.
        ingestion = INGEST_PARTIAL
    else:
        ingestion = INGEST_NEVER_RUN

    # ── Monitoring: only CONNECTED if the listener really holds it ──
    intends_monitoring = (
        wallet.is_active
        and str(getattr(wallet.status, "value", wallet.status)) == "MONITORING"
    )
    if not intends_monitoring:
        monitoring = MONITOR_NOT_MONITORED
    elif not listener_available:
        monitoring = MONITOR_LISTENER_DOWN
    elif subscribed_addresses is not None and wallet.address in subscribed_addresses:
        monitoring = MONITOR_CONNECTED
    else:
        monitoring = MONITOR_REQUESTED

    metrics = getattr(wallet, "metrics", None)
    has_metrics = bool(metrics and metrics.skill_score is not None)

    return WalletStates(
        tracking=tracking,
        ingestion=ingestion,
        analysis=analysis_status(settled_trades, has_metrics),
        monitoring=monitoring,
        data_quality=data_quality_tier(settled_trades),
        provenance=provenance,
        total_transactions=wallet.total_transactions,
        settled_trades=settled_trades,
        last_ingestion_at=(
            wallet.last_ingestion_at.isoformat()
            if wallet.last_ingestion_at else None
        ),
        last_error=getattr(wallet, "last_ingestion_error", None),
        counts_as_evidence=(provenance == "REAL"),
    )


# ── Post-ingestion status: MONITORING is not an analysis verdict ────

def status_after_ingestion(trades_reconstructed: int):
    """The `status` a wallet takes once its history has been ingested.

    THE ONE DEFINITION. Both ingestion paths — the durable
    `IngestionWorker` and the legacy `worker/jobs.py` pipeline — call
    this, so they cannot drift into two answers about when a wallet is
    monitored.

    Always MONITORING. That is the change, and it is deliberate.

    Both call sites previously read:

        status = MONITORING if analysis.trades_reconstructed else DISABLED

    which made a FORWARD-looking capability conditional on a
    BACKWARD-looking analysis. A wallet whose history contained no
    reconstructable trade was set DISABLED, and `sync_subscriptions`
    only ever subscribes `status == MONITORING`, so it was never
    watched again — no WebSocket subscription, no observations, no
    signals, nothing. Adding a wallet and having the system silently
    decline to watch it is the single most direct way the core product
    journey fails.

    Reproduced in production: `9WzDXwBbmkg8…` holds 299 stored
    transactions, reconstructed 0 trades, and sits DISABLED.
    Reconstruction returning zero is common and says nothing about
    whether the wallet will trade NEXT — it happens when the history is
    transfers rather than swaps, when it predates the tokens we can
    price, or when pagination stopped short.

    "Can this wallet be scored?" is a real and separate question. It is
    already answered separately by `analysis_status()` above
    (NOT_ANALYSED / INSUFFICIENT_HISTORY / QUALIFIED) and reported on
    its own axis by `derive_states`, which is the whole reason those six
    independent states exist. Overloading `status` with it defeated that
    separation.

    Copy-worthiness is enforced later and elsewhere, at the DECISION
    stage, where `StrategyRuntime` returns WATCH for an unscorable
    wallet and SKIP for a low-scoring one — with a persisted reason. A
    wallet we watch but do not copy is a normal, visible, explainable
    state. A wallet we silently stopped watching is not.

    `trades_reconstructed` is still taken as a parameter and returned
    alongside the status, so callers keep recording the analysis outcome
    rather than discarding it.
    """
    from app.models.wallet import WalletStatus

    return WalletStatus.MONITORING


def analysis_note(trades_reconstructed: int) -> str:
    """Operator-facing explanation of what the analysis found.

    Written to a SystemEvent by both ingestion paths so "we are watching
    this wallet but cannot score it yet" is recorded as a fact rather
    than inferred from an absent metrics row.
    """
    if trades_reconstructed > 0:
        return (
            f"Ingestion complete: {trades_reconstructed} trade(s) "
            f"reconstructed. Wallet is now MONITORING."
        )
    return (
        "Ingestion complete but no trades could be reconstructed from the "
        "stored history. The wallet is MONITORING regardless — future "
        "activity will still be detected — but it cannot be scored yet, "
        "so copy decisions will report INSUFFICIENT_EVIDENCE (WATCH) "
        "until enough completed trades exist."
    )
