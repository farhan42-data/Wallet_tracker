"""Encryption for the delegated signer's secret key.

THE THREAT THIS ADDRESSES, PRECISELY

Unattended copy-trading needs a key the backend can use without a human
present. That is a real, unavoidable custody decision — it is not made
safe by wishing, only by bounding it. Two bounds apply, and this module
is the second:

  1. BOUNDED VALUE. The delegated wallet holds the working balance only
     (~1 SOL). The user's holdings stay in Phantom. That is a product
     decision, enforced in `execution_wallets` by keeping IDENTITY and
     SIGNER as separate rows.

  2. BOUNDED DISCLOSURE. The key is never at rest in the database in a
     usable form. `DATABASE_URL` points at a hosted Postgres with
     automated backups and a connection string that appears in `.env`,
     in process environments, and in operator shells. A plaintext key
     column would mean every one of those is equivalent to the key
     itself. With AES-GCM and an environment-held wrapping key, a
     database dump is ciphertext and nothing more.

WHAT THIS IS NOT

This is not an HSM, not a KMS, and not protection against an attacker
who already has code execution on the application host — such an
attacker has the environment, and therefore the key. It raises the bar
from "read one table" to "compromise the running process", which is the
honest description of what envelope encryption with an environment key
buys, and the reason `EXECUTION_ALLOW_MAINNET` exists as a separate
deliberate switch rather than being implied by having a signer at all.

CONSTRUCTION

AES-256-GCM. Authenticated, so tampering with the ciphertext fails
loudly at decrypt rather than yielding a different key and a
signature over a transaction nobody authorised.

    stored = v1.<base64url nonce>.<base64url ciphertext+tag>

The version prefix is present from the first row so a rotation is a
readable migration rather than an archaeological exercise. The AAD binds
the ciphertext to the wallet ADDRESS: ciphertext lifted from one row and
pasted into another fails to authenticate, so a database-write attacker
cannot redirect an existing key onto an address of their choosing.
"""

from __future__ import annotations

import base64
import hashlib
import os
from typing import Optional, Tuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

#: Current wrapping scheme. Stored on every row as `key_version`.
KEY_VERSION_V1 = "v1"

#: AES-GCM standard nonce length. 96 bits is the size the mode is
#: specified and analysed for; other lengths are permitted but weaker.
_NONCE_BYTES = 12

#: Environment variable holding the wrapping key. Deliberately NOT a
#: pydantic setting: settings objects are dumped in debug endpoints,
#: repr'd in tracebacks and serialised by test helpers. This value is
#: read from `os.environ` at the moment of use and never stored on an
#: object that anything else serialises.
ENV_KEY_NAME = "EXECUTION_KEY_ENCRYPTION_KEY"


class KeyVaultUnavailable(RuntimeError):
    """No usable wrapping key is configured.

    A distinct type because the correct response is distinct: this is
    not a transient failure to retry, and it must never degrade into
    storing a key in plaintext. Execution fails closed instead.
    """


class KeyVaultCorrupt(RuntimeError):
    """Stored ciphertext did not authenticate.

    Raised for a wrong key, a truncated value, a tampered row, or
    ciphertext moved between wallets. Deliberately does NOT distinguish
    between them in its message: telling a caller *which* of those it
    was is an oracle.
    """


def _wrapping_key() -> bytes:
    """The 32-byte AES key, derived from the environment value.

    Accepts either a 32-byte base64/base64url value (what
    `generate_wrapping_key` emits) or an arbitrary passphrase, which is
    stretched with SHA-256. The passphrase path exists because an
    operator WILL paste a passphrase eventually, and silently truncating
    or padding one into 32 bytes is worse than hashing it deliberately.

    A short or absent value raises rather than being padded. There is no
    default and there is no fallback: a wrapping key that the code could
    invent is not a wrapping key.
    """
    raw = os.environ.get(ENV_KEY_NAME, "").strip()
    if not raw:
        raise KeyVaultUnavailable(
            f"{ENV_KEY_NAME} is not set. A delegated signing key cannot "
            f"be created or used without it, and storing one unencrypted "
            f"is not an option. Generate one with "
            f"`python -m app.services.execution.keyvault` and add it to "
            f"the environment."
        )

    if len(raw) < 16:
        raise KeyVaultUnavailable(
            f"{ENV_KEY_NAME} is too short to be a wrapping key "
            f"({len(raw)} characters). Use the generated 32-byte value."
        )

    # Exactly 32 raw bytes of base64 → use as-is.
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            decoded = decoder(_pad_b64(raw))
        except Exception:                                  # noqa: BLE001
            continue
        if len(decoded) == 32:
            return decoded

    # Anything else is treated as a passphrase, explicitly.
    return hashlib.sha256(raw.encode("utf-8")).digest()


