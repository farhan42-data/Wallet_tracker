"""Copy-trading P&L — realised, unrealised, and what they exclude.

THE RULE THAT SHAPES EVERY FUNCTION HERE

Paper P&L and live P&L are NEVER summed.

They are different claims about different things. A simulated fill has
no slippage it actually paid, no priority fee it actually lost, and no
transaction that could have failed. Adding it to real money produces a
number that is true of no portfolio that exists. Every figure this
module returns is scoped to one ledger, and the combined view is a pair,
never a total.

The second rule: an unavailable number is null with a reason, never 0.
The existing `/api/portfolio/overview` already did this correctly —
returning nulls and `equity_unavailable_reason` rather than a fabricated
0.00 — and it was right to. The change is that the numbers can now
actually be computed, so the nulls appear only when something is
genuinely unknown.

UNREALISED P&L IS A PARTIAL SUM, AND SAYS SO

A position with no quotable exit route has no unrealised P&L. It is not
worth zero — it is worth an unknown amount. So `unrealized_pnl_sol`
covers only the positions that were successfully marked, and
`unmarked_positions` reports how many were left out. A total that
silently treats unmarked positions as worthless would understate a
portfolio precisely when its tokens are illiquid, which is exactly when
the number matters.
"""

from __future__ import annotations

import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from typing import List, Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.position import (
    Execution, ExecutionState, PaperPosition, UserPosition,
)


