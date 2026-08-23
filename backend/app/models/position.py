"""Position, trade intent, and execution models."""

from __future__ import annotations

from typing import Optional, List, Dict

import uuid
from datetime import datetime
from enum import Enum as PyEnum

from sqlalchemy import (
    BigInteger, String, Float, Integer, DateTime, Enum, ForeignKey, Index,
    Text, text,
)
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class ExecutionState(str, PyEnum):
    """§20 — Execution state machine."""
    DETECTED = "DETECTED"
    ANALYZING = "ANALYZING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"
    SUBMITTING = "SUBMITTING"
    SUBMITTED = "SUBMITTED"
    CONFIRMING = "CONFIRMING"
    CONFIRMED = "CONFIRMED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


class PositionAction(str, PyEnum):
    HOLD = "HOLD"
    PARTIAL_EXIT = "PARTIAL_EXIT"
    FULL_EXIT = "FULL_EXIT"
    EMERGENCY_EXIT = "EMERGENCY_EXIT"


class SourceWalletPosition(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Tracks the source wallet's position in a token."""

    __tablename__ = "source_wallet_positions"

    wallet_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("tracked_wallets.id", ondelete="CASCADE"),
        nullable=False,
    )
    wallet_address: Mapped[str] = mapped_column(String(64), nullable=False)
    token_address: Mapped[str] = mapped_column(String(64), nullable=False)
    token_symbol: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    # Position state
    is_open: Mapped[bool] = mapped_column(default=True)
    quantity: Mapped[float] = mapped_column(Float, default=0.0)
    avg_entry_price_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    avg_entry_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    total_entry_value_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    entry_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    exit_time: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Realized P&L
    realized_pnl_usd: Mapped[float] = mapped_column(Float, default=0.0)
    realized_pnl_sol: Mapped[float] = mapped_column(Float, default=0.0)

    # Partial exits
    partial_exits: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("ix_src_pos_wallet_token", "wallet_id", "token_address"),
        Index("ix_src_pos_open", "wallet_id", "is_open"),
    )


