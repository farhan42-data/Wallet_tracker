"""Swap calldata encoding — PHASE 6. Offline, deterministic.

Pins the `exactInputSingle` selector against its known value, round-trips
the encoded params, and enforces the slippage-floor safety — the swap
counterpart to the quoter's byte-math tests. No node.
"""

from __future__ import annotations

import pytest
from eth_abi import decode
from eth_utils import to_checksum_address

from app.services.execution.evm_signer import EvmSigningRefused
from app.services.execution.evm_swap import (
    SWAP_ROUTER_02,
    V3_EXACT_INPUT_SINGLE,
    build_v3_swap_transaction,
    encode_v3_exact_input_single,
)

TOKEN = to_checksum_address("0x" + "ab" * 20)
WETH = to_checksum_address("0x" + "cd" * 20)
RECIP = to_checksum_address("0x" + "ef" * 20)
TESTNET = 46630


def _params():
    return dict(
        token_in=TOKEN, token_out=WETH, fee=3000, recipient=RECIP,
        amount_in=1_000_000, amount_out_minimum=950_000,
    )


def test_selector_is_the_known_exact_input_single_value():
    assert V3_EXACT_INPUT_SINGLE == "0x04e45aaf"


def test_encode_round_trips_the_params():
    data = encode_v3_exact_input_single(**_params())
    assert data.startswith("0x04e45aaf")
    tup = decode(
        ["(address,address,uint24,address,uint256,uint256,uint160)"],
        bytes.fromhex(data[10:]),   # strip 0x + 8-char selector
    )[0]
    assert tup[2] == 3000           # fee
    assert tup[4] == 1_000_000      # amountIn
    assert tup[5] == 950_000        # amountOutMinimum
    assert tup[0].lower() == TOKEN.lower()
    assert tup[1].lower() == WETH.lower()


def test_zero_slippage_floor_is_refused_by_default():
    p = _params() | {"amount_out_minimum": 0}
    with pytest.raises(EvmSigningRefused, match="amountOutMinimum"):
        encode_v3_exact_input_single(**p)
    # But allowed when stated deliberately.
    assert encode_v3_exact_input_single(**p, allow_no_slippage_protection=True)


@pytest.mark.parametrize("bad", [
    {"fee": 1234},                       # not a v3 tier
    {"amount_in": 0},                    # nothing to sell
    {"token_out": TOKEN},                # in == out
    {"recipient": "0xnotanaddress"},
])
def test_malformed_params_are_refused(bad):
    with pytest.raises(EvmSigningRefused):
        encode_v3_exact_input_single(**(_params() | bad))


def test_build_targets_the_router_and_carries_no_value():
    tx = build_v3_swap_transaction(
        chain_id=TESTNET, nonce=4, gas=200_000,
        max_fee_per_gas=2_000_000_000, max_priority_fee_per_gas=1_000_000_000,
        **_params(),
    )
    assert tx["to"] == SWAP_ROUTER_02
    assert tx["value"] == 0          # the ERC-20 approval is a separate tx
    assert tx["type"] == 2
    assert tx["nonce"] == 4          # the queue's nonce, not one this module fetched
    assert tx["data"].startswith("0x04e45aaf")
