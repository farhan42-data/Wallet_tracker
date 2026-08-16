"""Event-driven portfolio simulator (ISSUE-08, ISSUE-09, ISSUE-10).

Replaces the previous accounting, which sized every trade from the
*initial* capital and then summed independent P&Ls:

    position = initial_capital * position_pct      # wrong
    equity  += trade_pnl                           # wrong

That let trade 50 be sized as though nothing had been deployed, and it
could spend money the portfolio did not have.

This simulator maintains a real ledger:

    cash + reserved (in open positions) + realized = equity

Capital is finite. A trade that cannot be afforded is resized or rejected
with a recorded reason — never silently funded.

The same object is used by every backtest scenario, so scenarios differ
only in entry selection, latency, price and cost assumptions, never in
accounting (ISSUE-10).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, List, Dict, Tuple

# Why a requested position was not opened at full size.
REASON_OK = "OK"
REASON_RESIZED = "RESIZED_TO_AVAILABLE"
REASON_NO_CASH = "SKIP_NO_CASH"
REASON_MAX_POSITION = "SKIP_MAX_POSITION"
REASON_MAX_TOKEN_EXPOSURE = "SKIP_MAX_TOKEN_EXPOSURE"
REASON_MAX_TOTAL_EXPOSURE = "SKIP_MAX_TOTAL_EXPOSURE"
REASON_BELOW_MINIMUM = "SKIP_BELOW_MINIMUM_SIZE"

# Sizing policy when capital is insufficient.
POLICY_RESIZE = "RESIZE"
POLICY_SKIP = "SKIP"


@dataclass
class SimPosition:
    """One open position in the simulated portfolio (ISSUE-09)."""

    position_id: str
    token_address: str
    entry_time: datetime
    entry_price_sol: float
    quantity: float
    capital_allocated_sol: float   # cash removed from the ledger at entry
    entry_fees_sol: float = 0.0
    source_wallet_address: Optional[str] = None

    exit_time: Optional[datetime] = None
    exit_price_sol: Optional[float] = None
    exit_fees_sol: Optional[float] = None
    realized_pnl_sol: Optional[float] = None
    return_pct: Optional[float] = None

    mark_price_sol: Optional[float] = None
    is_open: bool = True

    @property
    def unrealized_pnl_sol(self) -> Optional[float]:
        """None — not zero — when there is no reliable mark (Rule 4)."""
        if not self.is_open or self.mark_price_sol is None:
            return None
        return self.quantity * self.mark_price_sol - self.capital_allocated_sol

    @property
    def market_value_sol(self) -> Optional[float]:
        if self.mark_price_sol is None:
            return None
        return self.quantity * self.mark_price_sol

    def as_dict(self) -> dict:
        return {
            "position_id": self.position_id,
            "token_address": self.token_address,
            "entry_time": self.entry_time.isoformat() if self.entry_time else None,
            "entry_price_sol": self.entry_price_sol,
            "quantity": self.quantity,
            "capital_allocated_sol": self.capital_allocated_sol,
            "entry_fees_sol": self.entry_fees_sol,
            "exit_time": self.exit_time.isoformat() if self.exit_time else None,
            "exit_price_sol": self.exit_price_sol,
            "realized_pnl_sol": self.realized_pnl_sol,
            "return_pct": self.return_pct,
            "unrealized_pnl_sol": self.unrealized_pnl_sol,
            "is_open": self.is_open,
        }


@dataclass
class OpenResult:
    """Outcome of an attempt to open a position."""

    accepted: bool
    reason: str
    position: Optional[SimPosition] = None
    requested_sol: float = 0.0
    allocated_sol: float = 0.0

    @property
    def was_resized(self) -> bool:
        return self.accepted and self.allocated_sol < self.requested_sol - 1e-12

    def as_dict(self) -> dict:
        return {
            "accepted": self.accepted,
            "reason": self.reason,
            "requested_sol": self.requested_sol,
            "allocated_sol": self.allocated_sol,
            "was_resized": self.was_resized,
            "position_id": self.position.position_id if self.position else None,
        }


@dataclass
class PortfolioLimits:
    """Portfolio-level constraints, all as fractions of current equity."""

    max_position_pct: float = 5.0
    max_token_exposure_pct: float = 10.0
    max_total_exposure_pct: float = 60.0
    min_position_sol: float = 0.0001
    undersize_policy: str = POLICY_RESIZE


class PortfolioSimulator:
    """A finite pool of capital deployed across overlapping positions."""

    def __init__(
        self,
        initial_capital_sol: float,
        limits: Optional[PortfolioLimits] = None,
    ):
        if initial_capital_sol <= 0:
            raise ValueError("initial_capital_sol must be positive")

        self.initial_capital_sol = initial_capital_sol
        self.limits = limits or PortfolioLimits()

        self.cash_sol = initial_capital_sol
        self.realized_pnl_sol = 0.0
        self.fees_sol = 0.0

        self._open: Dict[str, SimPosition] = {}
        self._closed: List[SimPosition] = []

        self.peak_equity_sol = initial_capital_sol
        self.max_drawdown_pct = 0.0
        self.equity_curve: List[dict] = []
        self.rejections: List[dict] = []

    # ── Ledger ──────────────────────────────────────────────────────

    @property
    def reserved_sol(self) -> float:
        """Capital currently locked in open positions."""
        return sum(p.capital_allocated_sol for p in self._open.values())

    @property
    def equity_sol(self) -> float:
        """Cash plus the cost basis of open positions.

        Deliberately excludes unrealised gains: marks are frequently
        unavailable for memecoins, and counting an unmarked position at a
        guessed value would inflate equity (Rule 4). `equity_marked_sol`
        exposes the mark-inclusive view when marks exist.
        """
        return self.cash_sol + self.reserved_sol

    @property
    def equity_marked_sol(self) -> Optional[float]:
        """Mark-to-market equity, or None if any open position is unmarked."""
        if not self._open:
            return self.cash_sol
        total = self.cash_sol
        for p in self._open.values():
            mv = p.market_value_sol
            if mv is None:
                return None
            total += mv
        return total

    def portfolio_state(self, token_address: Optional[str] = None):
        """Read-only ledger state for the strategy/risk context (G2-B §1).

        The backtest previously handed the strategy `initial_capital` for
        every trade, so trade #400 was evaluated as though the portfolio
        were untouched. Live evaluates against evolving state; this makes
        the backtest do the same.

        Strictly a snapshot of what has ALREADY happened — it contains no
        information about trades not yet replayed, which is what keeps the
        historical decision causal.
        """
        from app.services.strategy.runtime import PortfolioState

        return PortfolioState(
            equity_sol=self.equity_sol,
            cash_sol=self.cash_sol,
            total_exposure_sol=self.reserved_sol,
            token_exposure_sol=(
                self.token_exposure_sol(token_address) if token_address else 0.0
            ),
            daily_realized_pnl_sol=self.realized_pnl_sol,
            open_positions=len(self._open),
        )

    @property
    def open_positions(self) -> List[SimPosition]:
        return list(self._open.values())

    @property
    def closed_positions(self) -> List[SimPosition]:
        return list(self._closed)

    def assert_no_shorts(self) -> None:
        """Invariant check: every position must hold positive inventory."""
        for p in self._open.values():
            if p.quantity <= 0:
                raise ValueError(
                    f"Short position detected: {p.position_id} holds "
                    f"{p.quantity} of {p.token_address}"
                )

    def token_quantity(self, token_address: str) -> float:
        """Total inventory held in a token. Must never be negative."""
        return sum(
            p.quantity for p in self._open.values()
            if p.token_address == token_address
        )

    def token_exposure_sol(self, token_address: str) -> float:
        return sum(
            p.capital_allocated_sol
            for p in self._open.values()
            if p.token_address == token_address
        )

    # ── Sizing ──────────────────────────────────────────────────────

    def can_open(self, notional_sol: float, token_address: str) -> Tuple[bool, str, float]:
        """Can this position be opened, and at what size?

        Returns (allowed, reason, allowable_sol). Every constraint is
        checked against *current* equity, not the initial capital.
        """
        if notional_sol <= 0:
            return (False, REASON_BELOW_MINIMUM, 0.0)

        equity = self.equity_sol
        caps = [
            (self.cash_sol, REASON_NO_CASH),
            (equity * self.limits.max_position_pct / 100.0, REASON_MAX_POSITION),
            (
                equity * self.limits.max_token_exposure_pct / 100.0
                - self.token_exposure_sol(token_address),
                REASON_MAX_TOKEN_EXPOSURE,
            ),
            (
                equity * self.limits.max_total_exposure_pct / 100.0
                - self.reserved_sol,
                REASON_MAX_TOTAL_EXPOSURE,
            ),
        ]

        allowable = notional_sol
        binding = REASON_OK
        for cap, reason in caps:
            if cap < allowable:
                allowable = cap
                binding = reason

        if allowable >= notional_sol - 1e-12:
            return (True, REASON_OK, notional_sol)

        if allowable < self.limits.min_position_sol:
            return (False, binding, max(0.0, allowable))

        if self.limits.undersize_policy == POLICY_SKIP:
            return (False, binding, max(0.0, allowable))

        return (True, REASON_RESIZED, allowable)

    # ── Position lifecycle ──────────────────────────────────────────

    def open_position(
        self,
        *,
        token_address: str,
        entry_price_sol: float,
        notional_sol: float,
        timestamp: datetime,
        fee_bps: int = 0,
        source_wallet_address: Optional[str] = None,
        position_id: Optional[str] = None,
    ) -> OpenResult:
        """Open a position, resizing or rejecting when capital is short."""
        if entry_price_sol <= 0:
            return OpenResult(
                accepted=False, reason=REASON_BELOW_MINIMUM,
                requested_sol=notional_sol,
            )

        allowed, reason, allocatable = self.can_open(notional_sol, token_address)
        if not allowed:
            self.rejections.append({
                "timestamp": timestamp.isoformat(),
                "token_address": token_address,
                "requested_sol": notional_sol,
                "available_sol": allocatable,
                "reason": reason,
            })
            return OpenResult(
                accepted=False, reason=reason,
                requested_sol=notional_sol, allocated_sol=0.0,
            )

        fees = allocatable * (fee_bps / 10_000.0)
        quantity = (allocatable - fees) / entry_price_sol

        # Spot invariant: never create non-positive inventory (no shorts).
        if quantity <= 0:
            self.rejections.append({
                "timestamp": timestamp.isoformat(),
                "token_address": token_address,
                "requested_sol": notional_sol,
                "available_sol": allocatable,
                "reason": REASON_BELOW_MINIMUM,
            })
            return OpenResult(
                accepted=False, reason=REASON_BELOW_MINIMUM,
                requested_sol=notional_sol, allocated_sol=0.0,
            )

        pos = SimPosition(
            position_id=position_id or uuid.uuid4().hex,
            token_address=token_address,
            entry_time=timestamp,
            entry_price_sol=entry_price_sol,
            quantity=quantity,
            capital_allocated_sol=allocatable,
            entry_fees_sol=fees,
            source_wallet_address=source_wallet_address,
        )

        # Cash leaves the ledger now; it is reserved until the position closes.
        self.cash_sol -= allocatable
        self.fees_sol += fees
        self._open[pos.position_id] = pos

        self._record_equity(timestamp)

        return OpenResult(
            accepted=True, reason=reason, position=pos,
            requested_sol=notional_sol, allocated_sol=allocatable,
        )

    def close_position(
        self,
        position_id: str,
        *,
        exit_price_sol: float,
        timestamp: datetime,
        fee_bps: int = 0,
    ) -> Optional[SimPosition]:
        """Close a position and return the capital plus P&L to cash."""
        pos = self._open.get(position_id)
        if pos is None or exit_price_sol <= 0:
            return None
        # Spot invariant: we can only sell inventory we actually hold.
        if pos.quantity <= 0:
            raise ValueError(
                f"Position {position_id} holds {pos.quantity}; a spot system "
                f"cannot sell what it does not own."
            )

        gross = pos.quantity * exit_price_sol
        fees = gross * (fee_bps / 10_000.0)
        proceeds = gross - fees

        pos.is_open = False
        pos.exit_time = timestamp
        pos.exit_price_sol = exit_price_sol
        pos.exit_fees_sol = fees
        pos.realized_pnl_sol = proceeds - pos.capital_allocated_sol
        pos.return_pct = (
            pos.realized_pnl_sol / pos.capital_allocated_sol * 100.0
            if pos.capital_allocated_sol else None
        )
        pos.mark_price_sol = None

        self.cash_sol += proceeds
        self.fees_sol += fees
        self.realized_pnl_sol += pos.realized_pnl_sol

        del self._open[position_id]
        self._closed.append(pos)

        self._record_equity(timestamp)
        return pos

    def close_positions_for_token(
        self, token_address: str, *, exit_price_sol: float,
        timestamp: datetime, fee_bps: int = 0,
    ) -> List[SimPosition]:
        """Close every open position in a token — used on a source sell."""
        ids = [
            p.position_id for p in self._open.values()
            if p.token_address == token_address
        ]
        closed = []
        for pid in ids:
            c = self.close_position(
                pid, exit_price_sol=exit_price_sol,
                timestamp=timestamp, fee_bps=fee_bps,
            )
            if c:
                closed.append(c)
        return closed

    def mark(self, token_address: str, price_sol: Optional[float]) -> int:
        """Mark open positions in a token. A None price clears the mark."""
        n = 0
        for p in self._open.values():
            if p.token_address == token_address:
                p.mark_price_sol = price_sol
                n += 1
        return n

    # ── Metrics ─────────────────────────────────────────────────────

    def _record_equity(self, timestamp: datetime) -> None:
        equity = self.equity_sol
        self.peak_equity_sol = max(self.peak_equity_sol, equity)
        if self.peak_equity_sol > 0:
            dd = (self.peak_equity_sol - equity) / self.peak_equity_sol * 100.0
            self.max_drawdown_pct = max(self.max_drawdown_pct, dd)

        self.equity_curve.append({
            "timestamp": timestamp.isoformat(),
            "equity_sol": round(equity, 10),
            "cash_sol": round(self.cash_sol, 10),
            "reserved_sol": round(self.reserved_sol, 10),
            "realized_pnl_sol": round(self.realized_pnl_sol, 10),
            "open_positions": len(self._open),
            "drawdown_pct": round(
                (self.peak_equity_sol - equity) / self.peak_equity_sol * 100.0
                if self.peak_equity_sol > 0 else 0.0, 6
            ),
        })

    def metrics(self) -> dict:
        """Portfolio-level results. Never inflated by unmarked positions."""
        closed = self._closed
        wins = [p for p in closed if (p.realized_pnl_sol or 0) > 0]
        losses = [p for p in closed if (p.realized_pnl_sol or 0) <= 0]

        gross_win = sum(p.realized_pnl_sol for p in wins) if wins else 0.0
        gross_loss = abs(sum(p.realized_pnl_sol for p in losses)) if losses else 0.0
        returns = [p.return_pct for p in closed if p.return_pct is not None]

        unmarked = sum(1 for p in self._open.values() if p.mark_price_sol is None)

        return {
            "initial_capital_sol": round(self.initial_capital_sol, 10),
            "cash_sol": round(self.cash_sol, 10),
            "reserved_sol": round(self.reserved_sol, 10),
            "equity_sol": round(self.equity_sol, 10),
            "equity_marked_sol": (
                round(self.equity_marked_sol, 10)
                if self.equity_marked_sol is not None else None
            ),
            "realized_pnl_sol": round(self.realized_pnl_sol, 10),
            "total_return_pct": round(
                self.realized_pnl_sol / self.initial_capital_sol * 100.0, 6
            ),
            "fees_sol": round(self.fees_sol, 10),
            "open_positions": len(self._open),
            "closed_positions": len(closed),
            "unmarked_open_positions": unmarked,
            "unrealized_note": (
                f"{unmarked} open position(s) have no mark; their value is "
                f"UNKNOWN and excluded from equity, not counted as zero."
                if unmarked else None
            ),
            "wins": len(wins),
            "losses": len(losses),
            "win_rate": round(len(wins) / len(closed) * 100.0, 4) if closed else None,
            "profit_factor": (
                round(gross_win / gross_loss, 6) if gross_loss > 0
                else (999.0 if gross_win > 0 else None)
            ),
            "expectancy_pct": (
                round(sum(returns) / len(returns), 6) if returns else None
            ),
            "max_drawdown_pct": round(self.max_drawdown_pct, 6),
            "peak_equity_sol": round(self.peak_equity_sol, 10),
            "rejected_entries": len(self.rejections),
            "resized_entries": sum(
                1 for r in self.rejections if r["reason"] == REASON_RESIZED
            ),
        }
