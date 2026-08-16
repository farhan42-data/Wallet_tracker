"""Phase E validation tests — the 13 required proofs.

These exist to make leakage fail loudly. A validation framework that
silently leaks is worse than none, because it manufactures confidence.
"""

from __future__ import annotations

import statistics
from datetime import datetime, timedelta, timezone

import pytest

from app.services.intelligence.horizons import CompletedTrade, completed_before
from app.services.intelligence.scoring import score_wallet
from app.services.validation.splits import (
    EMBARGO_EXCLUDED,
    PURGE_OVERLAPS_BOUNDARY,
    PURGE_UNKNOWN_EXIT,
    Observation,
    SplitConfig,
    build_walk_forward_folds,
    derive_embargo_seconds,
    is_real_wallet_address,
    split_wallets_for_holdout,
)
from app.services.validation.statistics import (
    INSUFFICIENT,
    bootstrap_ci,
    ev_distribution,
    overall_verdict,
    probability_superior,
    tail_capture,
)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def obs(i: int, entry_h: float, hold_h: float = 1.0, wallet="A") -> Observation:
    entry = T0 + timedelta(hours=entry_h)
    return Observation(
        trade_id=f"t{i}", wallet_address=wallet,
        entry_time=entry, exit_time=entry + timedelta(hours=hold_h),
        token_address=f"TOK{i}",
    )


def many(n=100, wallet="A", hold_h=1.0):
    return [obs(i, entry_h=i, hold_h=hold_h, wallet=wallet) for i in range(n)]


# ── 1 ───────────────────────────────────────────────────────────────
class TestFutureCannotChangeThePast:
    def test_appending_future_trades_leaves_past_score_identical(self):
        def ct(day, ret):
            e = T0 + timedelta(days=day)
            return CompletedTrade(entry_time=e, exit_time=e + timedelta(hours=1),
                                  return_pct=ret, pnl_sol=ret / 100, entry_value_sol=1.0)

        past = [ct(i, 2.0) for i in range(40)]
        spectacular_future = [ct(200 + i, 5000.0) for i in range(40)]
        cutoff = T0 + timedelta(days=100)

        before = score_wallet(past, as_of=cutoff)
        after = score_wallet(past + spectacular_future, as_of=cutoff)

        assert before.overall_score == after.overall_score
        assert before.long_term_skill == after.long_term_skill
        assert before.completed_trades == after.completed_trades

    def test_completed_before_requires_known_outcome(self):
        e = T0
        trades = [CompletedTrade(entry_time=e, exit_time=e + timedelta(days=100),
                                 return_pct=900.0, pnl_sol=9.0, entry_value_sol=1.0)]
        assert completed_before(trades, T0 + timedelta(days=10)) == []


# ── 2 ───────────────────────────────────────────────────────────────
class TestTemporalOrdering:
    def test_train_always_precedes_test(self):
        folds, _ = build_walk_forward_folds(many(120), SplitConfig(n_folds=4))
        assert folds
        for f in folds:
            assert f.train_end <= f.embargo_end <= f.test_start
            assert f.train_start < f.train_end
            assert f.test_start < f.test_end

    def test_no_training_observation_starts_after_its_cutoff(self):
        data = many(120)
        by_id = {o.trade_id: o for o in data}
        folds, _ = build_walk_forward_folds(data, SplitConfig(n_folds=4))
        for f in folds:
            for tid in f.train_ids:
                assert by_id[tid].entry_time < f.train_end

    def test_train_and_test_sets_never_intersect(self):
        folds, _ = build_walk_forward_folds(many(120), SplitConfig(n_folds=4))
        for f in folds:
            assert set(f.train_ids).isdisjoint(set(f.test_ids))


# ── 3 ───────────────────────────────────────────────────────────────
class TestPurging:
    def test_boundary_crossing_trade_is_purged(self):
        """Entered before the cutoff, resolved after → must not train."""
        data = many(60, hold_h=0.5)
        # One trade with a very long hold that straddles every boundary.
        straddler = Observation(
            trade_id="straddle", wallet_address="A",
            entry_time=T0 + timedelta(hours=1),
            exit_time=T0 + timedelta(hours=500),
            token_address="TOKX",
        )
        folds, _ = build_walk_forward_folds(
            data + [straddler], SplitConfig(n_folds=3)
        )
        assert folds
        purged_somewhere = any(
            any(e.trade_id == "straddle" and e.reason == PURGE_OVERLAPS_BOUNDARY
                for e in f.exclusions)
            for f in folds
        )
        assert purged_somewhere, "a boundary-crossing trade was not purged"
        for f in folds:
            assert "straddle" not in f.train_ids

    def test_unknown_exit_is_purged_not_assumed(self):
        data = many(60)
        open_trade = Observation(
            trade_id="open1", wallet_address="A",
            entry_time=T0 + timedelta(hours=2), exit_time=None,
        )
        folds, _ = build_walk_forward_folds(data + [open_trade], SplitConfig(n_folds=3))
        for f in folds:
            assert "open1" not in f.train_ids
        assert any(
            any(e.trade_id == "open1" and e.reason == PURGE_UNKNOWN_EXIT
                for e in f.exclusions)
            for f in folds
        )

    def test_purge_reasons_are_recorded(self):
        folds, _ = build_walk_forward_folds(many(120, hold_h=5), SplitConfig(n_folds=4))
        for f in folds:
            for e in f.exclusions:
                assert e.reason
                assert e.detail


