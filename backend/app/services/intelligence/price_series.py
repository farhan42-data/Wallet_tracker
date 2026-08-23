"""Historical token price reconstruction from observed on-chain swaps.

Spec §102 forbids substituting a formula like `price * (1 + latency * k)`
for real historical execution. So executable prices come from *actually
observed trades* in the token: every swap is a real print of price at a
real timestamp.

Every lookup returns a quality flag (§50, §57):
  EXACT     — a real swap within the tolerance window
  ESTIMATED — interpolated/carried between two real prints
  MISSING   — no usable data; the caller must not fabricate a value
"""

from __future__ import annotations

import bisect
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional, List, Dict, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.transaction import WalletTransaction, DataQuality
from app.services.blockchain.helius_provider import SOL_MINT


@dataclass
class PricePoint:
    """A real observed trade print."""
    timestamp: datetime
    price_sol: float
    volume_sol: float
    signature: str


@dataclass
class PriceLookup:
    """Result of asking for a token's price at a point in time."""
    price_sol: Optional[float]
    quality: DataQuality
    source_timestamp: Optional[datetime] = None
    seconds_from_request: Optional[float] = None
    note: Optional[str] = None


# Bumped whenever the price model changes. v2 made the executable fill
# strictly causal — first real print at or after execution time, with no
# interpolation and no carry-forward — and made the liquidity proxy
# backward-looking. A v1 experiment priced fills that v2 refuses, so the
# two are not comparable (G2-B Gate F).
PRICE_SERIES_VERSION = "price_series_v2"


class TokenPriceSeries:
    """Time-ordered real price prints for one token."""

    # A print older/newer than this is too stale to call EXACT.
    EXACT_TOLERANCE_SECONDS = 90
    # Beyond this gap we refuse to interpolate at all (diagnostics only).
    MAX_INTERPOLATION_SECONDS = 3600
    # How long we are willing to wait after the execution time for a real
    # print before declaring the trade unsettleable. A copier who cannot
    # transact within this window did not get a fill.
    MAX_EXECUTION_WAIT_SECONDS = 300

    def __init__(self, token_address: str, points: List[PricePoint]):
        self.token_address = token_address
        self.points = sorted(points, key=lambda p: p.timestamp)
        self._times = [p.timestamp for p in self.points]

    def __len__(self) -> int:
        return len(self.points)

    @property
    def first_seen(self) -> Optional[datetime]:
        return self.points[0].timestamp if self.points else None

    def executable_price_at(self, when: datetime) -> PriceLookup:
        """The price we could ACTUALLY have transacted at (G2 §2).

        Strictly causal: the first real observed print at or after `when`,
        within `MAX_EXECUTION_WAIT_SECONDS`. Nothing else is a fill.

        Three things are deliberately NOT done here:

        - No interpolation. Blending a print before with a print after
          manufactures a price that never traded, using a future print to
          do it.
        - No carry-forward. An earlier print is evidence of where the
          token traded THEN; executing against it pretends we filled in
          the past.
        - No widening of the window to find something. If no print exists
          in the window the answer is MISSING and the trade is
          unsettleable.
        """
        if not self.points:
            return PriceLookup(
                None, DataQuality.MISSING, note="No price prints for token."
            )

        idx = bisect.bisect_left(self._times, when)
        after = self.points[idx] if idx < len(self.points) else None

        if after is None:
            return PriceLookup(
                None, DataQuality.MISSING,
                note=(
                    "No observed print at or after the execution time. The "
                    "trade is unsettleable rather than filled at a past "
                    "price."
                ),
            )

        gap = (after.timestamp - when).total_seconds()
        if gap > self.MAX_EXECUTION_WAIT_SECONDS:
            return PriceLookup(
                None, DataQuality.MISSING,
                note=(
                    f"Next observed print is {gap:.0f}s after execution "
                    f"time, beyond the {self.MAX_EXECUTION_WAIT_SECONDS}s "
                    f"window. No executable fill."
                ),
            )

        quality = (
            DataQuality.EXACT if gap <= self.EXACT_TOLERANCE_SECONDS
            else DataQuality.ESTIMATED
        )
        return PriceLookup(
            after.price_sol, quality, after.timestamp, gap,
            note=(
                None if quality == DataQuality.EXACT
                else f"First observed print {gap:.0f}s after execution time."
            ),
        )

    def price_at(self, when: datetime) -> PriceLookup:
        """Executable price. Alias kept so callers cannot pick the wrong one.

        This used to interpolate and carry forward; both are now confined
        to `diagnostic_price_at` and are never used as a fill.
        """
        return self.executable_price_at(when)

    def diagnostic_price_at(self, when: datetime) -> PriceLookup:
        """Interpolated/carried price for RESEARCH DIAGNOSTICS ONLY.

        Uses prints on both sides of `when`, so it is NOT causal and must
        never be used as an executable fill or as a model feature. It
        exists to describe what the market was doing around a moment, not
        what we could have traded at.
        """
        if not self.points:
            return PriceLookup(None, DataQuality.MISSING, note="No price prints.")

        idx = bisect.bisect_left(self._times, when)
        after = self.points[idx] if idx < len(self.points) else None
        before = self.points[idx - 1] if idx > 0 else None

        if before is not None and after is not None:
            span = (after.timestamp - before.timestamp).total_seconds()
            if 0 < span <= self.MAX_INTERPOLATION_SECONDS:
                frac = (when - before.timestamp).total_seconds() / span
                value = (
                    before.price_sol
                    + (after.price_sol - before.price_sol) * frac
                )
                return PriceLookup(
                    value, DataQuality.ESTIMATED, after.timestamp,
                    (after.timestamp - when).total_seconds(),
                    note=(
                        f"DIAGNOSTIC ONLY — interpolated across a {span:.0f}s "
                        f"gap using a future print. Not executable."
                    ),
                )

        if before is not None:
            age = (when - before.timestamp).total_seconds()
            if age <= self.MAX_INTERPOLATION_SECONDS:
                return PriceLookup(
                    before.price_sol, DataQuality.ESTIMATED,
                    before.timestamp, -age,
                    note=(
                        f"DIAGNOSTIC ONLY — carried a {age:.0f}s-old print "
                        f"forward. Not executable."
                    ),
                )

        return PriceLookup(
            None, DataQuality.MISSING,
            note="No usable print for diagnostics.",
        )

    def path_after(
        self, start: datetime, until: Optional[datetime] = None
    ) -> List[PricePoint]:
        """Real prints in (start, until] — the subsequent price path (§50)."""
        idx = bisect.bisect_right(self._times, start)
        tail = self.points[idx:]
        if until is not None:
            tail = [p for p in tail if p.timestamp <= until]
        return tail

    def liquidity_proxy_sol(
        self, when: datetime, window_minutes: int = 30
    ) -> Optional[float]:
        """Traded SOL volume in the `window_minutes` BEFORE `when` (G2 §3).

        This is a *volume* proxy, not pool depth — named accordingly so it
        is never mistaken for true liquidity (§16 forbids overclaiming).

        The window used to be `when ± 30 minutes`, which let volume that
        had not happened yet influence a decision made at `when`. It is now
        strictly backward-looking: only prints at or before `when` count,
        so appending later trades cannot change the value.
        """
        vol, _ = self.liquidity_evidence(when, window_minutes)
        return vol

    def liquidity_evidence(
        self, when: datetime, window_minutes: int = 30
    ) -> "tuple[Optional[float], int]":
        """The volume proxy AND how many prints produced it.

        The count is not a detail — it decides whether the number means
        anything at all.

        A proxy built from ONE print is not a depth signal. When a source
        wallet buys a token we have never seen, the only stored print for
        that token is the buy we are reacting to, so the "liquidity" is
        just the source's own trade size wearing a different name. Sizing
        against a fixed share of it silently caps every copy at a
        fraction of the source's trade, which is the flat-$1000-floor bug
        in a new costume: same self-referential input, same class of
        wrong answer.

        Callers use the count to decide whether they have evidence. This
        function does not decide for them, because "how many prints are
        enough" is a policy question and policy lives in the sizer.
        """
        lo = when - timedelta(minutes=window_minutes)
        window = [p for p in self.points if lo <= p.timestamp <= when]
        vol = sum(p.volume_sol for p in window)
        return (vol or None, len(window))