class UserPosition(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """User's position created by copying a source wallet trade.

    THE REAL LEDGER. `PaperPosition` is the simulated one, and the two
    are kept apart on purpose — a P&L figure that silently mixes
    simulated fills with executed ones is worse than no figure. Every
    reader either asks for one or asks for both and labels them.

    Migration 0015 gave this table the columns `PaperPosition` already
    had (marks, SOL-denominated notional and fees, exit reason, source
    attribution, correlation id). Until then the table was structurally
    unable to describe a real copy trade, which is why it held zero rows
    while 17 paper positions existed.
    """

    __tablename__ = "user_positions"

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    #: Canonical id for the processing run that produced this position,
    #: matching every other record in the chain (G2-B Gate L).
    correlation_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True
    )
    decision_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("decisions.id", ondelete="CASCADE"), nullable=True,
    )
    source_position_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("source_wallet_positions.id"), nullable=True,
    )
    #: Which wallet actually paid for this. Nullable so rows predating
    #: migration 0015 stay legal; required for anything newly written.
    execution_wallet_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("execution_wallets.id"), nullable=True,
    )

    # ── Source attribution ──────────────────────────────────────────
    #
    # Which wallet's trade this mirrors, and which transaction of theirs.
    # Both are needed, not just the signature: a mirrored position copies
    # ONE source, so another tracked wallet selling the same token is not
    # this position's exit signal (the same rule paper enforces, P0-11).
    source_wallet_address: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True
    )
    source_signature: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )

    # ── Our own on-chain transactions ───────────────────────────────
    entry_signature: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )
    exit_signature: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )

    # Token
    token_address: Mapped[str] = mapped_column(String(64), nullable=False)
    token_symbol: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    # Position state
    is_open: Mapped[bool] = mapped_column(default=True)
    state: Mapped[ExecutionState] = mapped_column(
        Enum(ExecutionState, name="execution_state"),
        default=ExecutionState.DETECTED,
    )

    # Entry
    entry_price_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    entry_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    entry_amount: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    entry_value_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    entry_value_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    entry_time: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    entry_slippage_bps: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Exit
    exit_price_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    exit_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    exit_amount: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    exit_value_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    exit_time: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # P&L
    realized_pnl_usd: Mapped[float] = mapped_column(Float, default=0.0)
    realized_pnl_sol: Mapped[float] = mapped_column(Float, default=0.0)
    unrealized_pnl_usd: Mapped[float] = mapped_column(Float, default=0.0)
    return_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Execution analysis
    detection_latency_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    execution_latency_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    total_fees_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    execution_drag_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # ── SOL-denominated ledger (§14) ────────────────────────────────
    #
    # The execution ledger is SOL; USD is a separate mark-to-market view.
    # The original columns were USD-only, which made this table unable to
    # record what a Solana trade actually costs.
    quantity: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    notional_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    entry_fees_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    exit_fees_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    realized_pnl_sol_total: Mapped[Optional[float]] = mapped_column(
        Float, nullable=True
    )

    # ── Mark to market. UNKNOWN when unpriceable — never 0 (§66). ───
    mark_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    mark_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    unrealized_pnl_sol: Mapped[Optional[float]] = mapped_column(
        Float, nullable=True
    )
    #: How the mark was obtained, or why it is absent. Persisted so no
    #: consumer can mistake a missing price for a zero one.
    mark_quality: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    exit_reason: Mapped[Optional[str]] = mapped_column(String(48), nullable=True)
    hold_duration_seconds: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )

    # Trading mode
    is_paper: Mapped[bool] = mapped_column(default=True)

    # Partial exits
    partial_exits: Mapped[Optional[list]] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("ix_user_pos_user_open", "user_id", "is_open"),
        Index("ix_user_pos_token", "user_id", "token_address"),
        # ONE real position per source observation.
        #
        # The primary idempotency boundary is upstream —
        # `trade_intents.idempotency_key` is unique on
        # (wallet, signature, side), so a replayed observation cannot
        # even reach execution twice. This is the second line, at the
        # table that holds the money, because a duplicated position is
        # the failure the user would actually feel. Partial because
        # `source_signature` is NULL on rows predating 0015 and several
        # NULLs must stay legal.
        Index(
            "uq_user_pos_source_observation",
            "user_id", "source_wallet_address", "source_signature",
            unique=True,
            postgresql_where=text("source_signature IS NOT NULL"),
        ),
        Index("ix_user_pos_source_sig", "source_signature"),
    )


class PositionEvent(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Events in a position's lifecycle."""

    __tablename__ = "position_events"

    position_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("user_positions.id", ondelete="CASCADE"),
        nullable=False,
    )
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    state_before: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    state_after: Mapped[str] = mapped_column(String(32), nullable=False)
    details: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("ix_pos_events_position", "position_id", "created_at"),
    )