# ── 4 ───────────────────────────────────────────────────────────────
class TestEmbargo:
    def test_embargo_is_derived_from_holding_horizon(self):
        data = many(50, hold_h=3.0)
        seconds, rationale = derive_embargo_seconds(data, SplitConfig())
        assert seconds == pytest.approx(3 * 3600, rel=0.2)
        assert "median" in rationale.lower()
        assert "hardcoded" in rationale.lower()

    def test_embargo_override_is_honoured_and_explained(self):
        seconds, rationale = derive_embargo_seconds(
            many(20), SplitConfig(embargo_seconds_override=999.0)
        )
        assert seconds == 999.0
        assert "override" in rationale.lower()

    def test_embargoed_observations_enter_neither_set(self):
        folds, diag = build_walk_forward_folds(
            many(120, hold_h=2.0), SplitConfig(n_folds=4, embargo_hold_multiple=2.0)
        )
        assert diag["embargo_seconds"] > 0
        for f in folds:
            embargoed = {e.trade_id for e in f.exclusions if e.reason == EMBARGO_EXCLUDED}
            assert embargoed.isdisjoint(set(f.train_ids))
            assert embargoed.isdisjoint(set(f.test_ids))

    def test_embargo_is_point_in_time_not_dataset_wide(self):
        """A fold's embargo must not be set by trades that had not happened.

        Appending future trades with radically different holding periods
        must leave an already-completed fold's embargo, boundaries and
        membership untouched.
        """
        pinned = SplitConfig(
            n_folds=4,
            span_start=T0,
            span_end=T0 + timedelta(hours=125),
            embargo_hold_multiple=1.0,
        )
        base = many(120, hold_h=1.0)
        folds_a, _ = build_walk_forward_folds(base, pinned)

        # Later trades held for 40 days rather than 1 hour. Under a
        # dataset-wide median these would blow the embargo out and shift
        # every earlier boundary.
        wild = [
            obs(900 + i, entry_h=5000 + i, hold_h=24 * 40) for i in range(60)
        ]
        folds_b, _ = build_walk_forward_folds(base + wild, pinned)

        assert len(folds_a) == len(folds_b)
        for a, b in zip(folds_a, folds_b):
            assert a.embargo_seconds == b.embargo_seconds, (
                f"fold {a.index} embargo changed because of future trades"
            )
            assert a.train_end == b.train_end
            assert a.test_start == b.test_start
            assert a.train_ids == b.train_ids
            assert a.test_ids == b.test_ids
            assert a.purged_count == b.purged_count

    def test_each_fold_records_its_own_embargo_provenance(self):
        folds, diag = build_walk_forward_folds(
            many(120, hold_h=2.0), SplitConfig(n_folds=4)
        )
        assert diag["embargo_derivation"] == "PER_FOLD_POINT_IN_TIME"
        assert len(diag["embargo_per_fold"]) == len(folds)
        for f in folds:
            assert f.embargo_training_cutoff == f.test_start
            assert f.embargo_source
            # The cutoff must never postdate the test window it protects.
            assert f.embargo_training_cutoff <= f.test_start

    def test_embargo_ignores_positions_still_open_at_the_cutoff(self):
        """An unclosed position has no observable holding period."""
        data = many(40, hold_h=1.0)
        still_open = Observation(
            trade_id="open-huge", wallet_address="A",
            entry_time=T0 + timedelta(hours=2), exit_time=None,
        )
        a, _ = derive_embargo_seconds(data, SplitConfig())
        b, _ = derive_embargo_seconds(data + [still_open], SplitConfig())
        assert a == b

    def test_embargo_window_sits_between_train_and_test(self):
        folds, _ = build_walk_forward_folds(
            many(120, hold_h=2.0), SplitConfig(n_folds=4, embargo_hold_multiple=1.0)
        )
        for f in folds:
            assert f.embargo_start == f.train_end
            assert f.embargo_end == f.test_start