def _pad_b64(value: str) -> str:
    """base64 needs its padding; humans copying keys often drop it."""
    return value + "=" * (-len(value) % 4)


def key_is_configured() -> bool:
    """Whether a usable wrapping key exists, without raising.

    Used by health reporting and by `live_execution_supported()`, which
    must be able to answer "is signing possible?" without an exception
    escaping into a request path.
    """
    try:
        _wrapping_key()
        return True
    except KeyVaultUnavailable:
        return False


def generate_wrapping_key() -> str:
    """A fresh base64url wrapping key for an operator to install.

    Returned, never written: this process must not decide where a
    secret lives. Printed by `python -m app.services.execution.keyvault`.
    """
    return base64.urlsafe_b64encode(os.urandom(32)).decode("ascii")


def encrypt_secret(secret: bytes, *, address: str) -> Tuple[str, str]:
    """Wrap a signer's secret key. Returns `(stored_value, key_version)`.

    `address` becomes the AAD, binding this ciphertext to this wallet
    row. Moving the value to another row makes it fail to authenticate.
    """
    if not secret:
        raise ValueError("Refusing to encrypt an empty secret.")
    if not address:
        raise ValueError(
            "An address is required: it is the AAD that binds the "
            "ciphertext to its wallet row."
        )

    nonce = os.urandom(_NONCE_BYTES)
    blob = AESGCM(_wrapping_key()).encrypt(
        nonce, secret, address.encode("utf-8")
    )
    stored = (
        f"{KEY_VERSION_V1}."
        f"{base64.urlsafe_b64encode(nonce).decode('ascii')}."
        f"{base64.urlsafe_b64encode(blob).decode('ascii')}"
    )
    return stored, KEY_VERSION_V1


def decrypt_secret(stored: Optional[str], *, address: str) -> bytes:
    """Unwrap a signer's secret key.

    The return value is raw key material. Callers must use it inside the
    narrowest possible scope and must never log it, persist it, place it
    in an exception message, or attach it to a result object. In this
    codebase there is exactly one caller: `execution/signer.py`.
    """
    if not stored:
        raise KeyVaultCorrupt(
            "No stored key material for this wallet — it cannot sign."
        )

    parts = stored.split(".")
    if len(parts) != 3 or parts[0] != KEY_VERSION_V1:
        raise KeyVaultCorrupt(
            "Stored key material is not in a recognised format."
        )

    try:
        nonce = base64.urlsafe_b64decode(_pad_b64(parts[1]))
        blob = base64.urlsafe_b64decode(_pad_b64(parts[2]))
    except Exception as exc:                               # noqa: BLE001
        raise KeyVaultCorrupt(
            "Stored key material could not be decoded."
        ) from exc

    try:
        return AESGCM(_wrapping_key()).decrypt(
            nonce, blob, address.encode("utf-8")
        )
    except InvalidTag as exc:
        # One message for every failure mode, on purpose — see the
        # KeyVaultCorrupt docstring.
        raise KeyVaultCorrupt(
            "Stored key material failed authentication. Either "
            f"{ENV_KEY_NAME} is not the key this was encrypted with, or "
            f"the stored value has been altered."
        ) from exc


if __name__ == "__main__":                                 # pragma: no cover
    print(
        f"{ENV_KEY_NAME}={generate_wrapping_key()}\n\n"
        "Add this to your environment (.env is gitignored). Losing it "
        "makes every delegated signing key unrecoverable — the funds in "
        "those wallets would be stranded."
    )
