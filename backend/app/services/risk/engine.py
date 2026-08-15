"""Risk Engine — deterministic veto layer (§18).

The risk engine is deterministic. LLMs cannot override it.
It sits between the Decision Engine and Execution, with veto power.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.core.config import settings
from app.core.logging import get_logger

logger = get_logger(__name__)


@dataclass
class RiskCheckResult:
    """Result of risk engine evaluation."""
    approved: bool
    reasons: list[str] = field(default_factory=list)
    vetoes: list[str] = field(default_factory=list)


@dataclass
class RiskContext:
    """Portfolio and trade context for risk evaluation."""
    # Trade
    proposed_position_usd: float
    token_address: str
    token_risk_level: str
    estimated_slippage_bps: float
    liquidity_usd: float | None

    # Portfolio state
    total_equity_usd: float
    total_exposure_usd: float
    token_exposure_usd: float  # existing exposure to this token
    daily_realized_pnl_usd: float

    # Risk config
    max_position_pct: float = settings.MAX_POSITION_PCT
    max_token_exposure_pct: float = settings.MAX_TOKEN_EXPOSURE_PCT
    max_total_exposure_pct: float = settings.MAX_TOTAL_EXPOSURE_PCT
    max_daily_loss_pct: float = settings.MAX_DAILY_LOSS_PCT
    max_slippage_bps: int = settings.MAX_SLIPPAGE_BPS

    # System state
    trading_enabled: bool = settings.TRADING_ENABLED
    data_is_fresh: bool = True
    execution_service_healthy: bool = True


class RiskEngine:
    """Deterministic risk veto engine.

    Every check is a hard veto — if any fails, the trade is rejected.
    No probabilistic overrides allowed.
    """

    def evaluate(self, ctx: RiskContext) -> RiskCheckResult:
        """Run all risk checks. Returns APPROVE or REJECT with reasons."""
        result = RiskCheckResult(approved=True)

        checks = [
            self._check_trading_enabled,
            self._check_system_health,
            self._check_data_freshness,
            self._check_position_size,
            self._check_token_exposure,
            self._check_total_exposure,
            self._check_daily_loss,
            self._check_slippage,
            self._check_liquidity,
        ]

        for check in checks:
            check(ctx, result)

        if result.vetoes:
            result.approved = False
            logger.warning(
                "Risk engine REJECTED trade",
                vetoes=result.vetoes,
                token=ctx.token_address[:8],
            )
        else:
            result.reasons.append("All risk checks passed")
            logger.info("Risk engine APPROVED trade", token=ctx.token_address[:8])

        return result

    def _check_trading_enabled(self, ctx: RiskContext, result: RiskCheckResult):
        if not ctx.trading_enabled:
            result.vetoes.append("Trading is disabled")

    def _check_system_health(self, ctx: RiskContext, result: RiskCheckResult):
        if not ctx.execution_service_healthy:
            result.vetoes.append("Execution service is unhealthy")

    def _check_data_freshness(self, ctx: RiskContext, result: RiskCheckResult):
        """§5: If critical information is stale → NO TRADE."""
        if not ctx.data_is_fresh:
            result.vetoes.append("Market data is stale or unavailable")

    def _check_position_size(self, ctx: RiskContext, result: RiskCheckResult):
        """§17: Never copy source-wallet dollar size directly."""
        if ctx.total_equity_usd <= 0:
            result.vetoes.append("Portfolio equity is zero or negative")
            return

        position_pct = (ctx.proposed_position_usd / ctx.total_equity_usd) * 100
        if position_pct > ctx.max_position_pct:
            result.vetoes.append(
                f"Position size {position_pct:.1f}% exceeds max {ctx.max_position_pct:.1f}%"
            )
        else:
            result.reasons.append(f"Position size: {position_pct:.1f}%")

    def _check_token_exposure(self, ctx: RiskContext, result: RiskCheckResult):
        if ctx.total_equity_usd <= 0:
            return

        new_exposure = ctx.token_exposure_usd + ctx.proposed_position_usd
        exposure_pct = (new_exposure / ctx.total_equity_usd) * 100
        if exposure_pct > ctx.max_token_exposure_pct:
            result.vetoes.append(
                f"Token exposure {exposure_pct:.1f}% exceeds max {ctx.max_token_exposure_pct:.1f}%"
            )

    def _check_total_exposure(self, ctx: RiskContext, result: RiskCheckResult):
        if ctx.total_equity_usd <= 0:
            return

        new_total = ctx.total_exposure_usd + ctx.proposed_position_usd
        exposure_pct = (new_total / ctx.total_equity_usd) * 100
        if exposure_pct > ctx.max_total_exposure_pct:
            result.vetoes.append(
                f"Total exposure {exposure_pct:.1f}% exceeds max {ctx.max_total_exposure_pct:.1f}%"
            )

    def _check_daily_loss(self, ctx: RiskContext, result: RiskCheckResult):
        if ctx.total_equity_usd <= 0:
            return

        loss_pct = abs(min(0, ctx.daily_realized_pnl_usd)) / ctx.total_equity_usd * 100
        if loss_pct >= ctx.max_daily_loss_pct:
            result.vetoes.append(
                f"Daily loss {loss_pct:.1f}% exceeds max {ctx.max_daily_loss_pct:.1f}%"
            )

    def _check_slippage(self, ctx: RiskContext, result: RiskCheckResult):
        if ctx.estimated_slippage_bps > ctx.max_slippage_bps:
            result.vetoes.append(
                f"Estimated slippage {ctx.estimated_slippage_bps:.0f}bps "
                f"exceeds max {ctx.max_slippage_bps}bps"
            )

    def _check_liquidity(self, ctx: RiskContext, result: RiskCheckResult):
        if ctx.liquidity_usd is not None and ctx.liquidity_usd < 1000:
            result.vetoes.append(f"Insufficient liquidity: ${ctx.liquidity_usd:,.0f}")
        elif ctx.liquidity_usd is None:
            result.vetoes.append("Liquidity data unavailable")