# ── 5 & 6 ───────────────────────────────────────────────────────────
class TestWalletHoldoutHonesty:
    def test_seeded_fixtures_are_not_counted_as_real_wallets(self):
        """Fixture wallets must not inflate the validation sample."""
        assert not is_real_wallet_address("E2ETestWallet1111111111111111111111111111")
        assert not is_real_wallet_address("ActivityWallet11111111111111111111111111")
        assert not is_real_wallet_address("")
        assert is_real_wallet_address(
            "Du737UPJbLGRHKd21HVsfbffUwq3rVH83BGesd9zanwn"
        )
        assert is_real_wallet_address(
            "Hw6krLfpSCp82i3DXuTfdrZ6Yvf6AspxXBrVop655zAn"
        )

    def test_holdout_and_bootstrap_are_actually_persisted(self):
        """A result the API cannot serve is not a result."""
        import inspect
        from app.services.validation import runner

        src = inspect.getsource(runner.run_walk_forward)
        persisted = src.split("out_of_sample_result={")[1]
        for key in ("wallet_holdout", "bootstrap", "tail_capture",
                    "diagnostics", "verdict", "comparison"):
            assert f'"{key}"' in persisted, f"{key} is never persisted"

    def test_holdout_excludes_synthetic_wallets(self):
        import inspect
        from app.services.validation import runner

        src = inspect.getsource(runner._run_wallet_holdout)
        # Provenance is now the authority rather than address shape alone:
        # an explicitly-marked fixture is excluded even when its address is
        # structurally valid (G1 §4).
        assert "counts_as_evidence" in src
        assert "excluded_synthetic_wallets" in src

    def test_single_wallet_yields_no_rotations(self):
        """One wallet cannot be held out against itself."""
        assert split_wallets_for_holdout(["OnlyWallet"]) == []

    def test_holdout_result_is_declared_not_fabricated(self):
        """With <2 eligible wallets the runner must say NOT_TESTABLE."""
        import inspect
        from app.services.validation import runner

        src = inspect.getsource(runner._run_wallet_holdout)
        assert "NOT_TESTABLE" in src
        assert "len(eligible) < 2" in src
        # It must actually evaluate rotations, not just enumerate them.
        assert "_evaluate(" in src


class TestWalletHoldout:
    def test_holdout_wallets_are_excluded_from_every_fold(self):
        data = many(60, wallet="A") + many(60, wallet="B")
        for i, o in enumerate(data):
            o.trade_id = f"{o.wallet_address}-{i}"

        folds, diag = build_walk_forward_folds(
            data, SplitConfig(n_folds=3, holdout_wallets=["B"])
        )
        assert diag["holdout_wallets_excluded"] == ["B"]
        for f in folds:
            assert "B" not in f.train_wallets
            assert "B" not in f.test_wallets
            assert all(not t.startswith("B-") for t in f.train_ids)
            assert all(not t.startswith("B-") for t in f.test_ids)

    def test_rotation_covers_every_wallet_as_holdout(self):
        splits = split_wallets_for_holdout(["A", "B", "C", "D"])
        held = {h[0] for _, h in splits}
        assert held == {"A", "B", "C", "D"}
        for train, holdout in splits:
            assert set(train).isdisjoint(set(holdout))

    def test_rotation_is_deterministic(self):
        assert split_wallets_for_holdout(["A", "B", "C"]) == \
               split_wallets_for_holdout(["C", "B", "A"])

    def test_too_few_wallets_yields_no_split(self):
        assert split_wallets_for_holdout(["A"]) == []


# ── 11 ──────────────────────────────────────────────────────────────
class TestBootstrapReproducibility:
    def test_same_seed_gives_identical_interval(self):
        data = [1.0, -2.0, 30.0, 4.0, -5.0, 6.0, 7.0, -1.0, 12.0, 3.0, 8.0]
        assert bootstrap_ci(data, seed=42) == bootstrap_ci(data, seed=42)

    def test_different_seeds_may_differ_but_both_bracket_the_point(self):
        data = [1.0, -2.0, 30.0, 4.0, -5.0, 6.0, 7.0, -1.0, 12.0, 3.0, 8.0]
        a, b = bootstrap_ci(data, seed=1), bootstrap_ci(data, seed=2)
        for r in (a, b):
            assert r["ci_low"] <= r["point_estimate"] <= r["ci_high"]

    def test_probability_superior_is_reproducible(self):
        a = [5.0] * 40
        b = [1.0] * 40
        assert probability_superior(a, b, seed=7) == probability_superior(a, b, seed=7)


