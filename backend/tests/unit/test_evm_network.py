"""The EVM chain gate — PHASE 6.

`require_evm_chain` is the EVM sibling of `network.require_network`: chain
equality first, then the kill switch / wrapping key / mainnet
double-switch. These tests pin that a testnet transaction needs only the
kill switch and a key, that a mainnet transaction additionally needs the
deliberate allow-switch, and that a transaction for the wrong chain is
refused outright — the replay boundary an EIP-155 signature exists to
enforce. Offline: settings are monkeypatched, no node.
"""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.services.execution import evm_network as sut
from app.services.execution import keyvault
from app.services.execution.evm_network import (
    MAINNET_CHAIN_ID,
    TESTNET_CHAIN_ID,
    EvmNetworkNotPermitted,
    configured_evm_chain_id,
    evm_execution_permitted,
    require_evm_chain,
)


@pytest.fixture
def key_configured(monkeypatch):
    monkeypatch.setenv(keyvault.ENV_KEY_NAME, keyvault.generate_wrapping_key())


@pytest.fixture
def kill_switch_on(monkeypatch):
    monkeypatch.setattr(settings, "TRADING_ENABLED", True, raising=False)


def _network(monkeypatch, value):
    monkeypatch.setattr(settings, "EXECUTION_EVM_NETWORK", value, raising=False)


def _allow_mainnet(monkeypatch, value):
    monkeypatch.setattr(settings, "EXECUTION_EVM_ALLOW_MAINNET", value, raising=False)


# ── Chain-id resolution ──────────────────────────────────────────────────

def test_network_name_maps_to_chain_id(monkeypatch):
    _network(monkeypatch, "testnet")
    assert configured_evm_chain_id() == TESTNET_CHAIN_ID == 46630
    _network(monkeypatch, "mainnet")
    assert configured_evm_chain_id() == MAINNET_CHAIN_ID == 4663


def test_unrecognised_network_fails_closed_to_testnet(monkeypatch):
    _network(monkeypatch, "main")   # not exactly "mainnet"
    assert configured_evm_chain_id() == MAINNET_CHAIN_ID  # "main" is an accepted alias
    _network(monkeypatch, "gibberish")
    assert configured_evm_chain_id() == TESTNET_CHAIN_ID


# ── Testnet: kill switch + key only ──────────────────────────────────────

def test_testnet_permitted_with_switch_and_key(monkeypatch, kill_switch_on, key_configured):
    _network(monkeypatch, "testnet")
    require_evm_chain(TESTNET_CHAIN_ID)  # does not raise
    allowed, reasons = evm_execution_permitted()
    assert allowed and reasons == []


def test_testnet_blocked_without_kill_switch(monkeypatch, key_configured):
    monkeypatch.setattr(settings, "TRADING_ENABLED", False, raising=False)
    _network(monkeypatch, "testnet")
    with pytest.raises(EvmNetworkNotPermitted, match="TRADING_ENABLED"):
        require_evm_chain(TESTNET_CHAIN_ID)


# ── Mainnet: needs the second, deliberate switch ─────────────────────────

def test_mainnet_blocked_until_allow_switch(monkeypatch, kill_switch_on, key_configured):
    _network(monkeypatch, "mainnet")
    _allow_mainnet(monkeypatch, False)
    with pytest.raises(EvmNetworkNotPermitted, match="EXECUTION_EVM_ALLOW_MAINNET"):
        require_evm_chain(MAINNET_CHAIN_ID)

    _allow_mainnet(monkeypatch, True)
    require_evm_chain(MAINNET_CHAIN_ID)  # now permitted


# ── Equality: the replay boundary ────────────────────────────────────────

def test_wrong_chain_is_refused_even_when_otherwise_permitted(
    monkeypatch, kill_switch_on, key_configured
):
    _network(monkeypatch, "testnet")
    # A mainnet chain ID handed to a testnet deployment: a key funded on
    # testnet must never sign a mainnet transaction.
    with pytest.raises(EvmNetworkNotPermitted, match="must not be crossed"):
        require_evm_chain(MAINNET_CHAIN_ID)