class TradeIntent(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A validated intent to trade — idempotency boundary for execution."""

    __tablename__ = "trade_intents"

    # Canonical id for the processing run that produced this record
    # (G2-B Gate L). Distinct from the Solana signature and from this
    # row's own primary key.
    correlation_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    decision_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("decisions.id", ondelete="CASCADE"),
        nullable=False,
    )
    position_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("user_positions.id"), nullable=True,
    )

    # Intent identity
    idempotency_key: Mapped[str] = mapped_column(String(256), unique=True, nullable=False)

    # What to do
    side: Mapped[str] = mapped_column(String(8), nullable=False)  # BUY/SELL
    token_address: Mapped[str] = mapped_column(String(64), nullable=False)
    amount_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    amount_token: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    max_slippage_bps: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # State
    state: Mapped[ExecutionState] = mapped_column(
        Enum(ExecutionState, name="execution_state", create_type=False),
        default=ExecutionState.APPROVED,
    )
    is_stale: Mapped[bool] = mapped_column(default=False)
    expires_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # ── Durable execution queue (migration 0016) ────────────────────
    #
    # WHY AN INTENT IS ALSO A QUEUE ROW.
    #
    # Paper execution is pure computation and happens inline, inside the
    # runner's TXN B, in under a millisecond. A REAL swap cannot: it is
    # a quote, a build, a signature, a simulation, a broadcast and up to
    # 90 seconds of confirmation polling. `inbox/runner.py` deliberately
    # keeps every network call OUTSIDE a transaction — holding one open
    # across a ~940 ms link is how a link turns into lock contention —
    # so live execution cannot run inline without breaking that rule and
    # pinning a Supabase connection for a minute and a half.
    #
    # So a LIVE intent is COMMITTED in state APPROVED and left for
    # `execution/worker.py`, which claims it with the same
    # generation-fenced lease the inbox uses. This also makes crash
    # recovery natural rather than special: a process that dies after
    # broadcasting leaves a durable row, and the outcome of the
    # signature it already sent can be established later instead of
    # guessed at.
    #
    # `execution_mode` records which executor OWNS this intent, decided
    # when it was created. Without it the worker would have to re-derive
    # the mode from current runtime state, and an intent approved under
    # PAPER could be picked up and really executed after someone flipped
    # a switch — the decision and the execution would be describing
    # different systems.
    execution_mode: Mapped[Optional[str]] = mapped_column(
        String(16), nullable=True
    )
    claimed_by: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    claimed_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: The fence token. Increments on every claim; every ownership-
    #: sensitive write carries `AND claim_generation = :generation`, so a
    #: worker whose lease expired mid-flight commits nothing.
    claim_generation: Mapped[int] = mapped_column(Integer, default=0)
    lease_expires_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    #: The transaction this intent BROADCAST, recorded before sending it
    #: (migration 0017).
    #:
    #: A Solana signature is the ed25519 signature over the transaction's
    #: message, and ed25519 is deterministic — so it is fully known once
    #: the transaction is SIGNED and before it is sent. That is what lets
    #: the order be sign -> commit the signature -> simulate -> send,
    #: and it is the whole reason a crash can no longer double-buy.
    #:
    #: NULL means nothing was ever broadcast for this intent, which is
    #: the only safe reading of an absent value: the reclaim branch below
    #: is allowed to retry NULL rows and is forbidden from touching rows
    #: that carry a signature.
    submitted_signature: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True
    )

    __table_args__ = (
        Index("ix_trade_intents_user", "user_id", "created_at"),
        Index("ix_trade_intents_state", "state"),
        # The claim query's access path: claimable live intents, oldest
        # first. Partial so it stays small — the vast majority of rows
        # are terminal and can never be claimed again.
        Index(
            "ix_trade_intents_claimable",
            "next_attempt_at",
            postgresql_where=text(
                "execution_mode = 'LIVE' "
                "AND state IN ('APPROVED', 'SUBMITTING', 'CONFIRMING')"
            ),
        ),
        # Recovery's access path: "which broadcast transactions are still
        # unresolved?" Partial because only intents that actually sent
        # something can ever appear in that answer.
        Index(
            "ix_trade_intents_submitted_signature",
            "submitted_signature",
            postgresql_where=text("submitted_signature IS NOT NULL"),
        ),
    )


class Execution(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Record of an attempted transaction execution.

    One row per ATTEMPT, not per intent. A submission that times out
    without a confirmation and is then retried produces two rows, which
    is the honest record: the first attempt's signature may still land,
    and an audit needs to be able to see both. `trade_intent_id` is what
    ties them together.
    """

    __tablename__ = "executions"

    #: Canonical id for the processing run (G2-B Gate L).
    correlation_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True
    )

    trade_intent_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("trade_intents.id", ondelete="CASCADE"),
        nullable=False,
    )
    position_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("user_positions.id"), nullable=True,
    )
    #: Which key signed. Recorded on the attempt rather than inferred
    #: from the position, because a failed attempt has no position and
    #: still needs to say which wallet it was made from.
    execution_wallet_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("execution_wallets.id"), nullable=True,
    )

    # ── How the swap was routed ─────────────────────────────────────
    #
    # Named and snapshotted rather than reconstructed later: a quote is
    # a point-in-time object and the route that produced a fill cannot
    # be re-derived once liquidity moves. Without this, "why did we get
    # this price?" is unanswerable.
    route: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    quote_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)
    priority_fee_lamports: Mapped[Optional[int]] = mapped_column(
        BigInteger, nullable=True
    )
    #: Which chain this attempt was made against. Stored per row so a
    #: devnet-verified history can never be read as mainnet evidence.
    network: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    #: How many times submission was retried inside this attempt.
    attempt_no: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Transaction
    transaction_signature: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    state: Mapped[ExecutionState] = mapped_column(
        Enum(ExecutionState, name="execution_state", create_type=False),
        default=ExecutionState.SUBMITTING,
    )

    # Result
    success: Mapped[Optional[bool]] = mapped_column(default=None, nullable=True)
    error_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    fee_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    slippage_bps: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    executed_price_usd: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    executed_amount: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # Timing
    submitted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    confirmed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    # Simulation result (pre-execution check)
    simulation_result: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("ix_executions_intent", "trade_intent_id"),
        Index("ix_executions_sig", "transaction_signature"),
    )


