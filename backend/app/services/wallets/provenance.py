"""Wallet provenance classification (G1 §4).

A wallet's provenance decides whether its trades count as evidence.
Fixtures seeded for tests are not research data, and must never inflate a
sample size, a qualified-wallet count or an out-of-sample observation
count.

Classification is structural, never name-based. A Solana public key is
base58 and decodes to exactly 32 bytes; seeded fixtures such as
`E2ETestWallet111…` contain characters outside the base58 alphabet and
cannot be keys at all. Helius rejects them independently with
`Invalid mentions provided`, which is external corroboration rather than
a naming convention.

An explicit `wallet_type` stored on the row always wins, so an operator
can mark a structurally-valid address as DEMO without the classifier
second-guessing them.
"""

from __future__ import annotations

from typing import Optional

# Provenance values.
REAL = "REAL"
FIXTURE = "FIXTURE"
SYNTHETIC = "SYNTHETIC"
DEMO = "DEMO"
UNKNOWN = "UNKNOWN"

ALL_TYPES = (REAL, FIXTURE, SYNTHETIC, DEMO, UNKNOWN)

# Provenances excluded from every research and analytics population.
NON_EVIDENCE_TYPES = (FIXTURE, SYNTHETIC, DEMO)

_BASE58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def decode_base58_length(address: str) -> Optional[int]:
    """Byte length of a base58 string, or None if it is not base58."""
    if not address:
        return None
    n = 0
    for ch in address:
        if ch not in _BASE58:
            return None
        n = n * 58 + _BASE58.index(ch)
    leading = len(address) - len(address.lstrip("1"))
    body = (n.bit_length() + 7) // 8
    return leading + body


def is_valid_solana_address(address: str) -> bool:
    """True if `address` could be a Solana public key (32 bytes, base58)."""
    return decode_base58_length(address) == 32


def classify_address(address: str) -> str:
    """Structural provenance for an address with no explicit marking.

    Returns REAL for anything that could be a real Solana public key, and
    SYNTHETIC for anything that structurally cannot be. This never
    inspects the label or looks for substrings like "test".
    """
    return REAL if is_valid_solana_address(address) else SYNTHETIC


def effective_type(address: str, stored_type: Optional[str]) -> str:
    """Provenance to use: an explicit marking, else structural inference."""
    if stored_type and stored_type in ALL_TYPES and stored_type != UNKNOWN:
        return stored_type
    return classify_address(address)


def counts_as_evidence(address: str, stored_type: Optional[str]) -> bool:
    """Whether this wallet's trades may enter research or analytics."""
    return effective_type(address, stored_type) == REAL


def validate_new_address(address: str) -> tuple[bool, Optional[str]]:
    """Validate an address submitted for tracking (G1 groundwork for §11).

    Returns (ok, error). The error is written for a human operator, not a
    log line.
    """
    if address is None or not address.strip():
        return False, "Wallet address is required."

    address = address.strip()
    if len(address) < 32 or len(address) > 44:
        return False, (
            f"A Solana address is 32-44 characters; this one is "
            f"{len(address)}."
        )

    length = decode_base58_length(address)
    if length is None:
        bad = sorted({c for c in address if c not in _BASE58})
        return False, (
            f"Not valid base58 — these characters cannot appear in a Solana "
            f"address: {' '.join(bad)}. Note that base58 excludes 0, O, I "
            f"and l to avoid visual ambiguity."
        )
    if length != 32:
        return False, (
            f"Decodes to {length} bytes; a Solana public key is exactly 32."
        )
    return True, None
