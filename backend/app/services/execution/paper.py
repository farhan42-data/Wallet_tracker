"""Paper execution service (§62, §7, §34).

    ExecutionService
        ├── PaperExecutor    ← implemented here
        ├── ShadowExecutor   ← records hypotheticals, never submits
        └── LiveExecutor     ← DISABLED, fails closed

PaperExecutor holds no key, signs nothing, and submits nothing to any RPC.
It produces a deterministic fill from an observed price plus explicit
slippage and fee models, so the same event and market data always yield the
same simulated result (§7).

Positions are tracked to exit and closed by an explicit policy (§34, §65).
Nothing here may bypass the risk engine — that gate lives in the caller.
"""

from __future__ import annotations

import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any

from sqlalchemy import select, func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models.position import PaperOrder, PaperPosition
from app.models.transaction import DataQuality
from app.models.system import SystemEvent

logger = get_logger(__name__)

STRATEGY_VERSION = "paper_v1"

# ── SPOT-ONLY SEMANTICS ─────────────────────────────────────────────
#
# This is a spot wallet-copying system. It can only ever hold a long
# position it has paid for. A source SELL is an EXIT SIGNAL for inventory
# we already hold — never an independent signal to open a short.
#
#     SOURCE_BUY  → COPY_ENTRY        → open a spot position
#     SOURCE_SELL → MIRROR_EXIT       → close position(s) we hold
#     SOURCE_SELL with no inventory   → NO_POSITION, nothing happens
#
# MULTI-POSITION RULE (documented, deterministic, shared by live and
# backtest): a source SELL closes **every** open mirrored position in that
# token for that user — rule (A), close-all. Chosen because we mirror the
# source's *intent to be out of the token*, and we do not observe reliable
# partial-exit ratios on-chain. Rule (B), inventory-matched partial exit,
# would require trustworthy source position sizing we do not have.

# Source event types — what the tracked wallet did.
SOURCE_BUY = "SOURCE_BUY"
SOURCE_SELL = "SOURCE_SELL"

# Our actions — what we did in response.
ACTION_COPY_ENTRY = "COPY_ENTRY"
ACTION_MIRROR_EXIT = "MIRROR_EXIT"
ACTION_NONE = "NO_ACTION"

# Exit policies (§34, §28)
EXIT_MIRROR_SOURCE = "MIRROR_SOURCE"
EXIT_REASON_SOURCE_SOLD = "SOURCE_SOLD"
EXIT_RISK = "RISK_EXIT"
EXIT_MANUAL = "MANUAL"


class ShortPositionError(RuntimeError):
    """Raised if any code path would produce negative token inventory.

    Fails loudly rather than silently creating a short, which this product
    must never do.
    """ 


@dataclass
class FillModel:
    """Deterministic fill assumptions. No randomness (§7)."""

    slippage_bps: int = 100
    fee_bps: int = 30

    def buy_fill(self, observed_price_sol: float) -> float:
        """We cross the spread upward when buying."""
        return observed_price_sol * (1 + self.slippage_bps / 10_000.0)

    def sell_fill(self, observed_price_sol: float) -> float:
        """And downward when selling."""
        return observed_price_sol * (1 - self.slippage_bps / 10_000.0)

    def fee_sol(self, notional_sol: float) -> float:
        return notional_sol * (self.fee_bps / 10_000.0)


@dataclass
class ExecutionResult:
    """Outcome of an execution attempt."""

    accepted: bool
    reason: Optional[str] = None
    order_id: Optional[str] = None
    position_id: Optional[str] = None
    fill_price_sol: Optional[float] = None
    quantity: Optional[float] = None
    notional_sol: Optional[float] = None
    fees_sol: Optional[float] = None
    realized_pnl_sol: Optional[float] = None
    is_duplicate: bool = False

    def as_dict(self) -> dict:
        return {
            "accepted": self.accepted,
            "reason": self.reason,
            "order_id": self.order_id,
            "position_id": self.position_id,
            "fill_price_sol": self.fill_price_sol,
            "quantity": self.quantity,
            "notional_sol": self.notional_sol,
            "fees_sol": self.fees_sol,
            "realized_pnl_sol": self.realized_pnl_sol,
            "is_duplicate": self.is_duplicate,
        }


