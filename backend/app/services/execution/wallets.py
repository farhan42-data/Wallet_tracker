"""Execution wallet lifecycle — identity, delegation, balance.

THE ONE WRITER of `execution_wallets`. Routes call these functions; no
route builds the row itself, because three separate rules have to hold
together and a second writer will eventually honour only two of them:

  * a PHANTOM_IDENTITY row exists only after an ed25519 signature over a
    server-issued nonce verifies against the claimed address;
  * a DELEGATED_SIGNER row is created here and only here, because this
    is the only place a private key exists in this process at all;
  * key material is written encrypted, or the write does not happen.

WHY A NONCE, AND WHY IT IS SERVER-ISSUED

Without proof, "connect wallet" is a text field: a user — or anything
that can reach the API — could claim any address, and the dashboard
would then attribute funding and balances to a wallet nobody controls.
Signing a nonce the server generated proves possession of the private
key at this moment, which a signature over a client-chosen string does
not (it could be replayed from anywhere that string has ever been
signed).

WHAT THIS MODULE NEVER DOES

It never returns key material, never logs it, never puts it in an
exception, and never hands the raw secret to a caller. The only export
that touches plaintext is `load_signing_keypair`, which returns a
`Keypair` object for the signer to use and is deliberately not called
from any route.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import datetime, timedelta, timezone
from typing import List, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models.execution_wallet import (
    ExecutionWallet, ExecutionWalletKind, SolanaNetwork,
)
from app.models.system import AuditLog, SystemEvent
from app.services.execution import keyvault

logger = get_logger(__name__)

#: How long a verification nonce stays valid. Short, because its only
#: job is to prove possession *now*. Long enough that a user can read a
#: Phantom prompt and decide.
NONCE_TTL_SECONDS = 300

#: The message a user signs. Human-readable on purpose: a Phantom prompt
#: showing opaque bytes teaches users to approve things they cannot read.
#: It names the action so a signature captured here cannot be replayed
#: as consent to something else.
VERIFICATION_TEMPLATE = (
    "Wallet Autopilot — prove wallet ownership\n"
    "\n"
    "Signing this message proves you control this wallet.\n"
    "It does NOT approve any transaction and cannot move funds.\n"
    "\n"
    "Address: {address}\n"
    "Nonce: {nonce}\n"
)


class WalletVerificationError(RuntimeError):
    """The claimed address did not prove ownership."""


def build_verification_message(address: str, nonce: str) -> str:
    """The exact bytes the user will sign. One definition, both sides."""
    return VERIFICATION_TEMPLATE.format(address=address, nonce=nonce)


def _is_plausible_address(address: str) -> bool:
    """Structural check — a Solana pubkey is base58 over 32 bytes.

    Uses the same structural test the rest of the codebase uses for
    tracked wallets rather than a length heuristic, so "is this an
    address?" has one answer in this application.
    """
    try:
        from solders.pubkey import Pubkey

        Pubkey.from_string(address)
        return True
    except Exception:                                      # noqa: BLE001
        return False


# ── Reads ───────────────────────────────────────────────────────────

async def list_wallets(
    db: AsyncSession, user_id: uuid.UUID, *, include_inactive: bool = False,
) -> List[ExecutionWallet]:
    q = select(ExecutionWallet).where(ExecutionWallet.user_id == user_id)
    if not include_inactive:
        q = q.where(ExecutionWallet.is_active == True)     # noqa: E712
    return list((await db.execute(
        q.order_by(ExecutionWallet.created_at.desc())
    )).scalars().all())


async def get_identity(
    db: AsyncSession, user_id: uuid.UUID,
) -> Optional[ExecutionWallet]:
    """The user's connected Phantom wallet, if one is verified."""
    return (await db.execute(
        select(ExecutionWallet).where(
            ExecutionWallet.user_id == user_id,
            ExecutionWallet.kind == ExecutionWalletKind.PHANTOM_IDENTITY,
            ExecutionWallet.is_active == True,             # noqa: E712
        ).order_by(ExecutionWallet.created_at.desc())
    )).scalars().first()


