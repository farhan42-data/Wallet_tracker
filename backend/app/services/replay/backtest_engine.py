"""Historical delayed-copy backtest engine (§49-§54, §101-§103).

For every source trade this reconstructs *our hypothetical trade*:

    source entry (real print)
      → detection delay
      → our executable price (a real later print, never a formula)
      → slippage + fees
      → source exit
      → our exit
      → net P&L and attribution

Never copies the source's reported P&L (§49). Never fabricates a price:
when no usable print exists the trade is recorded as MISSING and excluded
from the equity curve (§50).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Optional, List, Dict, Any

from sqlalchemy import select, delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models.transaction import WalletTrade, DataQuality
from app.models.backtest import BacktestRun, BacktestTrade, BacktestMetrics
from app.models.wallet import TrackedWallet, WalletMetrics
from app.services.intelligence.price_series import (
    TokenPriceSeries,
    build_price_series,
)
from app.services.replay.cohort import compare_strategies
from app.services.replay.portfolio_simulator import (
    PortfolioSimulator, PortfolioLimits,
)
from app.services.intelligence.snapshot import build_snapshot, load_wallet_trades
from app.services.wallets.provenance import counts_as_evidence
from app.services.strategy.shared import (
    build_context, decision_to_copy_skip, evaluate as evaluate_strategy,
)

logger = get_logger(__name__)

# Counterfactual scenarios (§53)
MODE_PERFECT = "perfect"            # enter at the source's own price
MODE_NAIVE = "naive_delayed"        # copy everything, after delay
MODE_INTELLIGENT = "intelligent"    # COPY/SKIP filtering, after delay
MODE_CONSERVATIVE = "conservative"  # pessimistic costs
MODE_ADVERSARIAL = "adversarial"    # severe but plausible adverse fills

ALL_MODES = [
    MODE_PERFECT, MODE_NAIVE, MODE_INTELLIGENT,
    MODE_CONSERVATIVE, MODE_ADVERSARIAL,
]


@dataclass
class BacktestConfig:
    """Fully captured so a run is reproducible (§58)."""
    copy_mode: str = MODE_INTELLIGENT
    latency_seconds: float = 2.0
    slippage_bps: int = 100
    fee_bps: int = 30
    initial_capital_sol: float = 10.0
    position_pct: float = 2.0          # % of equity per position
    max_entry_deviation_pct: float = 5.0
    # A favourable move this large is treated as anomalous rather than a gift.
    max_favourable_deviation_pct: float = 30.0
    min_liquidity_proxy_sol: float = 1.0
    min_wallet_score: float = 50.0
    skip_deteriorating: bool = False
    # NOTE: there is deliberately NO flag to bypass the shared strategy
    # evaluator. A bypass flag is how two implementations drift apart
    # (G2-B Gate B). The intelligent scenario is always evaluated by
    # strategy/shared.py inside the chronological replay.
    # Portfolio limits, as % of CURRENT equity (ISSUE-08).
    max_position_pct: float = 5.0
    max_token_exposure_pct: float = 10.0
    max_total_exposure_pct: float = 60.0

    def multipliers(self) -> tuple:
        """(slippage, fee) multipliers, scaled by scenario severity."""
        slip = self.slippage_bps / 10_000.0
        fee = self.fee_bps / 10_000.0
        # PERFECT is a gross theoretical bound (§24): zero latency, zero
        # slippage, zero fees. Now that the ledger charges fees, they must
        # be zeroed here or the "upper bound" would carry costs.
        if self.copy_mode == MODE_PERFECT:
            return (0.0, 0.0)
        if self.copy_mode == MODE_CONSERVATIVE:
            slip, fee = slip * 2.0, fee * 1.5
        elif self.copy_mode == MODE_ADVERSARIAL:
            slip, fee = slip * 4.0, fee * 2.0
        return slip, fee

    def effective_latency(self) -> float:
        if self.copy_mode == MODE_PERFECT:
            return 0.0
        if self.copy_mode == MODE_CONSERVATIVE:
            return self.latency_seconds * 2.0
        if self.copy_mode == MODE_ADVERSARIAL:
            return self.latency_seconds * 4.0
        return self.latency_seconds


@dataclass
class SimulatedTrade:
    """One source trade and our counterfactual replication of it."""
    token_address: str
    source_entry_time: datetime
    source_entry_price: Optional[float]
    source_exit_price: Optional[float]
    source_return_pct: Optional[float]
    source_value_sol: Optional[float]
    source_hold_seconds: Optional[int]

    decision: str = "SKIP"
    decision_reasons: List[str] = field(default_factory=list)

    detected_at: Optional[datetime] = None
    replica_entry_price: Optional[float] = None
    replica_exit_price: Optional[float] = None
    replica_qty: Optional[float] = None
    replica_position_sol: Optional[float] = None
    replica_fees_sol: Optional[float] = None
    replica_slippage_sol: Optional[float] = None
    replica_pnl_sol: Optional[float] = None
    replica_return_pct: Optional[float] = None

    entry_deviation_pct: Optional[float] = None
    execution_drag_pct: Optional[float] = None
    entry_quality: DataQuality = DataQuality.MISSING
    exit_quality: DataQuality = DataQuality.MISSING
    liquidity_proxy_sol: Optional[float] = None
    source_wallet_address: Optional[str] = None
    # Exit timestamp provenance — actual source exit vs reconstructed.
    source_exit_time: Optional[datetime] = None
    exit_timestamp_source: Optional[str] = None
    # Portfolio outcome — how much capital was actually available (ISSUE-08).
    portfolio_allocated_sol: Optional[float] = None
    portfolio_reason: Optional[str] = None

    @property
    def is_settleable(self) -> bool:
        """Both fill prices known, so the ledger can open AND close it.

        Settleability must not depend on replica_pnl_sol: that is now
        produced by the ledger, not by price discovery.

        PENDING_REPLAY counts as admissible here: the intelligent scenario
        defers its decision to the chronological replay, so an opportunity
        awaiting evaluation must still be allowed to reach it. Excluding it
        would mean no intelligent trade was ever evaluated at all.
        """
        return (
            self.decision in ("COPY", PENDING_REPLAY)
            and self.replica_entry_price is not None
            and self.replica_exit_price is not None
        )
    # As-of intelligence captured at decision time (§17, §53).
    wallet_score_at_entry: Optional[float] = None
    wallet_trend_at_entry: Optional[str] = None

    # ── Separated lifecycle stages (G2-B §3) ────────────────────────
    # A COPY that the ledger could not fund is NOT a fill. Collapsing
    # these made an unfunded decision look like an execution.
    decision_stage: Optional[str] = None       # COPY / SKIP / WATCH
    risk_stage: Optional[str] = None           # APPROVED / REJECTED / N_A
    funding_stage: Optional[str] = None        # FUNDED / FUNDING_REJECTED
    execution_stage: Optional[str] = None      # FILLED / NO_FILL
    settlement_stage: Optional[str] = None     # SETTLED / UNSETTLED
    portfolio_state_at_decision: Optional[dict] = None
    # The point-in-time snapshot used for the decision, carried so the
    # replay can evaluate with the SAME intelligence price discovery saw.
    intelligence_snapshot: Optional[Any] = None
    strategy_version: Optional[str] = None
    scoring_version: Optional[str] = None
    risk_version: Optional[str] = None
    known_trades_at_entry: Optional[int] = None


# Provisional decision marker used between price discovery and the
# chronological replay. Never a terminal state.
PENDING_REPLAY = "PENDING_REPLAY"


def _decide(
    trade: WalletTrade,
    deviation_pct: Optional[float],
    liquidity: Optional[float],
    snapshot,
    cfg: BacktestConfig,
) -> tuple:
    """Baseline-scenario admission only (G2-B Gate B).

    This function used to contain a SECOND strategy implementation — score,
    deviation, liquidity and trend gates that the live path does not use.
    A config flag was the only thing keeping production off it, which meant
    the two semantics could diverge at any time.

    Those gates are gone. The intelligent scenario is evaluated exclusively
    by `strategy/shared.py` inside the chronological replay, where current
    portfolio state is known. What remains here is the counterfactual
    baselines' admission rule, which is deliberately "take everything" and
    is not a strategy.
    """
    if cfg.copy_mode == MODE_INTELLIGENT:
        # Unreachable by construction: the intelligent path defers to the
        # shared evaluator. Raising rather than returning a decision means
        # a future refactor that reintroduces a bypass fails loudly here
        # instead of silently producing divergent research.
        raise RuntimeError(
            "The intelligent scenario must be evaluated by "
            "strategy/shared.py inside the portfolio replay. Reaching "
            "_decide() means a second strategy implementation was "
            "reintroduced."
        )

    return "COPY", ["Scenario copies all eligible trades."]


def _simulate_perfect(trade, sim, cfg) -> "SimulatedTrade":
    """Theoretical upper bound: the source's exact entry and exit (§24).

    Explicitly NOT realistic execution. Reported as PERFECT / THEORETICAL
    UPPER BOUND so it is never mistaken for an achievable result.
    """
    sim.detected_at = trade.entry_time
    sim.entry_quality = DataQuality.EXACT
    sim.entry_deviation_pct = 0.0
    sim.decision = "COPY"
    sim.decision_reasons = [
        "PERFECT / THEORETICAL UPPER BOUND: entered at the source's own "
        "price with zero latency, slippage and fees. Not achievable."
    ]
    sim.replica_entry_price = trade.entry_price_sol
    sim.replica_position_sol = cfg.initial_capital_sol * (cfg.position_pct / 100.0)
    sim.replica_qty = sim.replica_position_sol / trade.entry_price_sol
    sim.replica_fees_sol = 0.0
    sim.replica_slippage_sol = 0.0

    if trade.exit_time is None or trade.exit_price_sol is None:
        sim.exit_quality = DataQuality.MISSING
        sim.decision_reasons.append("Source position still open — no exit.")
        return sim

    sim.exit_quality = DataQuality.EXACT
    sim.replica_exit_price = trade.exit_price_sol
    sim.replica_pnl_sol = sim.replica_qty * trade.exit_price_sol - sim.replica_position_sol
    sim.replica_return_pct = (
        sim.replica_pnl_sol / sim.replica_position_sol * 100.0
    ) if sim.replica_position_sol else None
    if trade.return_pct is not None and sim.replica_return_pct is not None:
        sim.execution_drag_pct = sim.replica_return_pct - trade.return_pct
    return sim


def simulate_trade(
    trade: WalletTrade,
    series: Optional[TokenPriceSeries],
    cfg: BacktestConfig,
    snapshot=None,
) -> SimulatedTrade:
    """Reconstruct our hypothetical execution of one source trade (§52)."""
    sim = SimulatedTrade(
        source_wallet_address=getattr(trade, "wallet_address", None),
        token_address=trade.token_address,
        source_entry_time=trade.entry_time,
        source_entry_price=trade.entry_price_sol,
        source_exit_price=trade.exit_price_sol,
        source_return_pct=trade.return_pct,
        source_value_sol=trade.entry_value_sol,
        source_hold_seconds=trade.hold_duration_seconds,
    )

    if series is None or trade.entry_price_sol is None:
        sim.decision = "SKIP"
        sim.decision_reasons = ["No historical price series for this token."]
        return sim

    # §5/§24: PERFECT is a theoretical upper bound — the source's own fill,
    # with no latency, slippage, fees or price-discovery assumption. Running
    # it through the reconstructed price series (as before) made the
    # "perfect" benchmark depend on data quality, which defeats its purpose.
    if cfg.copy_mode == MODE_PERFECT:
        return _simulate_perfect(trade, sim, cfg)

    latency = cfg.effective_latency()
    sim.detected_at = trade.entry_time + timedelta(seconds=latency)

    # Our executable entry: a real print at/after detection.
    entry_lookup = series.price_at(sim.detected_at)
    sim.entry_quality = entry_lookup.quality
    sim.liquidity_proxy_sol = series.liquidity_proxy_sol(trade.entry_time)

    if entry_lookup.price_sol is None:
        sim.decision = "SKIP"
        sim.decision_reasons = [
            entry_lookup.note or "No executable price after detection delay."
        ]
        return sim

    raw_entry = entry_lookup.price_sol
    sim.entry_deviation_pct = (
        (raw_entry - trade.entry_price_sol) / trade.entry_price_sol * 100.0
    )

    # Carried so the replay can evaluate with the SAME point-in-time
    # intelligence that price discovery used.
    sim.intelligence_snapshot = snapshot

    if snapshot is not None:
        sim.wallet_score_at_entry = snapshot.overall_score
        sim.wallet_trend_at_entry = snapshot.trend
        sim.known_trades_at_entry = snapshot.completed_trades

    if cfg.copy_mode == MODE_INTELLIGENT:
        # The real decision happens inside the chronological replay, where
        # current portfolio state is known (G2-B §1). Provisionally admit
        # the opportunity so its prices are discovered; the replay decides.
        # A distinct provisional marker, NOT "COPY". An opportunity that
        # never reaches the replay (no executable price, so unsettleable)
        # must not retain an admission it never received (G2-B Gate C).
        sim.decision = PENDING_REPLAY
        sim.decision_reasons = [
            "Pending evaluation against portfolio state during replay."
        ]
    else:
        decision, reasons = _decide(
            trade, sim.entry_deviation_pct, sim.liquidity_proxy_sol,
            snapshot, cfg,
        )
        sim.decision = decision
        sim.decision_reasons = reasons
        if decision != "COPY":
            return sim

    slip, _fee = cfg.multipliers()

    # ── PRICE DISCOVERY ONLY ────────────────────────────────────────
    # Slippage belongs here because it *is* the fill price: we cross the
    # spread. Sizing, fees and P&L are NOT computed here — the portfolio
    # ledger owns those, so there is exactly one authoritative calculation
    # of execution economics (ISSUE-10 fee ownership).
    sim.replica_entry_price = raw_entry * (1 + slip)

    if trade.exit_time is None or trade.exit_price_sol is None:
        sim.decision_reasons.append(
            "Source position still open — no exit simulated."
        )
        sim.exit_quality = DataQuality.MISSING
        return sim

    # Use the SOURCE'S ACTUAL EXIT TIMESTAMP. Reconstructing it from a hold
    # duration loses precision and drifts when the duration was itself
    # derived; fall back only when the timestamp is genuinely absent.
    sim.source_exit_time = trade.exit_time
    sim.exit_timestamp_source = "ACTUAL_SOURCE_EXIT_TIME"

    exit_lookup = series.price_at(trade.exit_time + timedelta(seconds=latency))
    sim.exit_quality = exit_lookup.quality
    if exit_lookup.price_sol is None:
        sim.decision_reasons.append(
            exit_lookup.note or "No executable price at exit time."
        )
        return sim

    # We sell: slippage pushes our fill down.
    sim.replica_exit_price = exit_lookup.price_sol * (1 - slip)

    # P&L is deliberately left None here. It is back-filled from the ledger
    # after the portfolio run, so every consumer sees the same number.
    return sim


def _run_portfolio(sims, cfg: BacktestConfig) -> PortfolioSimulator:
    """Replay settleable trades through a finite-capital ledger (ISSUE-08/10).

    This is the ONE authoritative calculation of execution economics after
    the fill price. `simulate_trade` supplies slippage-adjusted fill prices;
    everything downstream — position size, fees, quantity, P&L — is computed
    here exactly once, then written back onto each sim so every consumer
    (cohort analysis, skip value, metrics) reads the same numbers.

    Entries and exits are interleaved chronologically so positions genuinely
    overlap and later entries are sized from the capital that remains.
    """
    portfolio = PortfolioSimulator(
        cfg.initial_capital_sol,
        PortfolioLimits(
            max_position_pct=cfg.max_position_pct,
            max_token_exposure_pct=cfg.max_token_exposure_pct,
            max_total_exposure_pct=cfg.max_total_exposure_pct,
        ),
    )

    _slip, fee = cfg.multipliers()
    fee_bps = int(round(fee * 10_000))
    latency = cfg.effective_latency()

    events = []
    for i, s in enumerate(sims):
        if not s.is_settleable:
            continue

        entry_at = s.detected_at or s.source_entry_time

        # Prefer the source's ACTUAL exit timestamp. Only reconstruct from
        # hold duration when it is genuinely unavailable, and record that.
        if s.source_exit_time is not None:
            exit_at = s.source_exit_time + timedelta(seconds=latency)
            s.exit_timestamp_source = "ACTUAL_SOURCE_EXIT_TIME"
        else:
            exit_at = entry_at + timedelta(seconds=s.source_hold_seconds or 0)
            s.exit_timestamp_source = "RECONSTRUCTED_FROM_HOLD_DURATION"

        # An exit cannot precede its own entry.
        if exit_at < entry_at:
            exit_at = entry_at

        events.append((entry_at, 0, i, "OPEN", s))
        events.append((exit_at, 1, i, "CLOSE", s))

    events.sort(key=lambda e: (e[0], e[1]))

    opened: Dict[int, str] = {}
    for when, _order, idx, kind, s in events:
        if kind == "OPEN":
            # ── Strategy + risk against the CURRENT ledger (G2-B §1) ──
            # Evaluated here, inside the chronological replay, so the
            # context reflects capital as it actually stood at this
            # moment — not the initial capital for every trade.
            if cfg.copy_mode == MODE_INTELLIGENT:
                state = portfolio.portfolio_state(s.token_address)
                s.portfolio_state_at_decision = {
                    "cash_sol": round(state.cash_sol, 8),
                    "equity_sol": round(state.equity_sol, 8),
                    "total_exposure_sol": round(state.total_exposure_sol, 8),
                    "token_exposure_sol": round(state.token_exposure_sol, 8),
                    "open_positions": state.open_positions,
                    "daily_realized_pnl_sol": round(
                        state.daily_realized_pnl_sol, 8
                    ),
                }
                ctx = build_context(
                    timestamp=s.source_entry_time,
                    wallet_address=s.source_wallet_address or "",
                    token_address=s.token_address,
                    side="BUY",
                    source_price_sol=s.source_entry_price or 0.0,
                    executable_price_sol=s.replica_entry_price,
                    intelligence=s.intelligence_snapshot,
                    detection_latency_ms=int(cfg.latency_seconds * 1000),
                    source_value_sol=s.source_value_sol,
                    liquidity_sol=s.liquidity_proxy_sol,
                    price_quality=(
                        "EXACT" if s.replica_entry_price else "MISSING"
                    ),
                    cash_sol=state.cash_sol,
                    equity_sol=state.equity_sol,
                    total_exposure_sol=state.total_exposure_sol,
                    token_exposure_sol=state.token_exposure_sol,
                    daily_realized_pnl_sol=state.daily_realized_pnl_sol,
                )
                decision = evaluate_strategy(ctx)
                s.strategy_version = decision.strategy_version
                s.scoring_version = decision.scoring_version
                s.risk_version = decision.risk_version
                s.decision_stage = (
                    "COPY" if decision.action.startswith("COPY")
                    else decision.action
                )
                s.risk_stage = (
                    "APPROVED" if decision.risk_approved
                    else ("REJECTED" if decision.action.startswith("COPY")
                          else "NOT_REACHED")
                )
                action, reasons = decision_to_copy_skip(decision)
                s.decision = action
                s.decision_reasons = reasons
                if action != "COPY":
                    s.funding_stage = "NOT_ATTEMPTED"
                    s.execution_stage = "NO_FILL"
                    s.replica_pnl_sol = None
                    s.replica_return_pct = None
                    continue

            requested = portfolio.equity_sol * (cfg.position_pct / 100.0)
            r = portfolio.open_position(
                token_address=s.token_address,
                entry_price_sol=s.replica_entry_price,
                notional_sol=requested,
                timestamp=when,
                fee_bps=fee_bps,
                source_wallet_address=s.source_wallet_address,
            )
            s.portfolio_reason = r.reason
            s.portfolio_allocated_sol = r.allocated_sol if r.accepted else 0.0
            if r.accepted and r.position:
                opened[idx] = r.position.position_id
                s.replica_position_sol = r.allocated_sol
                s.replica_qty = r.position.quantity
                s.funding_stage = "FUNDED"
                s.execution_stage = "FILLED"
            else:
                # Approved but unfundable is NOT a fill (G2-B §3).
                s.funding_stage = "FUNDING_REJECTED"
                s.execution_stage = "NO_FILL"
                s.replica_pnl_sol = None
                s.replica_return_pct = None
        else:
            pid = opened.pop(idx, None)
            if pid is None:
                continue
            closed = portfolio.close_position(
                pid, exit_price_sol=s.replica_exit_price,
                timestamp=when, fee_bps=fee_bps,
            )
            if closed is None:
                continue

            # Back-fill the ledger's authoritative economics onto the sim.
            s.replica_pnl_sol = closed.realized_pnl_sol
            s.replica_return_pct = closed.return_pct
            s.replica_fees_sol = (closed.entry_fees_sol or 0.0) + (closed.exit_fees_sol or 0.0)
            s.replica_slippage_sol = (
                closed.capital_allocated_sol * _slip if closed.capital_allocated_sol else None
            )
            if s.source_return_pct is not None and s.replica_return_pct is not None:
                s.execution_drag_pct = s.replica_return_pct - s.source_return_pct

    # Any opportunity that never entered the replay was never evaluated and
    # never funded. Resolve it explicitly rather than leaving a provisional
    # marker that a consumer might read as an admission.
    for s_ in sims:
        if s_.decision == PENDING_REPLAY:
            s_.decision = "SKIP"
            s_.decision_stage = "NOT_EVALUATED"
            s_.funding_stage = "NOT_ATTEMPTED"
            s_.execution_stage = "NO_FILL"
            s_.settlement_stage = "UNSETTLED"
            s_.decision_reasons = [
                "No executable price at the required execution time, so the "
                "opportunity never reached evaluation. Not a rejection — "
                "there was nothing to act on."
            ]
            s_.replica_pnl_sol = None
            s_.replica_return_pct = None

    return portfolio


async def run_backtest(
    db: AsyncSession,
    run: BacktestRun,
    cfg: BacktestConfig,
) -> dict:
    """Execute a backtest against persisted historical evidence."""
    wallets = (await db.execute(
        select(TrackedWallet).where(
            TrackedWallet.address.in_(run.wallet_addresses)
        )
    )).scalars().all()

    # A backtest may legitimately replay a wallet that is no longer
    # tracked, but it must never silently include a seeded fixture — those
    # trades are not evidence (G2 §1).
    excluded = [
        w.address for w in wallets
        if not counts_as_evidence(w.address, getattr(w, "wallet_type", None))
    ]
    if excluded:
        raise ValueError(
            f"Refusing to backtest non-evidence wallet(s): {excluded}. "
            f"These addresses are seeded fixtures, not real Solana wallets."
        )

    if not wallets:
        raise ValueError(
            f"None of the requested wallets are tracked: {run.wallet_addresses}"
        )

    wallet_ids = [w.id for w in wallets]


    trades = (await db.execute(
        select(WalletTrade)
        .where(
            WalletTrade.wallet_id.in_(wallet_ids),
            WalletTrade.entry_time >= run.date_range_start,
            WalletTrade.entry_time <= run.date_range_end,
        )
        .order_by(WalletTrade.entry_time.asc())
    )).scalars().all()

    if not trades:
        raise ValueError(
            "No reconstructed trades in the requested date range. "
            "Run ingestion and analysis for these wallets first."
        )

    tokens = sorted({t.token_address for t in trades})
    series_map = await build_price_series(db, tokens)

    # §17: intelligence is recomputed AS OF each trade's entry, from the
    # wallet's own prior completed trades only. Loading a single current
    # score and reusing it would leak future outcomes backwards.
    trades_by_wallet: Dict[uuid.UUID, List[WalletTrade]] = {}
    for t in trades:
        trades_by_wallet.setdefault(t.wallet_id, []).append(t)

    full_history: Dict[uuid.UUID, List[WalletTrade]] = {}
    for w in wallets:
        full_history[w.id] = await load_wallet_trades(db, w.id)

    sims: List[SimulatedTrade] = []
    for t in trades:
        snapshot = build_snapshot(
            t.wallet_address,
            full_history.get(t.wallet_id, []),
            as_of=t.entry_time,
        )
        sims.append(
            simulate_trade(t, series_map.get(t.token_address), cfg, snapshot)
        )

    # ── Aggregate ────────────────────────────────────────────────────
    copied = [s for s in sims if s.decision == "COPY"]
    skipped = [s for s in sims if s.decision != "COPY"]
    # Settleable = both fills known. Whether it was FUNDED is the ledger's
    # decision and is reflected in replica_pnl_sol after the run.
    settled = [s for s in copied if s.is_settleable]

    # ISSUE-08/10: run the settled trades through a real portfolio ledger
    # instead of summing independent P&Ls. Capital is finite, positions
    # overlap, and a trade that cannot be afforded is resized or rejected.
    portfolio = _run_portfolio(settled, cfg)
    pmetrics = portfolio.metrics()
    equity = portfolio.equity_sol
    equity_curve = portfolio.equity_curve
    max_dd = portfolio.max_drawdown_pct

    # Win/loss counts come from positions the portfolio ACTUALLY opened.
    # Counting simulated trades the ledger could not fund would describe a
    # strategy that was never executed (ISSUE-10).
    ledger_closed = portfolio.closed_positions
    wins = [p for p in ledger_closed if (p.realized_pnl_sol or 0) > 0]
    losses = [p for p in ledger_closed if (p.realized_pnl_sol or 0) <= 0]
    gross_win = sum(p.realized_pnl_sol for p in wins) if wins else 0.0
    gross_loss = abs(sum(p.realized_pnl_sol for p in losses)) if losses else 0.0

    returns = [p.return_pct for p in ledger_closed if p.return_pct is not None]
    deviations = [s.entry_deviation_pct for s in copied if s.entry_deviation_pct is not None]
    drags = [s.execution_drag_pct for s in settled if s.execution_drag_pct is not None]

    # Data quality (§57)
    total = len(sims)
    exact = sum(1 for s in sims if s.entry_quality == DataQuality.EXACT)
    estimated = sum(1 for s in sims if s.entry_quality == DataQuality.ESTIMATED)
    missing = sum(1 for s in sims if s.entry_quality == DataQuality.MISSING)
    quality_score = round((exact + 0.5 * estimated) / total * 100.0, 1) if total else 0.0

    net_pnl = portfolio.realized_pnl_sol

    # ── Persist trades ───────────────────────────────────────────────
    await db.execute(
        delete(BacktestTrade).where(BacktestTrade.backtest_run_id == run.id)
    )
    for s in sims:
        db.add(BacktestTrade(
            backtest_run_id=run.id,
            # §6: never collapse multi-wallet runs onto the first address.
            source_wallet_address=s.source_wallet_address,
            token_address=s.token_address,
            source_entry_time=s.source_entry_time,
            source_entry_price=s.source_entry_price,
            source_exit_price=s.source_exit_price,
            source_position_value=s.source_value_sol,
            source_hold_time_seconds=s.source_hold_seconds,
            source_return_pct=s.source_return_pct,
            decision=s.decision,
            decision_reasons=s.decision_reasons,
            detected_at=s.detected_at,
            simulated_entry_price=s.replica_entry_price,
            simulated_entry_quantity=s.replica_qty,
            simulated_position_value=s.replica_position_sol,
            simulated_fees=s.replica_fees_sol,
            simulated_slippage=s.replica_slippage_sol,
            simulated_exit_price=s.replica_exit_price,
            simulated_pnl=s.replica_pnl_sol,
            simulated_return_pct=s.replica_return_pct,
            entry_deviation_pct=s.entry_deviation_pct,
            execution_drag_pct=s.execution_drag_pct,
            liquidity_at_entry=s.liquidity_proxy_sol,
        ))

    # ── Persist metrics ──────────────────────────────────────────────
    await db.execute(
        delete(BacktestMetrics).where(BacktestMetrics.backtest_run_id == run.id)
    )
    metrics = BacktestMetrics(
        backtest_run_id=run.id,
        total_source_trades=total,
        eligible_trades=total - sum(
            1 for s in sims if s.entry_quality == DataQuality.MISSING
        ),
        # Copied = decided to copy. funded = the ledger could afford it.
        copied_trades=len(copied),
        skipped_trades=len(skipped),
        initial_capital=cfg.initial_capital_sol,
        final_capital=equity,
        net_pnl=net_pnl,
        total_return_pct=(net_pnl / cfg.initial_capital_sol * 100.0)
        if cfg.initial_capital_sol else None,
        win_rate=(len(wins) / len(ledger_closed) * 100.0) if ledger_closed else None,
        profit_factor=(gross_win / gross_loss) if gross_loss > 0 else (
            999.0 if gross_win > 0 else None
        ),
        expectancy=(sum(returns) / len(returns)) if returns else None,
        avg_trade_return_pct=(sum(returns) / len(returns)) if returns else None,
        median_trade_return_pct=median(returns) if returns else None,
        max_drawdown_pct=max_dd,
        avg_detection_latency_ms=cfg.effective_latency() * 1000.0,
        avg_slippage_bps=float(cfg.slippage_bps),
        avg_entry_deviation_pct=(sum(deviations) / len(deviations)) if deviations else None,
        avg_execution_drag_pct=(sum(drags) / len(drags)) if drags else None,
        failed_trade_rate=(missing / total * 100.0) if total else None,
        equity_curve=equity_curve,
    )
    db.add(metrics)

    run.status = "completed"
    run.data_quality_score = quality_score
    run.data_quality_details = {
        "exact_entries": exact,
        "estimated_entries": estimated,
        "missing_entries": missing,
        "total_source_trades": total,
        "warning": (
            "Backtest confidence is LOW because a large share of entries "
            "lacked exact historical price prints."
            if quality_score < 70 else None
        ),
    }
    await db.flush()

    return {
        "backtest_id": str(run.id),
        "copy_mode": cfg.copy_mode,
        "total_source_trades": total,
        "copied": len(copied),
        "skipped": len(skipped),
        "settled": len(settled),
        "initial_capital_sol": cfg.initial_capital_sol,
        "final_capital_sol": round(equity, 6),
        "net_pnl_sol": round(net_pnl, 6),
        "total_return_pct": round(net_pnl / cfg.initial_capital_sol * 100.0, 3)
        if cfg.initial_capital_sol else None,
        "win_rate": round(len(wins) / len(settled) * 100.0, 2) if settled else None,
        "max_drawdown_pct": round(max_dd, 3),
        "avg_entry_deviation_pct": round(sum(deviations) / len(deviations), 3)
        if deviations else None,
        "data_quality_score": quality_score,
        # ISSUE-08: real ledger figures, labelled NEW ENGINE so they are not
        # compared against results from the old accounting (§40).
        "engine": "NEW_ENGINE_PORTFOLIO_SIMULATOR",
        "portfolio": {
            "cash_sol": pmetrics["cash_sol"],
            "reserved_sol": pmetrics["reserved_sol"],
            "fees_sol": pmetrics["fees_sol"],
            "rejected_entries": pmetrics["rejected_entries"],
            "open_positions": pmetrics["open_positions"],
            "closed_positions": pmetrics["closed_positions"],
            "peak_equity_sol": pmetrics["peak_equity_sol"],
        },
    }


async def run_scenario_comparison(
    db: AsyncSession,
    run: BacktestRun,
    base_cfg: BacktestConfig,
) -> dict:
    """Run every counterfactual scenario and compare them properly (§53, §15).

    Each scenario is simulated over the *same* source trades, then compared
    two ways:

      - headline: each strategy's own full result (NOT comparable across
        strategies, because trade counts differ)
      - common cohort: only opportunities every strategy copied and settled,
        which is the only like-for-like comparison

    Full accounting is reported so the difference is never hidden.
    """
    trades = (await db.execute(
        select(WalletTrade).where(
            WalletTrade.wallet_address.in_(run.wallet_addresses),
            WalletTrade.entry_time >= run.date_range_start,
            WalletTrade.entry_time <= run.date_range_end,
        ).order_by(WalletTrade.entry_time.asc())
    )).scalars().all()

    if not trades:
        return {"error": "No reconstructed trades in range."}

    tokens = sorted({t.token_address for t in trades})
    series_map = await build_price_series(db, tokens)

    # Skill scores, resolved once, used by the intelligent scenario.
    # As-of snapshots, computed once per trade and shared across scenarios
    # so every strategy sees exactly the same information (§18).
    history_by_wallet: Dict[uuid.UUID, List[WalletTrade]] = {}
    for addr in run.wallet_addresses:
        w = (await db.execute(
            select(TrackedWallet).where(TrackedWallet.address == addr)
        )).scalar_one_or_none()
        if w:
            history_by_wallet[w.id] = await load_wallet_trades(db, w.id)

    snapshots = {
        t.id: build_snapshot(
            t.wallet_address,
            history_by_wallet.get(t.wallet_id, []),
            as_of=t.entry_time,
        )
        for t in trades
    }

    runs: Dict[str, List[SimulatedTrade]] = {}
    headline: Dict[str, dict] = {}

    for mode in ALL_MODES:
        cfg = BacktestConfig(**{**base_cfg.__dict__, "copy_mode": mode})
        sims: List[SimulatedTrade] = [
            simulate_trade(
                t, series_map.get(t.token_address), cfg, snapshots.get(t.id)
            )
            for t in trades
        ]

        # ISSUE-10: every scenario runs through the SAME finite-capital
        # ledger. Scenarios may differ only in decision, latency, executable
        # price, slippage, fees and filtering — never in accounting.
        # Previously this summed replica P&Ls, which assumed unlimited
        # capital and made the comparison incomparable to run_backtest().
        portfolio = _run_portfolio(sims, cfg)
        pm = portfolio.metrics()

        runs[mode] = sims
        headline[mode] = {
            "final_capital_sol": round(portfolio.equity_sol, 6),
            "total_return_pct": round(pm["total_return_pct"], 3),
            "realized_pnl_sol": pm["realized_pnl_sol"],
            "funded_positions": pm["closed_positions"],
            "open_positions": pm["open_positions"],
            "rejected_entries": pm["rejected_entries"],
            "fees_sol": pm["fees_sol"],
            "max_drawdown_pct": pm["max_drawdown_pct"],
            "win_rate": pm["win_rate"],
            "profit_factor": pm["profit_factor"],
            "peak_equity_sol": pm["peak_equity_sol"],
            "engine": "NEW_ENGINE_PORTFOLIO_SIMULATOR",
        }

    comparison = compare_strategies(runs, base_cfg.initial_capital_sol)
    comparison["headline"] = headline
    comparison["headline_warning"] = (
        "Headline returns are NOT comparable across strategies — each acted "
        "on a different number of trades. Use cohort_results for a "
        "like-for-like comparison (§15). All scenarios share identical "
        "portfolio accounting via PortfolioSimulator; they differ only in "
        "decision, latency, executable price, slippage and fees."
    )
    comparison["engine"] = "NEW_ENGINE_PORTFOLIO_SIMULATOR"
    return comparison