class BaseExecutor(ABC):
    """Common executor interface (§62)."""

    name: str = "base"

    @abstractmethod
    async def submit_entry(self, db: AsyncSession, **kwargs) -> ExecutionResult: ...

    @abstractmethod
    async def submit_exit(self, db: AsyncSession, **kwargs) -> ExecutionResult: ...


class LiveExecutor(BaseExecutor):
    """Intentionally disabled. Fails closed (§62, §63)."""

    name = "live"

    async def submit_entry(self, db: AsyncSession, **kwargs) -> ExecutionResult:
        return ExecutionResult(
            accepted=False,
            reason=(
                "LIVE execution is disabled. No secure signer architecture has "
                "been reviewed and no research gate has been passed."
            ),
        )

    async def submit_exit(self, db: AsyncSession, **kwargs) -> ExecutionResult:
        return await self.submit_entry(db, **kwargs)


class PaperExecutor(BaseExecutor):
    """Simulated execution against observed market prices."""

    name = "paper"

    def __init__(self, fill_model: Optional[FillModel] = None):
        self.fill_model = fill_model or FillModel()

    async def submit_entry(
        self,
        db: AsyncSession,
        *,
        user_id: uuid.UUID,
        token_address: str,
        observed_price_sol: float,
        notional_sol: float,
        source_signature: str,
        source_wallet_address: Optional[str] = None,
        token_symbol: Optional[str] = None,
        decision_id: Optional[uuid.UUID] = None,
        price_quality: str = DataQuality.EXACT.value,
        detection_latency_ms: Optional[float] = None,
        wallet_score_at_entry: Optional[float] = None,
        decision_snapshot: Optional[dict] = None,
        correlation_id: Optional[str] = None,
    ) -> ExecutionResult:
        """Open a simulated position. Idempotent on the source signature."""
        if observed_price_sol is None or observed_price_sol <= 0:
            return ExecutionResult(
                accepted=False,
                reason="No usable observed price — refusing to invent a fill (§57).",
            )
        if notional_sol <= 0:
            return ExecutionResult(
                accepted=False, reason="Position size resolved to zero."
            )

        # Wallet-scoped: one chain transaction can involve several tracked
        # wallets, and an unscoped key made the second wallet's entry look
        # like a replay of the first (BLOCKER 3/5).
        idempotency_key = (
            f"paper:BUY:{source_wallet_address}:{source_signature}"
        )

        fill_price = self.fill_model.buy_fill(observed_price_sol)
        fees = self.fill_model.fee_sol(notional_sol)
        quantity = (notional_sol - fees) / fill_price

        # Spot invariant: an entry must acquire a positive quantity.
        if quantity <= 0:
            raise ShortPositionError(
                f"Entry would create non-positive inventory ({quantity}). "
                f"Spot positions must always be long."
            )
        slippage_sol = notional_sol * (self.fill_model.slippage_bps / 10_000.0)

        now = datetime.now(timezone.utc)

        position = PaperPosition(
            # Canonical id for the processing run (G2-B Gate L).
            correlation_id=correlation_id,
            user_id=user_id,
            source_wallet_address=source_wallet_address,
            token_address=token_address,
            token_symbol=token_symbol,
            is_open=True,
            entry_time=now,
            entry_price_sol=fill_price,
            quantity=quantity,
            notional_sol=notional_sol,
            entry_fees_sol=fees,
            strategy_version=STRATEGY_VERSION,
            wallet_score_at_entry=wallet_score_at_entry,
            decision_snapshot=decision_snapshot,
        )
        db.add(position)
        await db.flush()

        # ON CONFLICT DO NOTHING makes a replayed event a no-op rather than
        # a second fill (§46). The position is rolled back if the order was
        # a duplicate.
        stmt = (
            pg_insert(PaperOrder)
            .values([{
                "id": uuid.uuid4(),
                "correlation_id": correlation_id,
                "user_id": user_id,
                "decision_id": decision_id,
                "position_id": position.id,
                "idempotency_key": idempotency_key,
                "source_signature": source_signature,
                "source_wallet_address": source_wallet_address,
                "token_address": token_address,
                "token_symbol": token_symbol,
                "side": "BUY",
                "observed_price_sol": observed_price_sol,
                "fill_price_sol": fill_price,
                "quantity": quantity,
                "notional_sol": notional_sol,
                "fees_sol": fees,
                "slippage_sol": slippage_sol,
                "price_quality": price_quality,
                "status": "FILLED",
                "strategy_version": STRATEGY_VERSION,
                "detection_latency_ms": detection_latency_ms,
            }])
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(PaperOrder.id)
        )
        inserted = (await db.execute(stmt)).scalars().all()

        if not inserted:
            await db.delete(position)
            await db.flush()
            return ExecutionResult(
                accepted=False,
                is_duplicate=True,
                reason=(
                    f"A paper order already exists for {source_signature[:16]}… "
                    f"— replay ignored, no second position created (§46)."
                ),
            )

        db.add(SystemEvent(
            event_type="PAPER_ENTRY",
            severity="INFO",
            source="paper_executor",
            message=(
                f"Paper BUY {quantity:.4f} {token_symbol or token_address[:10]} "
                f"@ {fill_price:.8f} SOL ({notional_sol:.4f} SOL notional)"
            ),
            details={
                "position_id": str(position.id),
                "source_signature": source_signature,
                "fill_price_sol": fill_price,
                "notional_sol": notional_sol,
                "fees_sol": fees,
            },
        ))
        await db.flush()

        return ExecutionResult(
            accepted=True,
            order_id=str(inserted[0]),
            position_id=str(position.id),
            fill_price_sol=fill_price,
            quantity=quantity,
            notional_sol=notional_sol,
            fees_sol=fees,
        )

    async def submit_exit(
        self,
        db: AsyncSession,
        *,
        position: PaperPosition,
        observed_price_sol: float,
        source_signature: str,
        exit_reason: str = EXIT_MIRROR_SOURCE,
        price_quality: str = DataQuality.EXACT.value,
    ) -> ExecutionResult:
        """Close a simulated position and realise P&L (§34, §65)."""
        if not position.is_open:
            # A duplicate or late SELL must not re-close a position, and
            # must never flip it negative.
            return ExecutionResult(
                accepted=False,
                reason=(
                    "Position is already closed — a repeated source SELL "
                    "cannot close it twice or open a short."
                ),
            )
        if position.quantity is None or position.quantity <= 0:
            raise ShortPositionError(
                f"Position {position.id} holds non-positive inventory "
                f"({position.quantity}); refusing to sell."
            )
        if observed_price_sol is None or observed_price_sol <= 0:
            return ExecutionResult(
                accepted=False,
                reason="No usable exit price — position left open (§57).",
            )

        idempotency_key = f"paper:SELL:{source_signature}:{position.id}"

        fill_price = self.fill_model.sell_fill(observed_price_sol)
        gross_sol = position.quantity * fill_price
        fees = self.fill_model.fee_sol(gross_sol)
        net_sol = gross_sol - fees

        realized = net_sol - position.notional_sol
        now = datetime.now(timezone.utc)

        stmt = (
            pg_insert(PaperOrder)
            .values([{
                "id": uuid.uuid4(),
                "user_id": position.user_id,
                "position_id": position.id,
                "idempotency_key": idempotency_key,
                "source_signature": source_signature,
                "source_wallet_address": position.source_wallet_address,
                "token_address": position.token_address,
                "token_symbol": position.token_symbol,
                "side": "SELL",
                "observed_price_sol": observed_price_sol,
                "fill_price_sol": fill_price,
                "quantity": position.quantity,
                "notional_sol": gross_sol,
                "fees_sol": fees,
                "price_quality": price_quality,
                "status": "FILLED",
                "strategy_version": STRATEGY_VERSION,
            }])
            .on_conflict_do_nothing(index_elements=["idempotency_key"])
            .returning(PaperOrder.id)
        )
        inserted = (await db.execute(stmt)).scalars().all()
        if not inserted:
            return ExecutionResult(
                accepted=False,
                is_duplicate=True,
                reason="Exit already recorded for this signature — replay ignored.",
            )

        position.is_open = False
        position.exit_time = now
        position.exit_price_sol = fill_price
        position.exit_fees_sol = fees
        position.exit_reason = exit_reason
        position.realized_pnl_sol = realized
        position.return_pct = (
            realized / position.notional_sol * 100.0
            if position.notional_sol else None
        )
        if position.entry_time:
            position.hold_duration_seconds = int(
                (now - position.entry_time).total_seconds()
            )
        # Once closed, unrealised marks are meaningless.
        position.unrealized_pnl_sol = None
        position.mark_price_sol = None

        db.add(SystemEvent(
            event_type="PAPER_EXIT",
            severity="INFO",
            source="paper_executor",
            message=(
                f"Paper SELL {position.quantity:.4f} "
                f"{position.token_symbol or position.token_address[:10]} "
                f"@ {fill_price:.8f} SOL → {realized:+.6f} SOL "
                f"({position.return_pct:+.2f}%)"
                if position.return_pct is not None else "Paper SELL"
            ),
            details={
                "position_id": str(position.id),
                "realized_pnl_sol": realized,
                "exit_reason": exit_reason,
            },
        ))
        await db.flush()

        return ExecutionResult(
            accepted=True,
            order_id=str(inserted[0]),
            position_id=str(position.id),
            fill_price_sol=fill_price,
            quantity=position.quantity,
            fees_sol=fees,
            realized_pnl_sol=realized,
        )