async def get_active_signer(
    db: AsyncSession, user_id: uuid.UUID, network: SolanaNetwork,
) -> Optional[ExecutionWallet]:
    """The delegated wallet that may sign on this network.

    Network is a REQUIRED argument, never defaulted from configuration.
    A devnet key must not be selected for a mainnet transaction because
    an environment variable moved; the caller states which chain it is
    acting on and gets the key for that chain or nothing.
    """
    return (await db.execute(
        select(ExecutionWallet).where(
            ExecutionWallet.user_id == user_id,
            ExecutionWallet.kind == ExecutionWalletKind.DELEGATED_SIGNER,
            ExecutionWallet.network == network,
            ExecutionWallet.is_active == True,             # noqa: E712
        )
    )).scalars().first()


# ── Phantom identity ────────────────────────────────────────────────

async def begin_verification(
    db: AsyncSession, user_id: uuid.UUID, address: str,
) -> Tuple[str, str]:
    """Issue a nonce for `address`. Returns `(nonce, message_to_sign)`.

    Creates or refreshes an UNVERIFIED identity row. The row exists
    before verification so the nonce has somewhere to live and cannot be
    accepted from the client on the second call — a client-supplied
    nonce is not a challenge, it is a formality.
    """
    address = (address or "").strip()
    if not _is_plausible_address(address):
        raise WalletVerificationError(
            f"'{address[:16]}' is not a valid Solana address. A Solana "
            f"public key is base58 and decodes to exactly 32 bytes."
        )

    nonce = secrets.token_urlsafe(24)

    existing = (await db.execute(
        select(ExecutionWallet).where(
            ExecutionWallet.user_id == user_id,
            ExecutionWallet.address == address,
        )
    )).scalar_one_or_none()

    if existing is not None:
        if existing.kind != ExecutionWalletKind.PHANTOM_IDENTITY:
            raise WalletVerificationError(
                "That address is already registered as a delegated "
                "signing wallet. A wallet cannot be both your identity "
                "and the system's signer."
            )
        existing.verification_nonce = nonce
        existing.verified_at = None
        existing.is_active = True
    else:
        db.add(ExecutionWallet(
            user_id=user_id,
            address=address,
            label="Phantom",
            kind=ExecutionWalletKind.PHANTOM_IDENTITY,
            # Identity is chain-agnostic — the same keypair addresses
            # every Solana cluster. Recorded as devnet so the column is
            # never NULL; nothing reads it for an identity row.
            network=SolanaNetwork.DEVNET,
            is_active=True,
            verification_nonce=nonce,
        ))

    await db.flush()
    return nonce, build_verification_message(address, nonce)


async def complete_verification(
    db: AsyncSession, user_id: uuid.UUID, address: str, signature: str,
) -> ExecutionWallet:
    """Verify the signature over the issued nonce, then mark verified.

    Fails closed on every ambiguity: unknown address, no outstanding
    nonce, expired nonce, malformed signature, or a signature that does
    not verify. The nonce is consumed either way, so a failed attempt
    cannot be retried against the same challenge.
    """
    from solders.pubkey import Pubkey
    from solders.signature import Signature

    wallet = (await db.execute(
        select(ExecutionWallet).where(
            ExecutionWallet.user_id == user_id,
            ExecutionWallet.address == address,
            ExecutionWallet.kind == ExecutionWalletKind.PHANTOM_IDENTITY,
        )
    )).scalar_one_or_none()

    if wallet is None or not wallet.verification_nonce:
        raise WalletVerificationError(
            "No outstanding verification for that address. Start the "
            "connection again."
        )

    # The nonce is single-use whatever happens next.
    nonce = wallet.verification_nonce
    wallet.verification_nonce = None

    issued_at = wallet.updated_at or wallet.created_at
    if issued_at is not None:
        age = datetime.now(timezone.utc) - issued_at
        if age > timedelta(seconds=NONCE_TTL_SECONDS):
            await db.flush()
            raise WalletVerificationError(
                "The verification request expired. Start the connection "
                "again."
            )

    message = build_verification_message(address, nonce).encode("utf-8")

    try:
        sig = Signature.from_string(signature)
        pubkey = Pubkey.from_string(address)
    except Exception as exc:                               # noqa: BLE001
        await db.flush()
        raise WalletVerificationError(
            "The signature could not be decoded."
        ) from exc

    if not sig.verify(pubkey, message):
        await db.flush()
        raise WalletVerificationError(
            "The signature does not match that address. Nothing was "
            "connected."
        )

    wallet.verified_at = datetime.now(timezone.utc)
    wallet.is_active = True

    db.add(SystemEvent(
        event_type="EXECUTION_WALLET_CONNECTED",
        severity="INFO",
        source="execution_wallets",
        message=(
            f"Phantom wallet {address[:12]}… connected and ownership "
            f"verified by signature."
        ),
        details={"address": address, "kind": "PHANTOM_IDENTITY"},
    ))
    db.add(AuditLog(
        user_id=user_id,
        action="EXECUTION_WALLET_CONNECTED",
        entity_type="execution_wallet",
        entity_id=str(wallet.id),
        details={"address": address},
    ))
    await db.flush()
    logger.info("Phantom wallet verified", address=address[:12])
    return wallet