# ── 12 ──────────────────────────────────────────────────────────────
class TestInsufficientSample:
    def test_empty_distribution(self):
        d = ev_distribution([])
        assert d["status"] == INSUFFICIENT
        assert d["sample_size"] == 0
        assert "skewness" not in d

    def test_small_distribution_refuses_shape_statistics(self):
        d = ev_distribution([1.0, 2.0, 3.0])
        assert d["status"] == INSUFFICIENT
        assert "skewness" not in d, "shape reported on a 3-trade sample"
        assert d["mean"] is not None  # what exists is still shown

    def test_adequate_sample_reports_full_distribution(self):
        d = ev_distribution([float(i) for i in range(50)])
        assert d["status"] == "OK"
        assert d["skewness"] is not None
        assert d["p99"] >= d["p50"] >= d["p1"]

    def test_bootstrap_refuses_tiny_sample(self):
        r = bootstrap_ci([1.0, 2.0])
        assert r["status"] == INSUFFICIENT
        assert r["ci_low"] is None and r["ci_high"] is None

    def test_comparison_refuses_tiny_sample(self):
        r = probability_superior([1.0] * 3, [2.0] * 3)
        assert r["verdict"] == "INSUFFICIENT_SAMPLE"
        assert r["probability_superior"] is None

    def test_five_funded_trades_is_insufficient(self):
        """The exact situation in the current data."""
        r = probability_superior([10.0] * 5, [3.0] * 40)
        assert r["verdict"] == "INSUFFICIENT_SAMPLE"
        assert "5" in r["reason"]

    def test_verdict_is_insufficient_without_usable_folds(self):
        v = overall_verdict([{"usable": False}], {"verdict": "INCONCLUSIVE"})
        assert v["verdict"] == "INSUFFICIENT_SAMPLE"

    def test_overlapping_intervals_are_inconclusive_not_superior(self):
        a = [1.0, 2.0, 3.0] * 15
        b = [1.1, 2.1, 2.9] * 15
        r = probability_superior(a, b)
        assert r["verdict"] == "INCONCLUSIVE"


# ── 10 ──────────────────────────────────────────────────────────────
class TestTailCapture:
    def test_uses_actual_outcomes(self):
        pnls = {f"o{i}": float(i) for i in range(100)}
        # Capture only the single best opportunity.
        r = tail_capture(pnls, ["o99"])
        assert r["status"] == "OK"
        assert r["largest_winner_sol"] == 99.0
        assert r["top_1pct"]["captured"] == 1

    def test_missing_the_tail_shows_low_capture(self):
        pnls = {f"o{i}": float(i) for i in range(100)}
        # Capture only the worthless bottom.
        r = tail_capture(pnls, [f"o{i}" for i in range(10)])
        assert r["top_10pct"]["captured"] == 0
        assert r["top_10pct"]["capture_ratio_pct"] == 0.0

    def test_capturing_everything_is_full_capture(self):
        pnls = {f"o{i}": float(i) for i in range(50)}
        r = tail_capture(pnls, list(pnls.keys()))
        assert r["top_10pct"]["capture_ratio_pct"] == pytest.approx(100.0)

    def test_no_baseline_trades_is_insufficient(self):
        assert tail_capture({}, [])["status"] == INSUFFICIENT


