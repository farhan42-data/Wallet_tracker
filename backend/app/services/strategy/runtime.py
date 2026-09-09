"""StrategyRuntime — the ONE decision path (§47, Problem A, §76-4).

Before this existed, `live.py` carried its own `_grade_decision` and
`_risk_gate` while `decision/engine.py` and `risk/engine.py` sat unused.
That is two strategies pretending to be one: whatever the backtest proved
said nothing about what the live system would do.

Everything now flows through `StrategyRuntime.evaluate(context)`:

    LIVE ─┐
          ├─→ StrategyContext → StrategyRuntime → DecisionEngine → RiskEngine
BACKTEST ─┘

The only thing that differs between callers is what the context contains at
that timestamp.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional, List, Dict, Any

from app.core.config import settings
from app.core.logging import get_logger
from app.services.decision.engine import DecisionEngine, SignalContext
from app.services.risk.engine import RiskEngine, RiskContext
from app.services.strategy import source_conviction
from app.services.strategy.sizing import (
    PositionSizer, SizingInputs, SizingOutcome, LIQ_UNKNOWN,
)

logger = get_logger(__name__)

STRATEGY_VERSION = "strategy_v5"
SCORING_VERSION = "wallet_intelligence_v4"
RISK_VERSION = "risk_v1"

# Graded actions (§22). Multipliers are UNVALIDATED starting points —
# §44 walk-forward validation has not been run.
ACTION_SKIP = "SKIP"
ACTION_WATCH = "WATCH"
ACTION_COPY_SMALL = "COPY_SMALL"
ACTION_COPY_NORMAL = "COPY_NORMAL"
ACTION_COPY_HIGH = "COPY_HIGH_CONVICTION"

SIZE_MULTIPLIERS = {
    ACTION_SKIP: 0.0,
    ACTION_WATCH: 0.0,
    ACTION_COPY_SMALL: 0.25,
    ACTION_COPY_NORMAL: 0.5,
    ACTION_COPY_HIGH: 1.0,
}


@dataclass
class MarketSnapshot:
    """Observable market state for a token at an instant (§21).

    Fields are Optional on purpose: an unavailable value must stay None so
    downstream logic can refuse rather than score against a fabricated
    number (§57).
    """

    token_address: str
    timestamp: datetime
    price_sol: Optional[float] = None
    price_usd: Optional[float] = None
    liquidity_sol: Optional[float] = None
    #: How many prints produced `liquidity_sol`. Decides whether the
    #: volume is a depth signal or the source's own trade echoed back.
    liquidity_prints: Optional[int] = None
    liquidity_usd: Optional[float] = None
    market_cap_usd: Optional[float] = None
    token_age_minutes: Optional[float] = None
    dex: Optional[str] = None
    price_quality: str = "MISSING"

    def as_dict(self) -> dict:
        return {
            "token_address": self.token_address,
            "timestamp": self.timestamp.isoformat(),
            "price_sol": self.price_sol,
            "liquidity_sol": self.liquidity_sol,
            "liquidity_prints": self.liquidity_prints,
            "market_cap_usd": self.market_cap_usd,
            "token_age_minutes": self.token_age_minutes,
            "dex": self.dex,
            "price_quality": self.price_quality,
        }


@dataclass
class PortfolioState:
    """Capital available to the strategy right now (§8)."""

    equity_sol: float
    cash_sol: float
    total_exposure_sol: float = 0.0
    token_exposure_sol: float = 0.0
    daily_realized_pnl_sol: float = 0.0
    open_positions: int = 0


@dataclass
class StrategyContext:
    """Everything the strategy may legitimately see (§47)."""

    timestamp: datetime
    wallet_address: str
    token_address: str
    side: str
    source_price_sol: float
    source_quantity: Optional[float]
    source_value_sol: Optional[float]
    executable_price_sol: Optional[float]
    detection_latency_ms: int
    intelligence: Any                      # WalletIntelligenceSnapshot
    market: MarketSnapshot
    portfolio: PortfolioState
    trading_enabled: bool = True
    emergency_stop: bool = False
    is_paused: bool = False


@dataclass
class StrategyDecision:
    """Full, explainable outcome (§53)."""

    action: str = ACTION_SKIP
    outcome: str = "SKIP"                  # COPY / WATCH / SKIP for the ORM
    size_multiplier: float = 0.0
    notional_sol: float = 0.0
    copy_score: Optional[float] = None
    confidence: Optional[float] = None
    entry_deviation_pct: Optional[float] = None
    reasons: List[str] = field(default_factory=list)
    risk_approved: bool = False
    risk_reasons: List[str] = field(default_factory=list)
    insufficient_evidence: bool = False
    component_scores: Dict[str, Optional[float]] = field(default_factory=dict)

    #: The full sizing ladder for this decision. Present even when the
    #: outcome is SKIP, because "why was it not sized" is exactly the
    #: question an audit asks.
    sizing: Optional[SizingOutcome] = None
    #: Whether depth data was real or absent. Persisted so no consumer
    #: has to guess whether a liquidity figure meant anything.
    liquidity_quality: str = LIQ_UNKNOWN

    strategy_version: str = STRATEGY_VERSION
    scoring_version: str = SCORING_VERSION
    risk_version: str = RISK_VERSION

    def as_dict(self) -> dict:
        return {
            "action": self.action,
            "outcome": self.outcome,
            "size_multiplier": self.size_multiplier,
            "notional_sol": self.notional_sol,
            "copy_score": self.copy_score,
            "confidence": self.confidence,
            "entry_deviation_pct": self.entry_deviation_pct,
            "reasons": self.reasons,
            "risk_approved": self.risk_approved,
            "risk_reasons": self.risk_reasons,
            "insufficient_evidence": self.insufficient_evidence,
            "component_scores": self.component_scores,
            "liquidity_quality": self.liquidity_quality,
            "sizing": self.sizing.as_dict() if self.sizing else None,
            "strategy_version": self.strategy_version,
            "scoring_version": self.scoring_version,
            "risk_version": self.risk_version,
        }


class StrategyRuntime:
    """Single evaluation path for live, paper and backtest."""

    def __init__(
        self,
        decision_engine: Optional[DecisionEngine] = None,
        risk_engine: Optional[RiskEngine] = None,
        sizer: Optional[PositionSizer] = None,
    ):
        self.decision_engine = decision_engine or DecisionEngine()
        self.risk_engine = risk_engine or RiskEngine()
        # Sizing is a separate stage with its own configuration, not a
        # percentage constant on the runtime. `base_position_pct` used to
        # live here and was the entire sizing policy.
        self.sizer = sizer or PositionSizer()

    def evaluate(self, ctx: StrategyContext) -> StrategyDecision:
        """Score → grade → size → risk. Fails closed at every step."""
        d = StrategyDecision()

        if ctx.executable_price_sol is None or ctx.executable_price_sol <= 0:
            d.reasons = [
                "No executable price available — refusing to act on an "
                "invented fill (§57)."
            ]
            return d

        d.entry_deviation_pct = (
            (ctx.executable_price_sol - ctx.source_price_sol)
            / ctx.source_price_sol * 100.0
        ) if ctx.source_price_sol else None

        intel = ctx.intelligence

        # §40: never call a wallet bad merely because it is young. Absence of
        # evidence is reported as such and produces WATCH, not SKIP.
        if intel is None or not getattr(intel, "is_scorable", False):
            d.action = ACTION_WATCH
            d.outcome = "WATCH"
            d.insufficient_evidence = True
            known = getattr(intel, "completed_trades", 0) if intel else 0
            d.reasons = [
                f"INSUFFICIENT_EVIDENCE: only {known} completed trade(s) were "
                f"known at this moment, which is too few to score the wallet. "
                f"Watching — this is not a judgement that the wallet is bad."
            ]
            return d

        # ── Decision engine (the one implementation) ────────────────
        sig_ctx = SignalContext(
            wallet_address=ctx.wallet_address,
            wallet_skill_score=intel.overall_score,
            wallet_trades_count=intel.completed_trades,
            side=ctx.side,
            token_address=ctx.token_address,
            token_symbol=None,
            source_entry_price=ctx.source_price_sol,
            source_quantity=ctx.source_quantity or 0.0,
            source_value_usd=None,
            current_price=ctx.executable_price_sol,
            market_cap_usd=ctx.market.market_cap_usd,
            liquidity_usd=ctx.market.liquidity_usd,
            token_risk_level="UNKNOWN",
            token_age_minutes=ctx.market.token_age_minutes,
            detection_latency_ms=ctx.detection_latency_ms,
            min_skill_score=settings.MIN_WALLET_SKILL_SCORE,
            max_entry_deviation_pct=settings.MAX_ENTRY_DEVIATION_PCT,
            # UNKNOWN token risk is allowed through to the risk engine rather
            # than silently blocking every memecoin at the decision stage.
            allowed_risk_levels=["LOW", "MEDIUM", "UNKNOWN"],
        )
        engine_decision = self.decision_engine.evaluate(sig_ctx)

        d.copy_score = engine_decision.copy_score
        d.confidence = engine_decision.confidence
        d.reasons = list(engine_decision.reasons or [])
        d.component_scores = {
            "wallet_skill": engine_decision.wallet_skill_score,
            "price_deviation": engine_decision.price_deviation_score,
            "liquidity": engine_decision.liquidity_score,
            "entry_timing": engine_decision.entry_timing_score,
            "token_risk": engine_decision.token_risk_score,
            "setup_similarity": engine_decision.setup_similarity_score,
        }

        if engine_decision.outcome == "SKIP" or d.copy_score is None:
            d.action = ACTION_SKIP
            d.outcome = "SKIP"
            return d

        # ── Grade the action from the score (§22) ───────────────────
        d.action = self._grade(d.copy_score, intel, d.reasons)
        d.outcome = "COPY" if d.action.startswith("COPY") else d.action
        d.size_multiplier = SIZE_MULTIPLIERS[d.action]

        if d.size_multiplier <= 0:
            return d

        # ── Size against real available capital (§8) ────────────────
        #
        # Delegated to the ONE sizer. This was a single multiplication of
        # cash by a fixed percentage, which ignored the source trade size
        # entirely, held nothing back for fees, and on a ~1 SOL account
        # produced positions too small to be economic.
        # HOW HARD DID THE SOURCE BACK THIS ONE, BY THEIR OWN STANDARDS?
        #
        # `size_multiplier` above is entirely OUR opinion of the wallet —
        # its skill score, graded to 0.25/0.5/1.0. Their own conviction
        # was not read at all, so a wallet's routine buy and the largest
        # buy of its life were sized identically. One tracked wallet's
        # biggest trade is 162x its median; that is a signal worth having.
        #
        # The median comes off the intelligence snapshot, which is built
        # point-in-time, so a backtest cannot see sizes from the future.
        conviction = source_conviction.assess(
            ctx.source_value_sol,
            getattr(intel, "median_trade_sol", None),
            getattr(intel, "sized_trade_count", 0),
        )

        sizing = self.sizer.size(SizingInputs(
            conviction_multiplier=d.size_multiplier,
            equity_sol=ctx.portfolio.equity_sol,
            cash_sol=ctx.portfolio.cash_sol,
            total_exposure_sol=ctx.portfolio.total_exposure_sol,
            token_exposure_sol=ctx.portfolio.token_exposure_sol,
            source_value_sol=ctx.source_value_sol,
            liquidity_sol=ctx.market.liquidity_sol,
            liquidity_prints=ctx.market.liquidity_prints,
            source_conviction_multiplier=conviction.multiplier,
            source_conviction_detail=(
                conviction.detail
                if conviction.basis == source_conviction.BASIS_MEASURED
                else None
            ),
        ))
        d.sizing = sizing
        d.notional_sol = sizing.approved_notional_sol
        d.liquidity_quality = sizing.liquidity_quality
        d.reasons.extend(sizing.reasons)

        if sizing.rejected or d.notional_sol <= 0:
            d.action = ACTION_SKIP
            d.outcome = "SKIP"
            return d

        # ── Risk engine (never bypassed, §64) ───────────────────────
        # RiskContext fields are USD-denominated; the ledger is SOL (§14).
        # Convert explicitly rather than passing SOL into a *_usd field —
        # doing that silently compared 12 SOL against a $1,000 floor.
        rate = settings.SOL_USD_REFERENCE_RATE
        to_usd = lambda sol: (sol * rate) if sol is not None else None

        risk_ctx = RiskContext(
            proposed_position_usd=to_usd(d.notional_sol),
            token_address=ctx.token_address,
            token_risk_level="UNKNOWN",
            estimated_slippage_bps=float(settings.MAX_SLIPPAGE_BPS) / 2.0,
            liquidity_usd=to_usd(ctx.market.liquidity_sol),
            total_equity_usd=to_usd(ctx.portfolio.equity_sol),
            total_exposure_usd=to_usd(ctx.portfolio.total_exposure_sol),
            token_exposure_usd=to_usd(ctx.portfolio.token_exposure_sol),
            daily_realized_pnl_usd=to_usd(ctx.portfolio.daily_realized_pnl_sol),
            trading_enabled=ctx.trading_enabled and not ctx.emergency_stop
            and not ctx.is_paused,
            data_is_fresh=ctx.market.price_quality != "MISSING",
            execution_service_healthy=True,
        )
        risk_result = self.risk_engine.evaluate(risk_ctx)
        d.risk_approved = risk_result.approved
        # Vetoes explain a rejection; reasons explain an approval. Surface
        # whichever actually applies so a REJECT is never unexplained.
        d.risk_reasons = list(risk_result.vetoes or risk_result.reasons or [])

        if not d.risk_approved:
            d.action = ACTION_SKIP
            d.outcome = "SKIP"

        return d

    def _grade(self, score: float, intel, reasons: List[str]) -> str:
        """Map a copy score to a graded action (§22).

        Sizing by conviction rather than a binary cut preserves some
        exposure to fat-tail winners, which the previous binary filter
        destroyed (§41, measured FILTER_HURT).
        """
        if getattr(intel, "trend", None) == "DETERIORATING":
            reasons.append("Wallet edge is deteriorating — size reduced.")
            if score >= 90:
                return ACTION_COPY_NORMAL
            if score >= 68:
                return ACTION_COPY_SMALL
            return ACTION_WATCH

        if score < 55:
            reasons.append(f"Score {score:.0f} below the minimum for exposure.")
            return ACTION_SKIP
        if score < 68:
            reasons.append(f"Score {score:.0f} is marginal — watching only.")
            return ACTION_WATCH
        if score < 79:
            return ACTION_COPY_SMALL
        if score < 90:
            return ACTION_COPY_NORMAL
        return ACTION_COPY_HIGH


strategy_runtime = StrategyRuntime()
