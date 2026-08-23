"""Which chain execution acts on, and whether it is permitted to.

ONE definition, because the alternative already caused a documented
defect in this project. `live_execution_supported()` used to be a
function returning a constant `False` while `POST /api/trading/mode`
refused LIVE in its own words — two enforcements of one rule, able to
drift. The fix then was to name the fact once. This module is the same
discipline applied to the mainnet boundary.

THE RULE

A mainnet transaction requires FOUR independent facts, all true:

    1. TRADING_ENABLED            deployment kill switch (any execution)
    2. EXECUTION_NETWORK          says mainnet-beta
    3. EXECUTION_ALLOW_MAINNET    says true
    4. a wrapping key             so a signer can exist at all

(2) and (3) are separate on purpose. One switch means a typo, a copied
`.env`, or a careless `export` sends real money. Two means the operator
said it twice, in two different words, and neither is the default.

Devnet needs (1) and (4) only. That asymmetry is the point of the
rollout: the complete live path can be proven end-to-end with real
transactions before any real value is at risk.
"""

from __future__ import annotations

from typing import List, Tuple

from app.core.config import settings
from app.models.execution_wallet import SolanaNetwork


class NetworkNotPermitted(RuntimeError):
    """Execution was attempted on a chain that is not authorised."""


def configured_network() -> SolanaNetwork:
    """The chain execution is pointed at.

    Anything unrecognised resolves to DEVNET. Failing closed matters
    more than echoing the operator's typo: `EXECUTION_NETWORK=mainnet`
    (missing `-beta`) must not become "no valid network, so no checks
    apply" — it becomes devnet, which is harmless.
    """
    raw = (settings.EXECUTION_NETWORK or "").strip().lower()
    if raw in ("mainnet-beta", "mainnet", "mainnet_beta"):
        return SolanaNetwork.MAINNET
    return SolanaNetwork.DEVNET


def rpc_url_for(network: SolanaNetwork) -> str:
    """The HTTP RPC endpoint for a chain.

    Devnet and mainnet are separate settings rather than one that gets
    overwritten, because monitoring reads mainnet history while
    execution may be pointed at devnet. Those are different questions
    about different chains.
    """
    # Prefer the Helius endpoint on BOTH chains when a key exists. The
    # public endpoints rate-limit hard enough to lose a time-sensitive
    # entry on mainnet, and on devnet `api.devnet.solana.com` refuses
    # `requestAirdrop` outright under load — measured: 18 consecutive
    # refusals across three amounts, which makes the public endpoint
    # unusable for verifying the execution path.
    #
    # Only the HOST differs between the two, so this is one rule rather
    # than a mainnet special case that devnet quietly lacked.
    if settings.HELIUS_API_KEY:
        host = (
            "devnet" if network is SolanaNetwork.DEVNET else "mainnet"
        )
        return f"https://{host}.helius-rpc.com/?api-key={settings.HELIUS_API_KEY}"

    if network is SolanaNetwork.DEVNET:
        return settings.SOLANA_DEVNET_RPC_URL
    return settings.SOLANA_RPC_HTTP_URL


def execution_permitted() -> Tuple[bool, List[str]]:
    """May this deployment submit a real transaction right now?

    Returns `(allowed, blocking_reasons)`. Fail closed: any doubt is a
    block, and every reason is returned rather than the first, because
    an operator fixing one and rediscovering the next is how a rollout
    takes three restarts.

    Deliberately says nothing about trading MODE, emergency stop, pause
    or capital. Those live in `runtime/state.py` and are asked
    separately. This function answers only: is real execution
    structurally possible in this deployment?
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

    if configured_network() is SolanaNetwork.MAINNET:
        if not settings.EXECUTION_ALLOW_MAINNET:
            reasons.append(
                "EXECUTION_NETWORK is mainnet-beta but "
                "EXECUTION_ALLOW_MAINNET is false. Both must be set "
                "deliberately before real funds can move"
            )

    return (len(reasons) == 0, reasons)


def require_network(network: SolanaNetwork) -> None:
    """Raise unless `network` is the authorised one. Called before signing.

    The check is EQUALITY against the configured chain, not "is mainnet
    allowed". A devnet-funded key handed a mainnet transaction, or the
    reverse, is a category error regardless of which permissions are
    set — the transaction would be built for a chain the key was never
    funded on.
    """
    configured = configured_network()
    if network is not configured:
        raise NetworkNotPermitted(
            f"Refusing to act on {network.value}: this deployment is "
            f"configured for {configured.value}. Keys and balances are "
            f"per-chain and must not be crossed."
        )

    allowed, reasons = execution_permitted()
    if not allowed:
        raise NetworkNotPermitted(
            "Real execution is not permitted: " + "; ".join(reasons)
        )


def network_status() -> dict:
    """Serialisable capability report for the API and the dashboard.

    The UI needs to distinguish "devnet, working as intended" from
    "mainnet, blocked" from "nothing configured", and it must never
    render a mode that implies more than the system will do.
    """
    network = configured_network()
    allowed, reasons = execution_permitted()
    return {
        "network": network.value,
        "is_mainnet": network is SolanaNetwork.MAINNET,
        "execution_permitted": allowed,
        "blocking_reasons": reasons,
        "rpc_url_host": _host_only(rpc_url_for(network)),
        "explorer_base": explorer_base(network),
        "mainnet_allowed_by_config": settings.EXECUTION_ALLOW_MAINNET,
        "note": (
            "Devnet transactions are real transactions on a test chain: "
            "they prove the execution path works without risking funds."
            if network is SolanaNetwork.DEVNET else
            "MAINNET — transactions move real funds."
        ),
    }


def explorer_base(network: SolanaNetwork) -> str:
    """Explorer prefix for a signature link, per chain."""
    if network is SolanaNetwork.DEVNET:
        return "https://solscan.io/tx/{}?cluster=devnet"
    return "https://solscan.io/tx/{}"


def _host_only(url: str) -> str:
    """Host without the query string.

    The Helius RPC URL carries the API key as a query parameter, so the
    full URL must never be returned by an API or written to a log.
    """
    try:
        from urllib.parse import urlparse

        return urlparse(url).netloc or "unknown"
    except Exception:                                      # noqa: BLE001
        return "unknown"