# ── Delegated signer ────────────────────────────────────────────────

async def create_delegated_signer(
    db: AsyncSession,
    user_id: uuid.UUID,
    network: SolanaNetwork,
    *,
    label: Optional[str] = None,
) -> ExecutionWallet:
    """Generate a signing keypair and store its secret ENCRYPTED.

    The private key exists in this process for the duration of this
    function and is never returned, logged or persisted in the clear.
    The caller receives a row whose `as_dict()` has no key material in
    it at all.

    Refuses if the wrapping key is absent. That is the whole safety
    property: there is no branch in which a key is written unencrypted
    because encryption was unavailable.
    """
    if not keyvault.key_is_configured():
        raise keyvault.KeyVaultUnavailable(
            f"{keyvault.ENV_KEY_NAME} is not set, so a signing key cannot "
            f"be encrypted at rest. Refusing to create one — storing it "
            f"unencrypted is not an alternative. Generate a key with "
            f"`python -m app.services.execution.keyvault`."
        )

    existing = await get_active_signer(db, user_id, network)
    if existing is not None:
        raise ValueError(
            f"An active signing wallet already exists for "
            f"{network.value} ({existing.address[:12]}…). Deactivate it "
            f"before creating another — two active signers would split "
            f"the book across two balances."
        )

    from solders.keypair import Keypair

    keypair = Keypair()
    address = str(keypair.pubkey())
    secret = bytes(keypair.to_bytes_array())

    encrypted, key_version = keyvault.encrypt_secret(secret, address=address)

    # Drop the plaintext reference as early as the language allows. This
    # is hygiene, not a guarantee — Python does not let us wipe the
    # buffer — and it is written down as such so nobody reads it as one.
    del secret, keypair

    wallet = ExecutionWallet(
        user_id=user_id,
        address=address,
        label=label or f"Autopilot signer ({network.value})",
        kind=ExecutionWalletKind.DELEGATED_SIGNER,
        network=network,
        is_active=True,
        encrypted_secret=encrypted,
        key_version=key_version,
    )
    db.add(wallet)
    await db.flush()

    db.add(SystemEvent(
        event_type="DELEGATED_SIGNER_CREATED",
        severity="WARNING",
        source="execution_wallets",
        message=(
            f"A delegated signing wallet was created for {network.value}: "
            f"{address}. Fund it to enable automatic copy trading. Its "
            f"key is encrypted at rest and is never logged."
        ),
        details={
            "address": address,
            "network": network.value,
            "key_version": key_version,
        },
    ))
    db.add(AuditLog(
        user_id=user_id,
        action="DELEGATED_SIGNER_CREATED",
        entity_type="execution_wallet",
        entity_id=str(wallet.id),
        details={"address": address, "network": network.value},
    ))
    await db.flush()

    # Address only. A log line is the single easiest place for key
    # material to escape, so this one names what it deliberately omits.
    logger.warning(
        "Delegated signing wallet created (key encrypted at rest, not logged)",
        address=address[:12], network=network.value,
    )
    return wallet


