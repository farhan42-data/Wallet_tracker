"""Multi-horizon wallet performance with point-in-time correctness (§1, §13).

Two rules govern everything in this module:

1. **Only completed trades count.** A transaction is not a trade, and an
   open position has no outcome. Open positions are reported separately so
   they can never inflate a win rate (§1, §11).

2. **No lookahead.** Every function takes an `as_of` timestamp and may only
   consider trades whose outcome was *already known* at that instant — i.e.
   closed strictly before `as_of`. Entering before `as_of` is not enough;
   the exit must also have happened (§13).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from statistics import median, pstdev
from typing import Optional, List, Dict, Sequence

# Horizons required by §1.
STANDARD_HORIZONS = (5, 10, 15, 25, 50)

# Below this, a window's statistics are not meaningfully interpretable.
MIN_MEANINGFUL_SAMPLE = 5


@dataclass
class CompletedTrade:
    """A closed position with a known outcome.

    Deliberately separate from the ORM model so scoring stays pure and
    testable, and so backtests can construct synthetic histories.
    """

    entry_time: datetime
    exit_time: datetime
    return_pct: float
    pnl_sol: float
    entry_value_sol: float = 0.0
    hold_seconds: Optional[int] = None
    token_address: str = ""
    # Setup context, used by setup-similarity scoring (§8).
    liquidity_at_entry: Optional[float] = None
    market_cap_at_entry: Optional[float] = None
    token_age_minutes: Optional[float] = None

    @property
    def is_win(self) -> bool:
        return self.pnl_sol > 0


@dataclass
class OpenPosition:
    """An unresolved position. Never contributes to completed-trade stats."""

    entry_time: datetime
    entry_value_sol: float
    token_address: str = ""


@dataclass
class HorizonMetrics:
    """Performance over one window of completed trades."""

    window: str                     # "10" or "all"
    sample_size: int = 0
    requested_size: Optional[int] = None
    is_sufficient: bool = False

    win_rate: Optional[float] = None
    wins: int = 0
    losses: int = 0

    avg_return_pct: Optional[float] = None
    median_return_pct: Optional[float] = None
    expectancy_pct: Optional[float] = None
    profit_factor: Optional[float] = None
    avg_win_pct: Optional[float] = None
    avg_loss_pct: Optional[float] = None
    max_drawdown_pct: Optional[float] = None
    median_hold_seconds: Optional[float] = None
    total_pnl_sol: float = 0.0

    # Share of total profit contributed by the single best trade. A high
    # value means the record depends on one lucky outcome (§4).
    outlier_dependence: Optional[float] = None

    period_start: Optional[datetime] = None
    period_end: Optional[datetime] = None

    def as_dict(self) -> dict:
        return {
            "window": self.window,
            "sample_size": self.sample_size,
            "is_sufficient": self.is_sufficient,
            "win_rate": self.win_rate,
            "wins": self.wins,
            "losses": self.losses,
            "avg_return_pct": self.avg_return_pct,
            "median_return_pct": self.median_return_pct,
            "expectancy_pct": self.expectancy_pct,
            "profit_factor": self.profit_factor,
            "avg_win_pct": self.avg_win_pct,
            "avg_loss_pct": self.avg_loss_pct,
            "max_drawdown_pct": self.max_drawdown_pct,
            "median_hold_seconds": self.median_hold_seconds,
            "total_pnl_sol": self.total_pnl_sol,
            "outlier_dependence": self.outlier_dependence,
            "period_start": self.period_start.isoformat() if self.period_start else None,
            "period_end": self.period_end.isoformat() if self.period_end else None,
        }


def completed_before(
    trades: Sequence[CompletedTrade], as_of: Optional[datetime]
) -> List[CompletedTrade]:
    """Trades whose outcome was known strictly before `as_of` (§13).

    This is the single chokepoint that prevents lookahead. A trade entered
    before `as_of` but closed after it is *excluded*, because at `as_of`
    its outcome was still unknown.
    """
    ordered = sorted(trades, key=lambda t: t.exit_time)
    if as_of is None:
        return ordered
    return [t for t in ordered if t.exit_time < as_of]


def open_at(
    positions: Sequence[OpenPosition], as_of: Optional[datetime]
) -> List[OpenPosition]:
    """Positions already entered as of `as_of`."""
    if as_of is None:
        return list(positions)
    return [p for p in positions if p.entry_time <= as_of]


def _max_drawdown_pct(returns: Sequence[float]) -> Optional[float]:
    """Peak-to-trough decline of a compounding equity curve, in percent."""
    if not returns:
        return None
    equity = 1.0
    peak = 1.0
    worst = 0.0
    for r in returns:
        equity *= (1 + r / 100.0)
        peak = max(peak, equity)
        if peak > 0:
            worst = max(worst, (peak - equity) / peak * 100.0)
    return round(worst, 4)


def _outlier_dependence(trades: Sequence[CompletedTrade]) -> Optional[float]:
    """Fraction of gross profit coming from the single best trade (§4)."""
    gains = [t.pnl_sol for t in trades if t.pnl_sol > 0]
    if not gains:
        return None
    total = sum(gains)
    if total <= 0:
        return None
    return round(max(gains) / total, 4)


def compute_horizon(
    trades: Sequence[CompletedTrade],
    window: Optional[int],
    label: Optional[str] = None,
) -> HorizonMetrics:
    """Metrics over the most recent `window` completed trades.

    `trades` must already be point-in-time filtered and sorted by exit time.
    `window=None` means all available history.
    """
    name = label or (str(window) if window else "all")
    selected = list(trades[-window:]) if window else list(trades)

    m = HorizonMetrics(
        window=name,
        requested_size=window,
        sample_size=len(selected),
    )
    if not selected:
        return m

    m.is_sufficient = len(selected) >= MIN_MEANINGFUL_SAMPLE
    m.period_start = selected[0].exit_time
    m.period_end = selected[-1].exit_time

    returns = [t.return_pct for t in selected]
    wins = [t for t in selected if t.is_win]
    losses = [t for t in selected if not t.is_win]

    m.wins = len(wins)
    m.losses = len(losses)
    m.win_rate = round(len(wins) / len(selected) * 100.0, 4)
    m.avg_return_pct = round(sum(returns) / len(returns), 4)
    m.median_return_pct = round(median(returns), 4)
    m.total_pnl_sol = round(sum(t.pnl_sol for t in selected), 8)

    if wins:
        m.avg_win_pct = round(sum(t.return_pct for t in wins) / len(wins), 4)
    if losses:
        m.avg_loss_pct = round(sum(t.return_pct for t in losses) / len(losses), 4)

    # Expectancy per trade, in percent.
    m.expectancy_pct = m.avg_return_pct

    gross_win = sum(t.pnl_sol for t in wins)
    gross_loss = abs(sum(t.pnl_sol for t in losses))
    if gross_loss > 0:
        m.profit_factor = round(gross_win / gross_loss, 4)
    elif gross_win > 0:
        m.profit_factor = 999.0

    m.max_drawdown_pct = _max_drawdown_pct(returns)
    m.outlier_dependence = _outlier_dependence(selected)

    holds = [t.hold_seconds for t in selected if t.hold_seconds is not None]
    if holds:
        m.median_hold_seconds = round(median(holds), 2)

    return m


@dataclass
class MultiHorizonProfile:
    """All horizons for one wallet at one instant (§1)."""

    as_of: Optional[datetime]
    horizons: Dict[str, HorizonMetrics] = field(default_factory=dict)
    completed_count: int = 0
    open_count: int = 0
    open_capital_sol: float = 0.0

    def get(self, window: str) -> Optional[HorizonMetrics]:
        return self.horizons.get(window)

    def as_dict(self) -> dict:
        return {
            "as_of": self.as_of.isoformat() if self.as_of else None,
            "completed_count": self.completed_count,
            "open_count": self.open_count,
            "open_capital_sol": round(self.open_capital_sol, 8),
            "horizons": {k: v.as_dict() for k, v in self.horizons.items()},
        }


def build_multi_horizon_profile(
    trades: Sequence[CompletedTrade],
    positions: Sequence[OpenPosition] = (),
    as_of: Optional[datetime] = None,
    windows: Sequence[int] = STANDARD_HORIZONS,
) -> MultiHorizonProfile:
    """Full multi-horizon profile as it would have looked at `as_of` (§1, §13).

    Open positions are counted but kept strictly out of the completed-trade
    statistics, so survivorship bias cannot leak in (§11).
    """
    known = completed_before(trades, as_of)
    still_open = open_at(positions, as_of)

    profile = MultiHorizonProfile(
        as_of=as_of,
        completed_count=len(known),
        open_count=len(still_open),
        open_capital_sol=sum(p.entry_value_sol for p in still_open),
    )

    for w in windows:
        profile.horizons[str(w)] = compute_horizon(known, w)
    profile.horizons["all"] = compute_horizon(known, None, label="all")

    return profile
