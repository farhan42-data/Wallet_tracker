"""Correlation ids and per-stage latency (G2-B Gates L and I).

Before this, `latency_analytics` reported nulls for every stage except
detection, because no stage boundary was ever recorded — the only real
numbers came from two coarse fields. And nothing carried an id through the
pipeline, so an operator could not ask "what did this event do".
"""

from __future__ import annotations

import time
import uuid

import pytest

from app.services.observability.trace import (
    STAGES, EventTrace, StageTiming, new_correlation_id, percentiles,
)


def trace(**kw) -> EventTrace:
    return EventTrace(
        correlation_id=new_correlation_id(),
        source_signature=kw.get("signature", "sig-1"),
        wallet_address=kw.get("wallet", "W1"),
    ).begin(event_source=kw.get("event_source", "FIXTURE"))


# ── Gate L: identity ─────────────────────────────────────────────────
class TestCorrelationIdentity:
    def test_each_run_gets_a_unique_id(self):
        ids = {new_correlation_id() for _ in range(1000)}
        assert len(ids) == 1000

    def test_two_events_cannot_share_an_id(self):
        """The required adversarial case."""
        a, b = trace(signature="sigA"), trace(signature="sigB")
        assert a.correlation_id != b.correlation_id

    def test_replaying_one_signature_yields_two_distinct_runs(self):
        """A replay is a second processing run, not the same one."""
        a = trace(signature="same-sig")
        b = trace(signature="same-sig")
        assert a.source_signature == b.source_signature
        assert a.correlation_id != b.correlation_id, (
            "the correlation id was derived from the signature"
        )

    def test_signature_remains_separately_identifiable(self):
        t = trace(signature="abc123")
        assert t.source_signature == "abc123"
        assert t.correlation_id != "abc123"

    def test_identifiers_are_not_conflated(self):
        t = trace()
        d = t.as_dict()
        assert d["correlation_id"] != d["source_signature"]
        assert d["correlation_id"] != d["wallet_address"]

    def test_id_is_a_valid_uuid(self):
        uuid.UUID(new_correlation_id())

    def test_supplied_id_is_honoured(self):
        """An upstream producer may already have minted one."""
        given = new_correlation_id()
        t = EventTrace(correlation_id=given).begin()
        assert t.correlation_id == given


# ── Gate I: real measurement ─────────────────────────────────────────
class TestStageMeasurement:
    def test_stage_records_real_elapsed_time(self):
        t = trace()
        with t.stage("fetch"):
            time.sleep(0.02)
        st = t.stages["fetch"]
        assert st.status == "COMPLETED"
        assert st.duration_ms >= 15, "measured duration is implausibly small"
        assert st.started_at is not None and st.completed_at is not None

    def test_unrun_stage_is_null_not_zero(self):
        """A stage that did not happen took no measurable time — not 0ms."""
        t = trace()
        with t.stage("fetch"):
            pass
        st = t.stages["risk"]
        assert st.duration_ms is None
        assert st.status == "NOT_REACHED"

    def test_skipped_stage_records_its_reason(self):
        t = trace()
        t.skip("execution", "Decision was SKIP, so nothing executed.")
        assert t.stages["execution"].status == "SKIPPED"
        assert t.stages["execution"].note

    def test_failed_stage_still_records_the_time_it_took(self):
        t = trace()
        with pytest.raises(ValueError):
            with t.stage("parse"):
                time.sleep(0.01)
                raise ValueError("bad payload")
        st = t.stages["parse"]
        assert st.status == "FAILED"
        assert st.duration_ms >= 5
        assert "ValueError" in st.note

    def test_stage_timings_are_independent(self):
        t = trace()
        with t.stage("fetch"):
            time.sleep(0.02)
        with t.stage("decision"):
            pass
        assert t.stages["fetch"].duration_ms > t.stages["decision"].duration_ms

    def test_end_to_end_is_measured_not_summed(self):
        """Total is wall time, not the sum of stages."""
        t = trace()
        with t.stage("fetch"):
            time.sleep(0.01)
        time.sleep(0.02)  # orchestration time no stage claims
        t.finish("persisted")
        total = t.measured_total_ms()
        claimed = sum(s.duration_ms or 0 for s in t.stages.values())
        assert total > claimed, "total equals the stage sum — it was derived"

    def test_unaccounted_time_is_surfaced(self):
        t = trace()
        with t.stage("fetch"):
            time.sleep(0.005)
        time.sleep(0.02)
        t.finish("persisted")
        assert t.unaccounted_ms() > 10

    def test_every_stage_is_present_in_the_row(self):
        t = trace().finish("persisted")
        row = t.to_row()
        for name in STAGES:
            for suffix in ("_started_at", "_completed_at", "_ms", "_status"):
                assert f"{name}{suffix}" in row

    def test_row_carries_both_identifiers(self):
        row = trace(signature="sigX").finish("x").to_row()
        assert row["correlation_id"]
        assert row["source_signature"] == "sigX"

    def test_event_source_is_recorded(self):
        """FIXTURE/INJECTED must never be mistaken for REAL_EXTERNAL."""
        assert trace(event_source="FIXTURE").to_row()["event_source"] == "FIXTURE"
        assert trace(
            event_source="REAL_EXTERNAL"
        ).to_row()["event_source"] == "REAL_EXTERNAL"