async def build_price_series(
    db: AsyncSession,
    token_addresses: Optional[List[str]] = None,
    include_non_evidence: bool = False,
) -> Dict[str, TokenPriceSeries]:
    """Build price series for tokens from stored swap prints.

    Prints come from ingested wallets, so tracking more wallets that traded
    the same token yields a denser series.

    Provenance is enforced here (G2 §8). Excluding a fixture wallet from
    the research COHORT is not enough: its transactions would otherwise
    still become market-price observations that every other subsystem
    reads. A synthetic print is not a market price.

    `include_non_evidence` exists solely so an end-to-end test can drive
    the pipeline with seeded data. It must never be set by research,
    analytics or the live path — those require real prints.
    """
    from app.models.wallet import TrackedWallet
    from app.services.wallets.provenance import counts_as_evidence

    wallet_rows = (await db.execute(
        select(TrackedWallet.id, TrackedWallet.address, TrackedWallet.wallet_type)
    )).all()
    evidence_wallet_ids = {
        wid for wid, addr, wtype in wallet_rows
        if counts_as_evidence(addr, wtype)
    }

    query = select(WalletTransaction).where(
        WalletTransaction.is_swap == True,
        WalletTransaction.success == True,
        WalletTransaction.value_sol.isnot(None),
    )
    if evidence_wallet_ids and not include_non_evidence:
        query = query.where(
            WalletTransaction.wallet_id.in_(list(evidence_wallet_ids))
        )
    rows = (await db.execute(query)).scalars().all()

    buckets: Dict[str, List[PricePoint]] = {}
    wanted = set(token_addresses) if token_addresses else None

    for r in rows:
        # Identify the non-SOL side and the quantity that moved.
        if r.token_in_address == SOL_MINT:
            token, qty = r.token_out_address, r.token_out_amount
        elif r.token_out_address == SOL_MINT:
            token, qty = r.token_in_address, r.token_in_amount
        else:
            continue  # token-to-token; no direct SOL price

        if not token or not qty or qty <= 0 or not r.value_sol or r.value_sol <= 0:
            continue
        if wanted is not None and token not in wanted:
            continue

        buckets.setdefault(token, []).append(
            PricePoint(
                timestamp=r.block_time,
                price_sol=r.value_sol / qty,
                volume_sol=r.value_sol,
                signature=r.signature,
            )
        )

    return {t: TokenPriceSeries(t, pts) for t, pts in buckets.items()}
