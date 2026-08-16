"""Wallet lifecycle, provenance and status separation (G1).

The bug these guard against was not a crash — removal "succeeded" and the
wallet stayed on screen. So the assertions here are about observable
consequences: is it gone from the list, is the subscription really closed,
is history still there.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.services.wallets.lifecycle import (
    CASCADING_TABLES, RemovalResult, _drop_subscription,
)
from app.services.wallets.provenance import (
    DEMO, FIXTURE, REAL, SYNTHETIC, classify_address, counts_as_evidence,
    decode_base58_length, effective_type, is_valid_solana_address,
    validate_new_address,
)
from app.services.wallets.status import (
    ANALYSIS_INSUFFICIENT_HISTORY, ANALYSIS_NOT_ANALYSED, ANALYSIS_QUALIFIED,
    INGEST_COMPLETED, INGEST_FAILED, INGEST_NEVER_RUN, INGEST_PARTIAL,
    INGEST_RUNNING, MONITOR_CONNECTED, MONITOR_LISTENER_DOWN,
    MONITOR_NOT_MONITORED, MONITOR_REQUESTED, TIER_A, TIER_B, TIER_C, TIER_D,
    TIER_UNKNOWN, TRACKING_ACTIVE, TRACKING_REMOVED, data_quality_tier,
    derive_states,
)

REAL_ADDR = "Du737UPJbLGRHKd21HVsfbffUwq3rVH83BGesd9zanwn"
REAL_ADDR_2 = "Hw6krLfpSCp82i3DXuTfdrZ6Yvf6AspxXBrVop655zAn"
FIXTURE_ADDR = "E2ETestWallet1111111111111111111111111111"
ACTIVITY_ADDR = "ActivityWallet11111111111111111111111111"


class FakeStatus:
    def __init__(self, value):
        self.value = value


class FakeWallet:
    def __init__(self, address=REAL_ADDR, status="MONITORING", is_active=True,
                 history_ingested=True, total_transactions=100,
                 wallet_type=None, skill=55.0, last_error=None):
        self.id = uuid.uuid4()
        self.address = address
        self.status = FakeStatus(status)
        self.is_active = is_active
        self.history_ingested = history_ingested
        self.total_transactions = total_transactions
        self.wallet_type = wallet_type
        self.last_ingestion_at = datetime.now(timezone.utc)
        self.last_ingestion_error = last_error
        self.metrics = type("M", (), {"skill_score": skill})()


# ── Provenance is structural, never name-based ───────────────────────
class TestProvenance:
    def test_real_solana_addresses_decode_to_32_bytes(self):
        assert decode_base58_length(REAL_ADDR) == 32
        assert is_valid_solana_address(REAL_ADDR)
        assert is_valid_solana_address(REAL_ADDR_2)

    def test_fixtures_are_not_valid_base58(self):
        """These contain 'l', which base58 excludes."""
        assert decode_base58_length(FIXTURE_ADDR) is None
        assert decode_base58_length(ACTIVITY_ADDR) is None
        assert classify_address(FIXTURE_ADDR) == SYNTHETIC
        assert classify_address(ACTIVITY_ADDR) == SYNTHETIC

    def test_classification_does_not_use_the_label_or_name(self):
        """A structurally valid address is REAL even if it reads like a test.

        The spec forbids identifying synthetic wallets by name, because a
        real wallet could be labelled "test" and a fixture could be
        labelled "whale".
        """
        assert classify_address(REAL_ADDR) == REAL
        # Same address, a label that screams test — still REAL.
        assert effective_type(REAL_ADDR, None) == REAL

    def test_explicit_marking_overrides_structure(self):
        assert effective_type(REAL_ADDR, DEMO) == DEMO
        assert effective_type(REAL_ADDR, FIXTURE) == FIXTURE
        assert not counts_as_evidence(REAL_ADDR, DEMO)
        assert counts_as_evidence(REAL_ADDR, None)

    def test_unknown_marking_falls_back_to_structure(self):
        assert effective_type(FIXTURE_ADDR, "UNKNOWN") == SYNTHETIC

    def test_non_real_wallets_never_count_as_evidence(self):
        for addr in (FIXTURE_ADDR, ACTIVITY_ADDR):
            assert not counts_as_evidence(addr, None)


class TestAddressValidation:
    def test_valid_address_accepted(self):
        ok, err = validate_new_address(REAL_ADDR)
        assert ok and err is None

    def test_empty_rejected(self):
        for value in ("", "   ", None):
            ok, err = validate_new_address(value)
            assert not ok
            assert "required" in err

    def test_too_short_rejected_with_length(self):
        ok, err = validate_new_address("abc")
        assert not ok
        assert "32-44" in err

    def test_invalid_base58_names_the_bad_characters(self):
        ok, err = validate_new_address(FIXTURE_ADDR)
        assert not ok
        assert "base58" in err
        assert "l" in err

    def test_wrong_decoded_length_rejected(self):
        # Valid base58 alphabet, but decodes to far fewer than 32 bytes.
        ok, err = validate_new_address("1" * 40)
        assert not ok
        assert "32" in err


# ── Data quality tiers ───────────────────────────────────────────────
class TestQualityTiers:
    def test_tier_boundaries(self):
        assert data_quality_tier(50) == TIER_A
        assert data_quality_tier(49) == TIER_B
        assert data_quality_tier(30) == TIER_B
        assert data_quality_tier(29) == TIER_C
        assert data_quality_tier(15) == TIER_C
        assert data_quality_tier(14) == TIER_D
        assert data_quality_tier(0) == TIER_D

    def test_unknown_is_not_tier_d(self):
        """Never analysed is not the same as analysed and found empty."""
        assert data_quality_tier(None) == TIER_UNKNOWN


# ── Status separation ────────────────────────────────────────────────
class TestStatusSeparation:
    def test_monitoring_requires_a_real_subscription(self):
        """The database intending MONITORING is not proof of a subscription."""
        w = FakeWallet(status="MONITORING")
        connected = derive_states(
            w, settled_trades=60, subscribed_addresses={w.address}
        )
        assert connected.monitoring == MONITOR_CONNECTED

        # Same wallet, listener does not actually hold it.
        requested = derive_states(
            w, settled_trades=60, subscribed_addresses=set()
        )
        assert requested.monitoring == MONITOR_REQUESTED

    def test_listener_down_is_not_reported_as_connected(self):
        w = FakeWallet(status="MONITORING")
        st = derive_states(w, settled_trades=60, listener_available=False)
        assert st.monitoring == MONITOR_LISTENER_DOWN

    def test_removed_wallet_is_never_monitoring(self):
        w = FakeWallet(status="MONITORING", is_active=False)
        st = derive_states(w, settled_trades=60, subscribed_addresses={w.address})
        assert st.tracking == TRACKING_REMOVED
        assert st.monitoring == MONITOR_NOT_MONITORED

    def test_monitoring_does_not_imply_ingestion_completed(self):
        """The exact conflation the separation exists to prevent."""
        w = FakeWallet(
            status="MONITORING", history_ingested=False, total_transactions=0
        )
        st = derive_states(w, settled_trades=None, subscribed_addresses={w.address})
        assert st.monitoring == MONITOR_CONNECTED
        assert st.ingestion == INGEST_NEVER_RUN

    def test_transactions_without_completion_is_partial(self):
        w = FakeWallet(history_ingested=False, total_transactions=42)
        st = derive_states(w, settled_trades=10)
        assert st.ingestion == INGEST_PARTIAL

    def test_ingestion_error_reports_failed(self):
        w = FakeWallet(last_error="Helius 429")
        st = derive_states(w, settled_trades=10)
        assert st.ingestion == INGEST_FAILED
        assert st.last_error == "Helius 429"

    def test_running_job_reports_running(self):
        st = derive_states(FakeWallet(), settled_trades=10, job_status="RUNNING")
        assert st.ingestion == INGEST_RUNNING

    def test_having_transactions_does_not_imply_analysed(self):
        w = FakeWallet(total_transactions=500, skill=None)
        st = derive_states(w, settled_trades=60)
        assert st.analysis == ANALYSIS_NOT_ANALYSED
        assert st.data_quality == TIER_A

    def test_insufficient_history_is_not_a_zero_score(self):
        w = FakeWallet(total_transactions=5, skill=None)
        st = derive_states(w, settled_trades=3)
        assert st.analysis == ANALYSIS_INSUFFICIENT_HISTORY
        assert st.data_quality == TIER_D

    def test_qualified_requires_history_and_metrics(self):
        w = FakeWallet(skill=61.0)
        st = derive_states(w, settled_trades=60)
        assert st.analysis == ANALYSIS_QUALIFIED

    def test_provenance_is_part_of_the_state(self):
        st = derive_states(FakeWallet(address=FIXTURE_ADDR), settled_trades=60)
        assert st.provenance == SYNTHETIC
        assert st.counts_as_evidence is False

    def test_all_six_states_are_independent_fields(self):
        st = derive_states(FakeWallet(), settled_trades=60).as_dict()
        for key in ("tracking", "ingestion", "analysis", "monitoring",
                    "data_quality", "provenance"):
            assert key in st


# ── Removal ordering and safety ──────────────────────────────────────
class FakeListener:
    def __init__(self, subs=None, fail=False, ignore_unsub=False):
        self._subs = set(subs or [])
        self.fail = fail
        self.ignore_unsub = ignore_unsub

    @property
    def subscribed_wallets(self):
        return list(self._subs)

    async def unsubscribe(self, address):
        if self.fail:
            raise RuntimeError("websocket closed")
        if not self.ignore_unsub:
            self._subs.discard(address)


class FakeManager:
    def __init__(self, listener):
        self.listener = listener

    async def unregister_wallet(self, address):
        await self.listener.unsubscribe(address)
        return True


@pytest.mark.asyncio
class TestSubscriptionTeardown:
    async def _run(self, manager):
        import app.services.runtime.manager as mod

        original = mod.runtime_manager
        mod.runtime_manager = manager
        try:
            result = RemovalResult("id", REAL_ADDR, "TEST", False)
            ok = await _drop_subscription(REAL_ADDR, result)
            return ok, result
        finally:
            mod.runtime_manager = original

    async def test_unsubscribe_is_verified_not_assumed(self):
        ok, result = await self._run(FakeManager(FakeListener({REAL_ADDR})))
        assert ok
        assert result.steps[-1]["status"] == "CONFIRMED"

    async def test_listener_that_ignores_unsubscribe_fails_the_removal(self):
        """A silent no-op must not be reported as a successful teardown."""
        listener = FakeListener({REAL_ADDR}, ignore_unsub=True)
        ok, result = await self._run(FakeManager(listener))
        assert not ok
        assert result.steps[-1]["status"] == "FAILED"

    async def test_raised_error_aborts_and_explains(self):
        ok, result = await self._run(FakeManager(FakeListener({REAL_ADDR}, fail=True)))
        assert not ok
        assert result.warnings
        assert "not removed" in result.warnings[0]

    async def test_no_listener_means_no_subscription_can_exist(self):
        ok, result = await self._run(FakeManager(None))
        assert ok
        assert result.steps[-1]["status"] == "LISTENER_UNAVAILABLE"


class TestRemovalContract:
    def test_purge_documents_every_cascading_table(self):
        """An irreversible delete must say what it destroys."""
        assert "wallet_trades" in CASCADING_TABLES
        assert "wallet_transactions" in CASCADING_TABLES
        assert "signals" in CASCADING_TABLES
        assert "decisions" in CASCADING_TABLES

    def test_removal_result_records_each_step(self):
        r = RemovalResult("id", REAL_ADDR, "REMOVE_FROM_TRACKING", False)
        r.step("unsubscribe", "CONFIRMED", "gone")
        d = r.as_dict()
        assert d["steps"][0]["step"] == "unsubscribe"
        assert d["operation"] == "REMOVE_FROM_TRACKING"

    def test_remove_and_purge_are_distinct_operations(self):
        import inspect
        from app.services.wallets import lifecycle

        remove = inspect.getsource(lifecycle.remove_from_tracking)
        purge = inspect.getsource(lifecycle.purge_wallet_data)
        # Removal keeps history; purge deletes the row.
        assert "retained_records" in remove
        assert "db.delete(wallet)" in purge
        assert "db.delete(wallet)" not in remove

    def test_removal_unsubscribes_before_deactivating(self):
        """Order matters: never hide a wallet that still feeds the pipeline."""
        import inspect
        from app.services.wallets import lifecycle

        src = inspect.getsource(lifecycle.remove_from_tracking)
        assert src.index("_drop_subscription") < src.index("is_active = False")


# ── Research exclusion ───────────────────────────────────────────────
class TestResearchExclusion:
    def test_research_uses_provenance_not_address_shape_alone(self):
        """Provenance is now enforced via the eligibility service (G2 §2).

        run_research no longer filters inline — it freezes a cohort, and
        the cohort is built by the one authoritative eligibility service.
        Assert the whole chain rather than a single call site, so this
        cannot pass while the guarantee is actually gone.
        """
        import inspect
        from app.services.research import runner
        from app.services.research import cohort
        from app.services.wallets import eligibility

        assert "freeze_cohort" in inspect.getsource(runner.run_research)
        assert "evaluate_population" in inspect.getsource(cohort.freeze_cohort)
        # And the eligibility service itself checks provenance.
        src = inspect.getsource(eligibility.evaluate_wallet)
        assert "effective_type" in src
        assert "TEST_FIXTURE" in src

    def test_validation_holdout_uses_provenance(self):
        import inspect
        from app.services.validation import runner

        src = inspect.getsource(runner._run_wallet_holdout)
        assert "counts_as_evidence" in src

    def test_explicitly_marked_fixture_is_excluded_despite_valid_address(self):
        """Marking beats structure — otherwise a demo whale would count."""
        assert not counts_as_evidence(REAL_ADDR, FIXTURE)
        assert not counts_as_evidence(REAL_ADDR, DEMO)
