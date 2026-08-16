"""Executable targets and tail labels (F3, F4).

The research target is not "did the source wallet's trade win". It is
"what would we have obtained had we actually tried to copy it" — after
detection latency, executable price, slippage, fees, available capital and
overlapping positions.

That number comes from `PortfolioSimulator` via the existing backtest
engine. This module does no P&L arithmetic of its own; duplicating the
accounting is exactly the failure mode Phase D existed to remove.

Tail labels (F4) are computed from a TRAINING distribution and then
applied to test observations. A threshold derived from the full dataset
would encode the future into the label itself.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Optional, List, Dict, Sequence, Any

from app.services.replay.backtest_engine import (
    BacktestConfig, MODE_NAIVE, simulate_trade, _run_portfolio,
)

INSUFFICIENT = "INSUFFICIENT_SAMPLE"

# A tail threshold fitted on very few points is noise dressed as a label.
MIN_TAIL_FIT_SAMPLES = 20


@dataclass
class TargetConfig:
    """Execution assumptions the target is computed under (F15 varies these)."""

    latency_seconds: float = 2.0
    slippage_bps: int = 100
    fee_bps: int = 30
    initial_capital_sol: float = 10.0

    def as_dict(self) -> dict:
        return {
            "latency_seconds": self.latency_seconds,
            "slippage_bps": self.slippage_bps,
            "fee_bps": self.fee_bps,
            "initial_capital_sol": self.initial_capital_sol,
        }

    def label(self) -> str:
        return (
            f"lat{self.latency_seconds}s/slip{self.slippage_bps}bp/"
            f"fee{self.fee_bps}bp"
        )


def build_executable_targets(
    trades: Sequence[Any],
    series_map: Dict[str, Any],
    cfg: TargetConfig,
) -> Dict[str, dict]:
    """Executable outcome per observation, keyed by trade id.

    Every opportunity is priced under the NAIVE policy — copy everything —
    because the research question is what each opportunity was WORTH, not
    what the current filter chose to take. Filter behaviour is measured
    separately in the failure analysis (F9).
    """
    bt = BacktestConfig(
        copy_mode=MODE_NAIVE,
        latency_seconds=cfg.latency_seconds,
        slippage_bps=cfg.slippage_bps,
        fee_bps=cfg.fee_bps,
        initial_capital_sol=cfg.initial_capital_sol,
    )

    sims = []
    order: List[str] = []
    for t in trades:
        sim = simulate_trade(t, series_map.get(t.token_address), bt, None)
        sims.append(sim)
        order.append(str(t.id))

    # The single accounting engine owns sizing, fees, quantity and P&L.
    _run_portfolio(sims, bt)

    out: Dict[str, dict] = {}
    for tid, sim in zip(order, sims):
        funded = sim.replica_pnl_sol is not None
        out[tid] = {
            "funded": funded,
            "executable_pnl_sol": sim.replica_pnl_sol,
            "executable_return_pct": sim.replica_return_pct,
            "hold_seconds": sim.source_hold_seconds,
            "execution_drag_pct": sim.execution_drag_pct,
            "entry_deviation_pct": sim.entry_deviation_pct,
            "fees_sol": sim.replica_fees_sol,
            "slippage_sol": sim.replica_slippage_sol,
            "position_sol": sim.replica_position_sol,
            "not_funded_reason": None if funded else (
                sim.portfolio_reason or "No executable price or capital."
            ),
            "profitable": (
                None if sim.replica_pnl_sol is None
                else sim.replica_pnl_sol > 0
            ),
            "source_return_pct": sim.source_return_pct,
            "accounting_engine": "PORTFOLIO_SIMULATOR",
        }
    return out


def _quantile(sorted_values: Sequence[float], q: float) -> float:
    """Linear-interpolated quantile. Deterministic for reproducibility."""
    if not sorted_values:
        raise ValueError("empty")
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = (len(sorted_values) - 1) * q
    lo = math.floor(pos)
    hi = math.ceil(pos)
    if lo == hi:
        return sorted_values[int(pos)]
    return (
        sorted_values[lo] * (hi - pos) + sorted_values[hi] * (pos - lo)
    )


@dataclass
class TailThresholds:
    """Tail cut-points fitted on training outcomes only (F4)."""

    status: str
    fitted_on: int
    thresholds: Dict[str, Optional[float]]
    reason: str = ""

    def as_dict(self) -> dict:
        return {
            "status": self.status,
            "fitted_on_train_observations": self.fitted_on,
            "thresholds": self.thresholds,
            "reason": self.reason,
        }


def fit_tail_thresholds(
    train_returns: Sequence[float],
    percentiles: Sequence[float] = (0.99, 0.95, 0.90, 0.80),
) -> TailThresholds:
    """Fit tail cut-points on TRAINING outcomes.

    Called once per fold with that fold's training returns. The resulting
    thresholds are then applied to the fold's test observations — never
    refitted on the test data, and never fitted on the whole dataset.
    """
    values = sorted(v for v in train_returns if v is not None)
    if len(values) < MIN_TAIL_FIT_SAMPLES:
        return TailThresholds(
            status=INSUFFICIENT,
            fitted_on=len(values),
            thresholds={},
            reason=(
                f"{len(values)} training outcome(s); at least "
                f"{MIN_TAIL_FIT_SAMPLES} are required to fit a tail "
                f"threshold that is not noise. No tail label is assigned."
            ),
        )

    names = {0.99: "top_1pct", 0.95: "top_5pct", 0.90: "top_10pct",
             0.80: "top_20pct"}
    thresholds = {
        names.get(p, f"top_{int((1 - p) * 100)}pct"): round(
            _quantile(values, p), 6
        )
        for p in percentiles
    }
    return TailThresholds(
        status="OK",
        fitted_on=len(values),
        thresholds=thresholds,
        reason=(
            f"Fitted on {len(values)} training outcomes. Applied unchanged "
            f"to the test window."
        ),
    )


def apply_tail_labels(
    executable_return_pct: Optional[float],
    thresholds: TailThresholds,
) -> Dict[str, Optional[bool]]:
    """Label one test observation using pre-fitted training thresholds."""
    if thresholds.status != "OK" or executable_return_pct is None:
        return {k: None for k in
                ("is_top_1pct", "is_top_5pct", "is_top_10pct", "is_top_20pct")}
    t = thresholds.thresholds
    return {
        "is_top_1pct": (
            executable_return_pct >= t["top_1pct"] if "top_1pct" in t else None
        ),
        "is_top_5pct": (
            executable_return_pct >= t["top_5pct"] if "top_5pct" in t else None
        ),
        "is_top_10pct": (
            executable_return_pct >= t["top_10pct"] if "top_10pct" in t else None
        ),
        "is_top_20pct": (
            executable_return_pct >= t["top_20pct"] if "top_20pct" in t else None
        ),
    }
