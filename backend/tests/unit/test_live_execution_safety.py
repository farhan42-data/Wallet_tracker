"""The safety properties of real execution, tested directly.

THE ONE THAT MATTERS MOST

`LiveAttempt.may_retry` must be False the moment a signature exists.

A broadcast transaction whose confirmation timed out MAY STILL LAND.
Retrying it means broadcasting a second swap for the same source trade —
buying the same token twice with money we had once. Every other
protection in the execution path (the intent's unique idempotency key,
the queue's terminal states, the position's unique index) is a backstop
for this one property being right.

The rest of this file covers the caps that do not depend on the strategy
being correct: an absolute SOL ceiling, a daily count, and a balance read
from the chain rather than from our own accounting.
"""

from __future__ import annotations

import pytest

from app.core.config import settings
from app.models.position import ExecutionState
from app.services.execution import live as livemod
from app.services.execution.live import LiveAttempt


def attempt(notional=0.05) -> LiveAttempt:
    return LiveAttempt(
        token_address="TokenMintAddress1111111111111111111111111",
        requested_notional_sol=notional,
        wallet_address="SignerAddress111111111111111111111111111",
        network="devnet",
    )


class TestNothingIsRetriedOnceBroadcast:
    """The double-spend guard."""

    def test_a_transient_failure_before_broadcast_may_retry(self):
        a = attempt()
        a.fail_transient("RPC unreachable")
        assert a.signature is None
        assert a.may_retry is True

    def test_the_same_failure_may_NOT_retry_once_a_signature_exists(self):
        """The exact scenario: we sent it, then something went wrong."""
        a = attempt()
        a.fail_transient("confirmation poll died")
        a.signature = "5xTransactionSignatureThatWasActuallyBroadcast"
        assert a.may_retry is False, (
            "a transaction that was BROADCAST was marked retryable — this "
            "is the path that buys the same token twice"
        )

    def test_an_unknown_confirmation_never_retries(self):
        a = attempt()
        a.signature = "5xBroadcastButNeverConfirmed"
        a.state = ExecutionState.UNKNOWN
        a.refusal_code = livemod.OUTCOME_UNKNOWN
        a.error = "no confirmation within 90s"
        assert a.may_retry is False
        assert a.opened_position is False, (
            "an unconfirmed transaction must not open a position"
        )

    def test_an_onchain_failure_does_not_retry_either(self):
        """It failed for a reason; re-sending pays the fee again."""
        a = attempt()
        a.signature = "5xLandedAndFailed"
        a.state = ExecutionState.FAILED
        a.error = "slippage exceeded"
        assert a.may_retry is False

    def test_a_deliberate_refusal_never_retries(self):
        a = attempt()
        a.refuse(livemod.REFUSE_HARD_CAP, "above the absolute cap")
        assert a.may_retry is False
        assert a.state == ExecutionState.REJECTED


class TestAPositionRequiresAConfirmedFill:
    """`opened_position` is what decides whether money is recorded."""

    def test_confirmed_with_a_quantity_opens_a_position(self):
        a = attempt()
        a.state = ExecutionState.CONFIRMED
        a.filled_quantity = 1234.5
        assert a.opened_position is True

    def test_confirmed_without_a_quantity_does_NOT(self):
        """Quantity is read back from the chain and may be unavailable.

        Recording a position with no quantity would put a permanently
        wrong number into P&L, so the attempt reports confirmed-but-
        unrecorded instead and says so in `error`.
        """
        a = attempt()
        a.state = ExecutionState.CONFIRMED
        a.filled_quantity = None
        assert a.opened_position is False

    @pytest.mark.parametrize(
        "state",
        [ExecutionState.UNKNOWN, ExecutionState.FAILED,
         ExecutionState.REJECTED],
    )
    def test_no_other_state_opens_a_position(self, state):
        a = attempt()
        a.state = state
        a.filled_quantity = 1000.0
        assert a.opened_position is False


class TestFillIsReadBackNeverEstimated:
    """The quote's expected output is not a fill."""

    def test_fill_price_derives_from_the_quantity_actually_received(self):
        a = attempt(notional=0.1)
        a.state = ExecutionState.CONFIRMED
        a.filled_quantity = 500.0
        a.fill_price_sol = a.requested_notional_sol / a.filled_quantity
        assert a.fill_price_sol == pytest.approx(0.0002)

    def test_an_unread_quantity_leaves_the_price_unset(self):
        a = attempt()
        assert a.fill_price_sol is None
        assert a.as_dict()["fill_price_sol"] is None


class TestTheRefusalReasonSurvivesSerialisation:
    """A refusal a user cannot read is not an explanation."""

    def test_the_code_and_the_message_both_reach_the_payload(self):
        a = attempt()
        a.refuse(
            livemod.REFUSE_INSUFFICIENT_BALANCE,
            "Execution wallet holds 0.010000 SOL; this trade needs more.",
        )
        payload = a.as_dict()
        assert payload["refusal_code"] == "INSUFFICIENT_ONCHAIN_BALANCE"
        assert "0.010000 SOL" in payload["error"]
        assert payload["may_retry"] is False

    def test_an_explorer_link_appears_only_with_a_signature(self):
        a = attempt()
        assert a.as_dict()["explorer_url"] is None
        a.signature = "5xSomeSignature"
        assert "5xSomeSignature" in a.as_dict()["explorer_url"]


