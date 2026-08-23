"""The inbox runner must parse WITH the wallet, or nothing is a swap.

THE DEFECT
----------
`get_transaction(signature)` carries no wallet context, and
`_parse_helius_transaction` computes net asset flows only
`if wallet_address and success`. Parsed without a wallet, every
transaction returns `is_swap=False` with `token_in_address`,
`token_out_address` and `value_sol` all None.

`pipeline/live.py` re-parses with the wallet address and says why in a
comment. `inbox/runner.py` — the path `RuntimeServiceManager` actually
wires the listener to — did not. So the live path and the durable path
disagreed about what a swap is, and the one in production was the one
that could never find one.

Consequence, end to end: `classify_parsed` returns AMBIGUOUS, the runner
returns before the decision chain, and no Signal, Decision, position
size, risk verdict or paper order is ever produced. The system could
observe a copy-trade and never decide about it.

Reproduced against a real PUMP_AMM swap
(3xxfDWmLYkJz2d6ncNVpVvUp1gxJFQqD3NYdW…) on a genuinely monitored
wallet: Helius reported `is_swap=True`; the pipeline stored
`is_swap=False`, `value_sol=NULL`, both token sides NULL.
"""

from __future__ import annotations

import inspect

from app.services.blockchain.helius_provider import SOL_MINT, HeliusProvider
from app.services.inbox import runner as inbox_runner
from app.services.pipeline import live as live_pipeline

WALLET = "Du737UPJbLGRHKd21HVsfbffUwq3rVH83BGesd9zanwn"
TOKEN = "3Ny6KdJAuezwpMTTmaprCFYk9jCBfGS1DQZEz1KYpump"


def _raw_swap() -> dict:
    """A Helius payload shaped like a real SOL -> token pump.fun buy."""
    return {
        "signature": "TestSwapSignature1111111111111111111111111",
        "timestamp": 1_755_000_000,
        "slot": 1,
        "fee": 5000,
        "type": "UNKNOWN",          # pump.fun AMM really does report this
        "source": "PUMP_AMM",
        "transactionError": None,
        "accountData": [
            {
                "account": WALLET,
                "nativeBalanceChange": -1_000_000_000,   # -1 SOL
                "tokenBalanceChanges": [],
            },
            {
                "account": "poolaccount1111111111111111111111111111111",
                "nativeBalanceChange": 1_000_000_000,
                "tokenBalanceChanges": [],
            },
        ],
        "tokenTransfers": [
            {
                "fromUserAccount": "poolaccount1111111111111111111111111111111",
                "toUserAccount": WALLET,
                "mint": TOKEN,
                "tokenAmount": 500000.0,
            }
        ],
        "nativeTransfers": [],
    }


class TestParsingWithoutAWalletFindsNothing:
    """Establishes the mechanism the runner depends on."""

    def test_no_wallet_means_not_a_swap(self):
        parsed = HeliusProvider()._parse_helius_transaction(_raw_swap(), None)

        assert parsed.is_swap is False, (
            "this is the trap: with no wallet context a real swap parses "
            "as a non-swap, and every downstream stage is skipped"
        )
        assert parsed.token_in_address is None
        assert parsed.token_out_address is None
        assert parsed.value_sol is None

    def test_with_the_wallet_it_is_a_swap(self):
        parsed = HeliusProvider()._parse_helius_transaction(_raw_swap(), WALLET)

        assert parsed.is_swap is True
        assert parsed.token_in_address == SOL_MINT     # spent SOL
        assert parsed.token_out_address == TOKEN       # received the token
        assert parsed.value_sol == 1.0


class TestClassificationDependsOnIt:
    """A BUY is only visible once flows are computed against the wallet."""

    def test_unparsed_swap_classifies_as_ambiguous(self):
        from app.services.pipeline.live import LiveEventResult, classify_parsed

        parsed = HeliusProvider()._parse_helius_transaction(_raw_swap(), None)
        result = LiveEventResult(signature="x", wallet_address=WALLET)
        classify_parsed(parsed, result)

        assert result.classification == "AMBIGUOUS"
        assert result.side is None
        assert result.token_address is None

    def test_wallet_parsed_swap_classifies_as_buy(self):
        from app.services.pipeline.live import LiveEventResult, classify_parsed

        parsed = HeliusProvider()._parse_helius_transaction(_raw_swap(), WALLET)
        result = LiveEventResult(signature="x", wallet_address=WALLET)
        classify_parsed(parsed, result)

        assert result.classification == "BUY"
        assert result.side == "BUY"
        assert result.token_address == TOKEN
        assert result.value_sol == 1.0


class TestBothPipelinePathsReParse:
    """The live path and the durable path must agree about a swap.

    Structural, because the failure is an OMISSION — a missing call
    cannot be caught by asserting on what the remaining code returns
    without a live provider.
    """

    def test_the_inbox_runner_reparses_with_the_wallet(self):
        source = inspect.getsource(inbox_runner.run_once)

        assert "_parse_helius_transaction" in source, (
            "the inbox runner no longer re-parses with the wallet; every "
            "event will classify as a non-swap and no decision will ever "
            "be produced by the path the runtime actually uses"
        )
        assert "claim.wallet_address" in source, (
            "re-parsing without the claim's wallet address is the same bug"
        )

    def test_it_reparses_before_classifying(self):
        source = inspect.getsource(inbox_runner.run_once)
        assert source.index("_parse_helius_transaction") < source.index(
            "classify_parsed(parsed, result)"
        ), "classification runs before the wallet-aware re-parse"

    def test_the_live_path_still_reparses_too(self):
        source = inspect.getsource(live_pipeline._handle_wallet_event_inner)
        assert "_parse_helius_transaction" in source
        assert "result.wallet_address" in source

    def test_the_two_paths_use_the_same_classifier(self):
        """One definition of a BUY, not two."""
        assert "classify_parsed" in inspect.getsource(inbox_runner.run_once)
        assert "classify_parsed" in inspect.getsource(
            live_pipeline._handle_wallet_event_inner
        )
