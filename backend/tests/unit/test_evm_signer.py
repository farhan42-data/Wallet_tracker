"""The EVM delegated signer — PHASE 6.

Everything here is offline: a freshly generated secp256k1 key, encrypted
through the real `keyvault` with a test wrapping key, then signed and
recovered. No node, no database. The properties pinned are the ones that
make the signer safe to hand a funded key:

  * a transaction signed by the wallet recovers to that wallet;
  * only an active delegated signer can sign;
  * a key whose address does not match its row is refused;
  * the kill switch and a configured wrapping key are enforced;
  * a transaction with no chainId is refused (replay safety);
  * `approve` calldata is correct, and an unbounded allowance is refused
    unless asked for in as many words.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from eth_account import Account
from eth_utils import to_checksum_address

from app.services.execution import evm_signer as sut
from app.services.execution import keyvault
from app.services.execution.evm_network import EvmNetworkNotPermitted
from app.services.execution.evm_signer import (
    ERC20_APPROVE_SELECTOR,
    EvmDelegatedSigner,
    EvmSigningRefused,
    build_eip1559_transaction,
    encode_erc20_approve,
)

# Testnet, so the default config permits it once the kill switch is on —
# a mainnet chain ID would additionally require EXECUTION_EVM_ALLOW_MAINNET.
CHAIN_ID = 46630
SPENDER = to_checksum_address("0x" + "cd" * 20)
TO = to_checksum_address("0x" + "ab" * 20)


@pytest.fixture
def wrapping_key(monkeypatch):
    monkeypatch.setenv(keyvault.ENV_KEY_NAME, keyvault.generate_wrapping_key())


@pytest.fixture
def trading_on(monkeypatch):
    # The kill switch defaults off; the signer must refuse until it is on.
    from app.core.config import settings
    monkeypatch.setattr(settings, "TRADING_ENABLED", True, raising=False)


def _signer_wallet(account) -> SimpleNamespace:
    """An ExecutionWallet-shaped stand-in holding `account`'s encrypted key."""
    stored, _version = keyvault.encrypt_secret(account.key, address=account.address)
    return SimpleNamespace(
        address=account.address,
        encrypted_secret=stored,
        can_sign=True,
        is_active=True,
        kind=SimpleNamespace(value="DELEGATED_SIGNER"),
    )


def _tx(nonce=0):
    return build_eip1559_transaction(
        chain_id=CHAIN_ID, nonce=nonce, to=TO, value=0, data=b"",
        gas=120_000, max_fee_per_gas=2_000_000_000,
        max_priority_fee_per_gas=1_000_000_000,
    )


# ── The core property: a signed tx recovers to the signer ────────────────

def test_signed_transaction_recovers_to_the_wallet(wrapping_key, trading_on):
    acct = Account.create()
    signer = EvmDelegatedSigner(_signer_wallet(acct))

    raw = signer.sign_transaction(_tx(nonce=5))

    assert raw.startswith("0x")
    assert Account.recover_transaction(raw) == acct.address
    assert signer.public_key == acct.address


def test_refuses_a_key_that_does_not_match_its_row(wrapping_key, trading_on):
    # Ciphertext for one key, but the row claims a different address. The
    # AAD is bound to the claimed address, so decrypt itself fails —
    # scrubbed to a generic refusal, never echoing key bytes.
    acct = Account.create()
    wallet = _signer_wallet(acct)
    wallet.address = Account.create().address  # a different address
    with pytest.raises(EvmSigningRefused):
        EvmDelegatedSigner(wallet).sign_transaction(_tx())


# ── Refusals ─────────────────────────────────────────────────────────────

def test_identity_wallet_cannot_be_constructed_as_a_signer():
    identity = SimpleNamespace(
        address=Account.create().address, encrypted_secret=None,
        can_sign=False, is_active=True,
        kind=SimpleNamespace(value="WALLET_IDENTITY"),
    )
    with pytest.raises(EvmSigningRefused):
        EvmDelegatedSigner(identity)


