"""EVM execution: fees, nonce, submit, confirm. PHASE 6.

The EVM analog of `execution/rpc.py`, and it keeps that module's central
rule: an unconfirmed transaction is UNKNOWN, never FAILED. A transaction
that was broadcast and whose receipt has not yet appeared MAY still land;
recording it as failed would be a lie that a later confirmation
contradicts, and on EVM a "failed" nonce that actually mined would wedge
every transaction after it.

WHAT THIS MODULE DOES AND DOES NOT DECIDE

It talks to the node — gas, fees, nonce, `eth_sendRawTransaction`,
receipts — and nothing else. It does not build transactions (the swap
and signer modules do), does not sign (the signer does), and does not
allocate the nonce on its own: `pending_nonce` is a method the CALLER
invokes, because the only correct caller is the generation-fenced,
single-worker queue, where nonce allocation and signing happen under one
lock. A module that fetched and used a nonce in the same breath would
make that lock unenforceable.

CRASH SAFETY, THE EVM WAY

`send_raw` computes the transaction hash — keccak of the signed bytes —
BEFORE it broadcasts, and hands it to `on_before_broadcast` so the caller
can persist it first. This is the EVM form of the property migration
0017 added on Solana: if the process dies between recording and sending,
recovery has the exact hash to ask the chain about, rather than a swap
that may or may not have happened under an unknown identity.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from typing import Awaitable, Callable, Optional

from eth_utils import keccak

from app.core.logging import get_logger, safe_error
from app.services.blockchain.evm_rpc import _to_int, EvmRpcClient, RpcError

logger = get_logger(__name__)

#: A floor for the priority fee when the node cannot suggest one. 1 gwei
#: is enough to be included on an L2 whose base fee is a fraction of that.
_PRIORITY_FLOOR_WEI = 1_000_000_000

#: Estimated gas is padded: the estimate is against current state, and a
#: swap that crosses one more tick than the estimate saw reverts out of
#: gas. 25% is the usual headroom for AMM swaps.
_GAS_HEADROOM = 1.25


class SubmitStatus(str, Enum):
    CONFIRMED = "CONFIRMED"
    FAILED = "FAILED"        # mined, but the transaction reverted on chain
    UNKNOWN = "UNKNOWN"      # broadcast, no receipt yet — MAY still land


@dataclass
class EvmSubmitResult:
    tx_hash: str
    status: SubmitStatus
    block_number: Optional[int] = None
    gas_used: Optional[int] = None
    confirmed_at: Optional[datetime] = None
    error: Optional[str] = None


def transaction_hash(signed_raw_hex: str) -> str:
    """The hash of a signed transaction: keccak of its bytes.

    Known before broadcast, which is the whole point — it is the identity
    the chain will index the transaction under, computable without asking
    the node anything.
    """
    raw = bytes.fromhex(signed_raw_hex[2:] if signed_raw_hex.startswith("0x") else signed_raw_hex)
    return "0x" + keccak(raw).hex()


class EvmExecutionClient:
    """Node-facing execution: fees, nonce, submit, confirm."""

    def __init__(self, rpc: EvmRpcClient, chain_id: int):
        self.rpc = rpc
        self.chain_id = chain_id

    # ── Inputs the queue assembles a transaction from ────────────────

    async def pending_nonce(self, address: str) -> int:
        """Next nonce for `address`, counting queued-but-unmined transactions.

        "pending" not "latest": two sends in a row must take consecutive
        nonces, and "latest" would hand the second the same nonce as the
        first. The caller holds the fence that makes this allocation
        exclusive.
        """
        return _to_int(await self.rpc.call(
            "eth_getTransactionCount", [address, "pending"],
        ))

    async def suggest_fees(self) -> tuple[int, int]:
        """`(max_fee_per_gas, max_priority_fee_per_gas)` in wei.

        base fee from the latest block, priority from the node when it
        offers one and a floor when it does not. maxFee covers two base-fee
        increases plus the tip, so a transaction stays valid across a
        couple of blocks of rising demand rather than being dropped.
        """
        block = await self.rpc.get_block("latest")
        base = _to_int((block or {}).get("baseFeePerGas")) if block else 0

        try:
            priority = _to_int(await self.rpc.call("eth_maxPriorityFeePerGas", []))
        except RpcError:
            priority = 0
        priority = max(priority, _PRIORITY_FLOOR_WEI)

        max_fee = base * 2 + priority
        return max_fee, priority

    async def estimate_gas(self, *, from_address: str, to: str, data: str, value: int = 0) -> int:
        """Padded gas estimate for a call, or a raise the caller can act on."""
        raw = await self.rpc.call("eth_estimateGas", [{
            "from": from_address, "to": to, "data": data, "value": hex(value),
        }])
        return int(_to_int(raw) * _GAS_HEADROOM)

    # ── Broadcast and confirm ────────────────────────────────────────

    async def send_raw(
        self,
        signed_raw_hex: str,
        *,
        on_before_broadcast: Optional[Callable[[str], Awaitable[None]]] = None,
    ) -> str:
        """Broadcast a signed transaction. Returns its hash.

        The hash is computed and handed to `on_before_broadcast` BEFORE
        the send, so the caller records it first. The node echoes the hash
        it accepted; a mismatch means the bytes changed in flight and the
        send is refused rather than trusted.
        """
        tx_hash = transaction_hash(signed_raw_hex)

        if on_before_broadcast is not None:
            await on_before_broadcast(tx_hash)

        returned = await self.rpc.call("eth_sendRawTransaction", [signed_raw_hex])
        if isinstance(returned, str) and returned.lower() != tx_hash.lower():
            raise RpcError(
                f"Node accepted a different transaction hash ({returned}) "
                f"than the one signed ({tx_hash}). Not trusting the send."
            )
        return tx_hash

    async def confirm(
        self, tx_hash: str, *, timeout_s: float = 60.0, poll_s: float = 2.0,
    ) -> EvmSubmitResult:
        """Poll until the receipt appears, the deadline passes, or it reverts.

        A present receipt with `status` 0x1 is CONFIRMED; 0x0 is FAILED
        (mined and reverted). No receipt by the deadline is UNKNOWN — the
        transaction may still land, and the caller keeps watching it rather
        than declaring a failure the chain can contradict.
        """
        deadline = asyncio.get_running_loop().time() + timeout_s
        while True:
            try:
                receipt = await self.rpc.get_receipt(tx_hash)
            except RpcError as exc:
                # A transport hiccup is not an outcome; keep waiting.
                logger.warning("receipt poll failed", error=safe_error(exc))
                receipt = None

            if receipt:
                status = _to_int(receipt.get("status"))
                block = _to_int(receipt.get("blockNumber"))
                gas_used = _to_int(receipt.get("gasUsed"))
                if status == 1:
                    return EvmSubmitResult(
                        tx_hash=tx_hash, status=SubmitStatus.CONFIRMED,
                        block_number=block, gas_used=gas_used,
                        confirmed_at=datetime.now(timezone.utc),
                    )
                return EvmSubmitResult(
                    tx_hash=tx_hash, status=SubmitStatus.FAILED,
                    block_number=block, gas_used=gas_used,
                    error="Transaction mined but reverted on chain (status 0).",
                )

            if asyncio.get_running_loop().time() >= deadline:
                return EvmSubmitResult(
                    tx_hash=tx_hash, status=SubmitStatus.UNKNOWN,
                    error=(
                        f"No receipt within {timeout_s}s. The transaction MAY "
                        f"still land; recorded as UNKNOWN, not FAILED."
                    ),
                )
            await asyncio.sleep(poll_s)
