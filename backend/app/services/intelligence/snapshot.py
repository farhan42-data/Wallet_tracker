"""Shared wallet intelligence snapshot (§18, §29).

One function, used by BOTH the live pipeline and the backtest, so the
strategy being researched is the strategy being run. The only difference
between the two is which data exists at `as_of`.

This replaces the previous backtest behaviour of loading today's
`WalletMetrics.skill_score` once and applying it to every historical
trade — that let outcomes from 2026 influence a decision in 2025, which is
straightforward look-ahead leakage (§17).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, List, Dict, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.transaction import WalletTrade
from app.services.intelligence.horizons import (
    CompletedTrade,
    OpenPosition,
    build_multi_horizon_profile,
    completed_before,
)
from app.services.intelligence.scoring import (
    ScoringWeights,
    WalletScore,
    score_wallet,
)

# Bumped whenever the scoring logic changes, so persisted decisions remain
# interpretable against the model that produced them (§74).
INTELLIGENCE_VERSION = "wallet_intelligence_v4"


@dataclass
class WalletIntelligenceSnapshot:
    """Everything the system legitimately knew about a wallet at `as_of`."""

    wallet_address: str
    as_of: datetime
    version: str = INTELLIGENCE_VERSION

    overall_score: Optional[float] = None
    long_term_skill: Optional[float] = None
    recent_form: Optional[float] = None
    setup_score: Optional[float] = None
    trend: str = "INSUFFICIENT_DATA"
    recent_confidence: Optional[float] = None
    long_term_confidence: Optional[float] = None

    completed_trades: int = 0
    open_positions: int = 0
    closed_ratio: Optional[float] = None
    horizon_ladder: Dict[str, Optional[float]] = field(default_factory=dict)

    survivorship_penalty: float = 0.0
    outlier_penalty: float = 0.0

    reasons: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    is_scorable: bool = False

    # ── The wallet's OWN typical trade size ─────────────────────────
    #
    # Used by `strategy/source_conviction.py` to ask whether the trade
    # in front of us is unusual FOR THIS WALLET. Computed here, from the
    # same `all_trades` the score is built from, rather than queried at
    # decision time — that is what makes it point-in-time correct. A
    # median read fresh from the database during a backtest would
    # include trades the strategy could not have seen, which is exactly
    # the look-ahead this snapshot exists to prevent.
    median_trade_sol: Optional[float] = None
    #: How many sized trades produced the median. Sizing refuses to act
    #: on too few, so the count travels with the value.
    sized_trade_count: int = 0

    def as_dict(self) -> dict:
        return {
            "wallet_address": self.wallet_address,
            "as_of": self.as_of.isoformat(),
            "version": self.version,
            "overall_score": self.overall_score,
            "long_term_skill": self.long_term_skill,
            "recent_form": self.recent_form,
            "setup_score": self.setup_score,
            "trend": self.trend,
            "recent_confidence": self.recent_confidence,
            "long_term_confidence": self.long_term_confidence,
            "completed_trades": self.completed_trades,
            "open_positions": self.open_positions,
            "closed_ratio": self.closed_ratio,
            "horizon_ladder": self.horizon_ladder,
            "survivorship_penalty": self.survivorship_penalty,
            "outlier_penalty": self.outlier_penalty,
            "reasons": self.reasons,
            "warnings": self.warnings,
            "is_scorable": self.is_scorable,
        }


def _to_completed(trades: Sequence[WalletTrade]) -> List[CompletedTrade]:
    return [
        CompletedTrade(
            entry_time=t.entry_time,
            exit_time=t.exit_time,
            return_pct=t.return_pct or 0.0,
            pnl_sol=t.realized_pnl_sol or 0.0,
            entry_value_sol=t.entry_value_sol or 0.0,
            hold_seconds=t.hold_duration_seconds,
            token_address=t.token_address,
            liquidity_at_entry=t.liquidity_at_entry,
            market_cap_at_entry=t.market_cap_at_entry,
        )
        for t in trades
        if not t.is_open and t.exit_time and t.entry_time
    ]


def _to_open(trades: Sequence[WalletTrade], as_of: datetime) -> List[OpenPosition]:
    """Positions open *at as_of* — entered before it, not yet exited."""
    result = []
    for t in trades:
        if not t.entry_time or t.entry_time > as_of:
            continue
        # Open at as_of if it had not exited by then, even if it later did.
        if t.exit_time is None or t.exit_time >= as_of:
            result.append(
                OpenPosition(
                    entry_time=t.entry_time,
                    entry_value_sol=t.entry_value_sol or 0.0,
                    token_address=t.token_address,
                )
            )
    return result


def build_snapshot(
    wallet_address: str,
    all_trades: Sequence[WalletTrade],
    as_of: datetime,
    current_setup: Optional[Dict[str, Optional[float]]] = None,
    weights: Optional[ScoringWeights] = None,
) -> WalletIntelligenceSnapshot:
    """Score a wallet using only what was knowable at `as_of` (§17, §29).

    `all_trades` may contain trades from any period; filtering to the
    point-in-time view happens here, in one place.
    """
    completed = _to_completed(all_trades)
    open_positions = _to_open(all_trades, as_of)

    # Median entry size across everything visible at `as_of`. Median
    # rather than mean because these distributions are extremely
    # skewed — one wallet's largest trade is 162x its median, and a mean
    # would be dragged toward the outliers it is meant to detect.
    sized = sorted(
        t.entry_value_sol for t in all_trades
        if getattr(t, "entry_value_sol", None)
        and t.entry_value_sol > 0
        and t.entry_time is not None
        and t.entry_time <= as_of
    )
    median_trade_sol = _median(sized)

    score: WalletScore = score_wallet(
        completed,
        open_positions,
        as_of=as_of,
        current_setup=current_setup,
        weights=weights,
    )

    snap = WalletIntelligenceSnapshot(
        wallet_address=wallet_address,
        as_of=as_of,
        overall_score=score.overall_score,
        long_term_skill=score.long_term_skill,
        recent_form=score.recent_form,
        setup_score=score.setup_score,
        trend=score.trend,
        recent_confidence=score.recent_confidence,
        long_term_confidence=score.long_term_confidence,
        completed_trades=score.completed_trades,
        open_positions=score.open_positions,
        closed_ratio=score.closed_ratio,
        horizon_ladder=score.horizon_ladder,
        survivorship_penalty=score.survivorship_penalty,
        outlier_penalty=score.outlier_penalty,
        reasons=score.reasons,
        warnings=score.warnings,
        is_scorable=score.overall_score is not None,
        median_trade_sol=median_trade_sol,
        sized_trade_count=len(sized),
    )
    return snap


def _median(values) -> Optional[float]:
    """Median of a SORTED sequence, or None when there is nothing.

    Local rather than `statistics.median` so an empty input returns None
    instead of raising — an unscored wallet is a normal state here, not
    an error.
    """
    n = len(values)
    if n == 0:
        return None
    mid = n // 2
    if n % 2:
        return float(values[mid])
    return (float(values[mid - 1]) + float(values[mid])) / 2.0


async def load_wallet_trades(
    db: AsyncSession, wallet_id: uuid.UUID
) -> List[WalletTrade]:
    """All reconstructed trades for a wallet, oldest first."""
    return list((await db.execute(
        select(WalletTrade)
        .where(WalletTrade.wallet_id == wallet_id)
        .order_by(WalletTrade.entry_time.asc())
    )).scalars().all())


async def snapshot_for_wallet(
    db: AsyncSession,
    wallet_id: uuid.UUID,
    wallet_address: str,
    as_of: datetime,
    current_setup: Optional[Dict[str, Optional[float]]] = None,
) -> WalletIntelligenceSnapshot:
    """Convenience wrapper for the live path."""
    trades = await load_wallet_trades(db, wallet_id)
    return build_snapshot(wallet_address, trades, as_of, current_setup)
