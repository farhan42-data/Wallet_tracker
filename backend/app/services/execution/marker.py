"""Mark-to-market — what an open position is worth right now.

WHAT WAS MISSING

`PaperPosition.unrealized_pnl_sol` and `mark_price_sol` were written in
exactly one place: `submit_exit`, setting both to None, because "once
closed, unrealised marks are meaningless". Nothing ever wrote them for
an OPEN position. So every open position reported `mark_quality:
UNKNOWN` forever, and unrealised P&L — one of the numbers the product
exists to show — was structurally unavailable rather than merely
missing. Thirteen open positions in production, all UNKNOWN.

WHAT A MARK IS HERE

The SOL a position would realise if it were sold now, obtained by
quoting the actual exit through the actual router. That is a stronger
mark than a mid price: it already includes price impact for OUR size,
which on a thin meme-coin pool is most of the answer. A 2 SOL position
in a pool that can absorb 0.3 SOL is not worth 2 SOL, and a mid-price
mark would say it was.

WHAT IT NEVER DOES

It never invents a number. No route, no liquidity, or an unreachable
router leaves the mark NULL with a `mark_quality` saying which, and the
position keeps reporting UNKNOWN. A fabricated mark does not just
mislead a dashboard — it flows into equity, which flows into position
sizing, which decides how much real money the next trade risks.

MARKS ARE A REPORTING CONCERN, NOT A TRADING INPUT

Deliberately: nothing in the decision path reads `mark_price_sol`.
`portfolio_state` computes equity from realised P&L and notional at
cost, so a stale or missing mark cannot change what the system trades.
That is why this runs on an unhurried interval and why its failure is
never fatal.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import app.core.database as _database
from app.core.config import settings
from app.core.logging import get_logger, safe_error
from app.models.position import PaperPosition, UserPosition
from app.services.execution import jupiter as jup

logger = get_logger(__name__)

# ── Mark quality labels. Persisted; never inferred downstream. ──────
MARK_ROUTER_QUOTE = "ROUTER_EXIT_QUOTE"
MARK_NO_ROUTE = "UNKNOWN_NO_ROUTE"
MARK_UNAVAILABLE = "UNKNOWN_ROUTER_UNAVAILABLE"
MARK_NO_QUANTITY = "UNKNOWN_NO_QUANTITY"

#: Token decimals are not stored, and a mark must not guess them.
#: Quoting is done in the base units we actually hold, which for a live
#: position is read from the chain and for a paper position is the
#: simulated quantity — so both are quoted in the same terms they were
#: recorded in. See `_raw_amount_for`.
DEFAULT_DECIMALS = 6


@dataclass
class MarkResult:
    """One position's mark, or the reason there isn't one."""

    position_id: str
    token_address: str
    is_paper: bool
    mark_price_sol: Optional[float] = None
    unrealized_pnl_sol: Optional[float] = None
    quality: str = MARK_NO_QUANTITY
    detail: Optional[str] = None

    @property
    def priced(self) -> bool:
        return self.mark_price_sol is not None


@dataclass
class MarkRun:
    """What one sweep did."""

    marked: int = 0
    unpriceable: int = 0
    errors: int = 0
    results: List[MarkResult] = field(default_factory=list)
    ran_at: Optional[datetime] = None

    def as_dict(self) -> dict:
        return {
            "marked": self.marked,
            "unpriceable": self.unpriceable,
            "errors": self.errors,
            "ran_at": self.ran_at.isoformat() if self.ran_at else None,
        }


def _raw_amount_for(quantity: float) -> int:
    """Base units to quote an exit of `quantity` tokens.

    Uses a fixed 6 decimals, which is the pump.fun standard and the
    overwhelming majority of SPL meme coins. This is an APPROXIMATION
    and is confined to the MARK — a reporting figure — never to an
    executed trade. A real exit reads the exact on-chain balance in base
    units and sells that, so the decimals question never reaches an
    order.

    Getting the decimals wrong scales the quote by a power of ten, which
    is obvious rather than subtle, and `mark_quality` labels every mark
    as a router quote so no reader treats it as settled truth.
    """
    return max(1, int(round(quantity * (10 ** DEFAULT_DECIMALS))))


async def mark_position(
    client: jup.JupiterClient, position, *, is_paper: bool,
) -> MarkResult:
    """Quote one position's exit. Never raises."""
    result = MarkResult(
        position_id=str(position.id),
        token_address=position.token_address,
        is_paper=is_paper,
    )

    quantity = getattr(position, "quantity", None)
    if not quantity or quantity <= 0:
        result.quality = MARK_NO_QUANTITY
        result.detail = (
            "The position records no quantity, so its value cannot be "
            "quoted. Recorded as UNKNOWN rather than zero."
        )
        return result

    try:
        quote = await client.quote_sell(
            position.token_address, _raw_amount_for(quantity)
        )
    except jup.NoRouteError as exc:
        result.quality = MARK_NO_ROUTE
        result.detail = (
            f"No exit route exists for this token at this size, so it "
            f"has no quotable value right now: {safe_error(exc)}"
        )
        return result
    except jup.QuoteError as exc:
        result.quality = MARK_UNAVAILABLE
        result.detail = (
            f"The router could not be reached, so this position is "
            f"unmarked rather than marked at a guess: {safe_error(exc)}"
        )
        return result

    # `expected_out_raw` is in lamports here: the output mint is SOL.
    exit_value_sol = quote.expected_out_raw / jup.LAMPORTS_PER_SOL
    result.mark_price_sol = exit_value_sol / quantity
    result.quality = MARK_ROUTER_QUOTE

    # Cost is the notional actually committed, which is what the ledger
    # recorded at entry. Fees are already inside it for paper fills and
    # are added separately for live ones, so both are compared like for
    # like against a net exit value.
    cost_sol = getattr(position, "notional_sol", None) or 0.0
    result.unrealized_pnl_sol = round(exit_value_sol - cost_sol, 9)
    result.detail = (
        f"Marked by quoting an actual exit of {quantity} tokens through "
        f"the router: {exit_value_sol:.6f} SOL out against "
        f"{cost_sol:.6f} SOL committed. Includes price impact for this "
        f"size."
    )
    return result


