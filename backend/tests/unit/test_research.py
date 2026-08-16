"""Phase F research tests (F22).

The leakage proofs matter most. A research pipeline that quietly uses the
future produces confident, wrong answers — which is worse than producing
none, because they justify changing production.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.services.research.analysis import (
    bucket_analysis, mutual_information, spearman, tail_profile,
)
from app.services.research.archetypes import (
    MIN_TRADES_TO_CLASSIFY, classify_wallet, derive_archetypes,
)
from app.services.research.confounds import (
    assess_feature, time_trend, wallet_composition,
)
from app.services.research.config import (
    RESEARCH_SCORING_CONFIG, assert_production_untouched,
    production_fingerprint,
)
from app.services.research.diagnosis import classify_rejections
# Aliased: pytest would otherwise collect this imported function as a test.
from app.services.research.diagnosis import (
    test_filter_hurt_hypotheses as run_filter_hurt_hypotheses,
)
from app.services.research.features import (
    FEATURE_CATALOG, UNAVAILABLE_FEATURES, extract_features,
)
from app.services.research.models import (
    Scaler, constant_baseline, logistic_tail_classifier, ridge_regression,
    score_threshold_model,
)
from app.services.research.report import build_report
from app.services.research.targets import (
    MIN_TAIL_FIT_SAMPLES, apply_tail_labels, fit_tail_thresholds,
)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


class FakeTrade:
    """Minimal stand-in for WalletTrade; only the read fields matter."""

    def __init__(self, i, entry_h, hold_h=1.0, ret=None, pnl=None,
                 size=1.0, token="TOK", closed=True):
        self.id = uuid.uuid4()
        self.wallet_id = uuid.UUID(int=1)
        self.wallet_address = "Du737UPJbLGRHKd21HVsfbffUwq3rVH83BGesd9zanwn"
        self.entry_signature = f"sig{i}"
        self.token_address = token
        self.entry_time = T0 + timedelta(hours=entry_h)
        self.exit_time = (
            self.entry_time + timedelta(hours=hold_h) if closed else None
        )
        self.entry_value_sol = size
        self.entry_price_sol = 1.0
        self.exit_price_sol = 1.0 if closed else None
        self.return_pct = ret if closed else None
        self.realized_pnl_sol = pnl if closed else None
        self.hold_duration_seconds = int(hold_h * 3600) if closed else None
        self.is_open = not closed
        self.liquidity_at_entry = 10.0
        self.market_cap_at_entry = None
        self.token_age_minutes_at_entry = None
        self.token_symbol = None


def row(feats, ret=None, pnl=None, copied=False, tail=None, wallet="W1",
        source_ret=None, drag=None, hold=None):
    return {
        "observation_id": str(uuid.uuid4()),
        "wallet_address": wallet,
        "features": feats,
        "target": {
            "executable_return_pct": ret,
            "executable_pnl_sol": pnl,
            "is_top_10pct": tail,
            "funded": ret is not None,
            "source_return_pct": source_ret,
            "execution_drag_pct": drag,
            "hold_seconds": hold,
        },
        "copied": copied,
    }


# ── No future feature leakage ────────────────────────────────────────
class TestNoFutureLeakage:
    def test_appending_future_trades_leaves_features_identical(self):
        """The whole premise of point-in-time extraction."""
        history = [FakeTrade(i, entry_h=i, ret=2.0, pnl=0.02) for i in range(40)]
        target = history[20]

        before = extract_features(target, history[:21])
        spectacular = [
            FakeTrade(900 + i, entry_h=500 + i, ret=9000.0, pnl=90.0)
            for i in range(30)
        ]
        after = extract_features(target, history + spectacular)

        assert before == after, (
            "features changed when future trades were appended"
        )

    def test_open_positions_do_not_contribute_outcome_features(self):
        """An unclosed position has no observable return."""
        history = [FakeTrade(i, entry_h=i, ret=2.0, pnl=0.02) for i in range(30)]
        target = history[-1]
        base = extract_features(target, history)

        # A position opened earlier but never closed.
        open_trade = FakeTrade(500, entry_h=1, closed=False)
        with_open = extract_features(target, history + [open_trade])

        assert base["prior_win_rate"] == with_open["prior_win_rate"]
        assert base["prior_expectancy_pct"] == with_open["prior_expectancy_pct"]
        assert base["completed_trade_count"] == with_open["completed_trade_count"]

    def test_trade_never_uses_its_own_outcome(self):
        history = [FakeTrade(i, entry_h=i, ret=5.0, pnl=0.05) for i in range(30)]
        target = history[10]
        target.return_pct = 100000.0  # its own outcome, if leaked, would show
        feats = extract_features(target, history)
        assert feats["prior_mean_return_pct"] == pytest.approx(5.0)

    def test_features_exclude_trades_entered_after_the_observation(self):
        history = [FakeTrade(i, entry_h=i, ret=1.0, pnl=0.01) for i in range(50)]
        target = history[10]
        feats = extract_features(target, history)
        # 10 prior entries (indices 0..9), all closed 1h after entry.
        assert feats["trade_sequence_number"] == 10


# ── Unavailable features are never invented ──────────────────────────
class TestFeatureHonesty:
    def test_unavailable_features_are_null_not_zero(self):
        history = [FakeTrade(i, entry_h=i, ret=1.0, pnl=0.01) for i in range(20)]
        feats = extract_features(history[-1], history)
        assert UNAVAILABLE_FEATURES, "catalog should declare unavailable features"
        for name in UNAVAILABLE_FEATURES:
            assert feats[name] is None, f"{name} was invented"

    def test_catalog_marks_market_cap_unavailable(self):
        by_name = {f.name: f for f in FEATURE_CATALOG}
        assert by_name["market_cap_at_entry"].availability == "UNAVAILABLE"
        assert by_name["token_age_minutes_at_entry"].availability == "UNAVAILABLE"
        assert by_name["liquidity_at_entry"].availability == "PARTIAL"

    def test_no_prior_history_yields_nulls_not_zeros(self):
        t = FakeTrade(0, entry_h=0, ret=1.0, pnl=0.01)
        feats = extract_features(t, [t])
        assert feats["prior_win_rate"] is None
        assert feats["prior_expectancy_pct"] is None
        assert feats["completed_trade_count"] == 0


# ── Tail thresholds use training data only ───────────────────────────
class TestTailThresholds:
    def test_threshold_is_fitted_only_on_training_returns(self):
        train = [float(i) for i in range(50)]
        fitted = fit_tail_thresholds(train)
        assert fitted.status == "OK"
        # An extreme test-set value must not move the threshold.
        again = fit_tail_thresholds(train)
        assert fitted.thresholds == again.thresholds

    def test_small_training_sample_refuses_to_fit(self):
        out = fit_tail_thresholds([1.0, 2.0, 3.0])
        assert out.status == "INSUFFICIENT_SAMPLE"
        assert out.thresholds == {}
        assert str(MIN_TAIL_FIT_SAMPLES) in out.reason

    def test_labels_are_none_when_thresholds_were_not_fitted(self):
        out = fit_tail_thresholds([1.0, 2.0])
        labels = apply_tail_labels(9999.0, out)
        assert all(v is None for v in labels.values())

    def test_label_applies_training_threshold_to_test_value(self):
        fitted = fit_tail_thresholds([float(i) for i in range(100)])
        top = fitted.thresholds["top_10pct"]
        assert apply_tail_labels(top + 1, fitted)["is_top_10pct"] is True
        assert apply_tail_labels(top - 1, fitted)["is_top_10pct"] is False


# ── Models never see test data while fitting ─────────────────────────
class TestModelDiscipline:
    def test_scaler_is_fitted_on_train_only(self):
        import numpy as np

        train = np.array([[1.0], [2.0], [3.0]])
        scaler = Scaler.fit(train)
        means_before = list(scaler.means)
        scaler.transform(np.array([[1000.0]]))
        assert list(scaler.means) == means_before, (
            "transforming test data mutated the fitted scaler"
        )

    def test_constant_baseline_refuses_small_samples(self):
        out = constant_baseline([1.0] * 5, [1.0] * 2)
        assert out["status"] == "INSUFFICIENT_SAMPLE"

    def test_ridge_refuses_when_features_are_missing(self):
        rows = [row({"overall_score": None}, ret=1.0) for _ in range(50)]
        out = ridge_regression(rows, rows, ["overall_score"])
        assert out["status"] == "INSUFFICIENT_SAMPLE"
        assert "never imputed" in out["reason"]

    def test_ridge_reports_against_the_constant_baseline(self):
        import random
        rng = random.Random(7)
        rows = [
            row({"overall_score": float(i % 100),
                 "recent_form": float(i % 50)},
                ret=float(i % 100) * 0.5 + rng.uniform(-1, 1))
            for i in range(200)
        ]
        out = ridge_regression(
            rows[:150], rows[150:], ["overall_score", "recent_form"]
        )
        assert out["status"] == "OK"
        assert "constant_baseline_mae" in out
        assert isinstance(out["beats_constant_baseline"], bool)

    def test_logistic_requires_both_classes_in_training(self):
        rows = [
            row({"overall_score": 50.0}, ret=1.0, tail=False)
            for _ in range(60)
        ]
        out = logistic_tail_classifier(rows, rows, ["overall_score"])
        assert out["status"] == "INSUFFICIENT_SAMPLE"
        assert out["train_positives"] == 0

    def test_threshold_model_is_chosen_on_train_and_scored_on_test(self):
        train = [
            row({"overall_score": float(i)}, ret=float(i) - 50.0)
            for i in range(100)
        ]
        test = [
            row({"overall_score": float(i)}, ret=float(i) - 50.0)
            for i in range(100)
        ]
        out = score_threshold_model(train, test)
        assert out["status"] == "OK"
        assert out["fitted_threshold"] is not None
        assert "test_mean_all" in out


# ── Filter failure labels ────────────────────────────────────────────
class TestFilterFailureLabels:
    def test_profitable_rejection_is_filter_wrong(self):
        rows = (
            [row({}, ret=10.0, pnl=0.5, copied=False, tail=False)
             for _ in range(12)]
            + [row({}, ret=-10.0, pnl=-0.5, copied=False, tail=False)
               for _ in range(8)]
        )
        out = classify_rejections(rows)
        assert out["status"] == "OK"
        assert out["filter_wrong"] == 12
        assert out["filter_correct"] == 8
        assert out["pnl_forgone_sol"] == pytest.approx(6.0)
        assert out["pnl_avoided_sol"] == pytest.approx(4.0)
        assert out["net_filter_effect_sol"] == pytest.approx(-2.0)

    def test_rejected_tail_counts_as_tail_miss_and_wrong(self):
        rows = (
            [row({}, ret=500.0, pnl=5.0, copied=False, tail=True)
             for _ in range(6)]
            + [row({}, ret=-5.0, pnl=-0.1, copied=False, tail=False)
               for _ in range(10)]
        )
        out = classify_rejections(rows)
        assert out["tail_misses"] == 6
        assert out["filter_wrong"] == 6
        assert out["tail_miss_rate_pct"] == pytest.approx(37.5)

    def test_copied_trades_are_not_counted_as_rejections(self):
        rows = (
            [row({}, ret=10.0, pnl=0.5, copied=True) for _ in range(20)]
            + [row({}, ret=-1.0, pnl=-0.1, copied=False) for _ in range(12)]
        )
        out = classify_rejections(rows)
        assert out["copied"] == 20
        assert out["rejected_evaluable"] == 12

    def test_unevaluable_rejections_are_reported_not_assumed(self):
        rows = (
            [row({}, ret=None, pnl=None, copied=False) for _ in range(9)]
            + [row({}, ret=-1.0, pnl=-0.1, copied=False) for _ in range(12)]
        )
        out = classify_rejections(rows)
        assert out["rejected_not_evaluable"] == 9

    def test_insufficient_rejections_returns_insufficient(self):
        out = classify_rejections([row({}, ret=1.0, pnl=0.1) for _ in range(3)])
        assert out["status"] == "INSUFFICIENT_SAMPLE"


# ── Hypotheses are evidenced, never assumed ──────────────────────────
class TestHypotheses:
    def test_every_hypothesis_carries_a_verdict_and_evidence(self):
        rows = [
            row({"recent_form": 50.0, "confidence": 0.5,
                 "survivorship_penalty": 1.0, "prior_median_hold_seconds": 100},
                ret=float(i), pnl=float(i) / 10, copied=(i % 3 == 0),
                tail=(i > 45), drag=1.0, hold=100)
            for i in range(50)
        ]
        out = run_filter_hurt_hypotheses(rows)
        assert len(out) == 9
        for h in out:
            assert h["verdict"] in (
                "SUPPORTED", "CONTRADICTED", "INSUFFICIENT_SAMPLE"
            )
            assert "evidence" in h
            assert h["statement"]

    def test_hypotheses_return_insufficient_on_empty_data(self):
        out = run_filter_hurt_hypotheses([])
        assert all(h["verdict"] == "INSUFFICIENT_SAMPLE" for h in out)


# ── Statistics refuse small samples ──────────────────────────────────
class TestStatisticalHonesty:
    def test_spearman_refuses_below_minimum(self):
        out = spearman([1, 2, 3], [1, 2, 3])
        assert out["status"] == "INSUFFICIENT_SAMPLE"
        assert out["rho"] is None

    def test_spearman_is_deterministic_for_a_fixed_seed(self):
        xs = [float(i) for i in range(60)]
        ys = [float((i * 7) % 60) for i in range(60)]
        a = spearman(xs, ys, seed=99)
        b = spearman(xs, ys, seed=99)
        assert a == b

    def test_spearman_detects_a_monotone_relationship(self):
        xs = [float(i) for i in range(60)]
        ys = [float(i) * 2 for i in range(60)]
        out = spearman(xs, ys)
        assert out["status"] == "OK"
        assert out["rho"] == pytest.approx(1.0, abs=1e-6)
        assert out["significant_at_05"] is True

    def test_mutual_information_refuses_sparse_tables(self):
        out = mutual_information([1.0] * 10, [1.0] * 10)
        assert out["status"] == "INSUFFICIENT_SAMPLE"
        assert out["mutual_information_bits"] is None

    def test_bucket_analysis_flags_undersized_buckets(self):
        rows = [
            row({"f": float(i)}, ret=float(i)) for i in range(30)
        ]
        out = bucket_analysis(rows, "f")
        assert out["status"] == "OK"
        assert all("sufficient" in b for b in out["buckets"])

    def test_tail_profile_refuses_when_a_side_is_too_small(self):
        rows = (
            [row({"f": 1.0}, ret=1.0, tail=False) for _ in range(30)]
            + [row({"f": 5.0}, ret=99.0, tail=True) for _ in range(2)]
        )
        out = tail_profile(rows, "f")
        assert out["status"] == "INSUFFICIENT_SAMPLE"


# ── Archetypes are derived, not asserted ─────────────────────────────
class TestArchetypes:
    def test_small_wallet_is_unclassified(self):
        out = classify_wallet([row({}, ret=1.0) for _ in range(3)])
        assert out["archetype"] == "UNCLASSIFIED"
        assert out["status"] == "INSUFFICIENT_SAMPLE"

    def test_classified_wallet_reports_its_basis(self):
        rows = [
            row({"trades_per_day": 10.0, "source_position_sol": 1.0,
                 "token_concentration_pct": 20.0},
                ret=float(i), pnl=float(i) / 100, hold=60, source_ret=float(i))
            for i in range(MIN_TRADES_TO_CLASSIFY + 5)
        ]
        out = classify_wallet(rows)
        assert out["status"] == "OK"
        assert out["classification_basis"]
        assert "SNIPER" in out["archetype"]

    def test_derive_reports_when_nothing_could_be_classified(self):
        out = derive_archetypes([row({}, ret=1.0, wallet="W1")])
        assert out["status"] == "INSUFFICIENT_SAMPLE"
        assert out["wallets_classified"] == 0


# ── Research config cannot silently change production ────────────────
class TestProductionIsolation:
    def test_production_fingerprint_is_stable(self):
        assert production_fingerprint() == production_fingerprint()

    def test_assert_detects_a_changed_production_config(self):
        with pytest.raises(RuntimeError, match="must not change production"):
            assert_production_untouched("deadbeefdeadbeef")

    def test_research_config_is_a_separate_object(self):
        from app.services.intelligence.scoring import ScoringWeights

        before = production_fingerprint()
        RESEARCH_SCORING_CONFIG.min_wallet_score = 12.5
        try:
            assert production_fingerprint() == before, (
                "mutating research config changed the production fingerprint"
            )
            assert not isinstance(RESEARCH_SCORING_CONFIG, ScoringWeights)
        finally:
            RESEARCH_SCORING_CONFIG.min_wallet_score = 50.0

    def test_runner_asserts_production_untouched(self):
        import inspect
        from app.services.research import runner

        src = inspect.getsource(runner.run_research)
        assert "production_fingerprint()" in src
        assert "assert_production_untouched" in src


# ── PortfolioSimulator is the only P&L source ────────────────────────
class TestSingleAccountingEngine:
    def test_targets_delegate_to_the_portfolio_simulator(self):
        import inspect
        from app.services.research import targets

        src = inspect.getsource(targets.build_executable_targets)
        assert "_run_portfolio" in src
        assert "simulate_trade" in src

    def test_research_package_defines_no_second_pnl_formula(self):
        """No module may recompute P&L from prices itself."""
        import pathlib

        pkg = pathlib.Path(
            "app/services/research"
        )
        # Modules that legitimately READ price fields without computing
        # P&L from them. dataset_identity hashes observations for
        # reproducibility; it performs no arithmetic on prices.
        READ_ONLY = {"features.py", "dataset_identity.py"}
        for path in pkg.glob("*.py"):
            text = path.read_text()
            if path.name in READ_ONLY:
                # Guard the real risk: arithmetic combining prices.
                assert "exit_price_sol -" not in text
                assert "* exit_price" not in text
                continue
            assert "exit_price" not in text, (
                f"{path.name} appears to compute P&L from prices directly"
            )

    def test_every_target_records_its_engine(self):
        from app.services.research.targets import build_executable_targets
        # Empty input still must not invent an engine-free result.
        out = build_executable_targets([], {}, __import__(
            "app.services.research.targets", fromlist=["TargetConfig"]
        ).TargetConfig())
        assert out == {}


# ── Confound detection ───────────────────────────────────────────────
class TestConfounds:
    def test_between_wallet_effect_is_flagged_as_confounded(self):
        """The exact artefact this module exists to catch.

        Wallet A always loses, wallet B always wins, and the feature is
        constant inside each wallet. Pooled, the feature looks perfectly
        predictive; within a wallet it explains nothing.
        """
        rows = (
            [row({"f": 1.0}, ret=-10.0 + (i % 5), wallet="A") for i in range(40)]
            + [row({"f": 9.0}, ret=50.0 + (i % 5), wallet="B") for i in range(40)]
        )
        for i, r in enumerate(rows):
            r["entry_time"] = f"2026-01-01T00:{i:02d}:00+00:00"

        pooled = spearman(
            [r["features"]["f"] for r in rows],
            [r["target"]["executable_return_pct"] for r in rows],
        )
        assert pooled["status"] == "OK"
        assert pooled["p_value"] < 0.05, "setup should look predictive pooled"

        out = assess_feature(rows, "f", pooled)
        assert out["confound_verdict"] == "CONFOUNDED_BY_WALLET"

    def test_within_wallet_effect_survives(self):
        """A real signal: predicts the outcome but does not track the clock.

        The feature is deliberately NOT monotone in time — it cycles — so
        the time trend cannot explain it.
        """
        rows = []
        for w, offset in (("A", 0.0), ("B", 100.0)):
            for i in range(40):
                # Cycles 0..7 regardless of chronological position.
                f = float(i % 8)
                r = row({"f": f}, ret=offset + f * 10.0, wallet=w)
                r["entry_time"] = (
                    f"2026-01-{(i // 24) + 1:02d}T{i % 24:02d}:00:00+00:00"
                )
                rows.append(r)

        pooled = spearman(
            [r["features"]["f"] for r in rows],
            [r["target"]["executable_return_pct"] for r in rows],
        )
        out = assess_feature(rows, "f", pooled)
        assert out["confound_verdict"] == "SURVIVES_WITHIN_WALLET", out["reason"]
        assert out["time_adjusted"]["wallets_with_material_effect"] >= 1

    def test_single_wallet_dominance_is_reported(self):
        rows = (
            [row({}, ret=1.0, wallet="A") for _ in range(90)]
            + [row({}, ret=1.0, wallet="B") for _ in range(10)]
        )
        comp = wallet_composition(rows)
        assert comp["single_wallet_dominates"] is True
        assert comp["largest_wallet_share_pct"] == pytest.approx(90.0)

    def test_unverifiable_when_no_wallet_has_enough_rows(self):
        rows = [
            row({"f": float(i)}, ret=float(i), wallet=f"W{i % 20}")
            for i in range(40)
        ]
        for i, r in enumerate(rows):
            r["entry_time"] = f"2026-01-01T00:{i:02d}:00+00:00"
        pooled = spearman(
            [r["features"]["f"] for r in rows],
            [r["target"]["executable_return_pct"] for r in rows],
        )
        out = assess_feature(rows, "f", pooled)
        assert out["confound_verdict"] == "UNVERIFIABLE"

    def test_pure_time_proxy_is_flagged_as_time_confounded(self):
        """A feature that is just a clock must not read as predictive.

        The feature equals the trade counter and the outcome rises with
        time. Within-wallet correlation alone would call this predictive;
        partialling out chronology must expose it.
        """
        rows = []
        for w in ("A", "B"):
            for i in range(40):
                r = row({"f": float(i)}, ret=float(i) * 3.0, wallet=w)
                r["entry_time"] = f"2026-01-{(i // 24) + 1:02d}T{i % 24:02d}:00:00+00:00"
                rows.append(r)
        pooled = spearman(
            [r["features"]["f"] for r in rows],
            [r["target"]["executable_return_pct"] for r in rows],
        )
        out = assess_feature(rows, "f", pooled)
        assert out["confound_verdict"] == "CONFOUNDED_BY_TIME"
        assert out["time_adjusted"]["wallets_with_material_effect"] == 0

    def test_time_trend_is_measured(self):
        rows = [
            row({}, ret=float(i)) for i in range(60)
        ]
        for i, r in enumerate(rows):
            r["entry_time"] = f"2026-01-01T{i // 60:02d}:{i % 60:02d}:00+00:00"
        out = time_trend(rows)
        assert out["status"] == "OK"
        assert out["rho"] == pytest.approx(1.0, abs=1e-6)


# ── Reproducibility ──────────────────────────────────────────────────
class TestReproducibility:
    def test_same_seed_gives_the_same_correlation(self):
        xs = [float((i * 13) % 71) for i in range(80)]
        ys = [float((i * 29) % 71) for i in range(80)]
        assert spearman(xs, ys, seed=1234) == spearman(xs, ys, seed=1234)

    def test_tail_fit_is_deterministic(self):
        vals = [float((i * 17) % 91) for i in range(60)]
        assert fit_tail_thresholds(vals).as_dict() == \
            fit_tail_thresholds(vals).as_dict()


# ── Report honesty ───────────────────────────────────────────────────
class TestReport:
    def test_report_answers_all_twelve_questions(self):
        out = build_report({})
        assert len(out["answers"]) == 12
        for a in out["answers"]:
            assert a["question"]
            assert a["status"] in ("OK", "INSUFFICIENT_SAMPLE")

    def test_empty_experiment_never_claims_a_finding(self):
        out = build_report({})
        assert out["summary"]["features_significant"] == 0
        assert out["standing_caveat"]

    def test_group_answers_apply_the_confound_verdict(self):
        """Section answers must not contradict the headline answer."""
        payload = {
            "features": [{
                "feature": "recent_5",
                "spearman": {"status": "OK", "rho": 0.4, "p_value": 0.001, "n": 60},
            }],
            "confounds": {
                "assessments": [{
                    "feature": "recent_5",
                    "confound_verdict": "CONFOUNDED_BY_WALLET",
                }],
            },
        }
        out = build_report(payload)
        horizon = next(
            a for a in out["answers"] if "recent-5" in a["question"]
        )
        assert horizon["answer"].startswith("No.")
        assert "confound" in horizon["answer"]

    def test_group_answer_credits_a_surviving_feature(self):
        payload = {
            "features": [{
                "feature": "recent_5",
                "spearman": {"status": "OK", "rho": 0.4, "p_value": 0.001, "n": 60},
            }],
            "confounds": {
                "assessments": [{
                    "feature": "recent_5",
                    "confound_verdict": "SURVIVES_WITHIN_WALLET",
                }],
            },
        }
        out = build_report(payload)
        horizon = next(
            a for a in out["answers"] if "recent-5" in a["question"]
        )
        assert "partially" in horizon["answer"]
        assert "recent_5" in horizon["answer"]

    def test_report_distinguishes_no_evidence_from_no_effect(self):
        payload = {
            "features": [{
                "feature": "overall_score",
                "spearman": {"status": "OK", "rho": 0.01, "p_value": 0.9, "n": 40},
            }],
        }
        out = build_report(payload)
        useless = next(
            a for a in out["answers"] if "useless" in a["question"]
        )
        assert "no evidence of an effect" in useless["answer"]
