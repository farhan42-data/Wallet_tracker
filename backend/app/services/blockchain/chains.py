"""Which chain a value belongs to, and what a valid address looks like.

PHASE 0 OF THE ROBINHOOD CHAIN MIGRATION. See
`ROBINHOOD_CHAIN_MIGRATION.md`. This module adds a seam and changes no
behaviour: Solana remains the only chain the system actually talks to,
and every existing caller keeps its existing answer.

WHY A SEAM IS NEEDED AT ALL

`providers.py` declares four abstract interfaces and calls its transfer
object "Normalized transaction from any blockchain data provider". It is
not normalized — `signature`, `slot`, `fee_sol` and `program_id` are
Solana vocabulary, and there has only ever been one implementation. An
abstraction with a single implementation is shaped around that
implementation; you find out which parts were real the first time you
add a second.

Address validation had the same problem, in the one place it is most
load-bearing: `validate_new_address` hardcodes base58 and 32 bytes, and
its error messages say "a Solana address". A wallet address is the very
first thing a user types, so it is also the first thing that breaks on
another chain.

WHAT THIS IS NOT

It is not an EVM implementation. Nothing here connects to Robinhood
Chain, and `DEFAULT_CHAIN` is SOLANA. It is the shape that lets one be
added without editing forty call sites — and it is worth having on its
own merits, because it turns a decorative abstraction into a real one.
"""

from __future__ import annotations

from enum import Enum
from typing import Optional, Tuple

_HEX = set("0123456789abcdefABCDEF")


class Chain(str, Enum):
    """A chain this system can be pointed at.

    `str`-valued so it serialises into JSON, a database column and a log
    line without a conversion at every boundary — the same reason the
    other enums in this codebase are.
    """

    SOLANA = "SOLANA"
    #: Robinhood Chain. EVM, Arbitrum Orbit stack, mainnet chain ID 4663
    #: and testnet 46630. Declared before it is implemented so that the
    #: code which must branch on chain has something to branch on, and so
    #: the branches are visible in review rather than implied.
    ROBINHOOD = "ROBINHOOD"


#: EVM chain IDs, for the day the signer needs them. An EIP-155 signature
#: commits to the chain ID, which is what stops a transaction signed for
#: a testnet being replayed on mainnet — so these are a safety boundary,
#: not configuration trivia.
EVM_CHAIN_IDS = {
    "robinhood-mainnet": 4663,
    "robinhood-testnet": 46630,
}


def active_chain() -> Chain:
    """The chain this deployment trades.

    Read from settings at CALL time, never captured at import. A module
    constant was right while Solana was the only implementation — there
    was nothing to choose and a setting would have invited a deployment
    to select a chain with nothing behind it. Both chains are now
    implemented, so the choice is real and belongs in configuration.

    Resolved per call rather than bound once because tests and the
    reconciler both need to change it without reimporting the world.

    An unrecognised value falls back to SOLANA rather than raising: a
    typo in an environment variable must not take down a running trading
    system, and the wrong-but-known chain is a state the operator can
    see on the dashboard.
    """
    from app.core.config import settings

    raw = str(getattr(settings, "ACTIVE_CHAIN", "") or "").upper()
    try:
        return Chain(raw)
    except ValueError:
        return Chain.SOLANA


#: Compatibility alias for callers that want a default argument. It is a
#: FUNCTION CALL at import time, so a module which imports this binds
#: whatever was configured then — prefer `active_chain()` in new code.
DEFAULT_CHAIN = Chain.SOLANA


def native_symbol(chain: Chain) -> str:
    """Ticker of the chain's native asset, for display only.

    Never for arithmetic. Amounts move through this system as floats in
    NATIVE UNITS — 0.5 means half a SOL or half an ETH — which is why
    the sizing, risk and P&L layers port between chains untouched. A
    function that returned a decimals count would invite someone to
    multiply by it downstream, where the value has already been
    converted.
    """
    return {Chain.SOLANA: "SOL", Chain.ROBINHOOD: "ETH"}[chain]