class PaperOrder(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A simulated order (§7). No key, no signing, no broadcast.

    Every monetary field names its unit (§14). The execution ledger is
    SOL-denominated; USD is a separate mark-to-market view.
    """

    __tablename__ = "paper_orders"

    # Canonical id for the processing run that produced this record
    # (G2-B Gate L). Distinct from the Solana signature and from this
    # row's own primary key.
    correlation_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    decision_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("decisions.id", ondelete="CASCADE"), nullable=True
    )
    trade_intent_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("trade_intents.id"), nullable=True
    )
    position_id: Mapped[Optional[uuid.UUID]] = mapped_column(
        UUID(as_uuid=True), ForeignKey("paper_positions.id"), nullable=True
    )

    # Idempotency: one order per (source signature, side) — a replayed
    # blockchain event must never create a second fill (§46, §67G).
    idempotency_key: Mapped[str] = mapped_column(String(256), unique=True, nullable=False)

    source_signature: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    source_wallet_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    token_address: Mapped[str] = mapped_column(String(64), nullable=False)
    token_symbol: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    side: Mapped[str] = mapped_column(String(8), nullable=False)  # BUY / SELL

    requested_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    observed_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    fill_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    quantity: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    notional_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    fees_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    slippage_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    price_quality: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
    status: Mapped[str] = mapped_column(String(24), default="FILLED")
    rejected_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    strategy_version: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    detection_latency_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    __table_args__ = (
        Index("ix_paper_orders_user_time", "user_id", "created_at"),
        Index("ix_paper_orders_token", "token_address"),
    )


class PaperPosition(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """A simulated position tracked to exit (§7, §34)."""

    __tablename__ = "paper_positions"

    # Canonical id for the processing run that produced this record
    # (G2-B Gate L). Distinct from the Solana signature and from this
    # row's own primary key.
    correlation_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    source_wallet_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    token_address: Mapped[str] = mapped_column(String(64), nullable=False)
    token_symbol: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    is_open: Mapped[bool] = mapped_column(default=True)

    entry_time: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    entry_price_sol: Mapped[float] = mapped_column(Float, nullable=False)
    quantity: Mapped[float] = mapped_column(Float, nullable=False)
    notional_sol: Mapped[float] = mapped_column(Float, nullable=False)
    entry_fees_sol: Mapped[float] = mapped_column(Float, default=0.0)

    exit_time: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    exit_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    exit_fees_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    exit_reason: Mapped[Optional[str]] = mapped_column(String(48), nullable=True)

    realized_pnl_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    return_pct: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    hold_duration_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    # Mark-to-market. UNKNOWN when no reliable price exists — never 0 (§66).
    mark_price_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    mark_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    unrealized_pnl_sol: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    mark_quality: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    strategy_version: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    wallet_score_at_entry: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    decision_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB, nullable=True)

    __table_args__ = (
        Index("ix_paper_pos_user_open", "user_id", "is_open"),
        Index("ix_paper_pos_token", "token_address", "is_open"),
    )
