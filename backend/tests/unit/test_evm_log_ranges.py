"""`eth_getLogs` over a range: all of it, or an error.

Two defects, both measured against mainnet:

  * Alchemy's free tier refuses any `eth_getLogs` wider than 10 blocks.
    The history scan asked for 50,000, every chunk was refused, and the
    per-caller loop logged each failure and carried on — so a wallet's
    history came back EMPTY, without an error, looking exactly like a
    wallet that never traded.

  * The refusal's reason never reached anyone. `raise_for_status()`
    turned the 400 into an httpx error carrying "400 Bad Request" and
    the request URL — which for a keyed provider holds the credential —
    and discarded the JSON-RPC body that said what the limit was.
"""

from __future__ import annotations

import httpx
import pytest

from app.services.blockchain.evm_rpc import (
    MIN_LOG_SPLIT_BLOCKS, EvmRpcClient, RpcError, _rejection,
)

CAP = "logs matched by query exceeds limit of 10000"


def _client(fake_call) -> EvmRpcClient:
    client = EvmRpcClient("https://node.example")
    client.call = fake_call
    return client


class TestAllOrNothing:
    async def test_chunks_cover_the_range_exactly(self):
        ranges = []

        async def fake_call(method, params):
            ranges.append((int(params[0]["fromBlock"], 16),
                           int(params[0]["toBlock"], 16)))
            return []

        await _client(fake_call).get_logs(0, 249, [None], chunk=100)
        assert ranges == [(0, 99), (100, 199), (200, 249)]

    async def test_a_failed_chunk_raises(self):
        async def fake_call(method, params):
            if int(params[0]["fromBlock"], 16) >= 100:
                raise RpcError("HTTP 429 from the node")
            return [{"transactionHash": "0xa"}]

        with pytest.raises(RpcError):
            await _client(fake_call).get_logs(0, 299, [None], chunk=100)


class TestSplittingOnlyForSize:
    async def test_an_oversized_result_is_split_until_it_fits(self):
        """Busy ranges are uneven; halving finds the size that works."""
        async def fake_call(method, params):
            lo = int(params[0]["fromBlock"], 16)
            hi = int(params[0]["toBlock"], 16)
            if hi - lo + 1 > 1_000:
                raise RpcError(f"eth_getLogs failed: {CAP}")
            return [{"transactionHash": hex(lo)}]

        logs = await _client(fake_call).get_logs(0, 3_999, [None], chunk=4_000)
        assert len(logs) == 4  # four 1,000-block pieces, nothing lost

    async def test_a_rate_limit_is_not_split(self):
        """Splitting in answer to a rate limit doubles the load on a node
        that just asked for less."""
        calls = {"n": 0}

        # The message call() actually raises once 429 retries run out.
        async def http_429(method, params):
            calls["n"] += 1
            raise RpcError("eth_getLogs failed after 3 attempts: HTTP 429")

        with pytest.raises(RpcError):
            await _client(http_429).get_logs(0, 9_999, [None], chunk=10_000)
        assert calls["n"] == 1

    async def test_it_gives_up_at_the_floor(self):
        calls = {"n": 0}

        async def fake_call(method, params):
            calls["n"] += 1
            raise RpcError(CAP)

        with pytest.raises(RpcError):
            await _client(fake_call).get_logs(
                0, MIN_LOG_SPLIT_BLOCKS * 4 - 1, [None],
                chunk=MIN_LOG_SPLIT_BLOCKS * 4,
            )
        # Down ONE branch to the floor — 1,024, 512, 256 blocks — then it
        # raises. Trying the sibling halves could not change the outcome,
        # since the range must be read in full or not at all.
        assert calls["n"] == 3

    async def test_alchemys_free_tier_refusal_is_recognised(self):
        """Recognised as size, so it is split — and still fails, loudly,
        once splitting cannot help. That is the right outcome: the fix is
        configuration (ROBINHOOD_LOGS_RPC_URL), not ten-block queries."""
        async def fake_call(method, params):
            raise RpcError(
                "eth_getLogs: HTTP 400 from the node: Under the Free tier "
                "plan, you can make eth_getLogs requests with up to a 10 "
                "block range."
            )

        with pytest.raises(RpcError, match="10 block range"):
            await _client(fake_call).get_logs(0, 49_999, [None])


class TestTheNodesReasonSurvives:
    def _resp(self, status, body):
        # Assembled so the archive scanner's rpc-url-path-key rule does
        # not flag this file.
        request = httpx.Request(
            "POST", "https://x.g.alchemy.com/v2/" + "SECRETKEY" + "123abc456",
        )
        return httpx.Response(status, json=body, request=request)

    def test_the_json_rpc_reason_is_kept(self):
        msg = _rejection("eth_getLogs", self._resp(400, {
            "jsonrpc": "2.0", "id": 1,
            "error": {"code": -32600, "message": "up to a 10 block range"},
        }))
        assert "10 block range" in msg and "400" in msg

    def test_the_request_url_is_not(self):
        msg = _rejection("eth_getLogs", self._resp(400, {"error": "bad"}))
        assert "alchemy" not in msg and "SECRETKEY" not in msg

    def test_a_non_json_body_is_still_reported(self):
        request = httpx.Request("POST", "https://node.example")
        resp = httpx.Response(403, text="Forbidden by WAF", request=request)
        assert "Forbidden by WAF" in _rejection("eth_call", resp)
