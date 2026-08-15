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


class TokenPriceSeries:
    """Time-ordered real price prints for one token."""

    # A print older/newer than this is too stale to call EXACT.
    EXACT_TOLERANCE_SECONDS = 90
    # Beyond this gap we refuse to interpolate at all.
    MAX_INTERPOLATION_SECONDS = 3600

    def __init__(self, token_address: str, points: List[PricePoint]):
        self.token_address = token_address
        self.points = sorted(points, key=lambda p: p.timestamp)
        self._times = [p.timestamp for p in self.points]

    def __len__(self) -> int:
        return len(self.points)

    @property
    def first_seen(self) -> Optional[datetime]:
        return self.points[0].timestamp if self.points else None

    def price_at(self, when: datetime) -> PriceLookup:
        """Best available executable price at `when`.

        Prefers the first real print at-or-after `when`, because a copier
        executing after a delay transacts against a *later* print, never an
        earlier one. Looking backwards would flatter the backtest.
        """
        if not self.points:
            return PriceLookup(None, DataQuality.MISSING, note="No price prints for token.")

        idx = bisect.bisect_left(self._times, when)

        after = self.points[idx] if idx < len(self.points) else None
        before = self.points[idx - 1] if idx > 0 else None

        if after is not None:
            gap = (after.timestamp - when).total_seconds()
            if gap <= self.EXACT_TOLERANCE_SECONDS:
                return PriceLookup(
                    after.price_sol, DataQuality.EXACT, after.timestamp, gap
                )

        # No close print ahead — interpolate between surrounding prints.
        if before is not None and after is not None:
            span = (after.timestamp - before.timestamp).total_seconds()
            if span <= self.MAX_INTERPOLATION_SECONDS and span > 0:
                frac = (when - before.timestamp).total_seconds() / span
                interpolated = (
                    before.price_sol + (after.price_sol - before.price_sol) * frac
                )
                return PriceLookup(
                    interpolated,
                    DataQuality.ESTIMATED,
                    after.timestamp,
                    (after.timestamp - when).total_seconds(),
                    note=f"Interpolated across a {span:.0f}s gap.",
                )

        # Only a stale print behind us.
        if before is not None:
            age = (when - before.timestamp).total_seconds()
            if age <= self.MAX_INTERPOLATION_SECONDS:
                return PriceLookup(
                    before.price_sol,
                    DataQuality.ESTIMATED,
                    before.timestamp,
                    -age,
                    note=f"Carried forward a {age:.0f}s-old print.",
                )

        return PriceLookup(
            None,
            DataQuality.MISSING,
            note="Nearest price print is outside the usable window.",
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

    def liquidity_proxy_sol(self, when: datetime, window_minutes: int = 30) -> Optional[float]:
        """Traded SOL volume around `when`.

        This is a *volume* proxy, not pool depth — named accordingly so it is
        never mistaken for true liquidity (§16 forbids overclaiming).
        """
        lo = when - timedelta(minutes=window_minutes)
        hi = when + timedelta(minutes=window_minutes)
        vol = sum(p.volume_sol for p in self.points if lo <= p.timestamp <= hi)
        return vol or None


async def build_price_series(
    db: AsyncSession,
    token_addresses: Optional[List[str]] = None,
) -> Dict[str, TokenPriceSeries]:
    """Build price series for tokens from every stored swap print.

    Prints come from all ingested wallets, so tracking more wallets that
    traded the same token yields a denser, more accurate series.
    """
    query = select(WalletTransaction).where(
        WalletTransaction.is_swap == True,
        WalletTransaction.success == True,
        WalletTransaction.value_sol.isnot(None),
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
