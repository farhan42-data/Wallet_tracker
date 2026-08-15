"""Tests for the Decision Engine — COPY/SKIP/WATCH logic."""

import pytest

from app.services.decision.engine import DecisionEngine, SignalContext


class TestDecisionEngine:
    def setup_method(self):
        self.engine = DecisionEngine()

    def _make_context(self, **overrides) -> SignalContext:
        defaults = {
            "wallet_address": "TestWallet111111111111111111111111111111",
            "wallet_skill_score": 80.0,
            "wallet_trades_count": 200,
            "side": "BUY",
            "token_address": "TokenA111111111111111111111111111111111111",
            "token_symbol": "TOKEN-A",
            "source_entry_price": 0.001,
            "source_quantity": 1000000.0,
            "source_value_usd": 100.0,
            "current_price": 0.00102,  # +2% deviation
            "market_cap_usd": 50000.0,
            "liquidity_usd": 10000.0,
            "token_risk_level": "MEDIUM",
            "token_age_minutes": 30.0,
            "detection_latency_ms": 1500,
            "min_skill_score": 60.0,
            "max_entry_deviation_pct": 5.0,
            "allowed_risk_levels": ["LOW", "MEDIUM"],
        }
        defaults.update(overrides)
        return SignalContext(**defaults)

    def test_good_signal_copies(self):
        """High skill, low deviation, good liquidity, low latency → COPY."""
        ctx = self._make_context(
            wallet_skill_score=90.0,
            current_price=0.00101,  # +1% deviation — very close
            liquidity_usd=50000.0,
            detection_latency_ms=500,
        )
        decision = self.engine.evaluate(ctx)
        assert decision.outcome == "COPY"
        assert decision.copy_score > 70

    def test_low_skill_skips(self):
        """Wallet skill below minimum → SKIP."""
        ctx = self._make_context(wallet_skill_score=40.0)
        decision = self.engine.evaluate(ctx)
        assert decision.outcome == "SKIP"

    def test_high_deviation_skips(self):
        """Price moved too far → SKIP (core feature §15)."""
        ctx = self._make_context(current_price=0.0013)  # +30% deviation
        decision = self.engine.evaluate(ctx)
        assert decision.outcome == "SKIP"
        assert any("deviation" in r.lower() or "price" in r.lower() for r in decision.reasons)

    def test_high_risk_token_skips(self):
        """HIGH risk token not in allowed list → SKIP."""
        ctx = self._make_context(token_risk_level="HIGH")
        decision = self.engine.evaluate(ctx)
        assert decision.outcome == "SKIP"

    def test_low_liquidity_skips(self):
        """Very low liquidity → SKIP."""
        ctx = self._make_context(liquidity_usd=500.0)
        decision = self.engine.evaluate(ctx)
        assert decision.outcome == "SKIP"

    def test_missing_price_skips(self):
        """Missing price data → SKIP."""
        ctx = self._make_context(source_entry_price=0.0, current_price=0.0)
        decision = self.engine.evaluate(ctx)
        assert decision.outcome == "SKIP"

    def test_borderline_watches(self):
        """Score near threshold → WATCH."""
        ctx = self._make_context(
            wallet_skill_score=62.0,
            current_price=0.00104,  # +4% deviation (near limit)
            liquidity_usd=2000.0,
            detection_latency_ms=8000,
        )
        decision = self.engine.evaluate(ctx)
        # Should be either WATCH or SKIP, not COPY
        assert decision.outcome in ("WATCH", "SKIP")
