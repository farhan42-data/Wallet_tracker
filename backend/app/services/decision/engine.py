"""Decision Engine — COPY/SKIP/WATCH/DELAY (§14-§15).

The core question: given this wallet's history and current transaction,
is this trade still worth replicating at our executable price?

This is rule-based V1 per §33. Weights should be experimentally validated.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)


@dataclass
class CopyDecision:
    """Result of the decision engine analysis."""
    outcome: str  # COPY, SKIP, WATCH, DELAY
    copy_score: float = 0.0
    confidence: float = 0.0
    reasons: list[str] = field(default_factory=list)

    # Score components
    wallet_skill_score: float = 0.0
    setup_similarity_score: float = 0.0
    entry_timing_score: float = 0.0
    price_deviation_score: float = 0.0
    liquidity_score: float = 0.0
    token_risk_score: float = 0.0


@dataclass
class SignalContext:
    """All context needed for a copy decision."""
    # Wallet
    wallet_address: str
    wallet_skill_score: float
    wallet_trades_count: int

    # Source trade
    side: str  # BUY/SELL
    token_address: str
    token_symbol: str | None
    source_entry_price: float
    source_quantity: float
    source_value_usd: float | None

    # Current market
    current_price: float
    market_cap_usd: float | None
    liquidity_usd: float | None

    # Token risk
    token_risk_level: str  # LOW/MEDIUM/HIGH/UNKNOWN
    token_age_minutes: float | None

    # Timing
    detection_latency_ms: int

    # Config
    min_skill_score: float = 60.0
    max_entry_deviation_pct: float = 5.0
    allowed_risk_levels: list[str] = field(default_factory=lambda: ["LOW", "MEDIUM"])


class DecisionEngine:
    """Produces COPY/SKIP/WATCH/DELAY decisions for detected wallet trades."""

    def evaluate(self, ctx: SignalContext) -> CopyDecision:
        """Evaluate whether to copy a detected trade.

        Returns a decision with score, outcome, and reasons.
        """
        decision = CopyDecision(outcome="SKIP")
        reasons = []

        # ── 1. Wallet skill check ──
        if ctx.wallet_skill_score < ctx.min_skill_score:
            decision.reasons = [
                f"Wallet skill score {ctx.wallet_skill_score:.0f} below minimum {ctx.min_skill_score:.0f}"
            ]
            return decision

        skill_score = min(100, ctx.wallet_skill_score)
        decision.wallet_skill_score = skill_score
        reasons.append(f"Wallet skill score: {skill_score:.0f}/100")

        # ── 2. Entry deviation check (§15 — core feature) ──
        if ctx.source_entry_price > 0 and ctx.current_price > 0:
            deviation_pct = (
                (ctx.current_price - ctx.source_entry_price) / ctx.source_entry_price
            ) * 100

            if abs(deviation_pct) > ctx.max_entry_deviation_pct:
                decision.reasons = [
                    f"Price deviation {deviation_pct:+.2f}% exceeds threshold "
                    f"±{ctx.max_entry_deviation_pct:.1f}%"
                ]
                decision.price_deviation_score = 0
                return decision

            # Score: 100 at 0% deviation, 0 at max deviation
            dev_ratio = abs(deviation_pct) / ctx.max_entry_deviation_pct
            decision.price_deviation_score = max(0, (1 - dev_ratio) * 100)
            reasons.append(f"Price deviation: {deviation_pct:+.2f}%")
        else:
            decision.reasons = ["Missing price data"]
            return decision

        # ── 3. Token risk check ──
        if ctx.token_risk_level not in ctx.allowed_risk_levels:
            decision.reasons = [
                f"Token risk level '{ctx.token_risk_level}' not in allowed: {ctx.allowed_risk_levels}"
            ]
            decision.token_risk_score = 0
            return decision

        risk_scores = {"LOW": 100, "MEDIUM": 60, "HIGH": 20, "UNKNOWN": 30}
        decision.token_risk_score = risk_scores.get(ctx.token_risk_level, 30)
        reasons.append(f"Token risk: {ctx.token_risk_level}")

        # ── 4. Liquidity check ──
        if ctx.liquidity_usd is not None:
            if ctx.liquidity_usd < 1000:
                decision.reasons = [f"Liquidity too low: ${ctx.liquidity_usd:,.0f}"]
                decision.liquidity_score = 0
                return decision

            # Score liquidity (log scale)
            import math
            liq_log = math.log10(max(ctx.liquidity_usd, 1))
            decision.liquidity_score = min(100, max(0, (liq_log - 3) * 33))
            reasons.append(f"Liquidity: ${ctx.liquidity_usd:,.0f}")
        else:
            decision.liquidity_score = 30  # Unknown = conservative
            reasons.append("Liquidity: UNKNOWN")

        # ── 5. Entry timing ──
        if ctx.detection_latency_ms < 2000:
            decision.entry_timing_score = 100
        elif ctx.detection_latency_ms < 5000:
            decision.entry_timing_score = 70
        elif ctx.detection_latency_ms < 10000:
            decision.entry_timing_score = 40
        else:
            decision.entry_timing_score = 10
        reasons.append(f"Detection latency: {ctx.detection_latency_ms}ms")

        # ── 6. Setup similarity (placeholder for V2+) ──
        # §24: a fabricated baseline of 50 is a passing grade invented from
        # nothing. When no setup evidence exists the component is absent and
        # its weight is redistributed, never defaulted.
        decision.setup_similarity_score = None
        reasons.append("Setup similarity: baseline")

        # ── Composite score ──
        weights = {
            "wallet_skill": 0.25,
            "price_deviation": 0.25,
            "token_risk": 0.15,
            "liquidity": 0.15,
            "entry_timing": 0.10,
            "setup_similarity": 0.10,
        }

        # Components with no evidence are dropped and their weight is
        # redistributed across the rest (§24, §57). Never substitute a
        # default value — that manufactures a score out of nothing.
        components = {
            "wallet_skill": decision.wallet_skill_score,
            "price_deviation": decision.price_deviation_score,
            "token_risk": decision.token_risk_score,
            "liquidity": decision.liquidity_score,
            "entry_timing": decision.entry_timing_score,
            "setup_similarity": decision.setup_similarity_score,
        }
        available = {k: v for k, v in components.items() if v is not None}
        missing = [k for k, v in components.items() if v is None]

        total_weight = sum(weights[k] for k in available)
        if total_weight <= 0:
            decision.outcome = "SKIP"
            decision.copy_score = None
            decision.confidence = None
            decision.reasons = reasons + [
                "No scoring component had usable evidence — cannot score this "
                "signal, so it is skipped rather than guessed."
            ]
            return decision

        composite = sum(
            available[k] * weights[k] for k in available
        ) / total_weight

        decision.copy_score = round(composite, 1)
        # Confidence is reduced by how much of the model was unavailable —
        # a score built from half the inputs is not as trustworthy (§16).
        decision.confidence = round(composite * total_weight, 1)
        if missing:
            reasons.append(
                f"Scored without: {', '.join(missing)} (no evidence); "
                f"{total_weight:.0%} of the model was available."
            )
        decision.reasons = reasons

        # ── Final outcome ──
        min_copy_score = settings.MIN_COPY_SCORE

        if decision.copy_score >= min_copy_score:
            decision.outcome = "COPY"
        elif decision.copy_score >= min_copy_score * 0.8:
            decision.outcome = "WATCH"
        else:
            decision.outcome = "SKIP"

        logger.info(
            "Decision made",
            outcome=decision.outcome,
            score=decision.copy_score,
            wallet=ctx.wallet_address[:8],
            token=ctx.token_symbol or ctx.token_address[:8],
        )

        return decision