@dataclass
class LedgerPnL:
    """P&L for ONE ledger — paper or live. Never a blend of both."""

    ledger: str                       # "PAPER" | "LIVE"

    open_positions: int = 0
    closed_positions: int = 0

    #: Cost basis currently deployed.
    invested_sol: float = 0.0
    #: Settled. Always available — it is arithmetic over closed rows.
    realized_pnl_sol: float = 0.0

    #: Mark-dependent, and therefore PARTIAL. See the module docstring.
    unrealized_pnl_sol: Optional[float] = None
    marked_positions: int = 0
    unmarked_positions: int = 0
    #: Current value of the marked open positions only.
    marked_value_sol: Optional[float] = None

    #: realised + unrealised, or None when unrealised is unavailable.
    total_pnl_sol: Optional[float] = None

    wins: int = 0
    losses: int = 0
    win_rate: Optional[float] = None
    best_trade_sol: Optional[float] = None
    worst_trade_sol: Optional[float] = None

    notes: List[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return asdict(self)


async def _ledger_from_rows(rows, ledger: str) -> LedgerPnL:
    """Compute one ledger's P&L from its position rows.

    Shared by paper and live because the arithmetic is identical; only
    the source table differs. Two copies of P&L arithmetic is how two
    dashboards start disagreeing about the same portfolio.
    """
    out = LedgerPnL(ledger=ledger)

    open_rows = [p for p in rows if p.is_open]
    closed_rows = [p for p in rows if not p.is_open]

    out.open_positions = len(open_rows)
    out.closed_positions = len(closed_rows)
    out.invested_sol = round(
        sum((p.notional_sol or 0.0) for p in open_rows), 9
    )

    realized = [
        p.realized_pnl_sol for p in closed_rows
        if p.realized_pnl_sol is not None
    ]
    out.realized_pnl_sol = round(sum(realized), 9)
    out.wins = sum(1 for r in realized if r > 0)
    out.losses = sum(1 for r in realized if r < 0)
    settled = out.wins + out.losses
    if settled:
        out.win_rate = round(out.wins / settled * 100.0, 2)
        out.best_trade_sol = round(max(realized), 9)
        out.worst_trade_sol = round(min(realized), 9)

    # ── Unrealised: only over positions that actually have a mark ───
    marked = [
        p for p in open_rows
        if p.unrealized_pnl_sol is not None and p.mark_price_sol is not None
    ]
    out.marked_positions = len(marked)
    out.unmarked_positions = len(open_rows) - len(marked)

    if marked:
        out.unrealized_pnl_sol = round(
            sum(p.unrealized_pnl_sol for p in marked), 9
        )
        out.marked_value_sol = round(
            sum(
                (p.mark_price_sol or 0.0) * (p.quantity or 0.0)
                for p in marked
            ),
            9,
        )
        out.total_pnl_sol = round(
            out.realized_pnl_sol + out.unrealized_pnl_sol, 9
        )
    elif open_rows:
        # Open positions exist and NONE could be marked. Distinct from
        # having no open positions at all, and the reason is stated.
        out.notes.append(
            f"{len(open_rows)} open position(s) could not be priced, so "
            f"unrealised P&L is unavailable rather than zero. Total P&L "
            f"is therefore unavailable too — only realised P&L is known."
        )
    else:
        # Nothing open: unrealised is genuinely zero, not unknown.
        out.unrealized_pnl_sol = 0.0
        out.marked_value_sol = 0.0
        out.total_pnl_sol = out.realized_pnl_sol

    if out.unmarked_positions and marked:
        out.notes.append(
            f"Unrealised P&L covers {out.marked_positions} of "
            f"{out.open_positions} open position(s); "
            f"{out.unmarked_positions} could not be priced and are "
            f"excluded rather than counted as zero."
        )

    return out


async def paper_pnl(db: AsyncSession, user_id: uuid.UUID) -> LedgerPnL:
    rows = list((await db.execute(
        select(PaperPosition).where(PaperPosition.user_id == user_id)
    )).scalars().all())
    return await _ledger_from_rows(rows, "PAPER")


async def live_pnl(db: AsyncSession, user_id: uuid.UUID) -> LedgerPnL:
    rows = list((await db.execute(
        select(UserPosition).where(
            UserPosition.user_id == user_id,
            UserPosition.is_paper == False,                  # noqa: E712
        )
    )).scalars().all())
    return await _ledger_from_rows(rows, "LIVE")


@dataclass
class ExecutionCounts:
    """How execution attempts actually turned out.

    `unknown` is reported on its own and never folded into `failed`.
    They are different facts with different responses: a failed trade is
    done, an unknown one may still be a position nobody has recorded.
    """

    attempted: int = 0
    confirmed: int = 0
    failed: int = 0
    refused: int = 0
    unknown: int = 0

    def as_dict(self) -> dict:
        return asdict(self)


async def execution_counts(
    db: AsyncSession, *, since_hours: Optional[int] = None,
) -> ExecutionCounts:
    q = select(Execution.state, func.count()).group_by(Execution.state)
    if since_hours is not None:
        q = q.where(
            Execution.created_at
            >= datetime.now(timezone.utc) - timedelta(hours=since_hours)
        )

    counts = ExecutionCounts()
    for state, n in (await db.execute(q)).all():
        value = getattr(state, "value", str(state))
        counts.attempted += n
        if value == ExecutionState.CONFIRMED.value:
            counts.confirmed += n
        elif value == ExecutionState.REJECTED.value:
            counts.refused += n
        elif value == ExecutionState.UNKNOWN.value:
            counts.unknown += n
        else:
            counts.failed += n
    return counts


async def copy_trading_summary(
    db: AsyncSession, user_id: uuid.UUID,
) -> dict:
    """The performance block the dashboard renders.

    Returns paper and live SEPARATELY, plus a `combined` view that is a
    pair rather than a sum. There is deliberately no field anywhere in
    this response that adds simulated money to real money.
    """
    paper = await paper_pnl(db, user_id)
    live = await live_pnl(db, user_id)
    executions = await execution_counts(db)

    return {
        "paper": paper.as_dict(),
        "live": live.as_dict(),
        "executions": executions.as_dict(),
        "combined": {
            # A PAIR, not a total. Named so no consumer can add them by
            # accident and believe the result means something.
            "paper_total_pnl_sol": paper.total_pnl_sol,
            "live_total_pnl_sol": live.total_pnl_sol,
            "note": (
                "Paper and live P&L are reported separately and are "
                "never summed. A simulated fill paid no slippage, no "
                "priority fee, and could not have failed; adding it to "
                "real money describes no portfolio that exists."
            ),
        },
    }
