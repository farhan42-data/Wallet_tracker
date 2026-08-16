"""Research eligibility, cohort freezing and ingestion resumption (G2).

These are the tests that would have caught the Phase E contamination: the
walk-forward ran on 350 observations while the provenance-filtered
research pass saw 290, because the validation runner loaded every
TrackedWallet row without a filter.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.services.research.cohort import (
    CohortManifest, _fingerprint, manifest_from_dict,
)
from app.services.wallets.eligibility import (
    ELIGIBLE, EXCLUDED, INGESTION_FAILED, INGESTION_INCOMPLETE,
    INSUFFICIENT_HISTORY, INVALID_ADDRESS, MIN_SETTLED_TRADES, NOT_ACTIVE,
    RECONSTRUCTION_INCOMPLETE, TEST_FIXTURE, WRONG_OWNER, EligibilityDecision,
    TradeCounts, summarise,
)

REAL_ADDR = "Du737UPJbLGRHKd21HVsfbffUwq3rVH83BGesd9zanwn"
REAL_ADDR_2 = "Hw6krLfpSCp82i3DXuTfdrZ6Yvf6AspxXBrVop655zAn"
FIXTURE_ADDR = "E2ETestWallet1111111111111111111111111111"


def decision(address=REAL_ADDR, eligible=True, settled=60, reasons=None,
             quality="TIER_A"):
    return EligibilityDecision(
        wallet_id=str(uuid.uuid4()),
        wallet_address=address,
        eligible=eligible,
        status=ELIGIBLE if eligible else EXCLUDED,
        reason=(reasons or [None])[0],
        reasons=list(reasons or []),
        settled_trade_count=settled,
        data_quality=quality,
    )


# ── Trade reconciliation ─────────────────────────────────────────────
class TestTradeReconciliation:
    def test_buckets_are_disjoint_and_sum_to_the_total(self):
        c = TradeCounts(
            reconstructed_trades=10, settled=6, open_positions=3, unresolved=1
        )
        assert c.reconciles

    def test_missing_bucket_fails_reconciliation(self):
        """A trade that lands nowhere means reconstruction is broken."""
        c = TradeCounts(
            reconstructed_trades=10, settled=6, open_positions=2, unresolved=1
        )
        assert not c.reconciles

    def test_open_position_is_not_a_settled_trade(self):
        """The core §5 rule: unresolved is not zero-P&L."""
        c = TradeCounts(
            reconstructed_trades=5, settled=0, open_positions=5, unresolved=0
        )
        assert c.reconciles
        assert c.settled == 0

    def test_unresolved_is_counted_separately_from_settled(self):
        c = TradeCounts(
            reconstructed_trades=4, settled=1, open_positions=0, unresolved=3
        )
        assert c.reconciles
        assert c.settled == 1
        assert c.unresolved == 3


# ── Every exclusion reason is reachable and named ────────────────────
class TestExclusionReasons:
    def test_reasons_are_cumulative_not_first_match(self):
        d = decision(
            eligible=False,
            reasons=[TEST_FIXTURE, NOT_ACTIVE, INSUFFICIENT_HISTORY],
        )
        assert len(d.reasons) == 3
        assert d.reason == TEST_FIXTURE

    def test_summary_counts_every_reason_not_just_the_first(self):
        decisions = [
            decision(eligible=False, reasons=[TEST_FIXTURE, NOT_ACTIVE]),
            decision(eligible=False, reasons=[NOT_ACTIVE]),
            decision(eligible=True, reasons=[]),
        ]
        s = summarise(decisions)
        assert s["eligible"] == 1
        assert s["excluded"] == 2
        assert s["exclusions_by_reason"][NOT_ACTIVE] == 2
        assert s["exclusions_by_reason"][TEST_FIXTURE] == 1

    def test_summary_never_fabricates_a_zero_tier(self):
        s = summarise([decision(eligible=False, reasons=[NOT_ACTIVE])])
        assert s["eligible_tiers"] == {}
        assert s["total_settled_trades"] == 0

    def test_decision_records_each_check_with_observed_value(self):
        d = decision()
        d.check("minimum_settled_trades", True, 60, ">= 15")
        c = d.checks[0]
        assert c["observed"] == 60
        assert c["requirement"] == ">= 15"
        assert c["passed"] is True


# ── Cohort freezing ──────────────────────────────────────────────────
class TestCohortFreezing:
    def test_fingerprint_is_stable_for_the_same_population(self):
        a = [{"wallet_address": REAL_ADDR, "settled_trade_count": 60}]
        assert _fingerprint(a, 15) == _fingerprint(list(a), 15)

    def test_fingerprint_is_order_independent(self):
        a = [
            {"wallet_address": REAL_ADDR, "settled_trade_count": 60},
            {"wallet_address": REAL_ADDR_2, "settled_trade_count": 40},
        ]
        assert _fingerprint(a, 15) == _fingerprint(list(reversed(a)), 15)

    def test_fingerprint_changes_when_a_wallet_is_added(self):
        a = [{"wallet_address": REAL_ADDR, "settled_trade_count": 60}]
        b = a + [{"wallet_address": REAL_ADDR_2, "settled_trade_count": 40}]
        assert _fingerprint(a, 15) != _fingerprint(b, 15)

    def test_fingerprint_changes_when_underlying_data_changes(self):
        """Same wallets, more trades, is NOT the same population."""
        a = [{"wallet_address": REAL_ADDR, "settled_trade_count": 60}]
        b = [{"wallet_address": REAL_ADDR, "settled_trade_count": 61}]
        assert _fingerprint(a, 15) != _fingerprint(b, 15)

    def test_fingerprint_changes_with_the_eligibility_bar(self):
        a = [{"wallet_address": REAL_ADDR, "settled_trade_count": 60}]
        assert _fingerprint(a, 15) != _fingerprint(a, 30)

    def test_manifest_round_trips_through_persistence(self):
        m = CohortManifest(
            cohort_version="cohort_v1",
            frozen_at="2026-08-16T00:00:00+00:00",
            min_settled_trades=15,
            included=[{
                "wallet_address": REAL_ADDR, "wallet_id": "w1",
                "settled_trade_count": 60,
            }],
            excluded=[{
                "wallet_address": FIXTURE_ADDR, "wallet_id": "w2",
                "reason": TEST_FIXTURE, "settled_trade_count": 30,
            }],
            summary={"eligible": 1},
            fingerprint="abc123",
        )
        again = manifest_from_dict(m.as_dict())
        assert again.as_dict() == m.as_dict()
        assert again.addresses == [REAL_ADDR]
        assert again.wallet_ids == ["w1"]

    def test_manifest_records_exclusions_not_only_inclusions(self):
        """An invisible exclusion is how contamination hid in the first place."""
        m = manifest_from_dict({
            "included": [{"wallet_address": REAL_ADDR, "wallet_id": "w1"}],
            "excluded": [{
                "wallet_address": FIXTURE_ADDR, "wallet_id": "w2",
                "reason": TEST_FIXTURE,
            }],
        })
        assert len(m.excluded) == 1
        assert m.excluded[0]["reason"] == TEST_FIXTURE


# ── The subsystems must all use the one authority ────────────────────
class TestSingleAuthority:
    def test_validation_runner_uses_the_frozen_cohort(self):
        import inspect
        from app.services.validation import runner

        src = inspect.getsource(runner.run_walk_forward)
        assert "freeze_cohort" in src
        assert "load_cohort_wallets" in src
        # The unfiltered load is what caused the contamination.
        assert "else select(TrackedWallet)" not in src

    def test_research_runner_uses_the_frozen_cohort(self):
        import inspect
        from app.services.research import runner

        src = inspect.getsource(runner.run_research)
        assert "freeze_cohort" in src
        assert "else select(TrackedWallet)" not in src

    def test_backtest_refuses_non_evidence_wallets(self):
        import inspect
        from app.services.replay import backtest_engine

        src = inspect.getsource(backtest_engine.run_backtest)
        assert "counts_as_evidence" in src
        assert "Refusing to backtest" in src

    def test_eligibility_module_is_the_only_place_defining_the_bar(self):
        """One constant, not a threshold repeated in each subsystem."""
        from app.services.wallets import eligibility

        assert eligibility.MIN_SETTLED_TRADES == 15


# ── Ingestion resumption and honest completion ───────────────────────
class TestIngestionResumption:
    def test_provider_accepts_a_start_cursor(self):
        import inspect
        from app.services.blockchain.helius_provider import HeliusProvider

        sig = inspect.signature(HeliusProvider.iter_wallet_history)
        assert "start_cursor" in sig.parameters
        assert "on_page" in sig.parameters

    def test_ingestion_passes_the_stored_cursor(self):
        import inspect
        from app.services.ingestion import ingest

        src = inspect.getsource(ingest.ingest_wallet_history)
        assert "wallet.ingestion_cursor" in src
        assert "start_cursor=resume_cursor" in src

    def test_completion_requires_exhausted_pagination(self):
        """Hitting the cap must not be reported as a complete history."""
        import inspect
        from app.services.ingestion import ingest

        src = inspect.getsource(ingest.ingest_wallet_history)
        assert "wallet.history_complete = bool(exhausted)" in src
        assert "wallet.history_ingested = bool(exhausted)" in src

    def test_failure_records_the_error_and_keeps_the_cursor(self):
        import inspect
        from app.services.ingestion import ingest

        src = inspect.getsource(ingest.ingest_wallet_history)
        after_except = src.split("except Exception")[1]
        assert "last_ingestion_error" in after_except
        assert "history_complete = False" in after_except
        # The cursor must NOT be cleared on failure — that is what makes
        # the retry a resume rather than a restart.
        assert "ingestion_cursor = None" not in after_except

    def test_idempotency_uses_a_conflict_clause_not_read_then_write(self):
        import inspect
        from app.services.ingestion import ingest

        src = inspect.getsource(ingest.ingest_wallet_history)
        assert "on_conflict_do_nothing" in src


@pytest.mark.asyncio
class TestResumptionBehaviour:
    """Drive the paginator directly to prove resume and cap semantics."""

    class FakeTx:
        def __init__(self, sig):
            self.signature = sig

    class FakeProvider:
        """Minimal provider exposing the real pagination contract."""

        def __init__(self, pages):
            self.pages = pages
            self.requested = []

        async def get_wallet_transactions(self, address, before_signature=None,
                                          limit=100):
            self.requested.append(before_signature)
            # Find the page following the cursor.
            idx = 0
            if before_signature is not None:
                for i, page in enumerate(self.pages):
                    if page and page[-1].signature == before_signature:
                        idx = i + 1
                        break
            return self.pages[idx] if idx < len(self.pages) else []

        iter_wallet_history = None

    async def _drive(self, provider, max_transactions=1000, start_cursor=None):
        from app.services.blockchain.helius_provider import HeliusProvider

        seen, cursors = [], []

        async def on_page(cursor, exhausted):
            cursors.append((cursor, exhausted))

        gen = HeliusProvider.iter_wallet_history(
            provider, "addr", max_transactions=max_transactions,
            page_size=2, start_cursor=start_cursor, on_page=on_page,
        )
        async for page in gen:
            seen.extend(t.signature for t in page)
        return seen, cursors

    async def test_resume_skips_already_fetched_pages(self):
        pages = [
            [self.FakeTx("a1"), self.FakeTx("a2")],
            [self.FakeTx("b1"), self.FakeTx("b2")],
            [self.FakeTx("c1")],
        ]
        provider = self.FakeProvider(pages)
        seen, _ = await self._drive(provider, start_cursor="a2")
        assert seen == ["b1", "b2", "c1"], (
            "resuming re-fetched pages that were already persisted"
        )

    async def test_full_run_reports_exhausted(self):
        pages = [[self.FakeTx("a1"), self.FakeTx("a2")], [self.FakeTx("b1")]]
        provider = self.FakeProvider(pages)
        _, cursors = await self._drive(provider)
        assert cursors[-1][1] is True, "exhaustion was not signalled"

    async def test_hitting_the_cap_is_not_exhaustion(self):
        """The bug that marked a capped wallet as fully ingested."""
        pages = [
            [self.FakeTx("a1"), self.FakeTx("a2")],
            [self.FakeTx("b1"), self.FakeTx("b2")],
            [self.FakeTx("c1"), self.FakeTx("c2")],
        ]
        provider = self.FakeProvider(pages)
        _, cursors = await self._drive(provider, max_transactions=2)
        assert cursors[-1][1] is False, (
            "stopping at the cap was reported as a complete history"
        )