# ── 13 ──────────────────────────────────────────────────────────────
class TestCompletedFoldsAreImmutable:
    def test_future_observations_do_not_alter_earlier_folds(self):
        base = many(120)
        # Pin the span — this is what makes a completed fold immutable.
        pinned = SplitConfig(
            n_folds=4,
            span_start=T0,
            span_end=T0 + timedelta(hours=125),
        )
        folds_a, _ = build_walk_forward_folds(base, pinned)

        future = [obs(900 + i, entry_h=5000 + i) for i in range(40)]
        folds_b, _ = build_walk_forward_folds(base + future, pinned)

        # The first fold's training set is built from the earliest data and
        # must not change when later observations appear.
        assert folds_a[0].train_ids == folds_b[0].train_ids, (
            "appending future observations changed a completed fold's "
            "training set"
        )

    def test_unpinned_geometry_is_flagged_as_data_dependent(self):
        """If the span is not pinned, say so rather than imply immutability."""
        _, diag = build_walk_forward_folds(many(120), SplitConfig(n_folds=4))
        assert diag["geometry"] == "DERIVED_FROM_DATA"
        assert "geometry_warning" in diag

    def test_observation_spacing_survives_a_data_gap(self):
        """Bursty data must not produce empty test folds.

        Real trading has dead periods; this dataset has an eight-month one.
        Equal-time folds drop boundaries into the gap and yield zero test
        observations, which silently destroys the validation.
        """
        early = [obs(i, entry_h=i) for i in range(120)]
        late = [obs(500 + i, entry_h=7000 + i) for i in range(120)]
        data = early + late

        by_time, _ = build_walk_forward_folds(
            data, SplitConfig(n_folds=4, fold_spacing="TIME")
        )
        by_count, _ = build_walk_forward_folds(
            data, SplitConfig(n_folds=4, fold_spacing="OBSERVATION")
        )

        empty_time = sum(1 for f in by_time if not f.test_ids)
        empty_count = sum(1 for f in by_count if not f.test_ids)
        assert empty_time > 0, "expected equal-time folds to fall into the gap"
        assert empty_count == 0, "observation spacing still produced empty folds"
        for f in by_count:
            assert f.train_end <= f.embargo_end <= f.test_start

    def test_abstention_is_not_reported_as_zero_return(self):
        """A filter that declines everything has NO return, not 0%.

        Reporting 0.0% would make a do-nothing strategy appear to beat a
        losing baseline, which is exactly the false confidence this phase
        exists to prevent.
        """
        import inspect
        from app.services.validation import runner

        src = inspect.getsource(runner._evaluate)
        assert "NO_TRADES" in src
        assert '"oos_return_pct": None' in src

    def test_pinned_rerun_is_bit_for_bit_reproducible(self):
        """Experiment A, then more data, then A again — identical.

        This is the whole point of pinning: a reported result must not
        quietly change because the database grew.
        """
        pinned = SplitConfig(
            n_folds=4,
            span_start=T0,
            span_end=T0 + timedelta(hours=125),
            embargo_hold_multiple=1.0,
        )
        base = many(120, hold_h=1.0)
        folds_a, diag_a = build_walk_forward_folds(base, pinned)

        # Ingest more history: later trades, and wildly different holds.
        appended = (
            [obs(700 + i, entry_h=6000 + i, hold_h=24 * 30) for i in range(80)]
            + [obs(800 + i, entry_h=9000 + i, hold_h=0.05) for i in range(40)]
        )
        folds_b, diag_b = build_walk_forward_folds(base + appended, pinned)

        assert diag_a["geometry"] == "ABSOLUTE_PINNED"
        assert diag_b["geometry"] == "ABSOLUTE_PINNED"
        assert diag_a["span_start"] == diag_b["span_start"]
        assert diag_a["span_end"] == diag_b["span_end"]
        assert len(folds_a) == len(folds_b)

        for a, b in zip(folds_a, folds_b):
            # fold boundaries identical
            assert (a.train_start, a.train_end) == (b.train_start, b.train_end)
            assert (a.test_start, a.test_end) == (b.test_start, b.test_end)
            # embargo boundaries identical
            assert (a.embargo_start, a.embargo_end) == (
                b.embargo_start, b.embargo_end
            )
            assert a.embargo_seconds == b.embargo_seconds
            # membership identical
            assert a.train_ids == b.train_ids
            assert a.test_ids == b.test_ids
            # purge counts identical
            assert a.purged_count == b.purged_count
            assert a.embargoed_count == b.embargoed_count
            # and the serialised record a report would quote
            assert a.as_dict() == b.as_dict()

    def test_runner_pins_span_into_its_persisted_config(self):
        """The runner must not leave geometry DERIVED_FROM_DATA."""
        import inspect
        from app.services.validation import runner

        src = inspect.getsource(runner.run_walk_forward)
        assert "span_start=span_start" in src
        assert "span_end=span_end" in src
        assert "span_start" in runner.ValidationConfig().as_dict()

    def test_pinned_geometry_is_reported(self):
        _, diag = build_walk_forward_folds(
            many(120),
            SplitConfig(n_folds=4, span_start=T0, span_end=T0 + timedelta(hours=125)),
        )
        assert diag["geometry"] == "ABSOLUTE_PINNED"


class TestSplitDeterminism:
    def test_same_input_gives_same_folds(self):
        data = many(120)
        a, _ = build_walk_forward_folds(data, SplitConfig(n_folds=4))
        b, _ = build_walk_forward_folds(data, SplitConfig(n_folds=4))
        assert [f.as_dict() for f in a] == [f.as_dict() for f in b]

    def test_too_little_data_returns_no_folds_with_reason(self):
        folds, diag = build_walk_forward_folds(many(5), SplitConfig())
        assert folds == []
        assert "error" in diag
        assert "5" in diag["error"]
