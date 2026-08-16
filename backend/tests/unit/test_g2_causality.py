"""Causality, leakage and reconstruction integrity (G2 §2-§5).

Each test here corresponds to a defect that was present and measurable,
not a hypothetical. The partial-exit case in particular turned a +0.4 SOL
trade into a -0.1 SOL loss, which corrupted every wallet metric and every
research label derived from it.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from app.models.transaction import DataQuality
from app.services.intelligence.price_series import PricePoint, TokenPriceSeries
from app.services.intelligence.wallet_analyzer import WalletAnalyzer

SOL = "So11111111111111111111111111111111111111112"
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def pt(seconds: float, price: float, volume: float = 1.0) -> PricePoint:
    return PricePoint(
        timestamp=T0 + timedelta(seconds=seconds),
        price_sol=price,
        volume_sol=volume,
        signature=f"sig{seconds}",
    )


class Swap:
    """Minimal stand-in for a stored swap transaction."""

    def __init__(self, sig, tin, tout, tin_amt, tout_amt, value_sol, when):
        self.signature = sig
        self.token_in_address = tin
        self.token_out_address = tout
        self.token_in_amount = tin_amt
        self.token_out_amount = tout_amt
        self.value_sol = value_sol
        self.block_time = when
        self.token_out_symbol = None
        self.is_swap = True
        self.success = True


# ── §2 Executable price must be causal ───────────────────────────────
class TestExecutablePriceCausality:
    def test_print_before_execution_only_is_not_executable(self):
        """A past print is where it traded then, not a fill for us."""
        series = TokenPriceSeries("TOK", [pt(0, 1.0)])
        lookup = series.executable_price_at(T0 + timedelta(seconds=60))
        assert lookup.price_sol is None
        assert lookup.quality == DataQuality.MISSING
        assert "at or after" in lookup.note

    def test_print_after_execution_is_executable(self):
        series = TokenPriceSeries("TOK", [pt(30, 2.0)])
        lookup = series.executable_price_at(T0)
        assert lookup.price_sol == 2.0
        assert lookup.quality == DataQuality.EXACT

    def test_first_valid_print_after_execution_is_used(self):
        """Not the closest, not the best — the FIRST one we could hit."""
        series = TokenPriceSeries("TOK", [pt(-60, 9.9), pt(10, 1.0), pt(20, 5.0)])
        lookup = series.executable_price_at(T0)
        assert lookup.price_sol == 1.0

    def test_large_gap_after_execution_is_missing(self):
        series = TokenPriceSeries("TOK", [pt(10_000, 3.0)])
        lookup = series.executable_price_at(T0)
        assert lookup.price_sol is None
        assert lookup.quality == DataQuality.MISSING
        assert "beyond" in lookup.note

    def test_executable_price_never_interpolates_across_the_moment(self):
        """The old path blended a before and an after print into a fill."""
        series = TokenPriceSeries("TOK", [pt(-200, 1.0), pt(200, 3.0)])
        lookup = series.executable_price_at(T0)
        # 200s ahead is inside the 300s wait window, so we fill at the
        # real later print — never at an interpolated 2.0.
        assert lookup.price_sol == 3.0
        assert lookup.price_sol != 2.0

    def test_price_at_delegates_to_the_executable_path(self):
        """Callers must not be able to pick the non-causal one by accident."""
        series = TokenPriceSeries("TOK", [pt(-100, 1.0)])
        assert series.price_at(T0).price_sol is series.executable_price_at(T0).price_sol

    def test_diagnostic_path_is_labelled_and_separate(self):
        series = TokenPriceSeries("TOK", [pt(-200, 1.0), pt(200, 3.0)])
        diag = series.diagnostic_price_at(T0)
        assert diag.price_sol == pytest.approx(2.0)
        assert "DIAGNOSTIC ONLY" in diag.note
        assert "Not executable" in diag.note

    def test_empty_series_is_missing_not_zero(self):
        lookup = TokenPriceSeries("TOK", []).executable_price_at(T0)
        assert lookup.price_sol is None
        assert lookup.quality == DataQuality.MISSING


# ── §3 Liquidity must not see the future ─────────────────────────────
class TestLiquidityCausality:
    def test_future_volume_does_not_change_a_past_feature(self):
        """The leakage test the spec asks for, with future trades added."""
        before_only = [pt(-600, 1.0, volume=5.0), pt(-60, 1.0, volume=3.0)]
        at_t = TokenPriceSeries("TOK", before_only).liquidity_proxy_sol(T0)

        with_future = before_only + [
            pt(60, 1.0, volume=1000.0),
            pt(600, 1.0, volume=2000.0),
        ]
        after_append = TokenPriceSeries("TOK", with_future).liquidity_proxy_sol(T0)

        assert at_t == after_append, (
            "appending trades after T changed the liquidity feature at T"
        )
        assert at_t == pytest.approx(8.0)

    def test_only_prints_at_or_before_the_moment_count(self):
        series = TokenPriceSeries("TOK", [
            pt(-60, 1.0, volume=2.0),
            pt(0, 1.0, volume=3.0),
            pt(1, 1.0, volume=99.0),
        ])
        assert series.liquidity_proxy_sol(T0) == pytest.approx(5.0)

    def test_window_is_bounded_backwards(self):
        series = TokenPriceSeries("TOK", [
            pt(-31 * 60, 1.0, volume=100.0),
            pt(-60, 1.0, volume=4.0),
        ])
        assert series.liquidity_proxy_sol(T0, window_minutes=30) == pytest.approx(4.0)

    def test_no_prior_volume_is_none_not_zero(self):
        series = TokenPriceSeries("TOK", [pt(60, 1.0, volume=10.0)])
        assert series.liquidity_proxy_sol(T0) is None


# ── §4 Partial-exit cost basis ───────────────────────────────────────
class TestPartialExitAccounting:
    def _analyze(self, swaps):
        return WalletAnalyzer().reconstruct_trades(swaps, "W")

    def test_the_worked_example_from_the_spec(self):
        """BUY 100 @1.0, SELL 30 @0.5, SELL 70 @0.9 → +0.4 SOL, not -0.1."""
        trades = self._analyze([
            Swap("b1", SOL, "TOK", 1.0, 100.0, 1.0, T0),
            Swap("s1", "TOK", SOL, 30.0, 0.5, 0.5, T0 + timedelta(hours=1)),
            Swap("s2", "TOK", SOL, 70.0, 0.9, 0.9, T0 + timedelta(hours=2)),
        ])
        closed = [t for t in trades if not t.is_open]
        assert len(closed) == 1
        t = closed[0]
        assert t.realized_pnl_sol == pytest.approx(0.4)
        assert t.return_pct == pytest.approx(40.0)
        assert t.realized_proceeds_sol == pytest.approx(1.4)
        assert t.realized_cost_sol == pytest.approx(1.0)

    def test_partial_exit_relieves_only_its_share_of_cost(self):
        trades = self._analyze([
            Swap("b1", SOL, "TOK", 2.0, 100.0, 2.0, T0),
            Swap("s1", "TOK", SOL, 25.0, 0.6, 0.6, T0 + timedelta(hours=1)),
        ])
        open_pos = [t for t in trades if t.is_open][0]
        # 25% sold → 0.5 SOL of the 2.0 cost relieved, 1.5 remains.
        assert open_pos.realized_cost_sol == pytest.approx(0.5)
        assert open_pos.remaining_cost_basis_sol == pytest.approx(1.5)
        assert open_pos.remaining_amount == pytest.approx(75.0)
        assert open_pos.partial_exits[0]["realized_pnl_sol"] == pytest.approx(0.1)

    def test_multiple_partial_exits_accumulate_correctly(self):
        trades = self._analyze([
            Swap("b1", SOL, "TOK", 1.0, 100.0, 1.0, T0),
            Swap("s1", "TOK", SOL, 25.0, 0.4, 0.4, T0 + timedelta(hours=1)),
            Swap("s2", "TOK", SOL, 25.0, 0.4, 0.4, T0 + timedelta(hours=2)),
            Swap("s3", "TOK", SOL, 50.0, 0.7, 0.7, T0 + timedelta(hours=3)),
        ])
        t = [x for x in trades if not x.is_open][0]
        assert t.realized_proceeds_sol == pytest.approx(1.5)
        assert t.realized_cost_sol == pytest.approx(1.0)
        assert t.realized_pnl_sol == pytest.approx(0.5)

    def test_scaling_in_then_partial_exit(self):
        trades = self._analyze([
            Swap("b1", SOL, "TOK", 1.0, 100.0, 1.0, T0),
            Swap("b2", SOL, "TOK", 1.0, 100.0, 1.0, T0 + timedelta(minutes=10)),
            Swap("s1", "TOK", SOL, 100.0, 1.5, 1.5, T0 + timedelta(hours=1)),
        ])
        pos = [t for t in trades if t.is_open][0]
        # Half of a 2.0 cost basis relieved.
        assert pos.realized_cost_sol == pytest.approx(1.0)
        assert pos.remaining_cost_basis_sol == pytest.approx(1.0)
        assert pos.remaining_amount == pytest.approx(100.0)

    def test_full_exit_in_one_sale_is_unchanged(self):
        trades = self._analyze([
            Swap("b1", SOL, "TOK", 1.0, 100.0, 1.0, T0),
            Swap("s1", "TOK", SOL, 100.0, 1.3, 1.3, T0 + timedelta(hours=1)),
        ])
        t = [x for x in trades if not x.is_open][0]
        assert t.realized_pnl_sol == pytest.approx(0.3)
        assert t.return_pct == pytest.approx(30.0)

    def test_loss_is_still_a_loss(self):
        trades = self._analyze([
            Swap("b1", SOL, "TOK", 1.0, 100.0, 1.0, T0),
            Swap("s1", "TOK", SOL, 50.0, 0.2, 0.2, T0 + timedelta(hours=1)),
            Swap("s2", "TOK", SOL, 50.0, 0.3, 0.3, T0 + timedelta(hours=2)),
        ])
        t = [x for x in trades if not x.is_open][0]
        assert t.realized_pnl_sol == pytest.approx(-0.5)

    def test_open_position_has_no_realised_pnl(self):
        trades = self._analyze([Swap("b1", SOL, "TOK", 1.0, 100.0, 1.0, T0)])
        pos = trades[0]
        assert pos.is_open
        assert pos.realized_pnl_sol is None

    def test_positions_in_different_tokens_do_not_interfere(self):
        trades = self._analyze([
            Swap("b1", SOL, "AAA", 1.0, 100.0, 1.0, T0),
            Swap("b2", SOL, "BBB", 2.0, 200.0, 2.0, T0 + timedelta(minutes=1)),
            Swap("s1", "AAA", SOL, 100.0, 1.5, 1.5, T0 + timedelta(hours=1)),
        ])
        closed = [t for t in trades if not t.is_open]
        assert len(closed) == 1
        assert closed[0].token_address == "AAA"
        assert closed[0].realized_pnl_sol == pytest.approx(0.5)


# ── §5 Token-to-token must not fabricate a SOL trade ─────────────────
class TestTokenToTokenClassification:
    def test_token_to_token_creates_no_trade(self):
        analyzer = WalletAnalyzer()
        trades = analyzer.reconstruct_trades(
            [Swap("t1", "AAA", "BBB", 5.0, 7.0, None, T0)], "W"
        )
        assert trades == []
        assert len(analyzer.last_non_copyable) == 1
        assert analyzer.last_non_copyable[0]["classification"] == "TOKEN_TO_TOKEN"

    def test_token_to_token_does_not_open_a_position_to_sell_into(self):
        """Otherwise a later SOL sale would invent a round trip."""
        analyzer = WalletAnalyzer()
        trades = analyzer.reconstruct_trades([
            Swap("t1", "AAA", "BBB", 5.0, 7.0, None, T0),
            Swap("s1", "BBB", SOL, 7.0, 3.0, 3.0, T0 + timedelta(hours=1)),
        ], "W")
        assert trades == [], "a SOL sale matched a fabricated token-to-token entry"

    def test_sol_buy_is_still_classified_as_a_buy(self):
        trades = WalletAnalyzer().reconstruct_trades(
            [Swap("b1", SOL, "TOK", 1.0, 100.0, 1.0, T0)], "W"
        )
        assert len(trades) == 1
        assert trades[0].side == "BUY"

    def test_non_copyable_swaps_are_recorded_for_reconciliation(self):
        analyzer = WalletAnalyzer()
        analyzer.reconstruct_trades([
            Swap("t1", "AAA", "BBB", 1.0, 1.0, None, T0),
            Swap("t2", "CCC", "DDD", 1.0, 1.0, None, T0 + timedelta(minutes=1)),
        ], "W")
        assert len(analyzer.last_non_copyable) == 2
        for row in analyzer.last_non_copyable:
            assert row["reason"]


# ── §8 Synthetic prints must not become market prices ────────────────
class TestPriceSeriesProvenance:
    def test_build_price_series_filters_by_provenance(self):
        import inspect
        from app.services.intelligence import price_series

        src = inspect.getsource(price_series.build_price_series)
        assert "counts_as_evidence" in src
        assert "evidence_wallet_ids" in src
