"""Signing — the only place a private key is used.

The scope of plaintext key material in this system is one function body,
`sign_transaction`. It decrypts, signs, and returns a base64 transaction.
It does not return the key, log it, store it, attach it to a result
object, or hand it to a caller in any form.

WHAT THE SIGNER REFUSES, AND WHY EACH REFUSAL IS SEPARATE

  * a wallet that is not an active DELEGATED_SIGNER — enforced in
    `wallets.load_signing_keypair`, so an identity row can never sign
    even if a caller passes one;
  * a chain other than the configured one — enforced by
    `network.require_network`, because a devnet-funded key handed a
    mainnet transaction is a category error whatever the permissions
    say;
  * a deployment where real execution is not permitted — same call,
    which checks the kill switch and the mainnet double-switch.

They are separate checks rather than one composite because they fail for
different reasons and an operator needs to know which one applies.

WHY THIS IS NOT AN ABSTRACTION OVER "A SIGNER"

`providers.WalletSigner` describes a signer interface, and this class
implements it. But there is deliberately no registry, no plugin lookup
and no configuration that selects a signer implementation by name. A
string in a config file choosing which code holds your keys is a
supply-chain problem wearing an architecture hat.
"""

from __future__ import annotations

import base64
from typing import Optional

from app.core.logging import get_logger
from app.models.execution_wallet import ExecutionWallet
from app.services.execution.network import require_network

logger = get_logger(__name__)


class SigningRefused(RuntimeError):
    """Signing was requested and deliberately not performed."""


class DelegatedSigner:
    """Signs with the encrypted keypair held for one execution wallet."""

    def __init__(self, wallet: ExecutionWallet):
        if not wallet.can_sign:
            raise SigningRefused(
                f"Wallet {wallet.address[:12]}… holds no signing "
                f"authority ({wallet.kind.value}, "
                f"active={wallet.is_active})."
            )
        self.wallet = wallet

    @property
    def public_key(self) -> str:
        """The address that will pay. Safe to log, display and store."""
        return self.wallet.address

    def sign_transaction(self, unsigned_tx_b64: str) -> str:
        """Sign a base64 versioned transaction. Returns base64.

        The keypair exists only inside this function. `finally` drops
        the reference as early as the language allows — which is
        hygiene, not erasure: CPython does not let us zero the buffer,
        and claiming otherwise would be the kind of security theatre
        this codebase avoids elsewhere.
        """
        from solders.transaction import VersionedTransaction

        require_network(self.wallet.network)

        from app.services.execution.wallets import load_signing_keypair

        keypair = None
        try:
            keypair = load_signing_keypair(self.wallet)

            raw = base64.b64decode(unsigned_tx_b64)
            unsigned = VersionedTransaction.from_bytes(raw)

            # Re-sign the message the builder produced. Constructing a
            # new VersionedTransaction from `unsigned.message` is what
            # attaches our signature; the builder returns a transaction
            # with a placeholder signature in our slot.
            signed = VersionedTransaction(unsigned.message, [keypair])

            # Check our own work before it reaches the network.
            #
            # A transaction carrying a placeholder or malformed
            # signature is rejected by the node anyway — but it is
            # rejected AFTER a network round trip, as a generic error,
            # at a moment when a meme-coin entry is time-critical. This
            # catches it here, for free, and says exactly what happened.
            #
            # `verify_with_results` returns one boolean per required
            # signer, so a partially-signed transaction is visible as
            # such rather than as a bare False.
            results = list(signed.verify_with_results())
            if not results or not all(results):
                raise SigningRefused(
                    f"The signed transaction does not verify "
                    f"({sum(1 for r in results if r)}/{len(results)} "
                    f"signatures valid). Nothing was broadcast."
                )

            return base64.b64encode(bytes(signed)).decode("ascii")
        except SigningRefused:
            raise
        except Exception as exc:                           # noqa: BLE001
            # The exception is re-raised with a message built ONLY from
            # the type. `str(exc)` from a signing library can echo the
            # bytes it was given, and those bytes are adjacent to key
            # material in the caller's frame.
            raise SigningRefused(
                f"Signing failed ({type(exc).__name__}). No transaction "
                f"was produced."
            ) from None
        finally:
            del keypair


def signer_for(wallet: Optional[ExecutionWallet]) -> DelegatedSigner:
    """The signer for `wallet`, or a refusal that says what is missing.

    Takes an Optional so the common "no signer configured" case produces
    a clear domain error here rather than an AttributeError somewhere
    downstream.
    """
    if wallet is None:
        raise SigningRefused(
            "No delegated signing wallet is configured for this network, "
            "so no transaction can be signed. Create one from the "
            "Settings page and fund it."
        )
    return DelegatedSigner(wallet)
