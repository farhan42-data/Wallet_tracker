"""Wallet intelligence pipeline (§98 steps 10-16).

Turns persisted swap evidence into persisted analysis:

    stored swaps
      → reconstructed trades   (wallet_trades)
      → metrics + skill score  (wallet_metrics)
      → behavioural DNA        (wallet_profiles)

Idempotent: re-running replaces a wallet's derived rows rather than
appending duplicates. Raw evidence is never touched.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional, List, Dict

from sqlalchemy import select, delete, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models.transaction import WalletTrade, WalletTransaction, TradeSide, DataQuality
from app.models.wallet import (
    TrackedWallet, WalletMetrics, WalletProfile, WalletScoreSnapshot,
)
from app.models.system import SystemEvent
from app.services.ingestion.ingest import load_swap_transactions
from app.services.intelligence.wallet_analyzer import (
    WalletAnalyzer,
    ReconstructedTrade,
)
from app.services.intelligence.price_series import build_price_series
from app.services.intelligence.horizons import CompletedTrade, OpenPosition
from app.services.intelligence.scoring import score_wallet

logger = get_logger(__name__)


@dataclass
class AnalysisResult:
    wallet_address: str
    swaps_analyzed: int = 0
    trades_reconstructed: int = 0
    closed_trades: int = 0
    open_trades: int = 0
    skill_score: Optional[float] = None
    raw_skill_score: Optional[float] = None
    survivorship: Optional[dict] = None
    wallet_score: Optional[dict] = None
    metrics: Optional[dict] = None
    dna: Optional[dict] = None
    note: Optional[str] = None

    def as_dict(self) -> dict:
        return {
            "wallet_address": self.wallet_address,
            "swaps_analyzed": self.swaps_analyzed,
            "trades_reconstructed": self.trades_reconstructed,
            "closed_trades": self.closed_trades,
            "open_trades": self.open_trades,
            "skill_score": self.skill_score,
            "raw_skill_score": self.raw_skill_score,
            "survivorship": self.survivorship,
            "wallet_score": self.wallet_score,
            "metrics": self.metrics,
            "dna": self.dna,
            "note": self.note,
        }


def assess_survivorship_bias(trades: List[ReconstructedTrade]) -> dict:
    """Detect win-rate inflation from never-closed positions (§9).

    A wallet that sells winners and holds losers indefinitely shows a
    spectacular win rate on closed trades while its real portfolio bleeds.
    Metrics computed only over closed trades are then actively misleading,
    so we quantify the exposure and discount the score rather than
    reporting a flattering number.
    """
    total = len(trades)
    if total == 0:
        return {
            "closed_ratio": None,
            "bias_risk": "UNKNOWN",
            "confidence_multiplier": 0.0,
            "warning": "No trades to assess.",
        }

    closed = [t for t in trades if not t.is_open]
    open_trades = [t for t in trades if t.is_open]
    closed_ratio = len(closed) / total

    stranded_sol = sum(t.entry_value_sol or 0.0 for t in open_trades)
    realized_sol = sum(t.realized_pnl_sol or 0.0 for t in closed)

    # Worst case: every unclosed position is a total loss. This is the
    # honest bound, not a prediction.
    worst_case_pnl_sol = realized_sol - stranded_sol

    if closed_ratio >= 0.8:
        risk, mult = "LOW", 1.0
    elif closed_ratio >= 0.5:
        risk, mult = "MODERATE", 0.85
    elif closed_ratio >= 0.25:
        risk, mult = "HIGH", 0.6
    else:
        risk, mult = "SEVERE", 0.35

    warning = None
    if risk in ("HIGH", "SEVERE"):
        warning = (
            f"Only {len(closed)}/{total} positions ({closed_ratio:.0%}) were ever "
            f"closed. Win rate and P&L are computed over closed trades only, so "
            f"they are inflated by survivorship bias. {stranded_sol:.3f} SOL sits "
            f"in {len(open_trades)} unclosed position(s); if those are worthless, "
            f"realised P&L of {realized_sol:+.3f} SOL becomes "
            f"{worst_case_pnl_sol:+.3f} SOL."
        )

    return {
        "total_positions": total,
        "closed_positions": len(closed),
        "open_positions": len(open_trades),
        "closed_ratio": round(closed_ratio, 4),
        "stranded_capital_sol": round(stranded_sol, 6),
        "realized_pnl_sol": round(realized_sol, 6),
        "worst_case_pnl_sol": round(worst_case_pnl_sol, 6),
        "bias_risk": risk,
        "confidence_multiplier": mult,
        "warning": warning,
    }


def _persist_trade(
    trade: ReconstructedTrade,
    wallet: TrackedWallet,
    quality: DataQuality,
) -> WalletTrade:
    return WalletTrade(
        wallet_id=wallet.id,
        wallet_address=wallet.address,
        token_address=trade.token_address,
        token_symbol=trade.token_symbol,
        side=TradeSide.BUY,
        entry_signature=trade.entry_signature or "",
        entry_time=trade.entry_time,
        entry_price_sol=trade.entry_price_sol,
        entry_amount=trade.entry_amount or 0.0,
        entry_value_sol=trade.entry_value_sol,
        exit_signature=trade.exit_signature,
        exit_time=trade.exit_time,
        exit_price_sol=trade.exit_price_sol,
        exit_amount=trade.exit_amount,
        exit_value_sol=trade.exit_value_sol,
        realized_pnl_sol=trade.realized_pnl_sol,
        return_pct=trade.return_pct,
        hold_duration_seconds=trade.hold_duration_seconds,
        market_cap_at_entry=trade.market_cap_at_entry,
        liquidity_at_entry=trade.liquidity_at_entry,
        is_open=trade.is_open,
        price_data_quality=quality,
    )


async def analyze_wallet(
    db: AsyncSession,
    wallet: TrackedWallet,
) -> AnalysisResult:
    """Reconstruct trades and compute + persist wallet intelligence."""
    result = AnalysisResult(wallet_address=wallet.address)
    analyzer = WalletAnalyzer()

    swaps = await load_swap_transactions(db, wallet.id)
    result.swaps_analyzed = len(swaps)

    if not swaps:
        # Distinguish "no history" from "history exists but this address never
        # swaps". The latter is the signature of a token/program account being
        # tracked by mistake, and the user needs to be told which it is.
        total_tx = (await db.execute(
            select(func.count()).select_from(WalletTransaction)
            .where(WalletTransaction.wallet_id == wallet.id)
        )).scalar() or 0

        if total_tx == 0:
            result.note = (
                "No transactions found for this address in the ingestion "
                "window. It may be inactive or brand new."
            )
        else:
            result.note = (
                f"{total_tx} transaction(s) were ingested, but this address is "
                f"never the buying or selling party in any of them. That is "
                f"the signature of a token account, pool, or program address "
                f"rather than a trader's wallet. Track the owner wallet "
                f"instead. No metrics were computed — none would be meaningful."
            )

        # Persist the explanation so the dashboard can show it.
        profile = (await db.execute(
            select(WalletProfile).where(WalletProfile.wallet_id == wallet.id)
        )).scalar_one_or_none()
        if profile is None:
            profile = WalletProfile(wallet_id=wallet.id)
            db.add(profile)
        profile.behavioral_dna = {
            "analysis_note": result.note,
            "transactions_ingested": total_tx,
            "swaps_detected": 0,
            "is_trading_wallet": False,
        }

        db.add(SystemEvent(
            event_type="WALLET_NOT_A_TRADER",
            severity="WARNING",
            source="intelligence",
            message=f"{wallet.address[:12]}…: {result.note}",
            details={"transactions": total_tx},
        ))
        await db.flush()
        return result

    trades = analyzer.reconstruct_trades(swaps, wallet.address)
    result.trades_reconstructed = len(trades)
    result.closed_trades = sum(1 for t in trades if not t.is_open)
    result.open_trades = sum(1 for t in trades if t.is_open)

    # Attach observed market context to each entry. Volume is a proxy for
    # activity, explicitly not a claim about pool depth.
    tokens = sorted({t.token_address for t in trades})
    series_map = await build_price_series(db, tokens)
    for t in trades:
        series = series_map.get(t.token_address)
        if series and t.entry_time:
            t.liquidity_at_entry = series.liquidity_proxy_sol(t.entry_time)

    # Replace derived rows — raw evidence is untouched.
    await db.execute(delete(WalletTrade).where(WalletTrade.wallet_id == wallet.id))

    for t in trades:
        # Prices come straight from the wallet's own executed swaps, so the
        # entry/exit prices are exact prints, not estimates.
        db.add(_persist_trade(t, wallet, DataQuality.EXACT))
    await db.flush()

    metrics = analyzer.calculate_metrics(trades)
    skill = analyzer.calculate_skill_score(metrics)
    dna = analyzer.extract_behavioral_dna(trades)

    # Discount the score by how much of the record is unresolved (§9).
    survivorship = assess_survivorship_bias(trades)
    raw_skill = skill.overall
    adjusted_skill = round(raw_skill * survivorship["confidence_multiplier"], 2)

    metrics["closed_ratio"] = survivorship["closed_ratio"]
    metrics["stranded_capital_sol"] = survivorship["stranded_capital_sol"]
    metrics["worst_case_pnl_sol"] = survivorship["worst_case_pnl_sol"]
    metrics["survivorship_bias_risk"] = survivorship["bias_risk"]

    result.metrics = metrics
    result.raw_skill_score = raw_skill
    result.skill_score = adjusted_skill
    result.survivorship = survivorship
    result.dna = dna.__dict__ if hasattr(dna, "__dict__") else None
    if survivorship.get("warning"):
        result.note = survivorship["warning"]

    # ── wallet_metrics (upsert) ──────────────────────────────────────
    row = (await db.execute(
        select(WalletMetrics).where(WalletMetrics.wallet_id == wallet.id)
    )).scalar_one_or_none()
    if row is None:
        row = WalletMetrics(wallet_id=wallet.id)
        db.add(row)

    row.total_trades = metrics.get("total_trades", 0)
    row.winning_trades = metrics.get("winning_trades", 0)
    row.losing_trades = metrics.get("losing_trades", 0)
    row.win_rate = metrics.get("win_rate")
    row.total_pnl_sol = metrics.get("total_pnl_sol") or 0.0
    row.avg_trade_pnl_pct = metrics.get("avg_trade_pnl_pct")
    row.median_trade_pnl_pct = metrics.get("median_trade_pnl_pct")
    row.avg_win_pct = metrics.get("avg_win_pct")
    row.avg_loss_pct = metrics.get("avg_loss_pct")
    row.expectancy = metrics.get("expectancy")
    row.profit_factor = metrics.get("profit_factor")
    row.max_drawdown_pct = metrics.get("max_drawdown_pct")
    row.skill_score = adjusted_skill
    row.consistency_score = getattr(skill, "consistency", None)
    entry_times = [t.entry_time for t in trades if t.entry_time]
    if entry_times:
        row.period_start = min(entry_times)
        row.period_end = max(entry_times)

    # ── wallet_profiles / behavioural DNA (upsert) ───────────────────
    profile = (await db.execute(
        select(WalletProfile).where(WalletProfile.wallet_id == wallet.id)
    )).scalar_one_or_none()
    if profile is None:
        profile = WalletProfile(wallet_id=wallet.id)
        db.add(profile)

    profile.median_hold_duration_seconds = getattr(dna, "median_hold_duration_seconds", None)
    profile.avg_position_size_sol = getattr(dna, "avg_position_size_sol", None)
    profile.typical_entry_liquidity_usd = getattr(dna, "typical_entry_liquidity", None)
    profile.typical_entry_mcap_usd = getattr(dna, "typical_entry_mcap", None)
    profile.scales_in = getattr(dna, "scales_in", None)
    profile.scales_out = getattr(dna, "scales_out", None)
    profile.behavioral_dna = {
        **(result.dna or {}),
        "survivorship": survivorship,
        "raw_skill_score": raw_skill,
        "adjusted_skill_score": adjusted_skill,
    }

    # ── Intelligent multi-horizon scoring (§1-§7), persisted ─────────
    scored_at = datetime.now(timezone.utc)
    completed = [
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
    open_positions = [
        OpenPosition(
            entry_time=t.entry_time,
            entry_value_sol=t.entry_value_sol or 0.0,
            token_address=t.token_address,
        )
        for t in trades
        if t.is_open and t.entry_time
    ]

    wallet_score = score_wallet(completed, open_positions, as_of=scored_at)
    result.wallet_score = wallet_score.as_dict()

    db.add(WalletScoreSnapshot(
        wallet_id=wallet.id,
        wallet_address=wallet.address,
        as_of=scored_at,
        overall_score=wallet_score.overall_score,
        long_term_skill=wallet_score.long_term_skill,
        recent_form=wallet_score.recent_form,
        setup_score=wallet_score.setup_score,
        skill_trend=wallet_score.trend,
        recent_confidence=wallet_score.recent_confidence,
        long_term_confidence=wallet_score.long_term_confidence,
        completed_trades=wallet_score.completed_trades,
        open_positions=wallet_score.open_positions,
        closed_ratio=wallet_score.closed_ratio,
        outlier_penalty=wallet_score.outlier_penalty,
        survivorship_penalty=wallet_score.survivorship_penalty,
        trend_adjustment=wallet_score.trend_adjustment,
        horizon_ladder=wallet_score.horizon_ladder,
        detail=wallet_score.as_dict().get("detail"),
        scoring_weights=wallet_score.weights.as_dict() if wallet_score.weights else None,
        reasons=wallet_score.reasons,
        warnings=wallet_score.warnings,
    ))

    db.add(SystemEvent(
        event_type="WALLET_ANALYZED",
        severity="INFO",
        source="intelligence",
        message=(
            f"Analyzed {wallet.address[:12]}…: {result.trades_reconstructed} trades, "
            f"skill={adjusted_skill} (raw {raw_skill}, "
            f"bias={survivorship['bias_risk']})"
        ),
        details={
            "swaps": result.swaps_analyzed,
            "trades": result.trades_reconstructed,
            "closed": result.closed_trades,
            "skill_score": adjusted_skill,
            "raw_skill_score": raw_skill,
            "survivorship_bias_risk": survivorship["bias_risk"],
        },
    ))
    await db.flush()

    logger.info(
        "Wallet analyzed",
        wallet=wallet.address,
        trades=result.trades_reconstructed,
        skill=adjusted_skill,
    )
    return result
