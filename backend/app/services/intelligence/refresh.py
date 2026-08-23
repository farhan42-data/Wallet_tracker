"""Keep source-wallet intelligence current after ingestion.

THE DEFECT THIS CLOSES

`analyze_wallet` is the only writer of `wallet_trades` and of
`WalletMetrics` (skill score, win rate, total P&L). It was called from
exactly two places, both of them historical ingestion:
`ingestion/worker.py` and `worker/jobs.py`. The live pipeline records
raw evidence into `wallet_transactions` and never reconstructs it.

So everything derived about a source wallet was frozen at the moment it
was added, no matter how much it traded afterwards. That is worse than
a stale number on a page, because it is not only a page:

  DISPLAY   `/api/wallets` reports `source_pnl_sol`, `source_win_rate`
            and `source_skill_score` from `WalletMetrics`. A wallet that
            had traded fifty times since being added still showed its
            P&L at ingestion — reported as a current figure, with
            nothing saying it was months old.

  DECISIONS `snapshot_for_wallet` builds the live decision snapshot from
            `load_wallet_trades`, which reads `wallet_trades`. Every copy
            decision therefore scored the source on its history AS OF
            INGESTION. A wallet whose edge had decayed kept the score
            that got it approved, and a wallet that had improved never
            got credit for it.

The same class of bug was already found and fixed for the transaction
COUNT — `wallets.py` computes `_live_transaction_counts` with a grouped
aggregate rather than trusting `tracked_wallets.total_transactions`,
"a COUNT(*) snapshot written by historical ingestion and never updated
afterwards". The derived intelligence had the identical problem and was
not fixed with it.

WHY A BACKGROUND PASS RATHER THAN AN INLINE CALL

`analyze_wallet` deletes and rebuilds every `wallet_trades` row for the
wallet, then recomputes metrics and a score. That is far too much work
to sit inside the runner's TXN B, which is deliberately kept short
because it holds one of only eight pooled connections across a ~940 ms
link. Reconstruction is also inherently whole-history: there is no
"append one trade" operation, because a buy observed today may close a
position opened weeks ago.

So it runs here, on its own loop, in its own session, outside every
pipeline transaction — the same shape as `execution/marker.py` and
`runtime/reconciler.py`.

FAILURE IS NEVER FATAL

A refresh that fails leaves the previous metrics in place. They are
stale, which is what they already were, so nothing regresses and
trading is unaffected. The loop logs and continues.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from dataclasses import dataclass, field
from typing import List, Optional

from sqlalchemy import and_, exists, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import database as _database
from app.core.config import settings
from app.core.logging import get_logger, safe_error
from app.models.transaction import WalletTransaction
from app.models.wallet import TrackedWallet, WalletMetrics, WalletStatus

logger = get_logger(__name__)

#: Wallets re-analysed in one pass. Bounded so a backlog is worked
#: through steadily instead of one pass monopolising a connection.
MAX_PER_PASS = 5


@dataclass
class RefreshRun:
    ran_at: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc)
    )
    considered: int = 0
    refreshed: int = 0
    errors: int = 0
    notes: List[str] = field(default_factory=list)


async def find_stale_wallets(
    db: AsyncSession, *, limit: int = MAX_PER_PASS
) -> List[TrackedWallet]:
    """Wallets with evidence newer than their derived intelligence.

    The staleness test is `a transaction arrived after the metrics row
    was last written`, which is exactly the condition that makes the
    derived figures wrong, and is cheap: it is an EXISTS against an
    indexed `wallet_id`, not a COUNT of anything.

    Only MONITORING wallets qualify. A DISABLED or removed wallet
    produces no new evidence, so re-analysing it would rebuild the same
    rows from the same inputs forever.
    """
    stale_evidence = (
        exists()
        .where(
            and_(
                WalletTransaction.wallet_id == TrackedWallet.id,
                WalletTransaction.created_at > WalletMetrics.updated_at,
            )
        )
        .correlate(TrackedWallet, WalletMetrics)
    )

    rows = (await db.execute(
        select(TrackedWallet)
        .join(WalletMetrics, WalletMetrics.wallet_id == TrackedWallet.id)
        .where(
            TrackedWallet.is_active.is_(True),
            TrackedWallet.status == WalletStatus.MONITORING,
            stale_evidence,
        )
        .order_by(WalletMetrics.updated_at.asc())
        .limit(limit)
    )).scalars().all()
    return list(rows)


async def refresh_wallet_intelligence(
    db: AsyncSession, wallet: TrackedWallet
) -> bool:
    """Re-run reconstruction and scoring for one wallet.

    Returns True when the analysis ran. The caller commits: this
    function must compose with a pass that handles several wallets and
    must not commit one wallet's work while another's is in flight.
    """
    # Imported here rather than at module scope: `pipeline` imports a
    # broad slice of the intelligence package, and importing it eagerly
    # would make this module expensive to import from the runtime
    # manager at startup.
    from app.services.intelligence.pipeline import analyze_wallet

    await analyze_wallet(db, wallet)

    # Stamp the metrics row EXPLICITLY rather than relying on the
    # column's `onupdate`.
    #
    # `onupdate` fires only when an UPDATE is actually emitted, and
    # SQLAlchemy emits none when a re-analysis produces byte-identical
    # values — which is the common case for a wallet whose new
    # transactions were not swaps. The row's `updated_at` would then
    # never advance, the staleness query would keep selecting it, and
    # the pass would rebuild the same `wallet_trades` rows on every
    # tick forever. Setting the column in the statement's SET clause
    # also takes precedence over `onupdate`, so this is the value that
    # lands.
    await db.execute(
        update(WalletMetrics)
        .where(WalletMetrics.wallet_id == wallet.id)
        .values(updated_at=datetime.now(timezone.utc))
    )
    return True


async def refresh_stale_wallets(
    db: AsyncSession, *, limit: int = MAX_PER_PASS
) -> RefreshRun:
    """One pass. Every wallet is independent; one failure is not fatal."""
    run = RefreshRun()
    wallets = await find_stale_wallets(db, limit=limit)
    run.considered = len(wallets)

    for wallet in wallets:
        try:
            await refresh_wallet_intelligence(db, wallet)
            run.refreshed += 1
        except Exception as exc:                           # noqa: BLE001
            run.errors += 1
            run.notes.append(f"{wallet.address[:12]}…: {safe_error(exc)}")
            logger.warning(
                "Wallet intelligence refresh failed",
                wallet=wallet.address[:12], error=safe_error(exc),
            )
    return run


class WalletIntelligenceRefresher:
    """Background loop keeping `wallet_trades` and metrics current.

    Deliberately mirrors `PortfolioMarker`: same start/stop contract,
    same health shape, same rule that a failed pass is logged and the
    loop continues.
    """

    def __init__(self, interval_seconds: Optional[int] = None):
        self.interval = (
            interval_seconds
            or getattr(settings, "WALLET_REFRESH_INTERVAL_SECONDS", 60)
        )
        self._running = False
        self._task = None
        self.runs = 0
        self.refreshed = 0
        self.errors = 0
        self.last_run_at: Optional[datetime] = None
        self.last_error: Optional[str] = None

    def start(self):
        self._running = True
        self._task = asyncio.create_task(
            self._loop(), name="wallet-intelligence-refresher"
        )
        return self._task

    async def _loop(self) -> None:
        logger.info(
            "Wallet intelligence refresher started", interval=self.interval
        )
        while self._running:
            try:
                async with _database.async_session_factory() as db:
                    run = await refresh_stale_wallets(db)
                    await db.commit()
                self.runs += 1
                self.refreshed += run.refreshed
                self.errors += run.errors
                self.last_run_at = run.ran_at
                self.last_error = run.notes[0] if run.notes else None
                if run.refreshed:
                    logger.info(
                        "Wallet intelligence refreshed",
                        wallets=run.refreshed, errors=run.errors,
                    )
            except asyncio.CancelledError:
                break
            except Exception as exc:                       # noqa: BLE001
                self.errors += 1
                self.last_error = safe_error(exc)
                logger.warning(
                    "Wallet intelligence refresh pass failed",
                    error=self.last_error,
                )
            await asyncio.sleep(self.interval)
        logger.info("Wallet intelligence refresher stopped")

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None

    def health(self) -> dict:
        # `status` is REQUIRED, not decorative: `routes/health.py`
        # classifies every component by `v["status"]` to decide whether
        # the deployment is DEGRADED, and a component dict without one
        # raises a KeyError that takes the whole health endpoint down —
        # so the monitoring surface fails exactly when something is
        # already wrong. Shape matches `PortfolioMarker.health()`.
        return {
            "status": "RUNNING" if self._running else "STOPPED",
            "running": self._running,
            "interval_seconds": self.interval,
            "runs": self.runs,
            "wallets_refreshed": self.refreshed,
            "errors": self.errors,
            "last_run_at": (
                self.last_run_at.isoformat() if self.last_run_at else None
            ),
            "last_error": self.last_error,
            "detail": (
                "Rebuilds wallet_trades and WalletMetrics for wallets "
                "with new evidence. Unlike a mark, this IS a trading "
                "input: the live decision snapshot is built from "
                "wallet_trades."
            ),
        }
