"""The delegated signing key must not escape, by any route.

This is the safety gate for the entire delegated-execution design. The
product decision was: accept custody of a working balance in exchange
for unattended copy trading. That trade is only acceptable while the key
is genuinely confined, so "confined" has to be a tested property rather
than a described one.

FOUR EXITS ARE COVERED, because these are the four that have actually
leaked credentials in real systems:

  1. API responses      — a serialiser that dumps the ORM row
  2. logs               — an f-string with an object in it
  3. persisted rows     — SystemEvent.details, audit rows, error columns
  4. exception messages — a traceback carrying the value it failed on

Plus the structural rules that keep them closed: the plaintext boundary
is one function, the wrapping key is scrubbed from output, and the
database refuses key material on a row that is not allowed to sign.
"""

from __future__ import annotations

import json
import os
import re

import pytest

from app.core.logging import safe_error, scrub_secrets, secret_values
from app.models.execution_wallet import (
    ExecutionWallet, ExecutionWalletKind, SolanaNetwork,
)
from app.services.execution import keyvault

SENTINEL_KEY = "TEST-WRAPPING-KEY-do-not-use-0123456789abcdef"


@pytest.fixture
def wrapping_key(monkeypatch):
    monkeypatch.setenv(keyvault.ENV_KEY_NAME, SENTINEL_KEY)
    return SENTINEL_KEY


@pytest.fixture
def signer_row(wrapping_key):
    """An in-memory DELEGATED_SIGNER carrying real ciphertext."""
    from solders.keypair import Keypair

    keypair = Keypair()
    address = str(keypair.pubkey())
    secret = bytes(keypair.to_bytes_array())
    encrypted, version = keyvault.encrypt_secret(secret, address=address)

    row = ExecutionWallet(
        user_id=None,
        address=address,
        label="test signer",
        kind=ExecutionWalletKind.DELEGATED_SIGNER,
        network=SolanaNetwork.DEVNET,
        is_active=True,
        encrypted_secret=encrypted,
        key_version=version,
    )
    # The plaintext is handed to the test, never to production code.
    return row, secret, address


class TestTheApiRepresentationCarriesNoKeyMaterial:
    """Exit 1 — a response body."""

    def test_as_dict_omits_the_ciphertext_entirely(self, signer_row):
        row, secret, _ = signer_row
        payload = row.as_dict()

        assert "encrypted_secret" not in payload
        assert "key_version" not in payload

    def test_as_dict_omits_rather_than_masks(self, signer_row):
        """Absent, not '***'.

        A masked field invites a future maintainer to unmask it while
        debugging. An absent one has to be deliberately added back, and
        this test fails when it is.
        """
        row, _, _ = signer_row
        payload = row.as_dict()
        assert not any(
            "secret" in key.lower() or "key_version" in key.lower()
            for key in payload
        ), f"key-ish field present in the API representation: {payload}"

    def test_no_value_in_the_payload_resembles_the_stored_ciphertext(
        self, signer_row
    ):
        row, secret, _ = signer_row
        blob = json.dumps(row.as_dict(), default=str)

        assert row.encrypted_secret not in blob
        # Nor any recognisable fragment of it. A truncated credential is
        # still a leak — that is the exact defect `redact_url` exists for.
        assert row.encrypted_secret[:24] not in blob

    def test_the_public_address_IS_present(self, signer_row):
        """The wallet must still be usable: the user has to fund it."""
        row, _, address = signer_row
        assert row.as_dict()["address"] == address


class TestTheWrappingKeyIsScrubbedFromOutput:
    """Exits 2, 3 and 4 — logs, persisted rows, exception text."""

    def test_the_env_key_is_discovered_as_a_secret(self, wrapping_key):
        assert SENTINEL_KEY in secret_values(), (
            "EXECUTION_KEY_ENCRYPTION_KEY is not a Settings field, so the "
            "schema-driven discovery cannot see it. It must stay in "
            "_ENV_ONLY_CREDENTIALS or the most valuable secret this "
            "process holds is the one that is never redacted."
        )

    def test_it_is_scrubbed_from_a_plain_string(self, wrapping_key):
        assert SENTINEL_KEY not in scrub_secrets(
            f"connecting with {SENTINEL_KEY} now"
        )

    def test_it_is_scrubbed_from_a_nested_details_payload(self, wrapping_key):
        """SystemEvent.details is a dict of dicts and lists."""
        scrubbed = scrub_secrets({
            "outer": {"inner": [f"key={SENTINEL_KEY}", "harmless"]},
        })
        assert SENTINEL_KEY not in json.dumps(scrubbed)

    def test_it_is_scrubbed_from_an_exception(self, wrapping_key):
        text = safe_error(RuntimeError(f"failed using {SENTINEL_KEY}"))
        assert SENTINEL_KEY not in text
        # Still diagnosable — the type survives.
        assert "RuntimeError" in text


