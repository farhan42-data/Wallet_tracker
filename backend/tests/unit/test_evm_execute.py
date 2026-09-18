"""EVM execution client — PHASE 6. Offline, against a fake node.

Pins the machinery the live $5 trade depends on: the transaction hash is
the real one eth_account computes (so record-before-broadcast records the
right identity), fees assemble from base + tip with a floor, the nonce is
"pending", the record callback fires BEFORE the send, and confirm maps a
receipt to CONFIRMED / FAILED / UNKNOWN the way recovery needs. No node.
"""

from __future__ import annotations

import pytest
from eth_account import Account
from eth_utils import to_checksum_address

from app.services.blockchain.evm_rpc import EvmRpcClient, RpcError
from app.services.execution.evm_execute import (
    EvmExecutionClient,
    SubmitStatus,
    transaction_hash,
)


class FakeEvmRpc(EvmRpcClient):
    """An EvmRpcClient whose JSON-RPC is a dict, not a network."""

    def __init__(self, responses=None):
        super().__init__("http://fake")   # sets url only; no client is created
        self.responses = responses or {}
        self.calls = []

    async def call(self, method, params):
        self.calls.append((method, params))
        val = self.responses.get(method)
        if isinstance(val, Exception):
            raise val
        if callable(val):
            return val(params)
        return val

    async def close(self):
        pass


def _signed_tx():
    acct = Account.create()
    signed = Account.sign_transaction({
        "type": 2, "chainId": 46630, "nonce": 0,
        "to": to_checksum_address("0x" + "ab" * 20), "value": 0, "data": b"",
        "gas": 21000, "maxFeePerGas": 2_000_000_000,
        "maxPriorityFeePerGas": 1_000_000_000,
    }, acct.key)
    return signed


def test_transaction_hash_matches_eth_accounts_own_hash():
    signed = _signed_tx()
    assert transaction_hash(signed.raw_transaction.to_0x_hex()) == signed.hash.to_0x_hex()


@pytest.mark.asyncio
async def test_pending_nonce_reads_the_pending_count():
    rpc = FakeEvmRpc({"eth_getTransactionCount": "0x7"})
    client = EvmExecutionClient(rpc, chain_id=46630)
    assert await client.pending_nonce("0x" + "ab" * 20) == 7
    assert rpc.calls[-1] == ("eth_getTransactionCount", ["0x" + "ab" * 20, "pending"])


@pytest.mark.asyncio
async def test_suggest_fees_is_base_times_two_plus_tip():
    rpc = FakeEvmRpc({
        "eth_getBlockByNumber": {"baseFeePerGas": hex(100)},
        "eth_maxPriorityFeePerGas": hex(2_000_000_000),
    })
    client = EvmExecutionClient(rpc, chain_id=46630)
    max_fee, priority = await client.suggest_fees()
    assert priority == 2_000_000_000
    assert max_fee == 100 * 2 + 2_000_000_000


@pytest.mark.asyncio
async def test_suggest_fees_floors_the_tip_when_the_node_cannot_offer_one():
    rpc = FakeEvmRpc({
        "eth_getBlockByNumber": {"baseFeePerGas": hex(50)},
        "eth_maxPriorityFeePerGas": RpcError("method not supported"),
    })
    client = EvmExecutionClient(rpc, chain_id=46630)
    max_fee, priority = await client.suggest_fees()
    assert priority == 1_000_000_000          # the floor
    assert max_fee == 50 * 2 + 1_000_000_000


@pytest.mark.asyncio
async def test_estimate_gas_pads_the_estimate():
    rpc = FakeEvmRpc({"eth_estimateGas": hex(100_000)})
    client = EvmExecutionClient(rpc, chain_id=46630)
    assert await client.estimate_gas(
        from_address="0x" + "11" * 20, to="0x" + "22" * 20, data="0x",
    ) == 125_000  # 100k * 1.25


@pytest.mark.asyncio
async def test_send_records_the_hash_before_broadcasting():
    signed = _signed_tx()
    raw = signed.raw_transaction.to_0x_hex()
    order = []
    rpc = FakeEvmRpc({
        "eth_sendRawTransaction": lambda p: (order.append("send"), signed.hash.to_0x_hex())[1],
    })
    client = EvmExecutionClient(rpc, chain_id=46630)

    async def record(h):
        order.append(("record", h))

    returned = await client.send_raw(raw, on_before_broadcast=record)
    assert returned == signed.hash.to_0x_hex()
    # The record happened first — the crash-safety property.
    assert order[0] == ("record", signed.hash.to_0x_hex())
    assert order[1] == "send"


@pytest.mark.asyncio
async def test_send_refuses_a_hash_the_node_changed():
    raw = _signed_tx().raw_transaction.to_0x_hex()
    rpc = FakeEvmRpc({"eth_sendRawTransaction": "0x" + "de" * 32})
    client = EvmExecutionClient(rpc, chain_id=46630)
    with pytest.raises(RpcError, match="different transaction hash"):
        await client.send_raw(raw)


@pytest.mark.asyncio
async def test_confirm_maps_a_successful_receipt():
    rpc = FakeEvmRpc({"eth_getTransactionReceipt": {
        "status": "0x1", "blockNumber": hex(999), "gasUsed": hex(21000),
    }})
    client = EvmExecutionClient(rpc, chain_id=46630)
    r = await client.confirm("0x" + "aa" * 32, timeout_s=1, poll_s=0.01)
    assert r.status is SubmitStatus.CONFIRMED
    assert r.block_number == 999 and r.gas_used == 21000
    assert r.confirmed_at is not None


@pytest.mark.asyncio
async def test_confirm_maps_a_reverted_receipt_to_failed():
    rpc = FakeEvmRpc({"eth_getTransactionReceipt": {
        "status": "0x0", "blockNumber": hex(5), "gasUsed": hex(30000),
    }})
    client = EvmExecutionClient(rpc, chain_id=46630)
    r = await client.confirm("0x" + "aa" * 32, timeout_s=1, poll_s=0.01)
    assert r.status is SubmitStatus.FAILED
    assert "reverted" in r.error


@pytest.mark.asyncio
async def test_confirm_with_no_receipt_is_unknown_not_failed():
    rpc = FakeEvmRpc({"eth_getTransactionReceipt": None})
    client = EvmExecutionClient(rpc, chain_id=46630)
    r = await client.confirm("0x" + "aa" * 32, timeout_s=0, poll_s=0.01)
    assert r.status is SubmitStatus.UNKNOWN   # may still land; never a lie
