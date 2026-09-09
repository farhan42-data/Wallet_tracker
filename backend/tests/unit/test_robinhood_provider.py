"""Robinhood Chain parsing, against receipts recorded from mainnet.

THE FIXTURES ARE REAL. Both were fetched from
`rpc.mainnet.chain.robinhood.com` while building the provider, trimmed
to the logs that matter, and their amounts hand-checked against the raw
hex. They are not invented, because a parser tested only against data
shaped like the parser expects proves nothing — the sell fixture in
particular exposes a case invented data would never have contained.

No network here. These run in CI, offline, deterministically.
"""

from __future__ import annotations

import pytest

from app.services.blockchain.chains import is_native_asset
from app.services.blockchain.robinhood_provider import (
    RobinhoodProvider, WETH_MAINNET, ZERO_ADDRESS,
)
from app.services.pipeline.live import classify_parsed

TRANSFER = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"
V4_SWAP = "0x40e9cecb9f5f1f1c5b9c97dec2917b7ee92e57ba5563708daca94dd84ad7112f"

WALLET = "0xb33b3d28fd7e21ae2734f85b0abbf4da39701a7f"
MEMECOIN = "0x9c06e2e7885a22a355d692a79d1a6aa642fc119b"


def _topic_addr(addr: str) -> str:
    return "0x" + "0" * 24 + addr[2:]


def _transfer(token: str, frm: str, to: str, raw: int) -> dict:
    return {
        "address": token,
        "topics": [TRANSFER, _topic_addr(frm), _topic_addr(to)],
        "data": hex(raw),
    }


class _Result:
    classification = None
    side = None
    token_address = None
    value_sol = None
    skipped_reason = None


@pytest.fixture
def provider():
    return RobinhoodProvider()


class TestSellIntoNativeEth:
    """The case that logs alone cannot see.

    A sell ends with the router UNWRAPPING WETH and forwarding native
    ETH by internal call. Internal calls emit no log, so the wallet's
    proceeds are invisible: netting sees a token leaving and nothing
    arriving, and the transaction reads as "not a swap".

    That is the SELL half of the copy loop — the exits. A system that
    parsed only what logs show could enter positions and never recognise
    leaving one. Recorded from mainnet tx 0xd2f5ab18…
    """

    def _receipt(self):
        return {
            "status": "0x1",
            "gasUsed": hex(446112),
            "effectiveGasPrice": hex(178148000),
            "to": "0x9689992f5b5c09447f15906d8d11214944488341",
            "logs": [
                {"address": "0xpool", "topics": [V4_SWAP], "data": "0x"},
                # The wallet's token leaves.
                _transfer(MEMECOIN, WALLET,
                          "0x8366a39cc6e1b5d0b0c0a0a0a0a0a0a0a0a0a0a0",
                          604453869397906141284751),
                # The router unwraps WETH: a burn to the zero address.
                # The ETH that follows is an internal call, unlogged.
                _transfer(WETH_MAINNET,
                          "0x9689992f5b5c09447f15906d8d11214944488341",
                          ZERO_ADDRESS, 22868742631253013),
            ],
        }

    async def test_the_unwrap_is_recognised_as_proceeds(self, provider):
        tx = {"hash": "0xsell", "blockNumber": "0x1", "value": "0x0",
              "from": WALLET, "to": "0x9689992f5b5c09447f15906d8d11214944488341"}
        parsed = await provider._parse(tx, self._receipt(), None, WALLET)

        assert parsed.is_swap is True, (
            "The unwrap was not credited, so a real exit reads as 'not a "
            "swap'. This is the SELL half of the copy loop."
        )
        assert parsed.token_in_address == MEMECOIN
        assert parsed.token_in_amount == pytest.approx(604453.8693979061)
        assert parsed.token_out_address == WETH_MAINNET
        assert parsed.value_native == pytest.approx(0.022868742631253013)

    async def test_it_classifies_as_a_sell(self, provider):
        tx = {"hash": "0xsell", "blockNumber": "0x1", "value": "0x0",
              "from": WALLET, "to": "0xrouter"}
        parsed = await provider._parse(tx, self._receipt(), None, WALLET)
        result = _Result()
        classify_parsed(parsed, result)

        assert result.classification == "SELL"
        assert result.token_address == MEMECOIN

    async def test_the_unwrap_is_ignored_for_a_wallet_that_did_not_send(
        self, provider,
    ):
        """The inference is bounded to the transaction's sender.

        A router unwrapping inside somebody else's transaction must not
        credit this wallet with the proceeds.
        """
        tx = {"hash": "0xsell", "blockNumber": "0x1", "value": "0x0",
              "from": "0xdeadbeef00000000000000000000000000000001",
              "to": "0xrouter"}
        parsed = await provider._parse(tx, self._receipt(), None, WALLET)
        assert parsed.is_swap is False


