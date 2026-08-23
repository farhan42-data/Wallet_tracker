"""Execution wallet API — connect Phantom, delegate signing, read balance.

Thin HTTP over `services/execution/wallets.py`. Every rule lives in the
service; this module validates input shapes, maps domain errors to
status codes, and serialises through `ExecutionWallet.as_dict()`.

Serialising through `as_dict()` is not a style preference. It is the
single place that decides what leaves this system, and
`tests/unit/test_execution_key_secrecy.py` asserts that no route in this
file constructs a response body from the ORM object directly — which is
how `encrypted_secret` would eventually appear in a payload.
"""

from __future__ import annotations

import uuid
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.auth import require_execution_token
from app.core.config import settings
from app.core.database import get_db
from app.core.logging import get_logger, safe_error
from app.models.execution_wallet import SolanaNetwork
from app.services.execution import keyvault
from app.services.execution import wallets as wallet_service
from app.services.execution.network import configured_network, network_status
from app.services.scope import SINGLE_TENANT_USER_ID

router = APIRouter()
logger = get_logger(__name__)

DEFAULT_USER_ID = SINGLE_TENANT_USER_ID


# ── Request bodies ──────────────────────────────────────────────────

class BeginConnectRequest(BaseModel):
    address: str = Field(..., min_length=32, max_length=64)


class CompleteConnectRequest(BaseModel):
    address: str = Field(..., min_length=32, max_length=64)
    #: base58 ed25519 signature from Phantom's `signMessage`.
    signature: str = Field(..., min_length=64, max_length=128)


class CreateSignerRequest(BaseModel):
    label: Optional[str] = Field(None, max_length=128)


# ── Reads ───────────────────────────────────────────────────────────

@router.get("")
async def get_execution_wallets(db: AsyncSession = Depends(get_db)):
    """Everything the dashboard needs to describe execution authority.

    Reports the THREE separate facts rather than one blended "connected"
    boolean, because they fail independently and a user needs to know
    which one is missing:

        identity   — is a Phantom wallet connected and proven?
        signer     — does a delegated key exist that can trade unattended?
        capability — is live execution actually permitted right now?
    """
    rows = await wallet_service.list_wallets(
        db, DEFAULT_USER_ID, include_inactive=True
    )
    identity = await wallet_service.get_identity(db, DEFAULT_USER_ID)
    network = configured_network()
    signer = await wallet_service.get_active_signer(
        db, DEFAULT_USER_ID, network
    )

    return {
        "wallets": [w.as_dict() for w in rows],
        "identity": identity.as_dict() if identity else None,
        "signer": signer.as_dict() if signer else None,
        "network": network_status(),
        "key_vault_configured": keyvault.key_is_configured(),
        "note": (
            "Your Phantom wallet identifies the account and funds the "
            "signer. It cannot sign trades while you are away — Solana "
            "has no standing spend approval — so unattended copy "
            "trading requires the delegated signing wallet, which holds "
            "only the balance you send it."
        ),
    }


# ── Phantom identity ────────────────────────────────────────────────

@router.post("/connect/begin", dependencies=[Depends(require_execution_token)])
async def begin_connect(
    req: BeginConnectRequest, db: AsyncSession = Depends(get_db),
):
    """Issue a nonce for the browser to sign with Phantom.

    The message is returned in full so the client signs exactly what the
    server will verify. The client must not construct it itself: two
    constructions of the same message is how a verification silently
    starts passing against something other than the challenge.
    """
    try:
        nonce, message = await wallet_service.begin_verification(
            db, DEFAULT_USER_ID, req.address
        )
    except wallet_service.WalletVerificationError as exc:
        raise HTTPException(400, safe_error(exc))

    return {
        "address": req.address,
        "nonce": nonce,
        "message": message,
        "expires_in_seconds": wallet_service.NONCE_TTL_SECONDS,
        "note": (
            "Signing this proves you control the wallet. It authorises "
            "no transaction and cannot move funds."
        ),
    }


@router.post("/connect/complete", dependencies=[Depends(require_execution_token)])
async def complete_connect(
    req: CompleteConnectRequest, db: AsyncSession = Depends(get_db),
):
    """Verify the signature and record the wallet as connected."""
    try:
        wallet = await wallet_service.complete_verification(
            db, DEFAULT_USER_ID, req.address, req.signature
        )
    except wallet_service.WalletVerificationError as exc:
        # Committed deliberately: `complete_verification` consumes the
        # nonce whether or not verification succeeded, and that
        # consumption must survive the failure response or a challenge
        # could be attacked repeatedly.
        await db.commit()
        raise HTTPException(400, safe_error(exc))

    await db.commit()
    return {"wallet": wallet.as_dict(), "connected": True}


# ── Delegated signer ────────────────────────────────────────────────

@router.post("/signer", dependencies=[Depends(require_execution_token)])
async def create_signer(
    req: CreateSignerRequest, db: AsyncSession = Depends(get_db),
):
    """Create the delegated signing wallet for the configured network.

    Returns its ADDRESS so the user can fund it. There is no endpoint,
    now or planned, that returns the private key: an exported key is a
    key that exists in a browser, a clipboard and a shell history.
    """
    network = configured_network()
    try:
        wallet = await wallet_service.create_delegated_signer(
            db, DEFAULT_USER_ID, network, label=req.label
        )
    except keyvault.KeyVaultUnavailable as exc:
        # 503, not 400: the request was valid and the server is not
        # configured to serve it.
        raise HTTPException(503, safe_error(exc))
    except ValueError as exc:
        raise HTTPException(409, safe_error(exc))

    await db.commit()
    return {
        "wallet": wallet.as_dict(),
        "funding_instructions": (
            f"Send SOL to {wallet.address} from your Phantom wallet to "
            f"fund copy trading on {network.value}. Send only what you "
            f"are willing to trade with — this wallet's key is held by "
            f"the server so it can trade while you are away. Your main "
            f"holdings should stay in Phantom."
        ),
        "network": network_status(),
    }


@router.post("/{wallet_id}/deactivate", dependencies=[Depends(require_execution_token)])
async def deactivate_wallet(
    wallet_id: str, db: AsyncSession = Depends(get_db),
):
    """Stop using a wallet. Key material is retained, never destroyed."""
    try:
        wid = uuid.UUID(wallet_id)
    except ValueError:
        raise HTTPException(400, "Invalid wallet id.")

    try:
        wallet = await wallet_service.deactivate(db, DEFAULT_USER_ID, wid)
    except ValueError as exc:
        raise HTTPException(404, safe_error(exc))

    await db.commit()
    return {
        "wallet": wallet.as_dict(),
        "note": (
            "Deactivated, not deleted. The encrypted key is retained so "
            "any remaining balance stays recoverable. There is no delete "
            "endpoint for a signing wallet, deliberately."
        ),
    }


# ── Balance ─────────────────────────────────────────────────────────

@router.get("/balance")
async def get_balances(db: AsyncSession = Depends(get_db)):
    """Live SOL balances, fetched from the chain now.

    Deliberately NOT served from `last_balance_lamports`. That column is
    a render cache; a capital figure read from a stale cache is how an
    account tries to spend money it no longer has. On an RPC failure
    this reports the cached value clearly LABELLED as stale, with the
    error, rather than substituting it silently.
    """
    from app.services.execution.rpc import fetch_balances

    rows = await wallet_service.list_wallets(
        db, DEFAULT_USER_ID, include_inactive=False
    )
    result = await fetch_balances(db, rows)
    await db.commit()
    return result