# ── Percentiles ──────────────────────────────────────────────────────
class TestPercentiles:
    def test_empty_is_unavailable_not_zero(self):
        p = percentiles([])
        assert p["p50"] is None and p["p95"] is None and p["p99"] is None
        assert p["data_available"] is False
        assert p["observations"] == 0

    def test_single_observation_is_reported_with_a_warning(self):
        p = percentiles([12.0])
        assert p["p50"] == 12.0
        assert p["observations"] == 1
        assert p["sample_warning"]

    def test_percentiles_are_ordered(self):
        p = percentiles([float(i) for i in range(1, 101)])
        assert p["p50"] <= p["p95"] <= p["p99"] <= p["max"]

    def test_large_sample_drops_the_warning(self):
        p = percentiles([float(i) for i in range(50)])
        assert p["sample_warning"] is None

    def test_nulls_are_ignored_not_counted_as_zero(self):
        p = percentiles([10.0, None, 20.0])
        assert p["observations"] == 2
        assert p["mean"] == 15.0


# ── Wiring ───────────────────────────────────────────────────────────
class TestPipelineWiring:
    def test_pipeline_mints_and_propagates_the_id(self):
        import inspect
        from app.services.pipeline import live

        src = inspect.getsource(live._handle_wallet_event_inner)
        assert "new_correlation_id" in src
        assert "trace.correlation_id" in src

    def test_persistence_helpers_accept_the_id(self):
        import inspect
        from app.services.strategy import persistence

        for fn in ("persist_decision", "persist_risk_event",
                   "persist_trade_intent"):
            sig = inspect.signature(getattr(persistence, fn))
            assert "correlation_id" in sig.parameters, fn

    def test_records_carry_the_column(self):
        from app.models.decision import Decision, RiskEvent, Signal
        from app.models.position import PaperOrder, PaperPosition, TradeIntent

        for model in (Signal, Decision, RiskEvent, TradeIntent, PaperOrder,
                      PaperPosition):
            assert "correlation_id" in model.__table__.columns, model.__name__

    def test_trace_is_persisted_on_every_exit_path(self):
        import inspect
        from app.services.pipeline import live

        src = inspect.getsource(live.handle_wallet_event)
        assert "finally:" in src
        assert "_persist_trace" in src

    def test_tracing_failure_cannot_fail_an_event(self):
        import inspect
        from app.services.pipeline import live

        src = inspect.getsource(live._persist_trace)
        assert "except Exception" in src

    def test_latency_analytics_reads_real_traces(self):
        import inspect
        from app.services.analytics import service

        src = inspect.getsource(service.latency_analytics)
        assert "PipelineTrace" in src
        assert "MONOTONIC_CLOCK_AT_STAGE_BOUNDARIES" in src

    def test_configured_latency_is_labelled_as_an_assumption(self):
        import inspect
        from app.services.analytics import service

        src = inspect.getsource(service.latency_analytics)
        assert "configured_assumption" in src
        assert "not a measurement" in src


