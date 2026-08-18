"""End-to-end event tracing (G2-B Gates I and L).

One source event gets one canonical `correlation_id` at the moment it is
received, and that id is written onto every record the event produces.
Stage boundaries are stamped with real `time.perf_counter()` readings as
they happen — never derived by subtracting one total from another.

Why a dedicated trace row rather than columns on each table: the fifteen
stage timestamps describe the PROCESSING of an event, not the domain
object. Putting them on Signal would leave Decision unable to answer
"when did risk start", and putting them on all six tables would store the
same fifteen values six times.

Identifiers are deliberately distinct and must not be conflated:

- `correlation_id` — this processing run of this event
- `source_signature` — the Solana transaction, assigned by the chain
- `wallet_id`, `decision_id`, `order_id` — domain object identities

Two events with the same signature (a replay) get different correlation
ids, because they are two processing runs.
"""

from __future__ import annotations

import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field, asdict
from datetime import datetime, timezone
from typing import Optional, Dict, List, Any

# The stages, in pipeline order. A stage that does not run stays null —
# never zero, because "did not happen" and "took no time" differ.
#: `risk` is recorded but NOT independently measured — see the note it
#: carries. `persist` covers raw transaction evidence only; the trace row
#: is written after the measured pipeline ends.
STAGES = (
    "fetch",
    "parse",
    "decision",
    "risk",
    "funding",
    "execution",
    "persist",
)


# The three provenance categories. Their meanings are fixed:
#
# - REAL_EXTERNAL — arrived from the chain via the live listener. ONLY the
#   real ingestion boundary may apply this label, and it does so
#   explicitly. It is never inferred from wallet type, address shape,
#   signature or any downstream logic, because an inference that can be
#   satisfied by a fixture would let a fixture masquerade as proof the
#   live path works (Gate H).
# - FIXTURE — constructed by a test.
# - INJECTED — pushed in through an entry point by hand or by a tool.
#
# UNKNOWN is the absence of a label, not a fourth category. An event that
# reaches the pipeline unlabelled is a defect in whatever produced it.
EVENT_SOURCE_REAL_EXTERNAL = "REAL_EXTERNAL"
EVENT_SOURCE_FIXTURE = "FIXTURE"
EVENT_SOURCE_INJECTED = "INJECTED"
EVENT_SOURCE_UNKNOWN = "UNKNOWN"


def new_correlation_id() -> str:
    """Mint the canonical id for one processing run of one event."""
    return str(uuid.uuid4())


@dataclass
class StageTiming:
    started_at: Optional[datetime] = None
    completed_at: Optional[datetime] = None
    #: Measured with a monotonic clock, immune to wall-clock adjustment.
    duration_ms: Optional[float] = None
    #: NOT_REACHED / RUNNING / COMPLETED / FAILED / SKIPPED /
    #: COMBINED_WITH_DECISION. The last means the duration shown is
    #: borrowed from another stage and is not an independent measurement.
    status: str = "NOT_REACHED"
    note: Optional[str] = None

    @property
    def independently_measured(self) -> bool:
        """False when the duration is borrowed from another stage."""
        return self.status in ("COMPLETED", "FAILED")

    def as_dict(self) -> dict:
        return {
            "independently_measured": self.independently_measured,
            "started_at": self.started_at.isoformat() if self.started_at else None,
            "completed_at": (
                self.completed_at.isoformat() if self.completed_at else None
            ),
            "duration_ms": self.duration_ms,
            "status": self.status,
            "note": self.note,
        }