class TestThePlaintextBoundaryIsOneFunction:
    """Structural: only the signer may hold usable key material."""

    def test_decrypt_is_called_from_exactly_one_module(self):
        root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)
        )))
        callers = []
        for dirpath, _dirs, files in os.walk(os.path.join(root, "app")):
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(dirpath, name)
                rel = os.path.relpath(path, root)
                if rel.endswith("execution/keyvault.py"):
                    continue                    # defines it
                with open(path, "r", encoding="utf-8") as fh:
                    if re.search(r"\bdecrypt_secret\s*\(", fh.read()):
                        callers.append(rel)

        assert callers == ["app/services/execution/wallets.py"], (
            f"`decrypt_secret` must be called from exactly one place — "
            f"`wallets.load_signing_keypair`, which `execution/signer.py` "
            f"uses. Found: {callers}. Every additional caller is another "
            f"place a private key can escape."
        )

    def test_no_route_module_imports_the_keyvault_decryptor(self):
        root = os.path.dirname(os.path.dirname(os.path.dirname(
            os.path.abspath(__file__)
        )))
        routes = os.path.join(root, "app", "api", "routes")
        offenders = []
        for name in sorted(os.listdir(routes)):
            if not name.endswith(".py"):
                continue
            with open(os.path.join(routes, name), "r", encoding="utf-8") as fh:
                body = fh.read()
            if "decrypt_secret" in body or "load_signing_keypair" in body:
                offenders.append(name)
        assert not offenders, (
            f"HTTP routes must never reach usable key material: "
            f"{offenders}"
        )

    def test_an_identity_row_cannot_be_coerced_into_signing(self):
        from app.services.execution import wallets as wallet_service

        identity = ExecutionWallet(
            user_id=None,
            address="7estFLckAUzqvPRp8p4kdvcH9pu6BiRhLuBSTFLckAUz",
            kind=ExecutionWalletKind.PHANTOM_IDENTITY,
            network=SolanaNetwork.DEVNET,
            is_active=True,
            encrypted_secret=None,
        )
        assert identity.can_sign is False
        with pytest.raises(PermissionError):
            wallet_service.load_signing_keypair(identity)

    def test_a_deactivated_signer_cannot_sign(self, signer_row):
        from app.services.execution import wallets as wallet_service

        row, _, _ = signer_row
        row.is_active = False
        assert row.can_sign is False
        with pytest.raises(PermissionError):
            wallet_service.load_signing_keypair(row)


class TestCiphertextIsBoundToItsWallet:
    """A stolen row cannot be replayed onto an attacker's address."""

    def test_the_round_trip_works_for_the_right_address(self, signer_row):
        row, secret, address = signer_row
        assert keyvault.decrypt_secret(
            row.encrypted_secret, address=address
        ) == secret

    def test_moving_ciphertext_to_another_address_fails(self, signer_row):
        row, _, _ = signer_row
        with pytest.raises(keyvault.KeyVaultCorrupt):
            keyvault.decrypt_secret(
                row.encrypted_secret, address="SomeOtherAddress11111111"
            )

    def test_a_tampered_ciphertext_fails_loudly(self, signer_row):
        row, _, address = signer_row
        version, nonce, blob = row.encrypted_secret.split(".")
        flipped = blob[:-4] + ("AAAA" if blob[-4:] != "AAAA" else "BBBB")
        with pytest.raises(keyvault.KeyVaultCorrupt):
            keyvault.decrypt_secret(
                f"{version}.{nonce}.{flipped}", address=address
            )

    def test_a_different_wrapping_key_fails(self, signer_row, monkeypatch):
        row, _, address = signer_row
        monkeypatch.setenv(
            keyvault.ENV_KEY_NAME, "A-COMPLETELY-DIFFERENT-KEY-9876543210"
        )
        with pytest.raises(keyvault.KeyVaultCorrupt):
            keyvault.decrypt_secret(row.encrypted_secret, address=address)

    def test_failures_do_not_say_WHICH_failure_it_was(self, signer_row):
        """No oracle.

        Wrong key, tampered blob and wrong address must be
        indistinguishable to a caller, or the error becomes a probe.
        """
        row, _, address = signer_row
        try:
            keyvault.decrypt_secret(row.encrypted_secret, address="Other")
        except keyvault.KeyVaultCorrupt as exc:
            message = str(exc)
        assert "failed authentication" in message
        assert "wrong key" not in message.lower()
        assert "address" not in message.lower()


class TestEncryptionIsMandatory:
    """There is no branch that stores a key in the clear."""

    def test_encrypt_refuses_without_a_wrapping_key(self, monkeypatch):
        monkeypatch.delenv(keyvault.ENV_KEY_NAME, raising=False)
        assert keyvault.key_is_configured() is False
        with pytest.raises(keyvault.KeyVaultUnavailable):
            keyvault.encrypt_secret(b"x" * 64, address="Addr")

    def test_a_short_key_is_refused_rather_than_padded(self, monkeypatch):
        monkeypatch.setenv(keyvault.ENV_KEY_NAME, "tooshort")
        with pytest.raises(keyvault.KeyVaultUnavailable):
            keyvault.encrypt_secret(b"x" * 64, address="Addr")

    def test_generated_keys_are_32_bytes_and_distinct(self):
        import base64

        a, b = (
            keyvault.generate_wrapping_key(),
            keyvault.generate_wrapping_key(),
        )
        assert a != b
        assert len(base64.urlsafe_b64decode(a)) == 32

    def test_the_stored_form_is_versioned(self, signer_row):
        """A rotation must be a readable migration, not archaeology."""
        row, _, _ = signer_row
        assert row.encrypted_secret.startswith(f"{keyvault.KEY_VERSION_V1}.")
        assert row.key_version == keyvault.KEY_VERSION_V1

    def test_the_nonce_differs_between_two_encryptions(self, wrapping_key):
        """AES-GCM nonce reuse under one key is catastrophic."""
        first, _ = keyvault.encrypt_secret(b"k" * 64, address="Addr")
        second, _ = keyvault.encrypt_secret(b"k" * 64, address="Addr")
        assert first.split(".")[1] != second.split(".")[1]
        assert first != second
