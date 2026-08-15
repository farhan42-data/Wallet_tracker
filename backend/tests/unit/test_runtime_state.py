"""Tests for the trading runtime state gate (§105, §106, §107).

These cover the deterministic decision "may the system open a new trade?".
The gate must fail closed.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.services.runtime.state import (
    can_open_new_trades,
    state_to_dict,
    VALID_MODES,
    TRADING_MODES,
)


class FakeState:
    """Minimal stand-in for the SystemRuntimeState ORM object."""

    def __init__(
        self,
        trading_mode="OFF",
        is_paused=False,
        emergency_stop_active=False,
        emergency_stopped_at=None,
        emergency_stop_reason=None,
        previous_trading_mode=None,
        last_mode_change_at=None,
    ):
        self.trading_mode = trading_mode
        self.is_paused = is_paused
        self.emergency_stop_active = emergency_stop_active
        self.emergency_stopped_at = emergency_stopped_at
        self.emergency_stop_reason = emergency_stop_reason
        self.previous_trading_mode = previous_trading_mode
        self.last_mode_change_at = last_mode_change_at


class TestTradingGate:
    def test_off_mode_blocks(self):
        allowed, reasons = can_open_new_trades(FakeState(trading_mode="OFF"))
        assert allowed is False
        assert "Trading mode is OFF" in reasons

    @pytest.mark.parametrize("mode", ["PAPER", "SHADOW", "LIVE"])
    def test_trading_modes_allow_when_clean(self, mode):
        allowed, reasons = can_open_new_trades(FakeState(trading_mode=mode))
        assert allowed is True
        assert reasons == []

    def test_paused_blocks(self):
        allowed, reasons = can_open_new_trades(
            FakeState(trading_mode="PAPER", is_paused=True)
        )
        assert allowed is False
        assert "Trading is paused" in reasons

    def test_emergency_stop_blocks(self):
        allowed, reasons = can_open_new_trades(
            FakeState(trading_mode="PAPER", emergency_stop_active=True)
        )
        assert allowed is False
        assert "Emergency stop is active" in reasons

    def test_emergency_stop_blocks_even_in_live(self):
        """Emergency stop must override everything (§78)."""
        allowed, reasons = can_open_new_trades(
            FakeState(trading_mode="LIVE", emergency_stop_active=True)
        )
        assert allowed is False

    def test_all_blockers_reported_together(self):
        """The user should see every reason, not just the first."""
        allowed, reasons = can_open_new_trades(
            FakeState(
                trading_mode="OFF",
                is_paused=True,
                emergency_stop_active=True,
            )
        )
        assert allowed is False
        assert len(reasons) == 3

    def test_unknown_mode_fails_closed(self):
        """An unrecognized mode must block, never default to allowing."""
        allowed, reasons = can_open_new_trades(FakeState(trading_mode="BOGUS"))
        assert allowed is False
        assert any("Unknown trading mode" in r for r in reasons)

    def test_empty_mode_fails_closed(self):
        allowed, _ = can_open_new_trades(FakeState(trading_mode=""))
        assert allowed is False


class TestSerialization:
    def test_state_to_dict_shape(self):
        now = datetime.now(timezone.utc)
        d = state_to_dict(
            FakeState(
                trading_mode="PAPER",
                emergency_stopped_at=now,
                emergency_stop_reason="test",
                previous_trading_mode="OFF",
                last_mode_change_at=now,
            )
        )
        assert d["mode"] == "PAPER"
        assert d["can_open_new_trades"] is True
        assert d["blocking_reasons"] == []
        assert d["emergency_stopped_at"] == now.isoformat()
        assert d["previous_mode"] == "OFF"

    def test_state_to_dict_handles_nulls(self):
        d = state_to_dict(FakeState())
        assert d["emergency_stopped_at"] is None
        assert d["last_mode_change_at"] is None
        assert d["can_open_new_trades"] is False


class TestModeConstants:
    def test_off_is_valid_but_not_a_trading_mode(self):
        assert "OFF" in VALID_MODES
        assert "OFF" not in TRADING_MODES

    def test_trading_modes_are_subset_of_valid(self):
        assert set(TRADING_MODES).issubset(set(VALID_MODES))