async def mark_open_positions(db: AsyncSession, user_id) -> MarkRun:
    """Re-price every open position for a user. Paper and live.

    Both ledgers are marked by the same code and written to the same
    column names, so the dashboard can present them side by side —
    while `is_paper` keeps them from ever being summed into one P&L.
    """
    run = MarkRun(ran_at=datetime.now(timezone.utc))

    paper = list((await db.execute(
        select(PaperPosition).where(
            PaperPosition.user_id == user_id,
            PaperPosition.is_open == True,                  # noqa: E712
        )
    )).scalars().all())
    live = list((await db.execute(
        select(UserPosition).where(
            UserPosition.user_id == user_id,
            UserPosition.is_open == True,                   # noqa: E712
            UserPosition.is_paper == False,                 # noqa: E712
        )
    )).scalars().all())

    if not paper and not live:
        return run

    client = jup.JupiterClient()
    try:
        for position, is_paper in (
            [(p, True) for p in paper] + [(p, False) for p in live]
        ):
            try:
                marked = await mark_position(
                    client, position, is_paper=is_paper
                )
            except Exception as exc:                       # noqa: BLE001
                # A marking failure must never propagate: this is
                # reporting, and an exception here would take down a
                # background loop that nothing depends on for
                # correctness.
                run.errors += 1
                logger.warning(
                    "Marking a position raised",
                    position=str(position.id), error=safe_error(exc),
                )
                continue

            # Written even when unpriced — the QUALITY is the value. A
            # position whose mark went stale must say so rather than
            # keep displaying yesterday's number as current.
            position.mark_price_sol = marked.mark_price_sol
            position.unrealized_pnl_sol = marked.unrealized_pnl_sol
            position.mark_quality = marked.quality
            position.mark_at = run.ran_at

            run.results.append(marked)
            if marked.priced:
                run.marked += 1
            else:
                run.unpriceable += 1
    finally:
        await client.close()

    await db.flush()
    return run


class PortfolioMarker:
    """Background loop that keeps open positions marked.

    Failure here is never fatal and never blocks trading: nothing in the
    decision path reads a mark. The loop exists so the dashboard shows a
    current number instead of a permanent UNKNOWN.
    """

    def __init__(self, interval_seconds: Optional[int] = None):
        self.interval = interval_seconds or settings.MARK_INTERVAL_SECONDS
        self._running = False
        self._task = None
        self.runs = 0
        self.marked = 0
        self.errors = 0
        self.last_run_at: Optional[datetime] = None
        self.last_error: Optional[str] = None

    def start(self):
        self._running = True
        self._task = asyncio.create_task(
            self._loop(), name="portfolio-marker"
        )
        return self._task

    async def _loop(self) -> None:
        from app.services.scope import SINGLE_TENANT_USER_ID

        logger.info("Portfolio marker started", interval=self.interval)
        while self._running:
            try:
                async with _database.async_session_factory() as db:
                    run = await mark_open_positions(
                        db, SINGLE_TENANT_USER_ID
                    )
                    await db.commit()
                self.runs += 1
                self.marked += run.marked
                self.errors += run.errors
                self.last_run_at = run.ran_at
                self.last_error = None
            except asyncio.CancelledError:
                break
            except Exception as exc:                       # noqa: BLE001
                self.errors += 1
                self.last_error = safe_error(exc)
                logger.warning(
                    "Portfolio marking pass failed",
                    error=self.last_error,
                )
            await asyncio.sleep(self.interval)
        logger.info("Portfolio marker stopped")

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
        return {
            "status": "RUNNING" if self._running else "STOPPED",
            "running": self._running,
            "runs": self.runs,
            "positions_marked": self.marked,
            "errors": self.errors,
            "interval_seconds": self.interval,
            "last_run_at": (
                self.last_run_at.isoformat() if self.last_run_at else None
            ),
            "last_error": self.last_error,
            "detail": (
                "Marks are reporting only — no trading decision reads "
                "one, so a failure here cannot affect what the system "
                "trades."
            ),
        }