async def deactivate(
    db: AsyncSession, user_id: uuid.UUID, wallet_id: uuid.UUID,
) -> ExecutionWallet:
    """Stop using a wallet, without destroying it.

    Deactivation, not deletion. A deactivated signer keeps its encrypted
    key, so funds left at that address remain recoverable; deleting the
    row would make them permanently unreachable. The API has no delete
    for signers at all, which is deliberate.
    """
    wallet = (await db.execute(
        select(ExecutionWallet).where(
            ExecutionWallet.id == wallet_id,
            ExecutionWallet.user_id == user_id,
        )
    )).scalar_one_or_none()
    if wallet is None:
        raise ValueError("No such execution wallet.")

    wallet.is_active = False
    db.add(SystemEvent(
        event_type="EXECUTION_WALLET_DEACTIVATED",
        severity="WARNING",
        source="execution_wallets",
        message=(
            f"Execution wallet {wallet.address[:12]}… deactivated. It can "
            f"no longer fund or sign trades. Its key material is retained "
            f"so any remaining balance stays recoverable."
        ),
        details={"address": wallet.address, "kind": wallet.kind.value},
    ))
    db.add(AuditLog(
        user_id=user_id,
        action="EXECUTION_WALLET_DEACTIVATED",
        entity_type="execution_wallet",
        entity_id=str(wallet.id),
        details={"address": wallet.address},
    ))
    await db.flush()
    return wallet


# ── The single plaintext boundary ───────────────────────────────────

def load_signing_keypair(wallet: ExecutionWallet):
    """Decrypt and return the `Keypair` for a delegated signer.

    THE ONLY function in this codebase that produces usable key
    material. Called by `execution/signer.py` and by nothing else — no
    route, no serialiser, no logger, no test helper that persists its
    result.

    Refuses anything that is not an active delegated signer, so an
    identity row can never be coerced into signing even if a caller
    passes one.
    """
    if not wallet.can_sign:
        raise PermissionError(
            f"Wallet {wallet.address[:12]}… is not an active delegated "
            f"signer ({wallet.kind.value}, active={wallet.is_active}); it "
            f"holds no signing authority."
        )

    from solders.keypair import Keypair

    secret = keyvault.decrypt_secret(
        wallet.encrypted_secret, address=wallet.address
    )
    keypair = Keypair.from_bytes(secret)

    # The decrypted key must correspond to the row it was stored on.
    # The AAD already binds ciphertext to address, so this can only fail
    # if something is deeply wrong — which is exactly when a loud,
    # specific refusal is worth having.
    if str(keypair.pubkey()) != wallet.address:
        raise keyvault.KeyVaultCorrupt(
            "Decrypted key material does not correspond to this wallet's "
            "address. Refusing to sign."
        )
    return keypair


def load_evm_signing_key(wallet: ExecutionWallet) -> bytes:
    """Decrypt and return the raw secp256k1 secret for a delegated signer.

    The EVM sibling of `load_signing_keypair`, and here for the same
    structural reason: `keyvault.decrypt_secret` is called from this
    module and no other, so the plaintext boundary stays one file no
    matter how many chains sign. Returns raw key material — its only
    caller, `execution/evm_signer.py`, uses it inside a single function
    body and never lets it escape.

    Refuses anything that is not an active delegated signer, and checks
    the decrypted key derives the address the row claims before it is
    used — the AAD already binds ciphertext to address, so this can only
    fail if something is deeply wrong, which is exactly when a loud,
    specific refusal is worth having.
    """
    if not wallet.can_sign:
        raise PermissionError(
            f"Wallet {wallet.address[:12]}… is not an active delegated "
            f"signer ({wallet.kind.value}, active={wallet.is_active}); it "
            f"holds no signing authority."
        )

    secret = keyvault.decrypt_secret(
        wallet.encrypted_secret, address=wallet.address
    )

    from eth_account import Account

    if Account.from_key(secret).address.lower() != wallet.address.lower():
        raise keyvault.KeyVaultCorrupt(
            "Decrypted key material does not correspond to this wallet's "
            "address. Refusing to sign."
        )
    return secret