def test_kill_switch_off_refuses_even_with_a_valid_key(wrapping_key, monkeypatch):
    from app.core.config import settings
    monkeypatch.setattr(settings, "TRADING_ENABLED", False, raising=False)
    acct = Account.create()
    with pytest.raises(EvmNetworkNotPermitted, match="TRADING_ENABLED"):
        EvmDelegatedSigner(_signer_wallet(acct)).sign_transaction(_tx())


def test_missing_wrapping_key_refuses(monkeypatch, trading_on):
    acct = Account.create()
    # Build the wallet while a key exists, then remove it before signing.
    monkeypatch.setenv(keyvault.ENV_KEY_NAME, keyvault.generate_wrapping_key())
    wallet = _signer_wallet(acct)
    monkeypatch.delenv(keyvault.ENV_KEY_NAME, raising=False)
    with pytest.raises(EvmNetworkNotPermitted, match=keyvault.ENV_KEY_NAME):
        EvmDelegatedSigner(wallet).sign_transaction(_tx())


def test_transaction_without_chainid_is_refused(wrapping_key, trading_on):
    acct = Account.create()
    signer = EvmDelegatedSigner(_signer_wallet(acct))
    tx = _tx()
    tx["chainId"] = 0
    with pytest.raises(EvmSigningRefused, match="chain"):
        signer.sign_transaction(tx)


# ── build_eip1559_transaction ────────────────────────────────────────────

def test_builder_echoes_the_caller_supplied_nonce_and_chain():
    tx = build_eip1559_transaction(
        chain_id=CHAIN_ID, nonce=9, to=TO, gas=21_000,
        max_fee_per_gas=5, max_priority_fee_per_gas=1,
    )
    assert tx["type"] == 2
    assert tx["chainId"] == CHAIN_ID
    assert tx["nonce"] == 9  # the queue's nonce, never one the signer fetched


@pytest.mark.parametrize("bad", [
    dict(chain_id=0, nonce=0, to=TO, gas=1, max_fee_per_gas=2, max_priority_fee_per_gas=1),
    dict(chain_id=1, nonce=-1, to=TO, gas=1, max_fee_per_gas=2, max_priority_fee_per_gas=1),
    dict(chain_id=1, nonce=0, to="0xnothex", gas=1, max_fee_per_gas=2, max_priority_fee_per_gas=1),
    dict(chain_id=1, nonce=0, to=TO, gas=0, max_fee_per_gas=2, max_priority_fee_per_gas=1),
    # priority fee above the max fee
    dict(chain_id=1, nonce=0, to=TO, gas=1, max_fee_per_gas=1, max_priority_fee_per_gas=2),
])
def test_builder_rejects_malformed_fields(bad):
    with pytest.raises(EvmSigningRefused):
        build_eip1559_transaction(**bad)


# ── encode_erc20_approve ─────────────────────────────────────────────────

def test_approve_selector_is_the_known_erc20_value():
    assert ERC20_APPROVE_SELECTOR == "0x095ea7b3"


def test_approve_encodes_spender_and_amount():
    data = encode_erc20_approve(SPENDER, 1_000)
    assert data.startswith("0x095ea7b3")
    assert len(data) == 2 + 8 + 64 + 64  # 0x + selector + two words
    assert data.endswith(f"{1000:064x}")
    assert SPENDER[2:].lower() in data.lower()


def test_approve_refuses_an_unbounded_allowance_by_default():
    with pytest.raises(EvmSigningRefused, match="unbounded"):
        encode_erc20_approve(SPENDER, (1 << 256) - 1)
    # But allows it when asked for deliberately.
    assert encode_erc20_approve(SPENDER, (1 << 256) - 1, allow_unbounded=True)


def test_approve_rejects_a_bad_spender():
    with pytest.raises(EvmSigningRefused):
        encode_erc20_approve("0xnotanaddress", 1)