def validate_address(
    address: str, chain: Chain = DEFAULT_CHAIN,
) -> Tuple[bool, Optional[str]]:
    """Is this a well-formed address on `chain`?

    Returns `(ok, error)`, where the error is written for the person who
    typed the address rather than for a log line — this is the first
    thing a user does, and "invalid address" tells them nothing about
    which character was wrong.

    Well-formed is not the same as existing. Neither chain lets you
    prove an address is in use without a network call, and refusing an
    unfunded address would refuse a legitimate new wallet.
    """
    if address is None or not str(address).strip():
        return False, "Wallet address is required."

    address = str(address).strip()

    if chain is Chain.SOLANA:
        return _validate_solana(address)
    if chain is Chain.ROBINHOOD:
        return _validate_evm(address)
    return False, f"Unsupported chain: {chain}."


def _validate_solana(address: str) -> Tuple[bool, Optional[str]]:
    """Delegates the base58 decode rather than reimplementing it.

    `wallets/provenance.py` already owns what base58 means for this
    system, and a second copy here would be a second definition free to
    drift from the first — the same defect this codebase fixed for
    decisions, where the live path and the backtest each had their own
    idea of what a COPY was. Imported at call time to keep the module
    dependency one-directional.
    """
    from app.services.wallets.provenance import (
        _BASE58, decode_base58_length,
    )

    if len(address) < 32 or len(address) > 44:
        return False, (
            f"A Solana address is 32-44 characters; this one is "
            f"{len(address)}."
        )

    length = decode_base58_length(address)
    if length is None:
        bad = sorted({c for c in address if c not in _BASE58})
        return False, (
            f"Not valid base58 — these characters cannot appear in a "
            f"Solana address: {' '.join(bad)}. Note that base58 excludes "
            f"0, O, I and l to avoid visual ambiguity."
        )
    if length != 32:
        return False, (
            f"Decodes to {length} bytes; a Solana public key is exactly 32."
        )
    return True, None


def _validate_evm(address: str) -> Tuple[bool, Optional[str]]:
    """An EVM address: `0x` and exactly 40 hex characters.

    Checksum casing (EIP-55) is deliberately NOT enforced. It is a
    useful signal and a bad gate: addresses are routinely passed around
    lowercased by explorers, wallets and APIs, so rejecting a
    non-checksummed address would reject correct input from most places
    a user copies one. Mixed case is preserved rather than normalised so
    a caller that wants to verify the checksum still can.
    """
    if not address[:2].lower() == "0x":
        return False, (
            "An EVM address starts with 0x — this one does not. If you "
            "have pasted a Solana address, note that this deployment is "
            "configured for an EVM chain."
        )

    body = address[2:]
    if len(body) != 40:
        return False, (
            f"An EVM address is 0x followed by exactly 40 hex characters "
            f"(42 in total); this one has {len(body)} after 0x."
        )

    bad = sorted({c for c in body if c not in _HEX})
    if bad:
        return False, (
            f"Not valid hexadecimal — these characters cannot appear in "
            f"an EVM address: {' '.join(bad)}."
        )

    if int(body, 16) == 0:
        return False, (
            "That is the zero address, which is the burn address and "
            "cannot be tracked as a wallet."
        )
    return True, None


#: The mint/contract that represents the chain's NATIVE asset in a swap.
#:
#: Every chain wraps its native token to trade it on an AMM, so a swap
#: never names "SOL" or "ETH" directly — it names the wrapped contract.
#: Classification asks "was the native asset on one side of this?", and
#: that question needs this set to be answerable on more than one chain.
#:
#: A SET rather than a per-chain lookup because `classify_parsed` sees a
#: ParsedTransaction with no chain field on it. Membership is safe
#: precisely because the address FORMATS cannot collide: a base58 Solana
#: mint can never equal a 0x-prefixed EVM contract.
NATIVE_MINTS = {
    # Wrapped SOL.
    "So11111111111111111111111111111111111111112",
    # Wrapped ETH on Robinhood Chain. Verified on chain: symbol WETH,
    # 18 decimals, the second most transferred token on the network.
    "0x0bd7d308f8e1639fab988df18a8011f41eacad73",
}


