"""The LIVE gate is per-chain — PHASE 6.

On a Robinhood deployment, route_entry must consult the EVM switches, not
the Solana ones: real ETH moving cannot be authorised by a leftover
Solana EXECUTION_NETWORK. Offline — settings monkeypatched, no node.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from app.core.config import settings
from app.services.execution import keyvault
from app.services.execution.router import ROUTE_LIVE_DEFERRED, ROUTE_NONE, route_entry


@pytest.fixture
def robinhood(monkeypatch):
    monkeypatch.setattr(settings, "ACTIVE_CHAIN", "ROBINHOOD", raising=False)
    monkeypatch.setattr(settings, "EXECUTION_EVM_NETWORK", "testnet", raising=False)


def _live_state():
    return SimpleNamespace(trading_mode="LIVE")


def test_robinhood_live_blocked_when_evm_kill_switch_off(robinhood, monkeypatch):
    monkeypatch.setattr(settings, "TRADING_ENABLED", False, raising=False)
    monkeypatch.setenv(keyvault.ENV_KEY_NAME, keyvault.generate_wrapping_key())
    route = route_entry(_live_state())
    assert route.route == ROUTE_NONE
    assert route.execution_mode == "LIVE_BLOCKED"
    assert any("TRADING_ENABLED" in r for r in route.reasons)


def test_robinhood_live_deferred_when_evm_gate_satisfied(robinhood, monkeypatch):
    monkeypatch.setattr(settings, "TRADING_ENABLED", True, raising=False)
    monkeypatch.setenv(keyvault.ENV_KEY_NAME, keyvault.generate_wrapping_key())
    route = route_entry(_live_state())
    assert route.route == ROUTE_LIVE_DEFERRED
    assert route.execution_mode == "LIVE"


def test_robinhood_mainnet_still_needs_the_evm_allow_switch(robinhood, monkeypatch):
    monkeypatch.setattr(settings, "TRADING_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "EXECUTION_EVM_NETWORK", "mainnet", raising=False)
    monkeypatch.setattr(settings, "EXECUTION_EVM_ALLOW_MAINNET", False, raising=False)
    monkeypatch.setenv(keyvault.ENV_KEY_NAME, keyvault.generate_wrapping_key())
    route = route_entry(_live_state())
    assert route.route == ROUTE_NONE
    assert any("EXECUTION_EVM_ALLOW_MAINNET" in r for r in route.reasons)