async def find_open_positions_for_token(
    db: AsyncSession,
    user_id: uuid.UUID,
    token_address: str,
    *,
    source_wallet_address: str,
) -> List[PaperPosition]:
    """Open positions mirroring ONE source wallet in a token (§65).

    `source_wallet_address` is keyword-only and required on purpose. It
    used to be absent, so a sell by any tracked wallet closed every
    mirrored position in that token, including those copied from a
    different source — silently marking another wallet's position closed
    at this wallet's exit price. Making it required means no call site
    can reintroduce the aggregate behaviour by omission; a caller that
    genuinely wants token-wide exits has to say so.
    """
    return list((await db.execute(
        select(PaperPosition).where(
            PaperPosition.user_id == user_id,
            PaperPosition.token_address == token_address,
            PaperPosition.source_wallet_address == source_wallet_address,
            PaperPosition.is_open == True,
        )
    )).scalars().all())


async def paper_portfolio_summary(
    db: AsyncSession, user_id: uuid.UUID, starting_capital_sol: float
) -> dict:
    """Equity curve inputs for the dashboard (§35).

    Unrealised P&L is reported as UNKNOWN when no reliable mark exists,
    never as zero (§66).
    """
    rows = (await db.execute(
        select(PaperPosition).where(PaperPosition.user_id == user_id)
    )).scalars().all()

    closed = [p for p in rows if not p.is_open]
    open_pos = [p for p in rows if p.is_open]

    realized = sum(p.realized_pnl_sol or 0.0 for p in closed)
    wins = [p for p in closed if (p.realized_pnl_sol or 0) > 0]
    losses = [p for p in closed if (p.realized_pnl_sol or 0) <= 0]

    marked = [p for p in open_pos if p.unrealized_pnl_sol is not None]
    unmarked = len(open_pos) - len(marked)
    unrealized = sum(p.unrealized_pnl_sol or 0.0 for p in marked)

    gross_win = sum(p.realized_pnl_sol for p in wins) if wins else 0.0
    gross_loss = abs(sum(p.realized_pnl_sol for p in losses)) if losses else 0.0

    return {
        "starting_capital_sol": starting_capital_sol,
        "realized_pnl_sol": round(realized, 8),
        "unrealized_pnl_sol": round(unrealized, 8) if marked else None,
        "unrealized_unavailable_positions": unmarked,
        "unrealized_note": (
            f"{unmarked} open position(s) have no reliable mark price; their "
            f"value is UNKNOWN and excluded, not counted as zero."
            if unmarked else None
        ),
        "equity_sol": round(starting_capital_sol + realized, 8),
        "open_positions": len(open_pos),
        "closed_positions": len(closed),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate": round(len(wins) / len(closed) * 100.0, 2) if closed else None,
        "profit_factor": (
            round(gross_win / gross_loss, 4) if gross_loss > 0
            else (999.0 if gross_win > 0 else None)
        ),
        "expectancy_pct": (
            round(sum(p.return_pct or 0 for p in closed) / len(closed), 4)
            if closed else None
        ),
    }


# Default instances
paper_executor = PaperExecutor()
live_executor = LiveExecutor()
