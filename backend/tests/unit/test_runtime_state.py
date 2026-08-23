"""Tests for the trading runtime state gate (§105, §106, §107).

These cover the deterministic decision "may the system open a new trade?".
The gate must fail closed.

`can_open_new_trades` now answers about TWO switches, not one: the
deployment kill switch `TRADING_ENABLED`, and the database
`trading_mode`. Most tests in this module examine the database
dimension, so they hold the kill switch OPEN explicitly via the autouse
fixture below. That dependency used to be implicit and invisible — the
tests passed only because the gate ignored the kill switch entirely
(BLOCKER 0). `TestDeploymentKillSwitch` covers the other dimension.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from app.core.config import settings
from app.services.runtime.state import (
    can_open_new_trades,
    execution_enabled,
    live_execution_supported,
    state_to_dict,
    SIGNING_MODES,
    VALID_MODES,
    TRADING_MODES,
)


@pytest.fixture(autouse=True)
def _kill_switch_open(monkeypatch):
    """Isolate the database dimension by opening the deployment gate.

    Explicit, because the alternative is a suite whose result depends on
    whatever `.env` happened to contain on the machine running it.
    """
    monkeypatch.setattr(settings, "TRADING_ENABLED", True)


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

    @pytest.mark.parametrize("mode", ["PAPER", "SHADOW"])
    def test_trading_modes_allow_when_clean(self, mode):
        allowed, reasons = can_open_new_trades(FakeState(trading_mode=mode))
        assert allowed is True
        assert reasons == []

    def test_live_is_blocked_while_no_signer_exists(self):
        """LIVE is structurally unreachable, not merely refused by a route.

        `POST /api/trading/mode` rejects LIVE, but that only protects the
        one path that writes through it. A `trading_mode = 'LIVE'` row
        arriving by migration or manual SQL used to sail straight through
        the execution gate.
        """
        assert live_execution_supported() is False, (
            "a signer now exists; this test and the execution matrix must "
            "be rewritten deliberately, not deleted"
        )
        allowed, reasons = can_open_new_trades(FakeState(trading_mode="LIVE"))
        assert allowed is False
        assert any("secure signer" in r for r in reasons), reasons

    def test_live_is_blocked_at_the_execution_boundary_too(self):
        """Not just for OPENING — LIVE may not mutate execution at all."""
        allowed, reasons = execution_enabled(FakeState(trading_mode="LIVE"))
        assert allowed is False
        assert any("secure signer" in r for r in reasons), reasons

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

    def test_open_gate_is_never_weaker_than_the_execution_gate(self):
        """`can_open_new_trades` must imply `execution_enabled`.

        Property, not example: opening a position is a strict superset of
        executing at all, so no state may permit the former while
        refusing the latter. Previously the two functions listed their
        conditions independently and nothing held them in that order.
        """
        for mode in VALID_MODES + ("BOGUS",):
            for paused in (False, True):
                for stopped in (False, True):
                    st = FakeState(
                        trading_mode=mode,
                        is_paused=paused,
                        emergency_stop_active=stopped,
                    )
                    can_open, _ = can_open_new_trades(st)
                    can_exec, _ = execution_enabled(st)
                    assert not (can_open and not can_exec), (
                        f"mode={mode} paused={paused} stopped={stopped} may "
                        f"open a trade but may not execute"
                    )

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


class TestDeploymentKillSwitch:
    """TRADING_ENABLED=false is absolute, in every database mode.

    The other dimension. `.env` said TRADING_MODE=OFF and
    TRADING_ENABLED=false while the database row said PAPER — the mode
    the dashboard displayed. The gate read only the database, so the
    operator's kill switch did nothing at all (BLOCKER 0).
    """

    @pytest.fixture(autouse=True)
    def _kill_switch_closed(self, monkeypatch):
        monkeypatch.setattr(settings, "TRADING_ENABLED", False)

    @pytest.mark.parametrize("mode", list(VALID_MODES))
    def test_execution_blocked_in_every_mode(self, mode):
        allowed, reasons = execution_enabled(FakeState(trading_mode=mode))
        assert allowed is False, (
            f"TRADING_ENABLED=false permitted execution in mode {mode}"
        )
        assert any("TRADING_ENABLED" in r for r in reasons), reasons

    @pytest.mark.parametrize("mode", list(VALID_MODES))
    def test_opening_blocked_in_every_mode(self, mode):
        allowed, reasons = can_open_new_trades(FakeState(trading_mode=mode))
        assert allowed is False, (
            f"TRADING_ENABLED=false permitted opening in mode {mode}"
        )

    def test_the_reason_is_reported_not_silent(self):
        """An operator must be able to see WHICH switch stopped them."""
        _, reasons = execution_enabled(FakeState(trading_mode="PAPER"))
        assert any("kill switch" in r for r in reasons), reasons

    def test_serialized_state_admits_execution_is_disabled(self):
        """The API must not report PAPER as though it were executing."""
        d = state_to_dict(FakeState(trading_mode="PAPER"))
        assert d["mode"] == "PAPER"
        assert d["execution_enabled"] is False
        assert d["can_open_new_trades"] is False
        assert d["execution_blocking_reasons"], (
            "execution is disabled but no reason was surfaced"
        )