#: Precomputed once. Rebuilding a set inside a function called for every
#: classification is avoidable work on a hot path.
_NATIVE_EVM_LOWER = {m.lower() for m in NATIVE_MINTS if m.startswith("0x")}
_NATIVE_EXACT = {m for m in NATIVE_MINTS if not m.startswith("0x")}


def is_native_asset(address: Optional[str]) -> bool:
    """Is this the native asset of some supported chain?

    CASE HANDLING DIFFERS BY CHAIN, AND MUST.

    EVM addresses are case-insensitive — the mixed case in a checksummed
    address carries a checksum, not identity — so `0xABC…` and `0xabc…`
    are the same account, and an address copied from an explorer will
    not match one from an RPC response unless both are folded.

    Base58 is CASE-SENSITIVE. `So111…` and `so111…` are two different,
    equally valid Solana addresses. Folding case there was a real bug in
    the first version of this function: it reported a case-variant of the
    wrapped-SOL mint as the native asset, which on a chain full of
    deliberately confusable tokens is a classification an attacker can
    choose. A token minted at a case-variant address would have had its
    trades read as native-asset legs, inverting BUY/SELL.

    So EVM folds and Solana does not.
    """
    if not address:
        return False
    if address in _NATIVE_EXACT:
        return True
    lowered = address.lower()
    return lowered.startswith("0x") and lowered in _NATIVE_EVM_LOWER


def transaction_id_label(chain: Chain = DEFAULT_CHAIN) -> str:
    """What this chain calls a transaction identifier.

    Solana says "signature", EVM says "transaction hash", and the
    dashboard should use the word the user's block explorer uses. The
    system stores the value under one name internally; only the label
    changes.
    """
    return "signature" if chain is Chain.SOLANA else "transaction hash"


# ── The registry: one place that maps a chain to its implementation ──
#
# Four call sites used to name `HeliusProvider` or `BlockchainListener`
# directly — historical ingestion, the live pipeline, the runtime
# manager, and address validation. Four places that each had to be found
# and changed to add a chain, and any one of them missed would leave the
# system half-migrated in a way nothing detects: a listener on one chain
# feeding a parser built for another.


def provider_for(chain: Optional[Chain] = None):
    """The data provider for `chain`. Constructed fresh; callers cache."""
    chain = chain or active_chain()

    if chain is Chain.ROBINHOOD:
        from app.core.config import settings
        from app.services.blockchain.robinhood_provider import (
            RobinhoodProvider,
        )

        return RobinhoodProvider(
            rpc_url=settings.ROBINHOOD_RPC_URL or None,
            logs_url=settings.ROBINHOOD_LOGS_RPC_URL or None,
        )

    from app.services.blockchain.helius_provider import HeliusProvider

    return HeliusProvider()


def listener_for(chain: Optional[Chain] = None, *, on_event=None):
    """The listener for `chain`, wired to a receive boundary."""
    chain = chain or active_chain()

    if chain is Chain.ROBINHOOD:
        from app.core.config import settings
        from app.services.blockchain.robinhood_listener import (
            RobinhoodListener,
        )

        return RobinhoodListener(
            on_event=on_event,
            rpc_url=settings.ROBINHOOD_RPC_URL or None,
            ws_url=settings.ROBINHOOD_WS_URL or None,
            logs_url=settings.ROBINHOOD_LOGS_RPC_URL or None,
        )

    from app.services.blockchain.listener import BlockchainListener

    return BlockchainListener(on_event=on_event)
