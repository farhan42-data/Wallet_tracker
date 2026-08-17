"""Pipeline trace storage (G2-B Gates I and L).

One row per processing run of one source event, keyed by the canonical
`correlation_id`. The fifteen stage timestamps describe the PROCESSING of
an event rather than any domain object, which is why they live here
instead of being duplicated across Signal, Decision, TradeIntent,
PaperOrder and PaperPosition.

Those tables each carry the `correlation_id` so a trace can be joined back
to what it produced.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Optional

from sqlalchemy import DateTime, Float, Index, String
from sqlalchemy.orm import Mapped, mapped_column

from app.models.base import Base, TimestampMixin, UUIDPrimaryKeyMixin


class PipelineTrace(Base, UUIDPrimaryKeyMixin, TimestampMixin):
    """Measured timings for one event's journey through the pipeline."""

    __tablename__ = "pipeline_traces"

    #: The canonical id for this processing run. Unique: one run, one row.
    correlation_id: Mapped[str] = mapped_column(
        String(64), nullable=False, unique=True, index=True
    )
    #: The Solana transaction. NOT the correlation id — a replay of the
    #: same signature is a different processing run.
    source_signature: Mapped[Optional[str]] = mapped_column(
        String(128), nullable=True, index=True
    )
    wallet_address: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    #: FIXTURE / INJECTED / REAL_EXTERNAL. An injected event must never be
    #: counted as proof the live path works (Gate H).
    event_source: Mapped[str] = mapped_column(
        String(24), nullable=False, default="UNKNOWN"
    )

    event_received_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    finished_at: Mapped[Optional[datetime]] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    outcome_stage: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)

    #: MONOTONIC duration — same clock as the stage durations, so
    #: unaccounted_ms is a valid subtraction.
    end_to_end_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    #: WALL-CLOCK span, for chronology only. Never used in arithmetic.
    wall_clock_span_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    #: Time inside the run that no stage claimed — orchestration overhead
    #: made visible rather than silently attributed to a stage.
    unaccounted_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)

    # ── Per-stage timings. NULL means the stage did not run. ─────────
    # Status columns are 32 chars: COMBINED_WITH_DECISION is 22 and
    # overflowed the original 16-char definition (migration 0006).
    fetch_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    fetch_completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    fetch_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    fetch_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    fetch_note: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)

    parse_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    parse_completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    parse_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    parse_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    parse_note: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)

    decision_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    decision_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    decision_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    decision_note: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)

    risk_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    risk_completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    risk_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    risk_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    risk_note: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)

    funding_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    funding_completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    funding_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    funding_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    funding_note: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)

    execution_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    execution_completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    execution_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    execution_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    execution_note: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)

    persist_started_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    persist_completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    persist_ms: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    persist_status: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    persist_note: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)

    __table_args__ = (
        Index("ix_pipeline_traces_received", "event_received_at"),
        Index("ix_pipeline_traces_signature", "source_signature"),
    )
