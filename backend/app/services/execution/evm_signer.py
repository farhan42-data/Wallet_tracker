"""EVM signing — Robinhood Chain's `DelegatedSigner`. PHASE 6.

The Solana signer's discipline, transposed to secp256k1 and EIP-1559,
with the same one rule at its centre: plaintext key material exists in
exactly one function body, `EvmDelegatedSigner.sign_transaction`. It
decrypts, signs, verifies its own work, and returns a raw transaction
hex string. It does not return the key, log it, store it, attach it to a
result object, or place it in an exception message.

WHAT IS THE SAME AS SOLANA

  * Custody is unchanged. The key is an AES-256-GCM blob in
    `encrypted_secret`, unwrapped by the chain-agnostic `keyvault`, with
    the wallet address as AAD. secp256k1 instead of ed25519 changes the
    curve, not the envelope.
  * Only an active DELEGATED_SIGNER can sign — checked in `__init__` and
    again in the loader, so an identity row cannot be coerced into
    signing even if a caller passes one.
  * The signature is verified before the transaction leaves this
    process: the sender recovered from the signed bytes must equal the
    wallet's own address, or nothing is returned.

WHAT IS NEW, AND WHY IT LIVES OUTSIDE THIS MODULE

The migration doc names two EVM-only hazards. This module is built so
that neither is solved *here*, on purpose:

  * NONCE. EVM transactions are strictly ordered per account; a reused
    nonce drops a transaction and a gap stalls every one after it. So
    this signer NEVER fetches a nonce — the caller passes `nonce` in the
    transaction, and the only correct caller is the generation-fenced,
    single-worker execution queue, where nonce allocation and signing
    happen under the same lock. A signer that fetched its own nonce
    would make that lock unenforceable.

  * GAS. Likewise `gas`, `maxFeePerGas` and `maxPriorityFeePerGas` are
    the caller's to estimate against a node. This module does no I/O; it
    is pure construction, signing and verification, which is what lets
    it be tested exhaustively with no chain.

PERMISSION

Delegated to `execution/evm_network.require_evm_chain`, the EVM sibling
of `network.require_network`: the transaction's `chainId` must equal the
configured chain (a testnet-funded key is never handed a mainnet
transaction, or the reverse), and then the kill switch, wrapping key and
— on mainnet — the EVM allow-switch must all be satisfied. That check is
run BEFORE any key is decrypted, and its `EvmNetworkNotPermitted` is
allowed to propagate rather than being scrubbed, because it carries an
operator-facing reason and no key material.
"""

from __future__ import annotations

from typing import Optional

from eth_utils import is_address, keccak, to_checksum_address

from app.core.logging import get_logger
from app.models.execution_wallet import ExecutionWallet

logger = get_logger(__name__)

#: ERC-20 `approve(address,uint256)`. A router cannot spend an ERC-20
#: until the holder approves it — a second transaction and a second
#: failure mode with no Solana analogue.
ERC20_APPROVE_SELECTOR = "0x" + keccak(text="approve(address,uint256)")[:4].hex()

_UINT256_MAX = (1 << 256) - 1


class EvmSigningRefused(RuntimeError):
    """Signing was requested and deliberately not performed."""


def _same_address(a: str, b: str) -> bool:
    """EVM addresses compare case-insensitively; checksum is not identity."""
    return a.lower() == b.lower()


def encode_erc20_approve(
    spender: str, amount: int, *, allow_unbounded: bool = False,
) -> str:
    """Calldata for `approve(spender, amount)`.

    `amount` is bounded on purpose. The doc's guidance is explicit: a
    standing allowance "must be bounded rather than infinite", so the
    common `2**256-1` blanket approval is refused unless a caller opts
    into it in as many words. A bounded allowance means a later bug or a
    compromised router can spend at most one trade's worth, not the whole
    balance for all time.
    """
    if not is_address(spender):
        raise EvmSigningRefused(f"approve spender is not an address: {spender!r}")
    if amount < 0 or amount > _UINT256_MAX:
        raise EvmSigningRefused(f"approve amount out of uint256 range: {amount}")
    if amount == _UINT256_MAX and not allow_unbounded:
        raise EvmSigningRefused(
            "Refusing an unbounded (2**256-1) approval. Approve the amount "
            "this trade needs, or pass allow_unbounded=True deliberately."
        )
    spender_word = f"{int(spender, 16):064x}"
    amount_word = f"{amount:064x}"
    return ERC20_APPROVE_SELECTOR + spender_word + amount_word


