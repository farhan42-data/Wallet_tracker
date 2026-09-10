"""Helius RPC provider — primary blockchain data source.

Helius provides enhanced transaction parsing that makes swap detection
far more reliable than raw Solana RPC parsing.
"""

from __future__ import annotations

import base64
from datetime import datetime, timezone

import httpx
from tenacity import retry, stop_after_attempt, wait_exponential

from app.core.config import settings
from app.core.logging import get_logger
from app.services.blockchain.providers import (
    BlockchainDataProvider,
    ParsedTransaction,
)

logger = get_logger(__name__)

# Known DEX program IDs
PUMP_FUN_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
RAYDIUM_V4 = "675kPX9MHTjS2zt1qfr1NYHuzeLXfQM9H24wFSUt1Mp8"
RAYDIUM_CPMM = "CPMMoo8L3F4NbTegBCKVNunggL7H1ZpdTHKxQB5qKP1C"
JUPITER_V6 = "JUP6LkbZbjS1jKKwapdHNy74zcZ3tLUZoi5QNyVTaV4"
ORCA_WHIRLPOOL = "whirLbMiicVdio4qvUfM5KAg6Ct8VwpYzGff3uctyCc"

# SOL mint address
SOL_MINT = "So11111111111111111111111111111111111111112"


class HeliusProvider(BlockchainDataProvider):
    """Helius enhanced API for wallet transaction history."""

    def __init__(self, api_key: str | None = None):
        self.api_key = api_key or settings.HELIUS_API_KEY
        if not self.api_key:
            raise ValueError(
                "HELIUS_API_KEY is required. Get one at https://helius.dev"
            )
        self.base_url = f"https://api.helius.xyz/v0"
        self.rpc_url = f"https://mainnet.helius-rpc.com/?api-key={self.api_key}"
        self._client: httpx.AsyncClient | None = None

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=30.0)
        return self._client

    async def close(self):
        if self._client and not self._client.is_closed:
            await self._client.aclose()

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def get_wallet_transactions(
        self,
        wallet_address: str,
        before_signature: str | None = None,
        limit: int = 100,
    ) -> list[ParsedTransaction]:
        """Fetch parsed transactions using Helius enhanced API."""
        client = await self._get_client()

        url = f"{self.base_url}/addresses/{wallet_address}/transactions"
        params = {"api-key": self.api_key, "limit": min(limit, 100)}
        if before_signature:
            params["before"] = before_signature

        response = await client.get(url, params=params)
        if response.status_code == 429:
            raise httpx.HTTPStatusError(
                "Helius rate limit hit", request=response.request, response=response
            )
        response.raise_for_status()

        raw_txs = response.json()
        parsed = []

        for raw_tx in raw_txs:
            try:
                parsed_tx = self._parse_helius_transaction(raw_tx, wallet_address)
                if parsed_tx:
                    parsed.append(parsed_tx)
            except Exception as e:
                logger.warning(
                    "Failed to parse transaction",
                    signature=raw_tx.get("signature", "unknown"),
                    error=str(e),
                )

        return parsed

    async def iter_wallet_history(
        self,
        wallet_address: str,
        max_transactions: int = 2000,
        page_size: int = 100,
        start_cursor: str | None = None,
        on_page=None,
    ):
        """Yield pages of a wallet's history, walking backwards in time.

        Helius paginates with a `before` signature cursor.

        `start_cursor` resumes a previous run: pass the cursor recorded
        after the last successfully persisted page and fetching continues
        from there instead of re-walking the whole history.

        `on_page(cursor, exhausted)` is invoked after each yielded page so
        the caller can persist progress. It is called AFTER the consumer
        has processed the page, which is what makes resumption safe — a
        crash mid-page simply replays that page, and the unique-signature
        constraint makes the replay a no-op.
        """
        before: str | None = start_cursor
        fetched = 0

        while fetched < max_transactions:
            remaining = max_transactions - fetched
            batch = await self.get_wallet_transactions(
                wallet_address,
                before_signature=before,
                limit=min(page_size, remaining),
            )
            if not batch:
                if on_page:
                    await on_page(before, True)
                return

            yield batch
            fetched += len(batch)

            # Cursor must be the raw signature of the oldest tx in the page.
            before = batch[-1].signature
            exhausted = len(batch) < min(page_size, remaining)
            if on_page:
                await on_page(before, exhausted)
            if exhausted:
                return

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def get_transaction(
        self,
        signature: str,
        wallet_address: str | None = None,
    ) -> ParsedTransaction | None:
        """Fetch a single parsed transaction.

        Pass `wallet_address` to get swap fields. Without it the result
        has `is_swap=False` and empty swap fields, because net asset
        flows are computed for a wallet and there is no wallet to
        compute them for — the same rule the Robinhood provider follows.

        Existing callers omit it and then call
        `_parse_helius_transaction(raw, wallet)` themselves, which is
        why the parameter defaults to None and that two-step path still
        behaves exactly as before.
        """
        client = await self._get_client()

        url = f"{self.base_url}/transactions"
        params = {"api-key": self.api_key}
        payload = {"transactions": [signature]}

        response = await client.post(url, json=payload, params=params)
        response.raise_for_status()

        txs = response.json()
        if not txs:
            return None

        return self._parse_helius_transaction(txs[0], wallet_address)

    async def validate_address(self, address: str) -> bool:
        """Validate a Solana address by checking it on-chain."""
        try:
            # Basic format check: base58, 32-44 chars
            if not address or len(address) < 32 or len(address) > 44:
                return False

            # Try to decode as base58
            import base58
            decoded = base58.b58decode(address)
            return len(decoded) == 32
        except Exception:
            return False

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=10))
    async def get_wallet_token_balances(self, wallet_address: str) -> dict[str, float]:
        """Get current token balances via RPC."""
        client = await self._get_client()

        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "getTokenAccountsByOwner",
            "params": [
                wallet_address,
                {"programId": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"},
                {"encoding": "jsonParsed"},
            ],
        }

        response = await client.post(self.rpc_url, json=payload)
        response.raise_for_status()
        result = response.json()

        balances = {}
        accounts = result.get("result", {}).get("value", [])
        for account in accounts:
            info = account.get("account", {}).get("data", {}).get("parsed", {}).get("info", {})
            mint = info.get("mint")
            amount = info.get("tokenAmount", {}).get("uiAmount")
            if mint and amount and amount > 0:
                balances[mint] = amount

        return balances

    @staticmethod
    def _net_token_flows(raw: dict, wallet: str) -> dict:
        """Net token movement per mint for `wallet` in this transaction.

        Returns {mint: net_amount}; negative means the wallet spent it.
        Netting matters because a single swap can produce several transfer
        legs for the same mint (routing hops, fee legs, rent movements).
        """
        flows: dict = {}
        for tt in raw.get("tokenTransfers") or []:
            mint = tt.get("mint")
            amount = tt.get("tokenAmount")
            if not mint or amount is None:
                continue
            try:
                amount = float(amount)
            except (TypeError, ValueError):
                continue
            if tt.get("fromUserAccount") == wallet:
                flows[mint] = flows.get(mint, 0.0) - amount
            if tt.get("toUserAccount") == wallet:
                flows[mint] = flows.get(mint, 0.0) + amount
        return flows

    @staticmethod
    def _native_sol_change(raw: dict, wallet: str) -> float:
        """Net native SOL change for `wallet`, excluding the tx fee it paid.

        Used only when a swap leg settles in native SOL rather than wrapped
        SOL. Token-account rent movements are left in — they are corrected
        for by preferring the WSOL leg when one exists.
        """
        change_lamports = 0
        for ad in raw.get("accountData") or []:
            if ad.get("account") == wallet:
                change_lamports = ad.get("nativeBalanceChange") or 0
                break
        if raw.get("feePayer") == wallet:
            change_lamports += raw.get("fee", 0) or 0
        return change_lamports / 1e9

    def _parse_helius_transaction(
        self, raw: dict, wallet_address: str | None = None
    ) -> ParsedTransaction | None:
        """Parse a Helius enhanced transaction into our normalized format.

        Swap detection is based on the wallet's *net asset flows*, not on
        Helius's `type` field. Pump.fun AMM trades frequently arrive as
        `type: UNKNOWN` with `source: PUMP_AMM`, so trusting `type == "SWAP"`
        silently discards a large share of real trades.
        """
        signature = raw.get("signature")
        if not signature:
            return None

        timestamp = raw.get("timestamp")
        if not timestamp:
            return None
        block_time = datetime.fromtimestamp(timestamp, tz=timezone.utc)

        slot = raw.get("slot", 0)
        fee_sol = (raw.get("fee", 0) or 0) / 1e9
        helius_type = raw.get("type", "UNKNOWN")
        source = raw.get("source", "UNKNOWN")
        tx_error = raw.get("transactionError")
        success = tx_error is None

        token_in_addr = token_out_addr = None
        token_in_amount = token_out_amount = None
        value_sol = None
        is_swap = False

        if wallet_address and success:
            flows = self._net_token_flows(raw, wallet_address)

            # Wrapped SOL and native SOL are the same economic asset.
            native_delta = self._native_sol_change(raw, wallet_address)
            if abs(native_delta) > 1e-7:
                flows[SOL_MINT] = flows.get(SOL_MINT, 0.0) + native_delta

            # Ignore dust from rent and rounding.
            eps = 1e-9
            spent = {m: a for m, a in flows.items() if a < -eps}
            received = {m: a for m, a in flows.items() if a > eps}

            if len(spent) == 1 and len(received) == 1:
                token_in_addr, spent_amount = next(iter(spent.items()))
                token_out_addr, token_out_amount = next(iter(received.items()))
                token_in_amount = abs(spent_amount)
                is_swap = True

                if token_in_addr == SOL_MINT:
                    value_sol = token_in_amount          # BUY: SOL spent
                elif token_out_addr == SOL_MINT:
                    value_sol = token_out_amount         # SELL: SOL received

                # A SOL->SOL "swap" is a transfer artifact, not a trade.
                if token_in_addr == token_out_addr:
                    is_swap = False
                    token_in_addr = token_out_addr = None
                    token_in_amount = token_out_amount = value_sol = None

        tx_classification = (
            "SWAP" if is_swap
            else self._classify_transaction_type(helius_type, raw)
        )

        # Identify the venue from the program accounts involved.
        dex = source
        program_id = None
        for entry in raw.get("accountData") or []:
            acct = entry.get("account", "")
            if acct == PUMP_FUN_PROGRAM:
                dex, program_id = "pump_fun", PUMP_FUN_PROGRAM
                break
            if acct == RAYDIUM_V4:
                dex, program_id = "raydium", RAYDIUM_V4
                break
            if acct == RAYDIUM_CPMM:
                dex, program_id = "raydium_cpmm", RAYDIUM_CPMM
                break
            if acct == JUPITER_V6:
                dex, program_id = "jupiter", JUPITER_V6
                break
            if acct == ORCA_WHIRLPOOL:
                dex, program_id = "orca", ORCA_WHIRLPOOL
                break

        return ParsedTransaction(
            signature=signature,
            slot=slot,
            block_time=block_time,
            success=success,
            fee_sol=fee_sol,
            transaction_type=tx_classification,
            is_swap=is_swap,
            token_in_address=token_in_addr,
            token_in_symbol=None,
            token_in_amount=token_in_amount,
            token_out_address=token_out_addr,
            token_out_symbol=None,
            token_out_amount=token_out_amount,
            value_sol=value_sol,
            dex=dex,
            program_id=program_id,
            raw_data=raw,
        )

    def _classify_transaction_type(self, helius_type: str, raw: dict) -> str:
        """Map Helius transaction types to our classification."""
        type_map = {
            "SWAP": "SWAP",
            "TRANSFER": "TRANSFER",
            "TOKEN_MINT": "AIRDROP",
            "BURN": "UNKNOWN",
            "CREATE_ACCOUNT": "FUNDING",
            "CLOSE_ACCOUNT": "UNKNOWN",
            "STAKE": "STAKE",
            "UNSTAKE": "UNSTAKE",
            "COMPRESSED_NFT_MINT": "NFT",
            "NFT_SALE": "NFT",
            "NFT_LISTING": "NFT",
        }
        return type_map.get(helius_type, "UNKNOWN")
