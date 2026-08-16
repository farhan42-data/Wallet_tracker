"""Point-in-time feature extraction (F1, F2).

Every feature here answers: *what could we have known at the instant the
source wallet entered this trade?* Nothing else is admissible.

Two distinct cutoffs matter, and conflating them is the classic leak:

- **Activity** features (how often, how recently, how large) may use any
  trade ENTERED strictly before the observation. Entries are observable
  the moment they happen.
- **Outcome** features (win rate, expectancy, tail contribution) may only
  use trades that had already CLOSED — `exit_time <= as_of`. A position
  still open has no observable return, and assuming one imports the
  future.

Features whose underlying column is not populated in the historical data
are reported UNAVAILABLE rather than defaulted to zero (F2: do not invent
features).
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, List, Dict, Sequence, Any

from app.models.transaction import WalletTrade
from app.services.intelligence.snapshot import build_snapshot
from app.services.research.config import (
    AVAILABLE, PARTIAL, UNAVAILABLE, FeatureSpec,
)

# Declared availability, measured against the actual database rather than
# assumed from the schema. Columns exist for all of these; only some are
# populated by the ingestion path we actually have.
FEATURE_CATALOG: List[FeatureSpec] = [
    # ── Identity-derived, always present ──
    FeatureSpec("source_position_sol", "wallet_trade.entry_value_sol", AVAILABLE),
    FeatureSpec("entry_price_sol", "wallet_trade.entry_price_sol", AVAILABLE),
    FeatureSpec("trade_sequence_number", "derived", AVAILABLE),
    FeatureSpec("seconds_since_previous_trade", "derived", AVAILABLE),
    # ── Point-in-time wallet intelligence ──
    FeatureSpec("overall_score", "snapshot", AVAILABLE),
    FeatureSpec("long_term_skill", "snapshot", AVAILABLE),
    FeatureSpec("recent_form", "snapshot", AVAILABLE),
    FeatureSpec("recent_5", "snapshot.horizon_ladder", AVAILABLE),
    FeatureSpec("recent_10", "snapshot.horizon_ladder", AVAILABLE),
    FeatureSpec("recent_15", "snapshot.horizon_ladder", AVAILABLE),
    FeatureSpec("recent_25", "snapshot.horizon_ladder", AVAILABLE),
    FeatureSpec("recent_50", "snapshot.horizon_ladder", AVAILABLE),
    FeatureSpec("confidence", "snapshot.long_term_confidence", AVAILABLE),
    FeatureSpec("trend", "snapshot.trend", AVAILABLE),
    FeatureSpec("closed_ratio", "snapshot.closed_ratio", AVAILABLE),
    FeatureSpec("survivorship_penalty", "snapshot", AVAILABLE),
    # ── Point-in-time realised history ──
    FeatureSpec("completed_trade_count", "derived", AVAILABLE),
    FeatureSpec("prior_win_rate", "derived", AVAILABLE),
    FeatureSpec("prior_expectancy_pct", "derived", AVAILABLE),
    FeatureSpec("prior_median_return_pct", "derived", AVAILABLE),
    FeatureSpec("prior_mean_return_pct", "derived", AVAILABLE),
    FeatureSpec("prior_profit_factor", "derived", AVAILABLE),
    FeatureSpec("prior_max_drawdown_pct", "derived", AVAILABLE),
    FeatureSpec("prior_return_stdev_pct", "derived", AVAILABLE),
    FeatureSpec("prior_tail_contribution_pct", "derived", AVAILABLE),
    FeatureSpec("prior_median_hold_seconds", "derived", AVAILABLE),
    FeatureSpec("prior_mean_hold_seconds", "derived", AVAILABLE),
    FeatureSpec("prior_median_position_sol", "derived", AVAILABLE),
    FeatureSpec("position_size_percentile", "derived", AVAILABLE),
    FeatureSpec("trades_per_day", "derived", AVAILABLE),
    FeatureSpec("trades_last_7d", "derived", AVAILABLE),
    FeatureSpec("token_concentration_pct", "derived", AVAILABLE),
    FeatureSpec("prior_trades_same_token", "derived", AVAILABLE),
    # ── Partially populated ──
    FeatureSpec(
        "liquidity_at_entry", "wallet_trade.liquidity_at_entry", PARTIAL,
        "Populated for ~83% of trades; null elsewhere and never defaulted.",
    ),
    # ── Genuinely unavailable: column exists, data does not ──
    FeatureSpec(
        "market_cap_at_entry", "wallet_trade.market_cap_at_entry", UNAVAILABLE,
        "0 of 350 rows populated. Cannot be reconstructed historically.",
    ),
    FeatureSpec(
        "token_age_minutes_at_entry", "wallet_trade.token_age_minutes_at_entry",
        UNAVAILABLE, "0 of 350 rows populated.",
    ),
    FeatureSpec(
        "token_symbol", "wallet_trade.token_symbol", UNAVAILABLE,
        "0 of 350 rows populated.",
    ),
    FeatureSpec(
        "pre_entry_price_move_pct", "price_series", UNAVAILABLE,
        "No pre-entry tick history is stored; only entry/exit marks exist.",
    ),
    FeatureSpec(
        "observed_swap_volume", "n/a", UNAVAILABLE,
        "Not ingested. Would require pool-level history we do not collect.",
    ),
]

UNAVAILABLE_FEATURES = [
    f.name for f in FEATURE_CATALOG if f.availability == UNAVAILABLE
]

# Numeric features eligible for correlation / model work.
NUMERIC_FEATURES = [
    f.name for f in FEATURE_CATALOG
    if f.availability in (AVAILABLE, PARTIAL)
    and f.name not in ("trend",)
]


@dataclass
class Observation:
    """One copy opportunity, with everything knowable before acting."""

    observation_id: str
    wallet_address: str
    transaction_signature: str
    token_mint: str
    pool_address: Optional[str]
    entry_time: datetime
    source_exit_time: Optional[datetime]

    features: Dict[str, Any] = field(default_factory=dict)
    # Filled later by target construction (F3).
    target: Dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "observation_id": self.observation_id,
            "wallet_address": self.wallet_address,
            "transaction_signature": self.transaction_signature,
            "token_mint": self.token_mint,
            "pool_address": self.pool_address,
            "entry_time": self.entry_time.isoformat(),
            "source_exit_time": (
                self.source_exit_time.isoformat()
                if self.source_exit_time else None
            ),
            "features": self.features,
            "target": self.target,
        }


def _max_drawdown_pct(returns: Sequence[float]) -> Optional[float]:
    """Peak-to-trough of a compounding equity curve over prior returns."""
    if not returns:
        return None
    equity, peak, worst = 1.0, 1.0, 0.0
    for r in returns:
        equity *= (1.0 + r / 100.0)
        peak = max(peak, equity)
        if peak > 0:
            worst = max(worst, (peak - equity) / peak * 100.0)
    return round(worst, 4)


def _tail_contribution_pct(pnls: Sequence[float]) -> Optional[float]:
    """Share of gross profit coming from this wallet's top decile.

    High values mark a wallet whose edge lives in a few extreme trades —
    exactly the kind a variance-reducing filter is likely to destroy.
    """
    wins = sorted((p for p in pnls if p > 0), reverse=True)
    if len(wins) < 3:
        return None
    gross = sum(wins)
    if gross <= 0:
        return None
    k = max(1, int(round(len(wins) * 0.10)))
    return round(sum(wins[:k]) / gross * 100.0, 4)


def _percentile_of(value: float, population: Sequence[float]) -> Optional[float]:
    if not population:
        return None
    below = sum(1 for p in population if p < value)
    return round(below / len(population) * 100.0, 4)


def extract_features(
    trade: WalletTrade,
    wallet_history: Sequence[WalletTrade],
) -> Dict[str, Any]:
    """Everything knowable about `trade` at the instant it was entered.

    `wallet_history` is that wallet's full trade list; this function is
    responsible for cutting it correctly, so callers cannot leak by
    passing too much.
    """
    as_of = trade.entry_time

    # Entries are observable as they happen.
    prior_entries = [
        t for t in wallet_history
        if t.entry_time and t.entry_time < as_of and t.id != trade.id
    ]
    # Outcomes are observable only once closed.
    prior_closed = [
        t for t in prior_entries
        if t.exit_time and t.exit_time <= as_of and t.return_pct is not None
    ]

    returns = [t.return_pct for t in prior_closed]
    pnls = [
        t.realized_pnl_sol for t in prior_closed
        if t.realized_pnl_sol is not None
    ]
    holds = [
        t.hold_duration_seconds for t in prior_closed
        if t.hold_duration_seconds is not None
    ]
    sizes = [
        t.entry_value_sol for t in prior_entries
        if t.entry_value_sol is not None
    ]

    wins = [r for r in returns if r > 0]
    losses = [r for r in returns if r <= 0]
    gross_win = sum(r for r in returns if r > 0)
    gross_loss = abs(sum(r for r in returns if r < 0))

    # Point-in-time intelligence, from the same cut of history.
    snapshot = build_snapshot(trade.wallet_address, list(prior_entries), as_of=as_of)
    ladder = snapshot.horizon_ladder or {}

    span_days = None
    if prior_entries:
        first = min(t.entry_time for t in prior_entries)
        span_days = max((as_of - first).total_seconds() / 86400.0, 1e-9)

    same_token = [t for t in prior_entries if t.token_address == trade.token_address]
    token_counts: Dict[str, int] = {}
    for t in prior_entries:
        token_counts[t.token_address] = token_counts.get(t.token_address, 0) + 1
    concentration = (
        max(token_counts.values()) / len(prior_entries) * 100.0
        if prior_entries else None
    )

    last_entry = max((t.entry_time for t in prior_entries), default=None)

    feats: Dict[str, Any] = {
        # Trade-level
        "source_position_sol": trade.entry_value_sol,
        "entry_price_sol": trade.entry_price_sol,
        "trade_sequence_number": len(prior_entries),
        "seconds_since_previous_trade": (
            (as_of - last_entry).total_seconds() if last_entry else None
        ),
        # Intelligence snapshot
        "overall_score": snapshot.overall_score,
        "long_term_skill": snapshot.long_term_skill,
        "recent_form": snapshot.recent_form,
        "recent_5": ladder.get("5"),
        "recent_10": ladder.get("10"),
        "recent_15": ladder.get("15"),
        "recent_25": ladder.get("25"),
        "recent_50": ladder.get("50"),
        "confidence": snapshot.long_term_confidence,
        "trend": snapshot.trend,
        "closed_ratio": snapshot.closed_ratio,
        "survivorship_penalty": snapshot.survivorship_penalty,
        # Realised history
        "completed_trade_count": len(prior_closed),
        "prior_win_rate": (
            round(len(wins) / len(returns) * 100.0, 4) if returns else None
        ),
        "prior_expectancy_pct": (
            round(sum(returns) / len(returns), 4) if returns else None
        ),
        "prior_median_return_pct": (
            round(statistics.median(returns), 4) if returns else None
        ),
        "prior_mean_return_pct": (
            round(sum(returns) / len(returns), 4) if returns else None
        ),
        "prior_profit_factor": (
            round(gross_win / gross_loss, 4)
            if gross_loss > 0 else (None if not returns else None)
        ),
        "prior_max_drawdown_pct": _max_drawdown_pct(returns),
        "prior_return_stdev_pct": (
            round(statistics.pstdev(returns), 4) if len(returns) >= 2 else None
        ),
        "prior_tail_contribution_pct": _tail_contribution_pct(pnls),
        "prior_median_hold_seconds": (
            statistics.median(holds) if holds else None
        ),
        "prior_mean_hold_seconds": (
            round(sum(holds) / len(holds), 2) if holds else None
        ),
        "prior_median_position_sol": (
            round(statistics.median(sizes), 6) if sizes else None
        ),
        "position_size_percentile": (
            _percentile_of(trade.entry_value_sol, sizes)
            if trade.entry_value_sol is not None else None
        ),
        "trades_per_day": (
            round(len(prior_entries) / span_days, 4) if span_days else None
        ),
        "trades_last_7d": sum(
            1 for t in prior_entries
            if (as_of - t.entry_time).total_seconds() <= 7 * 86400
        ),
        "token_concentration_pct": (
            round(concentration, 4) if concentration is not None else None
        ),
        "prior_trades_same_token": len(same_token),
        # Partially populated — never defaulted.
        "liquidity_at_entry": trade.liquidity_at_entry,
    }

    # Unavailable features are explicitly absent, not zero.
    for name in UNAVAILABLE_FEATURES:
        feats[name] = None

    return feats


def build_observations(
    trades: Sequence[WalletTrade],
    history_by_wallet: Dict[Any, List[WalletTrade]],
) -> List[Observation]:
    """One observation per source trade, features cut point-in-time."""
    out: List[Observation] = []
    for t in trades:
        if not t.entry_time:
            continue
        history = history_by_wallet.get(t.wallet_id, [])
        out.append(Observation(
            observation_id=str(t.id),
            wallet_address=t.wallet_address,
            transaction_signature=t.entry_signature,
            token_mint=t.token_address,
            pool_address=None,
            entry_time=t.entry_time,
            source_exit_time=t.exit_time,
            features=extract_features(t, history),
        ))
    out.sort(key=lambda o: o.entry_time)
    return out
