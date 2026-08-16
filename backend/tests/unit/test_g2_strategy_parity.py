"""Live/backtest strategy parity (G2 §1).

The system previously had two decision implementations. The live pipeline
scored a signal through the DecisionEngine, graded it, sized it and ran the
RiskEngine. The backtest applied four hand-written threshold gates and
returned COPY or SKIP with no score, no confidence, no grade and no risk
stage — and returned SKIP where live returns WATCH.

That meant every Phase E and Phase F result measured a rule the deployed
system does not use. These tests exist so that can never silently recur.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.services.strategy.runtime import (
    ACTION_WATCH, RISK_VERSION, SCORING_VERSION, STRATEGY_VERSION,
    StrategyRuntime,
)
from app.services.strategy.shared import (
    build_context, decision_to_copy_skip, evaluate as shared_evaluate,
    strategy_versions,
)

T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


class Snapshot:
    """Point-in-time wallet intelligence."""

    def __init__(self, score=80.0, trades=40, trend="STABLE",
                 scorable=True, confidence=0.8):
        self.is_scorable = scorable
        self.overall_score = score
        self.completed_trades = trades
        self.trend = trend
        self.long_term_confidence = confidence
        self.recent_form = score
        self.as_of = T0


def context(**overrides):
    base = dict(
        timestamp=T0,
        wallet_address="Du737UPJbLGRHKd21HVsfbffUwq3rVH83BGesd9zanwn",
        token_address="TOK",
        side="BUY",
        source_price_sol=1.0,
        executable_price_sol=1.01,
        intelligence=Snapshot(),
        detection_latency_ms=2000,
        source_quantity=100.0,
        source_value_sol=1.0,
        liquidity_sol=50.0,
        price_quality="EXACT",
        cash_sol=10.0,
        equity_sol=10.0,
    )
    base.update(overrides)
    return build_context(**base)


class TestLiveBacktestParity:
    def test_identical_context_yields_identical_decision(self):
        """The acceptance requirement: same inputs, same decision.

        The live path calls StrategyRuntime.evaluate directly; the shared
        adapter is what the backtest calls. Both must agree on every
        reported field.
        """
        ctx = context()

        live = StrategyRuntime().evaluate(ctx)
        backtest = shared_evaluate(ctx)

        assert live.action == backtest.action
        assert live.outcome == backtest.outcome
        assert live.copy_score == backtest.copy_score
        assert live.confidence == backtest.confidence
        assert live.reasons == backtest.reasons
        assert live.size_multiplier == backtest.size_multiplier
        assert live.risk_approved == backtest.risk_approved
        assert live.risk_reasons == backtest.risk_reasons
        assert live.entry_deviation_pct == backtest.entry_deviation_pct
        assert live.component_scores == backtest.component_scores

    @pytest.mark.parametrize("score,trades,trend,scorable", [
        (95.0, 200, "IMPROVING", True),
        (80.0, 40, "STABLE", True),
        (55.0, 20, "DETERIORATING", True),
        (10.0, 30, "STABLE", True),
        (0.0, 0, "INSUFFICIENT_DATA", False),
    ])
    def test_parity_holds_across_wallet_profiles(self, score, trades, trend,
                                                 scorable):
        ctx = context(intelligence=Snapshot(score, trades, trend, scorable))
        live = StrategyRuntime().evaluate(ctx)
        backtest = shared_evaluate(ctx)
        assert (live.action, live.copy_score, live.risk_approved) == (
            backtest.action, backtest.copy_score, backtest.risk_approved
        )

    @pytest.mark.parametrize("executable", [None, 1.0, 1.05, 0.5, 2.0])
    def test_parity_holds_across_price_conditions(self, executable):
        ctx = context(executable_price_sol=executable)
        live = StrategyRuntime().evaluate(ctx)
        backtest = shared_evaluate(ctx)
        assert live.action == backtest.action
        assert live.reasons == backtest.reasons

    def test_evaluation_is_deterministic(self):
        ctx = context()
        a, b = shared_evaluate(ctx), shared_evaluate(ctx)
        assert (a.action, a.copy_score, a.confidence) == (
            b.action, b.copy_score, b.confidence
        )


class TestVersionsRecorded:
    def test_every_decision_carries_three_versions(self):
        d = shared_evaluate(context())
        assert d.strategy_version == STRATEGY_VERSION
        assert d.scoring_version == SCORING_VERSION
        assert d.risk_version == RISK_VERSION

    def test_versions_helper_matches_the_decision(self):
        v = strategy_versions()
        d = shared_evaluate(context())
        assert v["strategy_version"] == d.strategy_version
        assert v["scoring_version"] == d.scoring_version
        assert v["risk_version"] == d.risk_version


class TestUnscorableWalletIsWatchNotSkip:
    def test_insufficient_evidence_produces_watch(self):
        """The behavioural difference between the two old implementations."""
        d = shared_evaluate(context(intelligence=Snapshot(scorable=False)))
        assert d.action == ACTION_WATCH
        assert d.insufficient_evidence is True

    def test_watch_collapses_to_skip_but_says_why(self):
        d = shared_evaluate(context(intelligence=Snapshot(scorable=False)))
        action, reasons = decision_to_copy_skip(d)
        assert action == "SKIP"
        assert any("WATCH" in r for r in reasons)
        assert any("not a judgement that the wallet is bad" in r for r in reasons)


class TestNoSecondImplementation:
    def test_backtest_routes_through_the_shared_evaluator(self):
        """Assert the structure, not a call site (G2-B Gate B).

        The legacy gates were removed outright, so `_decide` no longer
        makes any strategy judgement. The replay is where the shared
        evaluator is called, and `_decide` now raises if the intelligent
        path ever reaches it.
        """
        import inspect
        from app.services.replay import backtest_engine

        replay_src = inspect.getsource(backtest_engine._run_portfolio)
        assert "evaluate_strategy" in replay_src
        assert "build_context" in replay_src

        decide_src = inspect.getsource(backtest_engine._decide)
        assert "raise RuntimeError" in decide_src
        # None of the removed gate semantics may reappear here.
        for gate in ("min_wallet_score", "max_entry_deviation_pct",
                     "min_liquidity_proxy_sol", "skip_deteriorating"):
            assert gate not in decide_src, (
                f"{gate} reappeared in the backtest's own decision path"
            )

    def test_config_has_no_bypass_flag(self):
        import dataclasses
        from app.services.replay.backtest_engine import BacktestConfig

        fields = {f.name for f in dataclasses.fields(BacktestConfig)}
        assert "use_shared_strategy" not in fields
        assert "evaluate_in_replay" not in fields

    def test_shared_module_is_the_only_evaluator(self):
        import inspect
        from app.services.strategy import shared

        src = inspect.getsource(shared.evaluate)
        assert "_runtime.evaluate" in src

    def test_missing_executable_price_refuses_in_both_paths(self):
        ctx = context(executable_price_sol=None)
        live = StrategyRuntime().evaluate(ctx)
        backtest = shared_evaluate(ctx)
        assert live.action == backtest.action
        assert not live.risk_approved
        assert any("executable price" in r.lower() for r in live.reasons)