class TestAbsoluteCapsAreIndependentOfEquity:
    """Caps that a bug in accounting cannot widen."""

    def test_the_notional_ceiling_is_a_fixed_sol_amount(self):
        assert settings.LIVE_MAX_NOTIONAL_SOL > 0
        assert isinstance(settings.LIVE_MAX_NOTIONAL_SOL, float)

    def test_the_ceiling_is_small_enough_for_a_one_sol_book(self):
        """A single trade must not be able to spend the whole account."""
        assert settings.LIVE_MAX_NOTIONAL_SOL <= settings.COPY_CAPITAL_SOL / 2

    def test_a_daily_trade_limit_exists(self):
        assert settings.LIVE_MAX_TRADES_PER_DAY >= 1

    async def _refusal_for(self, notional, recent=0):
        """Run the real `execute_entry` up to its first refusal.

        Reaching a refusal requires NO network: every absolute cap is
        checked before the first provider call, which is the property
        being relied on here. If a future change moves a network call
        earlier, this test hangs or errors rather than passing quietly.
        """
        from app.models.execution_wallet import (
            ExecutionWallet, ExecutionWalletKind, SolanaNetwork,
        )

        wallet = ExecutionWallet(
            user_id=None,
            address="SignerAddress111111111111111111111111111",
            kind=ExecutionWalletKind.DELEGATED_SIGNER,
            network=SolanaNetwork.DEVNET,
            is_active=True,
            # Never decrypted: the caps refuse before signing.
            encrypted_secret="v1.placeholder.placeholder",
        )
        return await livemod.live_executor.execute_entry(
            wallet=wallet,
            token_address="TokenMint111111111111111111111111111111",
            notional_sol=notional,
            recent_trade_count=recent,
        )

    @pytest.mark.asyncio
    async def test_an_oversized_notional_is_actually_REFUSED(self):
        """Behavioural, not structural.

        The ordering test below asserts WHERE the cap is checked. This
        asserts that it does anything at all — a mutation replacing the
        condition with `if False:` left the setting's name in the error
        message, so the ordering test still found it and passed.
        """
        result = await self._refusal_for(
            settings.LIVE_MAX_NOTIONAL_SOL * 10
        )
        assert result.state == ExecutionState.REJECTED
        assert result.refusal_code == livemod.REFUSE_HARD_CAP
        assert result.signature is None, "a capped trade reached the chain"

    @pytest.mark.asyncio
    async def test_the_daily_limit_is_actually_ENFORCED(self):
        result = await self._refusal_for(
            settings.LIVE_MAX_NOTIONAL_SOL / 2,
            recent=settings.LIVE_MAX_TRADES_PER_DAY,
        )
        assert result.state == ExecutionState.REJECTED
        assert result.refusal_code == livemod.REFUSE_DAILY_CAP
        assert result.signature is None

    @pytest.mark.asyncio
    async def test_an_underfunded_wallet_is_actually_REFUSED(
        self, monkeypatch
    ):
        """The chain balance, not our accounting, decides affordability.

        Stubs only the balance read. Everything after it — the quote,
        the build, the signature, the broadcast — must never be reached,
        which is what `signature is None` asserts: a real submission
        would have produced one.
        """
        notional = settings.LIVE_MAX_NOTIONAL_SOL / 2

        async def broke(_address, _network):
            return 0.001                      # far below notional + reserve

        monkeypatch.setattr(livemod.solrpc, "spendable_sol", broke)

        result = await self._refusal_for(notional)
        assert result.state == ExecutionState.REJECTED
        assert result.refusal_code == livemod.REFUSE_INSUFFICIENT_BALANCE
        assert result.signature is None, (
            "an underfunded trade reached the chain"
        )
        assert result.wallet_balance_sol == pytest.approx(0.001)

    @pytest.mark.asyncio
    async def test_an_unreadable_balance_is_transient_not_a_refusal(
        self, monkeypatch
    ):
        """"We could not ask" is not "we were told no".

        A refusal is terminal; an RPC outage must stay retryable, or a
        blip permanently discards a trade the strategy approved.
        """
        async def unreachable(_address, _network):
            raise livemod.solrpc.RpcError("connection reset")

        monkeypatch.setattr(livemod.solrpc, "spendable_sol", unreachable)

        result = await self._refusal_for(settings.LIVE_MAX_NOTIONAL_SOL / 2)
        assert result.state == ExecutionState.FAILED
        assert result.may_retry is True, (
            "an unreadable balance was treated as a terminal refusal"
        )
        assert result.signature is None

    def test_the_hard_cap_is_checked_before_any_network_call(self):
        """Structural: the refusal must precede quoting.

        A cap enforced after the quote would still be correct, and would
        also have told the router what we were about to do. More
        importantly the balance check must precede submission, and the
        ordering is easiest to assert once, here.
        """
        import inspect

        source = inspect.getsource(livemod.LiveExecutor.execute_entry)
        cap = source.index("LIVE_MAX_NOTIONAL_SOL")
        quote = source.index("quote_buy(")
        submit = source.index("send_transaction(")
        balance = source.index("spendable_sol(")
        assert cap < quote, "the hard cap is checked after quoting"
        assert balance < submit, (
            "the on-chain balance is read after submitting"
        )


class TestSimulationPayloadIsBounded:
    """A full simulation response is hundreds of kilobytes."""

    def test_only_the_diagnostic_parts_are_kept(self):
        trimmed = livemod._trim_simulation({
            "value": {
                "err": None,
                "logs": [f"line {i}" for i in range(200)],
                "unitsConsumed": 42,
                "accounts": ["enormous"] * 500,
            }
        })
        assert trimmed is not None
        assert "accounts" not in trimmed
        assert len(trimmed["logs"]) == 20
        assert trimmed["units_consumed"] == 42

    def test_none_stays_none(self):
        assert livemod._trim_simulation(None) is None