@dataclass
class EventTrace:
    """Everything measured about one event's journey through the pipeline."""

    correlation_id: str
    source_signature: Optional[str] = None
    wallet_address: Optional[str] = None
    event_received_at: Optional[datetime] = None
    finished_at: Optional[datetime] = None
    stages: Dict[str, StageTiming] = field(default_factory=dict)
    outcome_stage: Optional[str] = None
    #: FIXTURE / INJECTED / REAL_EXTERNAL — an injected event must never be
    #: countable as proof the live path works (G2-B Gate H).
    event_source: str = "UNKNOWN"

    #: Two clock domains, kept strictly separate. Wall clock answers
    #: "when did this happen" for chronology and display; the monotonic
    #: clock answers "how long did it take". Durations are NEVER computed
    #: across the two — a wall-clock total minus monotonic stage durations
    #: mixes domains and is wrong even when the numbers look plausible.
    _monotonic_start: Optional[float] = None
    _monotonic_end: Optional[float] = None

    def __post_init__(self):
        for name in STAGES:
            self.stages.setdefault(name, StageTiming())

    # ── Measurement ─────────────────────────────────────────────────
    def begin(self, event_source: str = "UNKNOWN") -> "EventTrace":
        self.event_received_at = datetime.now(timezone.utc)
        self._monotonic_start = time.perf_counter()
        self.event_source = event_source
        return self

    @contextmanager
    def stage(self, name: str):
        """Time one stage with a monotonic clock.

        Records the failure too: a stage that raised took real time and
        that time is part of the latency picture.
        """
        if name not in self.stages:
            self.stages[name] = StageTiming()
        st = self.stages[name]
        st.started_at = datetime.now(timezone.utc)
        t0 = time.perf_counter()
        st.status = "RUNNING"
        try:
            yield st
        except Exception as exc:
            st.completed_at = datetime.now(timezone.utc)
            st.duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            st.status = "FAILED"
            st.note = f"{type(exc).__name__}: {exc}"[:400]
            raise
        else:
            st.completed_at = datetime.now(timezone.utc)
            st.duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
            st.status = "COMPLETED"

    def skip(self, name: str, reason: str) -> None:
        """Mark a stage as deliberately not run, with the reason."""
        st = self.stages.setdefault(name, StageTiming())
        st.status = "SKIPPED"
        st.note = reason

    def finish(self, outcome_stage: Optional[str] = None) -> "EventTrace":
        self.finished_at = datetime.now(timezone.utc)
        self._monotonic_end = time.perf_counter()
        self.outcome_stage = outcome_stage
        return self

    @property
    def end_to_end_ms(self) -> Optional[float]:
        """Total duration, MONOTONIC domain.

        Same clock as the stage durations, so `unaccounted_ms` is a valid
        subtraction. Before an explicit finish() this reads the clock live
        so an in-flight trace can still be inspected.
        """
        if self._monotonic_start is None:
            return None
        end = self._monotonic_end
        if end is None:
            end = time.perf_counter()
        return round((end - self._monotonic_start) * 1000.0, 3)

    def measured_total_ms(self) -> Optional[float]:
        """Alias of `end_to_end_ms`. Monotonic, never wall clock."""
        return self.end_to_end_ms

    def wall_clock_span_ms(self) -> Optional[float]:
        """Wall-clock span, for chronology only.

        Kept separate and never used in duration arithmetic: NTP steps and
        clock adjustments can move it in ways the monotonic clock cannot.
        Reporting both makes a divergence visible instead of silent.
        """
        if not (self.event_received_at and self.finished_at):
            return None
        return round(
            (self.finished_at - self.event_received_at).total_seconds() * 1000.0, 3
        )

    def unaccounted_ms(self) -> Optional[float]:
        """Time inside the run that no stage claimed.

        This is how orchestration overhead and un-instrumented waits become
        visible instead of being silently attributed to a stage.
        """
        # Monotonic total minus monotonic stage durations — one domain.
        total = self.end_to_end_ms
        if total is None:
            return None
        # Only INDEPENDENTLY measured stages are subtracted. `risk` borrows
        # decision's duration, so counting it would double-subtract that
        # time and understate the residual.
        claimed = sum(
            s.duration_ms or 0.0
            for s in self.stages.values()
            if s.independently_measured
        )
        return round(total - claimed, 3)

    def as_dict(self) -> dict:
        return {
            "correlation_id": self.correlation_id,
            "source_signature": self.source_signature,
            "wallet_address": self.wallet_address,
            "event_source": self.event_source,
            "event_received_at": (
                self.event_received_at.isoformat()
                if self.event_received_at else None
            ),
            "finished_at": (
                self.finished_at.isoformat() if self.finished_at else None
            ),
            "outcome_stage": self.outcome_stage,
            "stages": {k: v.as_dict() for k, v in self.stages.items()},
            "end_to_end_ms": self.end_to_end_ms,
            "wall_clock_span_ms": self.wall_clock_span_ms(),
            "unaccounted_ms": self.unaccounted_ms(),
            "clock_model": {
                "durations": "MONOTONIC",
                "timestamps": "WALL_CLOCK",
                "note": (
                    "Durations and timestamps come from different clocks "
                    "and are never mixed in arithmetic."
                ),
            },
        }

    def to_row(self) -> dict:
        """Flatten to the persisted column layout."""
        row: Dict[str, Any] = {
            "correlation_id": self.correlation_id,
            "source_signature": self.source_signature,
            "wallet_address": self.wallet_address,
            "event_source": self.event_source,
            "event_received_at": self.event_received_at,
            "finished_at": self.finished_at,
            "outcome_stage": self.outcome_stage,
            "end_to_end_ms": self.end_to_end_ms,
            "wall_clock_span_ms": self.wall_clock_span_ms(),
            "unaccounted_ms": self.unaccounted_ms(),
            # NOTE: only persisted COLUMNS belong here. Descriptive fields
            # such as clock_model are part of as_dict()/the API response,
            # not the row — an extra key makes the insert fail to compile.
        }
        for name in STAGES:
            st = self.stages.get(name) or StageTiming()
            row[f"{name}_started_at"] = st.started_at
            row[f"{name}_completed_at"] = st.completed_at
            row[f"{name}_ms"] = st.duration_ms
            row[f"{name}_status"] = st.status
            row[f"{name}_note"] = st.note
        return row


def percentiles(values: List[float]) -> dict:
    """p50/p95/p99 with an explicit refusal below a usable sample.

    Percentiles from three observations are arithmetic, not statistics, so
    the count and a warning travel with every result.
    """
    clean = sorted(v for v in values if v is not None)
    if not clean:
        return {
            "observations": 0,
            "p50": None, "p95": None, "p99": None,
            "mean": None, "max": None,
            "data_available": False,
            "unavailable_reason": "No measured observations for this stage.",
        }

    def pct(p: float) -> float:
        if len(clean) == 1:
            return round(clean[0], 3)
        idx = (len(clean) - 1) * (p / 100.0)
        lo, hi = int(idx), min(int(idx) + 1, len(clean) - 1)
        frac = idx - lo
        return round(clean[lo] * (1 - frac) + clean[hi] * frac, 3)

    return {
        "observations": len(clean),
        "p50": pct(50), "p95": pct(95), "p99": pct(99),
        "mean": round(sum(clean) / len(clean), 3),
        "max": round(max(clean), 3),
        "data_available": True,
        "sample_warning": (
            f"Only {len(clean)} observation(s) — percentiles are indicative, "
            f"not stable."
            if len(clean) < 20 else None
        ),
    }