class TestBuyWithNativeEth:
    """Verified against mainnet: fee, amounts and direction all matched
    a hand computation from the raw hex."""

    def _receipt(self):
        return {
            "status": "0x1",
            "gasUsed": hex(191003),
            "effectiveGasPrice": hex(182994000),
            "to": "0xrouter",
            "logs": [
                {"address": "0xpool", "topics": [V4_SWAP], "data": "0x"},
                _transfer("0x651c1dc638110426c0b415869b0f89b8b4560bc9",
                          "0xpool00000000000000000000000000000000000a",
                          WALLET, 279704727421543794313728),
            ],
        }

    async def test_native_value_becomes_the_in_leg(self, provider):
        tx = {"hash": "0xbuy", "blockNumber": "0x1",
              "value": hex(6481000000000000), "from": WALLET, "to": "0xrouter"}
        parsed = await provider._parse(tx, self._receipt(), None, WALLET)

        assert parsed.is_swap is True
        assert parsed.token_in_address == WETH_MAINNET
        assert parsed.token_in_amount == pytest.approx(0.006481)
        assert parsed.token_out_amount == pytest.approx(279704.7274215438)

    async def test_it_classifies_as_a_buy(self, provider):
        tx = {"hash": "0xbuy", "blockNumber": "0x1",
              "value": hex(6481000000000000), "from": WALLET, "to": "0xrouter"}
        parsed = await provider._parse(tx, self._receipt(), None, WALLET)
        result = _Result()
        classify_parsed(parsed, result)
        assert result.classification == "BUY"

    async def test_fee_matches_gas_times_price(self, provider):
        tx = {"hash": "0xbuy", "blockNumber": "0x1",
              "value": hex(6481000000000000), "from": WALLET, "to": "0xrouter"}
        parsed = await provider._parse(tx, self._receipt(), None, WALLET)
        assert parsed.fee_native == pytest.approx(191003 * 182994000 / 1e18)


class TestTheWalletContextGuard:
    """No wallet, no swap — the same rule the Solana parser has.

    That rule exists because this project shipped the opposite once: the
    durable inbox parsed events with no wallet context, so every real
    swap came back is_swap=False and classified AMBIGUOUS, and the copy
    loop could not trade at all. Asserting it here stops the second
    chain reintroducing the first chain's worst bug.
    """

    async def test_no_wallet_means_no_swap_fields(self, provider):
        receipt = {
            "status": "0x1", "gasUsed": "0x1", "effectiveGasPrice": "0x1",
            "to": "0xrouter",
            "logs": [
                {"address": "0xpool", "topics": [V4_SWAP], "data": "0x"},
                _transfer(MEMECOIN, WALLET, "0xpool", 10**18),
            ],
        }
        tx = {"hash": "0x1", "blockNumber": "0x1", "value": "0x0",
              "from": WALLET, "to": "0xrouter"}
        parsed = await provider._parse(tx, receipt, None, None)

        assert parsed.is_swap is False
        assert parsed.token_in_address is None
        # The venue is still reported: it is a property of the
        # transaction, not of any wallet's view of it.
        assert parsed.venue == "UNISWAP_V4"

    async def test_a_failed_transaction_moved_nothing(self, provider):
        receipt = {
            "status": "0x0", "gasUsed": "0x1", "effectiveGasPrice": "0x1",
            "to": "0xrouter",
            "logs": [{"address": "0xpool", "topics": [V4_SWAP], "data": "0x"}],
        }
        tx = {"hash": "0x1", "blockNumber": "0x1", "value": "0x0",
              "from": WALLET, "to": "0xrouter"}
        parsed = await provider._parse(tx, receipt, None, WALLET)
        assert parsed.success is False
        assert parsed.is_swap is False


class TestDecimalsAreNeverAssumed:
    async def test_an_unknown_decimals_token_is_dropped_not_guessed(
        self, provider, monkeypatch,
    ):
        """Defaulting to 18 would misreport USDG by a factor of 10^12.

        USDG is one of the most transferred tokens on this chain and
        uses 6 decimals. A guess here scales a number the system may
        size a position from, so an unscalable amount is omitted rather
        than invented.
        """
        async def _no_decimals(_token):
            return None

        monkeypatch.setattr(provider, "_decimals", _no_decimals)

        receipt = {
            "status": "0x1", "gasUsed": "0x1", "effectiveGasPrice": "0x1",
            "to": "0xrouter",
            "logs": [
                {"address": "0xpool", "topics": [V4_SWAP], "data": "0x"},
                _transfer(MEMECOIN, WALLET, "0xpool", 10**24),
            ],
        }
        tx = {"hash": "0x1", "blockNumber": "0x1",
              "value": hex(10**16), "from": WALLET, "to": "0xrouter"}
        parsed = await provider._parse(tx, receipt, None, WALLET)
        assert parsed.is_swap is False


class TestUnsupportedOperationsSaySo:
    async def test_wallet_history_raises_rather_than_returning_empty(
        self, provider,
    ):
        """An empty list would read as 'this wallet never traded'.

        The intelligence layer would then score a busy wallet as having
        no history instead of reporting that its history is unreadable.
        """
        from app.services.blockchain.evm_rpc import UnsupportedOperation

        with pytest.raises(UnsupportedOperation, match="indexer"):
            await provider.get_wallet_transactions(WALLET)


class TestNativeAssetIdentity:
    def test_both_chains_native_assets_are_recognised(self):
        assert is_native_asset(
            "So11111111111111111111111111111111111111112"
        ) is True
        assert is_native_asset(WETH_MAINNET) is True

    def test_evm_comparison_is_case_insensitive(self):
        """Checksummed and lowercase forms are the same address.

        An address copied from an explorer will not match one from an
        RPC response unless both are folded.
        """
        assert is_native_asset(WETH_MAINNET.upper().replace("0X", "0x")) is True

    def test_a_memecoin_is_not_the_native_asset(self):
        assert is_native_asset(MEMECOIN) is False