def build_eip1559_transaction(
    *,
    chain_id: int,
    nonce: int,
    to: str,
    value: int = 0,
    data: str | bytes = b"",
    gas: int,
    max_fee_per_gas: int,
    max_priority_fee_per_gas: int,
) -> dict:
    """A type-2 (EIP-1559) transaction dict, validated, ready to sign.

    Pure: it reads nothing from a node. `nonce` and the three gas fields
    are the caller's, for the reasons in the module docstring.
    """
    if chain_id <= 0:
        raise EvmSigningRefused("A transaction must name its chain (chainId > 0).")
    if nonce < 0:
        raise EvmSigningRefused(f"nonce must be non-negative, got {nonce}.")
    if not is_address(to):
        raise EvmSigningRefused(f"`to` is not an address: {to!r}")
    if value < 0:
        raise EvmSigningRefused(f"value must be non-negative, got {value}.")
    for name, gwei in (
        ("gas", gas),
        ("max_fee_per_gas", max_fee_per_gas),
        ("max_priority_fee_per_gas", max_priority_fee_per_gas),
    ):
        if gwei <= 0:
            raise EvmSigningRefused(f"{name} must be positive, got {gwei}.")
    if max_priority_fee_per_gas > max_fee_per_gas:
        raise EvmSigningRefused(
            "maxPriorityFeePerGas cannot exceed maxFeePerGas "
            f"({max_priority_fee_per_gas} > {max_fee_per_gas})."
        )
    return {
        "type": 2,
        "chainId": chain_id,
        "nonce": nonce,
        "to": to_checksum_address(to),
        "value": value,
        "data": data,
        "gas": gas,
        "maxFeePerGas": max_fee_per_gas,
        "maxPriorityFeePerGas": max_priority_fee_per_gas,
    }


class EvmDelegatedSigner:
    """Signs EIP-1559 transactions with one execution wallet's key."""

    def __init__(self, wallet: ExecutionWallet):
        if not wallet.can_sign:
            raise EvmSigningRefused(
                f"Wallet {wallet.address[:12]}… holds no signing authority "
                f"({wallet.kind.value}, active={wallet.is_active})."
            )
        self.wallet = wallet

    @property
    def public_key(self) -> str:
        """The address that will pay. Safe to log, display and store."""
        return self.wallet.address

    def sign_transaction(self, tx: dict) -> str:
        """Sign a built EIP-1559 transaction. Returns `0x`-prefixed raw hex.

        The key exists only inside this function; `finally` drops the
        reference as early as CPython allows — hygiene, not erasure.
        """
        if not tx.get("chainId"):
            raise EvmSigningRefused(
                "Refusing to sign a transaction that does not name its chain "
                "(chainId). A signed transaction with no chain can, in "
                "principle, be replayed on another."
            )

        # The chain gate: equality against the configured chain, then the
        # kill switch / wrapping key / mainnet double-switch. Raised OUTSIDE
        # the try below — an EvmNetworkNotPermitted carries an operator-
        # facing reason and no key material, so it must reach the caller
        # intact rather than being scrubbed to a generic signing failure.
        from app.services.execution.evm_network import require_evm_chain

        require_evm_chain(tx["chainId"])

        from eth_account import Account

        # The ONLY place EVM key material is produced is
        # `wallets.load_evm_signing_key` — the same module that decrypts the
        # Solana keypair — so `keyvault.decrypt_secret` stays called from
        # exactly one file, and the plaintext boundary is one function no
        # matter how many chains sign.
        from app.services.execution.wallets import load_evm_signing_key

        secret = None
        try:
            secret = load_evm_signing_key(self.wallet)
            signed = Account.sign_transaction(tx, secret)
            raw = signed.raw_transaction

            # Verify our own work before it reaches a node: the sender the
            # signature recovers to must be this wallet. A transaction that
            # recovers to a different address — or does not recover — is
            # caught here, for free, rather than after a network round trip.
            recovered = Account.recover_transaction(raw)
            if not _same_address(recovered, self.wallet.address):
                raise EvmSigningRefused(
                    "The signed transaction recovers to a different address "
                    "than the signer. Nothing was broadcast."
                )
            # 0x-prefixed: `eth_sendRawTransaction` requires the prefix, and
            # HexBytes.hex() drops it.
            return raw.to_0x_hex()
        except EvmSigningRefused:
            raise
        except Exception as exc:                           # noqa: BLE001
            # Rebuilt from the type ONLY: a signing library's `str(exc)`
            # can echo the bytes it was handed, and those bytes sit next
            # to key material in this frame.
            raise EvmSigningRefused(
                f"Signing failed ({type(exc).__name__}). No transaction was "
                f"produced."
            ) from None
        finally:
            del secret


def evm_signer_for(wallet: Optional[ExecutionWallet]) -> EvmDelegatedSigner:
    """The EVM signer for `wallet`, or a refusal naming what is missing."""
    if wallet is None:
        raise EvmSigningRefused(
            "No delegated signing wallet is configured for this network, so "
            "no transaction can be signed. Create one and fund it."
        )
    return EvmDelegatedSigner(wallet)
