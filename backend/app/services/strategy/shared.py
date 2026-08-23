"""The one strategy evaluation used by live, paper, backtest and research.

Before this module there were two implementations. `StrategyRuntime.evaluate`
scored a signal through the DecisionEngine, graded it, sized it and passed
it to the RiskEngine. `backtest_engine._decide` applied four hand-written
threshold gates and returned COPY or SKIP.

They did not agree. `_decide` had no copy score, no confidence, no grading
and no risk stage, and it returned SKIP where the live path returns WATCH
for an unscorable wallet. Every Phase E and Phase F conclusion therefore
described a decision rule that the live system does not use.

This module owns the construction of a `StrategyContext` from historical
evidence so that a backtest feeds the SAME evaluator the live path uses.
The only thing that differs between callers is the inputs — what was
observable at that timestamp — never the logic.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional, Any

from app.services.strategy.runtime import (
    ACTION_SKIP, ACTION_WATCH, MarketSnapshot, PortfolioState,
    StrategyContext, StrategyDecision, StrategyRuntime,
    RISK_VERSION, SCORING_VERSION, STRATEGY_VERSION,
)

# One shared runtime instance. It is stateless with respect to a single
# evaluation — everything it needs arrives in the context.
_runtime = StrategyRuntime()


def strategy_versions() -> dict:
    """Versions recorded alongside every decision (G2 §1)."""
    return {
        "strategy_version": STRATEGY_VERSION,
        "scoring_version": SCORING_VERSION,
        "risk_version": RISK_VERSION,
    }


def build_context(
    *,
    timestamp: datetime,
    wallet_address: str,
    token_address: str,
    side: str,
    source_price_sol: float,
    executable_price_sol: Optional[float],
    intelligence: Any,
    detection_latency_ms: int,
    source_quantity: Optional[float] = None,
    source_value_sol: Optional[float] = None,
    liquidity_sol: Optional[float] = None,
    liquidity_prints: Optional[int] = None,
    price_quality: str = "EXACT",
    cash_sol: float = 0.0,
    equity_sol: float = 0.0,
    total_exposure_sol: float = 0.0,
    token_exposure_sol: float = 0.0,
    daily_realized_pnl_sol: float = 0.0,
    trading_enabled: bool = True,
) -> StrategyContext:
    """Assemble a StrategyContext from whatever the caller observed.

    A backtest passes historical values; the live path passes current ones.
    Neither gets to change what happens to those values afterwards.
    """
    return StrategyContext(
        timestamp=timestamp,
        wallet_address=wallet_address,
        token_address=token_address,
        side=side,
        source_price_sol=source_price_sol,
        source_quantity=source_quantity,
        source_value_sol=source_value_sol,
        executable_price_sol=executable_price_sol,
        detection_latency_ms=detection_latency_ms,
        intelligence=intelligence,
        market=MarketSnapshot(
            token_address=token_address,
            timestamp=timestamp,
            price_sol=executable_price_sol,
            liquidity_sol=liquidity_sol,
            liquidity_prints=liquidity_prints,
            price_quality=price_quality,
        ),
        portfolio=PortfolioState(
            cash_sol=cash_sol,
            equity_sol=equity_sol,
            total_exposure_sol=total_exposure_sol,
            token_exposure_sol=token_exposure_sol,
            daily_realized_pnl_sol=daily_realized_pnl_sol,
        ),
        trading_enabled=trading_enabled,
    )


def evaluate(ctx: StrategyContext) -> StrategyDecision:
    """THE strategy evaluation. No caller may substitute its own."""
    return _runtime.evaluate(ctx)


def decision_to_copy_skip(d: StrategyDecision) -> tuple:
    """Collapse a full decision to the backtest's COPY/SKIP vocabulary.

    WATCH means "not enough evidence to judge", which for the purposes of
    replaying capital is a non-entry — but it is reported distinctly in the
    reasons so it is never confused with an active rejection.
    """
    copied = d.action.startswith("COPY") and d.risk_approved
    reasons = list(d.reasons)
    if d.risk_reasons:
        reasons.extend(d.risk_reasons)
    if d.action == ACTION_WATCH:
        reasons.append(
            "WATCH: insufficient evidence to score the wallet at this point "
            "in its history — not a judgement that the wallet is bad."
        )
    return ("COPY" if copied else "SKIP"), reasons
