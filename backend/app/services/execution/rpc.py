"""Solana JSON-RPC for the EXECUTION side: balances, submit, confirm.

Separate from `blockchain/helius_provider.py` on purpose. That module
reads mainnet HISTORY for wallets we watch — an enriched-transaction API
keyed to Helius. This one talks plain JSON-RPC to whichever chain
execution is pointed at, which may be devnet, and does the three things
only an executor needs: how much SOL do we have, send this transaction,
did it land.

THE RULE THAT SHAPES THIS MODULE

An unconfirmed transaction is UNKNOWN, never FAILED.

A submitted signature can land after the client stopped waiting. Calling
that "failed" and retrying is how a copy-trading system buys the same
token twice with money it only had once. Every function here
distinguishes three outcomes — confirmed, definitively failed (the chain
returned an error for this signature), and unknown — and the unknown
case is propagated as unknown all the way to the database.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

import httpx

from app.core.config import settings
from app.core.logging import get_logger, redact_url, safe_error
from app.models.execution_wallet import ExecutionWallet, SolanaNetwork
from app.services.execution.network import configured_network, rpc_url_for

logger = get_logger(__name__)

LAMPORTS_PER_SOL = 1_000_000_000

# ── Confirmation outcomes. Stable strings: persisted. ───────────────
CONFIRM_CONFIRMED = "CONFIRMED"
CONFIRM_FAILED = "FAILED"
CONFIRM_UNKNOWN = "UNKNOWN"

#: Mark quality labels, shared with the position marker.
MARK_LIVE_QUOTE = "LIVE_QUOTE"
MARK_UNKNOWN = "UNKNOWN"


class RpcError(RuntimeError):
    """The RPC endpoint refused or failed a request.

    Retryable by nature — the inbox failure taxonomy classifies it as
    such — because an RPC that is down now is usually up shortly.
    """


@dataclass
class SubmitResult:
    """Outcome of ONE submission attempt.

    `signature` is present whenever the transaction was accepted by the
    node, INCLUDING when confirmation later times out. That is the whole
    point: a signature with an unknown outcome must be recorded, because
    it is the only way to find out later whether it landed.
    """

    submitted: bool = False
    signature: Optional[str] = None
    error: Optional[str] = None
    #: Simulation result when the node rejected before broadcast.
    simulation: Optional[dict] = None


@dataclass
class ConfirmResult:
    status: str = CONFIRM_UNKNOWN
    signature: Optional[str] = None
    slot: Optional[int] = None
    error: Optional[str] = None
    confirmed_at: Optional[datetime] = None
    waited_ms: Optional[float] = None
    #: Set when the outcome is UNKNOWN, explaining what is not known.
    unknown_reason: Optional[str] = None


class SolanaRpc:
    """Minimal JSON-RPC client for the execution chain."""

    def __init__(self, network: Optional[SolanaNetwork] = None):
        self.network = network or configured_network()
        self._url = rpc_url_for(self.network)
        self._client: Optional[httpx.AsyncClient] = None
        self._request_id = 0

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(
                timeout=settings.EXECUTION_TIMEOUT_SECONDS
            )
        return self._client

    async def close(self) -> None:
        if self._client and not self._client.is_closed:
            await self._client.aclose()
        self._client = None

    async def call(self, method: str, params: list) -> Any:
        """One JSON-RPC call. Raises RpcError on transport or RPC error.

        Every error message goes through `safe_error`, because the
        mainnet URL embeds the Helius API key in its query string and an
        httpx exception stringifies the full URL.
        """
        self._request_id += 1
        payload = {
            "jsonrpc": "2.0",
            "id": self._request_id,
            "method": method,
            "params": params,
        }
        client = await self._get_client()
        try:
            resp = await client.post(self._url, json=payload)
            resp.raise_for_status()
            body = resp.json()
        except Exception as exc:                           # noqa: BLE001
            raise RpcError(
                f"{method} failed against "
                f"{redact_url(self._url)}: {safe_error(exc)}"
            ) from exc

        if "error" in body:
            err = body["error"]
            raise RpcError(
                f"{method} returned an error: "
                f"{err.get('message', err)}"
            )
        return body.get("result")

    # ── Balance ─────────────────────────────────────────────────────

    async def get_balance_lamports(self, address: str) -> int:
        result = await self.call(
            "getBalance",
            [address, {"commitment": settings.SOLANA_RPC_COMMITMENT}],
        )
        if isinstance(result, dict):
            return int(result.get("value") or 0)
        return int(result or 0)

    async def get_token_balance(
        self, owner: str, mint: str
    ) -> Optional[float]:
        """UI-amount of `mint` held by `owner`, or None if no account.

        None means "no token account", which is different from a balance
        of zero: the first says we never held it, the second that we
        held it and sold. An exit path must be able to tell them apart.
        """
        result = await self.call(
            "getTokenAccountsByOwner",
            [
                owner,
                {"mint": mint},
                {
                    "encoding": "jsonParsed",
                    "commitment": settings.SOLANA_RPC_COMMITMENT,
                },
            ],
        )
        accounts = (result or {}).get("value") or []
        if not accounts:
            return None

        total = 0.0
        for acct in accounts:
            try:
                info = (
                    acct["account"]["data"]["parsed"]["info"]["tokenAmount"]
                )
                total += float(info.get("uiAmount") or 0.0)
            except (KeyError, TypeError, ValueError):
                continue
        return total

    # ── Submit ──────────────────────────────────────────────────────

    async def simulate(self, signed_tx_b64: str) -> dict:
        """Dry-run before broadcast.

        Cheap, and it converts a large class of failures — insufficient
        funds, missing token account, a route that no longer exists —
        from a paid on-chain error into a free refusal.
        """
        return await self.call(
            "simulateTransaction",
            [
                signed_tx_b64,
                {
                    "encoding": "base64",
                    "commitment": settings.SOLANA_RPC_COMMITMENT,
                    "replaceRecentBlockhash": True,
                },
            ],
        )

    async def send_transaction(
        self, signed_tx_b64: str, *, skip_preflight: bool = False,
    ) -> SubmitResult:
        """Broadcast. Returns the signature, or the refusal reason.

        `maxRetries: 0` because retrying is OUR decision to make, with a
        record of each attempt, not the node's to make silently. A node
        that rebroadcasts on its own can land a transaction we have
        already given up on and started replacing.
        """
        try:
            signature = await self.call(
                "sendTransaction",
                [
                    signed_tx_b64,
                    {
                        "encoding": "base64",
                        "skipPreflight": skip_preflight,
                        "preflightCommitment": (
                            settings.SOLANA_RPC_COMMITMENT
                        ),
                        "maxRetries": 0,
                    },
                ],
            )
        except RpcError as exc:
            return SubmitResult(submitted=False, error=str(exc))

        if not signature:
            return SubmitResult(
                submitted=False,
                error="Node accepted the request but returned no signature.",
            )
        return SubmitResult(submitted=True, signature=str(signature))

    # ── Confirm ─────────────────────────────────────────────────────

    async def confirm(
        self, signature: str, *, timeout_seconds: Optional[int] = None,
    ) -> ConfirmResult:
        """Poll until the signature confirms, fails, or time runs out.

        Times out to UNKNOWN, never to FAILED. See the module docstring:
        a signature we stopped watching may still land, and recording it
        as failed is what would authorise a duplicate buy.
        """
        deadline_s = (
            timeout_seconds
            if timeout_seconds is not None
            else settings.SWAP_CONFIRM_TIMEOUT_SECONDS
        )
        started = time.perf_counter()
        delay = 0.5

        while (time.perf_counter() - started) < deadline_s:
            try:
                result = await self.call(
                    "getSignatureStatuses",
                    [[signature], {"searchTransactionHistory": True}],
                )
            except RpcError as exc:
                # A polling failure is not a transaction failure. Keep
                # waiting; only the deadline ends this loop.
                logger.warning(
                    "Confirmation poll failed; still waiting",
                    signature=signature[:16], error=str(exc)[:160],
                )
                await asyncio.sleep(delay)
                delay = min(delay * 1.5, 4.0)
                continue

            value = ((result or {}).get("value") or [None])[0]
            if value is not None:
                waited = round((time.perf_counter() - started) * 1000, 2)
                if value.get("err") is not None:
                    return ConfirmResult(
                        status=CONFIRM_FAILED,
                        signature=signature,
                        slot=value.get("slot"),
                        error=str(value["err"])[:400],
                        waited_ms=waited,
                    )
                status = value.get("confirmationStatus")
                if status in ("confirmed", "finalized"):
                    return ConfirmResult(
                        status=CONFIRM_CONFIRMED,
                        signature=signature,
                        slot=value.get("slot"),
                        confirmed_at=datetime.now(timezone.utc),
                        waited_ms=waited,
                    )

            await asyncio.sleep(delay)
            delay = min(delay * 1.5, 4.0)

        return ConfirmResult(
            status=CONFIRM_UNKNOWN,
            signature=signature,
            waited_ms=round((time.perf_counter() - started) * 1000, 2),
            unknown_reason=(
                f"No confirmation within {deadline_s}s. The transaction "
                f"MAY still land — it is recorded as UNKNOWN rather than "
                f"failed so it is never retried into a duplicate buy."
            ),
        )

    async def get_latest_blockhash(self) -> Optional[str]:
        result = await self.call(
            "getLatestBlockhash",
            [{"commitment": settings.SOLANA_RPC_COMMITMENT}],
        )
        return ((result or {}).get("value") or {}).get("blockhash")


# ── Balance reporting for the API ───────────────────────────────────

async def fetch_balances(db, wallets: List[ExecutionWallet]) -> dict:
    """Live balances for a set of wallets, updating the render cache.

    On failure the cached value is returned but explicitly LABELLED
    stale, with the error and the timestamp it was taken at. A stale
    number presented as current is how an account tries to spend money
    it no longer has.
    """
    rpc = SolanaRpc()
    now = datetime.now(timezone.utc)
    out = []

    try:
        for w in wallets:
            entry = {
                "id": str(w.id),
                "address": w.address,
                "kind": w.kind.value,
                "network": w.network.value,
            }
            try:
                lamports = await rpc.get_balance_lamports(w.address)
                w.last_balance_lamports = lamports
                w.last_balance_at = now
                w.last_balance_error = None
                entry.update({
                    "lamports": lamports,
                    "sol": lamports / LAMPORTS_PER_SOL,
                    "fresh": True,
                    "as_of": now.isoformat(),
                    "error": None,
                })
            except RpcError as exc:
                message = safe_error(exc)[:500]
                w.last_balance_error = message
                entry.update({
                    "lamports": w.last_balance_lamports,
                    "sol": (
                        w.last_balance_lamports / LAMPORTS_PER_SOL
                        if w.last_balance_lamports is not None else None
                    ),
                    # The load-bearing field. A consumer that ignores it
                    # is reading a possibly-old number as current.
                    "fresh": False,
                    "as_of": (
                        w.last_balance_at.isoformat()
                        if w.last_balance_at else None
                    ),
                    "error": message,
                })
            out.append(entry)
    finally:
        await rpc.close()

    return {
        "balances": out,
        "checked_at": now.isoformat(),
        "note": (
            "`fresh: false` means the chain could not be reached and the "
            "figure shown is the last known value, not the current one. "
            "Position sizing never reads a cached balance."
        ),
    }


async def spendable_sol(address: str, network: SolanaNetwork) -> float:
    """SOL available to trade with, fetched NOW. Raises on failure.

    Deliberately raises rather than returning 0.0 on an RPC error. Zero
    is a meaningful answer — "the wallet is empty" — and returning it
    for "we could not ask" would turn a transient outage into a silent
    refusal to trade that looks exactly like an empty account.
    """
    rpc = SolanaRpc(network)
    try:
        lamports = await rpc.get_balance_lamports(address)
    finally:
        await rpc.close()
    return lamports / LAMPORTS_PER_SOL