# ── Item 3/4: honest stage semantics ─────────────────────────────────
class TestStageSemantics:
    def test_risk_is_marked_combined_not_independently_measured(self):
        st = StageTiming(status="COMBINED_WITH_DECISION", duration_ms=0.4)
        assert st.independently_measured is False

    def test_completed_stage_is_independently_measured(self):
        assert StageTiming(status="COMPLETED", duration_ms=1.0).independently_measured

    def test_borrowed_duration_is_not_subtracted_from_unaccounted(self):
        """Counting a borrowed duration would understate the residual."""
        t = trace()
        with t.stage("decision"):
            time.sleep(0.01)
        # Mirror what the pipeline does for risk.
        t.stages["risk"].duration_ms = t.stages["decision"].duration_ms
        t.stages["risk"].status = "COMBINED_WITH_DECISION"
        time.sleep(0.02)
        t.finish("decision")

        claimed_independent = sum(
            s.duration_ms or 0 for s in t.stages.values()
            if s.independently_measured
        )
        assert t.unaccounted_ms() == pytest.approx(
            t.measured_total_ms() - claimed_independent, abs=1e-6
        )

    def test_pipeline_marks_risk_as_combined(self):
        import inspect
        from app.services.pipeline import live

        src = inspect.getsource(live._handle_source_buy)
        assert "COMBINED_WITH_DECISION" in src
        assert "not measurable without changing" in src

    def test_analytics_does_not_present_risk_as_independent(self):
        import inspect
        from app.services.analytics import service

        src = inspect.getsource(service.latency_analytics)
        assert "COMBINED_WITH_DECISION" in src
        assert '"independently_measured"' in src

    def test_persist_scope_is_documented(self):
        import inspect
        from app.services.analytics import service

        src = inspect.getsource(service.latency_analytics)
        assert "RAW_TRANSACTION_EVIDENCE_ONLY" in src


# ── Item 8: traces persist on every outcome ──────────────────────────
class TestFailurePathCoverage:
    @pytest.mark.parametrize("outcome", [
        "persisted", "duplicate", "skipped", "no_signal", "decision",
        "risk_rejected", "no_trade", "no_execution", "paper_filled", "paper_rejected",
        "rejected", "error",
    ])
    def test_trace_is_finishable_for_every_outcome(self, outcome):
        t = trace().finish(outcome)
        row = t.to_row()
        assert row["outcome_stage"] == outcome
        assert row["correlation_id"]
        assert row["event_received_at"] is not None

    def test_provider_returning_nothing_still_yields_a_trace(self):
        t = trace()
        with t.stage("fetch"):
            pass
        t.skip("parse", "Provider returned no transaction detail.")
        t.finish("skipped")
        row = t.to_row()
        assert row["fetch_status"] == "COMPLETED"
        assert row["parse_status"] == "SKIPPED"
        assert row["parse_ms"] is None

    def test_parser_failure_is_recorded_with_its_duration(self):
        t = trace()
        with pytest.raises(RuntimeError):
            with t.stage("parse"):
                raise RuntimeError("malformed")
        t.finish("error")
        row = t.to_row()
        assert row["parse_status"] == "FAILED"
        assert row["parse_ms"] is not None

    def test_unexpected_exception_leaves_a_usable_trace(self):
        t = trace()
        with pytest.raises(KeyError):
            with t.stage("decision"):
                raise KeyError("boom")
        t.finish("error")
        assert t.to_row()["outcome_stage"] == "error"

    def test_duplicate_event_trace_has_no_downstream_stages(self):
        t = trace().finish("duplicate")
        row = t.to_row()
        for stage in ("decision", "risk", "funding", "execution"):
            assert row[f"{stage}_ms"] is None

    def test_tracing_is_wrapped_so_it_cannot_fail_the_pipeline(self):
        import inspect
        from app.services.pipeline import live

        outer = inspect.getsource(live.handle_wallet_event)
        assert "finally:" in outer
        persist = inspect.getsource(live._persist_trace)
        assert "except Exception" in persist
        assert "raise" not in persist.split("except Exception")[1]
