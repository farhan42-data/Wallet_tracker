"""Which EVM chain execution acts on, and whether it is permitted to.

`execution/network.py` is this discipline for Solana; this is its EVM
sibling, kept separate for the reason that module gives for keeping its
own switches separate — a mainnet transaction requires the operator to
have said "mainnet" twice, in two different words, neither of them a
default, and one shared flag across two chains would let a Solana
setting authorise EVM funds it never meant to.

THE RULE (mirrors `network.py`)

An EVM mainnet transaction requires all of:

    1. TRADING_ENABLED               deployment kill switch (any execution)
    2. EXECUTION_EVM_NETWORK         says mainnet
    3. EXECUTION_EVM_ALLOW_MAINNET   says true
    4. a wrapping key                so a signer can exist at all

Testnet needs (1) and (4) only — the same asymmetry that lets the full
live path be proven with real transactions on a test chain before any
real value is at risk.

WHY EQUALITY, NOT "IS MAINNET ALLOWED"

`require_evm_chain` compares the transaction's chain ID to the one this
deployment is configured for. An EIP-155 signature commits to the chain
ID; a key funded on testnet handed a mainnet chain ID — or the reverse —
is a category error whatever the permissions say, because the
transaction is being built for a chain the key was never funded on.
"""

from __future__ import annotations

from typing import List, Tuple

from app.core.config import settings
from app.services.blockchain.chains import EVM_CHAIN_IDS

MAINNET_CHAIN_ID = EVM_CHAIN_IDS["robinhood-mainnet"]   # 4663
TESTNET_CHAIN_ID = EVM_CHAIN_IDS["robinhood-testnet"]   # 46630


class EvmNetworkNotPermitted(RuntimeError):
    """EVM execution was attempted on a chain that is not authorised."""


def configured_evm_chain_id() -> int:
    """The EVM chain ID execution is pointed at.

    Anything unrecognised resolves to TESTNET. Failing closed matters
    more than echoing a typo: `EXECUTION_EVM_NETWORK=main` must not
    become "no valid network, so no checks apply" — it becomes testnet,
    which risks nothing.
    """
    raw = (settings.EXECUTION_EVM_NETWORK or "").strip().lower()
    if raw in ("mainnet", "main", "robinhood-mainnet"):
        return MAINNET_CHAIN_ID
    return TESTNET_CHAIN_ID


def is_evm_mainnet(chain_id: int) -> bool:
    return chain_id == MAINNET_CHAIN_ID


def evm_execution_permitted() -> Tuple[bool, List[str]]:
    """May this deployment sign a real EVM transaction right now?

    Returns `(allowed, blocking_reasons)`. Fail closed; every reason
    returned, not the first, so an operator fixing one and rediscovering
    the next is not how a rollout takes three restarts.
    """
    from app.services.execution import keyvault

    reasons: List[str] = []

    if not settings.TRADING_ENABLED:
        reasons.append(
            "TRADING_ENABLED is false (deployment execution kill switch)"
        )

    if not keyvault.key_is_configured():
        reasons.append(
            f"{keyvault.ENV_KEY_NAME} is not set, so no signing key can "
            f"be decrypted"
        )

    if is_evm_mainnet(configured_evm_chain_id()):
        if not settings.EXECUTION_EVM_ALLOW_MAINNET:
            reasons.append(
                "EXECUTION_EVM_NETWORK is mainnet but "
                "EXECUTION_EVM_ALLOW_MAINNET is false. Both must be set "
                "deliberately before real funds can move on Robinhood Chain"
            )

    return (len(reasons) == 0, reasons)


def require_evm_chain(chain_id: int) -> None:
    """Raise unless `chain_id` is the authorised one. Called before signing.

    Equality against the configured chain first — a testnet-funded key
    must never be handed a mainnet transaction, or the reverse — then the
    permission gate.
    """
    configured = configured_evm_chain_id()
    if chain_id != configured:
        raise EvmNetworkNotPermitted(
            f"Refusing to act on EVM chain {chain_id}: this deployment is "
            f"configured for {configured}. Keys and balances are per-chain "
            f"and must not be crossed."
        )

    allowed, reasons = evm_execution_permitted()
    if not allowed:
        raise EvmNetworkNotPermitted(
            "Real EVM execution is not permitted: " + "; ".join(reasons)
        )


def evm_network_status() -> dict:
    """Serialisable capability report for the API and the dashboard."""
    chain_id = configured_evm_chain_id()
    allowed, reasons = evm_execution_permitted()
    return {
        "chain_id": chain_id,
        "is_mainnet": is_evm_mainnet(chain_id),
        "execution_permitted": allowed,
        "blocking_reasons": reasons,
        "mainnet_allowed_by_config": settings.EXECUTION_EVM_ALLOW_MAINNET,
        "note": (
            "Testnet transactions are real transactions on a test chain: "
            "they prove the execution path works without risking funds."
            if not is_evm_mainnet(chain_id) else
            "MAINNET — transactions move real funds on Robinhood Chain."
        ),
    }
