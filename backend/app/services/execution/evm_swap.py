"""Swap calldata for Robinhood Chain — the execution counterpart to the
quoter. PHASE 6.

`uniswap.py` answers "what would this sell for"; this builds the
transaction that actually sells it. Pure encoding — it constructs
calldata and, with a caller-supplied nonce and gas, an EIP-1559
transaction dict. It reads nothing from a node and signs nothing; the
signer and the queue do those.

SCOPE, STATED PLAINLY

Uniswap on Robinhood Chain is deployed on MAINNET (chain 4663) only —
its docs list no testnet (46630) deployment. So a swap built here is a
mainnet action by nature. The Phase 6 testnet *proof* (sign → submit →
confirm → recover) therefore uses a minimal self-transfer, which
exercises the same signing machinery without a DEX that does not exist
on that chain. This module encodes the real trade for when execution is
pointed at mainnet.

Uniswap v3 `exactInputSingle` via SwapRouter02, sufficient for a
single-hop token→WETH (or WETH→token) sell, which is what copy-trading a
meme-coin exit needs. Multi-hop `exactInput` and v4's Universal Router
are deliberately not here yet; a single hop is what the quoter prices and
what the first live trades will do.
"""

from __future__ import annotations

from eth_abi import encode
from eth_utils import is_address, keccak, to_checksum_address

from app.services.execution.evm_signer import EvmSigningRefused, build_eip1559_transaction
from app.services.execution.uniswap import V3_FEE_TIERS

#: Uniswap SwapRouter02 on Robinhood Chain mainnet (4663), from Uniswap's
#: published deployments. The one contract this module targets.
SWAP_ROUTER_02 = to_checksum_address("0xcaf681a66d020601342297493863e78c959e5cb2")

#: exactInputSingle((address,address,uint24,address,uint256,uint256,uint160)).
#: SwapRouter02 dropped the `deadline` field the original SwapRouter had.
V3_EXACT_INPUT_SINGLE = "0x" + keccak(
    text="exactInputSingle((address,address,uint24,address,uint256,uint256,uint160))"
)[:4].hex()

_UINT256_MAX = (1 << 256) - 1


def encode_v3_exact_input_single(
    *,
    token_in: str,
    token_out: str,
    fee: int,
    recipient: str,
    amount_in: int,
    amount_out_minimum: int,
    sqrt_price_limit_x96: int = 0,
    allow_no_slippage_protection: bool = False,
) -> str:
    """Calldata for a single-hop `exactInputSingle` sell.

    `amount_out_minimum` is the slippage floor and is REQUIRED to be
    positive by default, for the same reason `encode_erc20_approve`
    refuses an unbounded allowance: a zero floor tells the router "accept
    any output", which on a thin meme-coin pool is how a sandwich takes
    the whole trade. A caller that genuinely wants no floor must say so in
    as many words.
    """
    if not is_address(token_in):
        raise EvmSigningRefused(f"token_in is not an address: {token_in!r}")
    if not is_address(token_out):
        raise EvmSigningRefused(f"token_out is not an address: {token_out!r}")
    if not is_address(recipient):
        raise EvmSigningRefused(f"recipient is not an address: {recipient!r}")
    if token_in.lower() == token_out.lower():
        raise EvmSigningRefused("token_in and token_out are the same token.")
    if fee not in V3_FEE_TIERS:
        raise EvmSigningRefused(
            f"fee {fee} is not a Uniswap v3 tier {V3_FEE_TIERS}."
        )
    if not (0 < amount_in <= _UINT256_MAX):
        raise EvmSigningRefused(f"amount_in out of range: {amount_in}")
    if amount_out_minimum < 0 or amount_out_minimum > _UINT256_MAX:
        raise EvmSigningRefused(
            f"amount_out_minimum out of uint256 range: {amount_out_minimum}"
        )
    if amount_out_minimum == 0 and not allow_no_slippage_protection:
        raise EvmSigningRefused(
            "Refusing amountOutMinimum=0 — a swap with no slippage floor "
            "accepts any output, including a sandwiched near-zero one. Pass "
            "a floor from the quote, or allow_no_slippage_protection=True "
            "deliberately."
        )

    params = (
        to_checksum_address(token_in),
        to_checksum_address(token_out),
        fee,
        to_checksum_address(recipient),
        amount_in,
        amount_out_minimum,
        sqrt_price_limit_x96,
    )
    body = encode(
        ["(address,address,uint24,address,uint256,uint256,uint160)"], [params],
    ).hex()
    return V3_EXACT_INPUT_SINGLE + body


def build_v3_swap_transaction(
    *,
    chain_id: int,
    nonce: int,
    token_in: str,
    token_out: str,
    fee: int,
    recipient: str,
    amount_in: int,
    amount_out_minimum: int,
    gas: int,
    max_fee_per_gas: int,
    max_priority_fee_per_gas: int,
    sqrt_price_limit_x96: int = 0,
    allow_no_slippage_protection: bool = False,
) -> dict:
    """A ready-to-sign EIP-1559 transaction that sells `token_in` for `token_out`.

    `value` is 0: this sells an ERC-20 the router already has an allowance
    to spend, so the approval is a SEPARATE prior transaction (see
    `evm_signer.encode_erc20_approve`), never bundled in. The nonce and
    gas are the caller's — the queue's — for the reasons the signer's
    docstring gives.
    """
    data = encode_v3_exact_input_single(
        token_in=token_in, token_out=token_out, fee=fee, recipient=recipient,
        amount_in=amount_in, amount_out_minimum=amount_out_minimum,
        sqrt_price_limit_x96=sqrt_price_limit_x96,
        allow_no_slippage_protection=allow_no_slippage_protection,
    )
    return build_eip1559_transaction(
        chain_id=chain_id, nonce=nonce, to=SWAP_ROUTER_02, value=0, data=data,
        gas=gas, max_fee_per_gas=max_fee_per_gas,
        max_priority_fee_per_gas=max_priority_fee_per_gas,
    )
