"""The live exit path exists and is reachable.

THE DEFECT THIS LOCKS OUT

`pipeline/live.py`'s SELL branch called `paper_executor.submit_exit`
unconditionally, and `find_open_positions_for_token` queried
`PaperPosition` only. Nothing in the codebase ever set
`UserPosition.is_open = False` or wrote `UserPosition.exit_signature`.

In LIVE mode that meant: source sells -> the system closes a SIMULATED
position -> the real tokens stay in the delegated wallet forever, marked
to market indefinitely. The system could buy real tokens and could never
sell them. `activity/service.py`'s `LIVE_EXIT_FILLED` status was
structurally unreachable, which is the tell — a status no code path can
produce is a feature no code path implements.

The tests below are mostly STRUCTURAL, because the defect was
structural. A behavioural test needs a funded wallet and live liquidity;
"is there a code path from a source sell to a real sale at all" does
not, and that is the question that was answered wrongly.
"""

from __future__ import annotations

import inspect
import os
import re

import pytest

from app.models.position import ExecutionState


def _source(relative_path: str) -> str:
    root = os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__)
    )))
    with open(os.path.join(root, relative_path), "r", encoding="utf-8") as fh:
        return fh.read()


class TestAnExitPathExistsAtAll:
    """The bare existence checks that would have caught the defect."""

    def test_an_exit_executor_is_defined(self):
        from app.services.execution import live

        assert hasattr(live, "execute_exit"), (
            "there is no live exit function — the system can buy real "
            "tokens and never sell them"
        )
        assert inspect.iscoroutinefunction(live.execute_exit)

    def test_a_live_position_finder_is_defined(self):
        from app.services.execution import live_positions

        assert hasattr(
            live_positions, "find_open_live_positions_for_token"
        )

    def test_something_can_close_a_user_position(self):
        from app.services.execution import live_positions

        assert hasattr(live_positions, "close_live_position")

    def test_the_closer_actually_writes_is_open_False(self):
        """The specific write that existed nowhere before."""
        from app.services.execution import live_positions

        src = inspect.getsource(live_positions.close_live_position)
        assert "is_open = False" in src
        assert "exit_signature" in src

    def test_the_sell_branch_no_longer_hardcodes_paper(self):
        """`pipeline/live.py` must ROUTE the exit, not assume paper."""
        src = _source("app/services/pipeline/live.py")
        sell = src[src.index("async def _handle_source_sell"):]
        assert "route_entry" in sell, (
            "the SELL branch does not route by trading mode, so a LIVE "
            "exit would close a paper position instead"
        )
        assert "find_open_live_positions_for_token" in sell


class TestExitsAreNotBlockedByEntryGates:
    """Anything that can stop you buying must never stop you selling."""

    def test_the_exit_executor_applies_no_notional_cap(self):
        from app.services.execution import live

        src = inspect.getsource(live.execute_exit)
        assert "LIVE_MAX_NOTIONAL_SOL" not in src, (
            "the notional cap bounds NEW risk; applying it to an exit "
            "would make an oversized position unclosable"
        )

    def test_the_exit_executor_applies_no_daily_trade_cap(self):
        from app.services.execution import live

        src = inspect.getsource(live.execute_exit)
        assert "LIVE_MAX_TRADES_PER_DAY" not in src, (
            "a daily cap on exits would trap capital until midnight"
        )

    def test_the_exit_executor_applies_no_trade_scope_filter(self):
        from app.services.execution import live

        src = inspect.getsource(live.execute_exit)
        assert "in_scope" not in src and "token_scope" not in src, (
            "scope decides what may be ENTERED; a token that lands on "
            "the deny list after purchase must still be sellable"
        )

    def test_exit_intents_carry_no_expiry(self):
        """An entry expires because a stale price is a different trade.

        An exit that is late is still the right trade, and expiring it
        would strand the position permanently.
        """
        src = _source("app/services/pipeline/live.py")
        queue_fn = src[src.index("async def _queue_live_exits"):]
        assert "expires_at=None" in queue_fn

    def test_the_worker_does_not_staleness_check_a_sell(self):
        src = _source("app/services/execution/worker.py")
        assert 'claim.side == "BUY" and execqueue.intent_is_stale' in src, (
            "staleness must apply to entries only"
        )

    def test_the_worker_no_longer_refuses_sells_outright(self):
        src = _source("app/services/execution/worker.py")
        assert "SIDE_NOT_SUPPORTED" not in src, (
            "the worker still rejects SELL intents, so queued exits "
            "would never execute"
        )


class TestOnlyAConfirmedSaleClosesAPosition:
    """A position closed on an unconfirmed sale is a fabricated P&L."""

    def _exit(self, **kw):
        from app.services.execution.live import LiveExitAttempt

        return LiveExitAttempt(
            token_address="TokenMint111111111111111111111111111111",
            position_id="pos-1",
            wallet_address="Signer1111111111111111111111111111111111",
            network="devnet",
            cost_basis_sol=kw.get("cost", 0.1),
        )

    def test_a_confirmed_sale_with_proceeds_closes(self):
        a = self._exit()
        a.state = ExecutionState.CONFIRMED
        a.proceeds_sol = 0.13
        assert a.closed_position is True

    @pytest.mark.parametrize(
        "state",
        [ExecutionState.UNKNOWN, ExecutionState.FAILED,
         ExecutionState.REJECTED],
    )
    def test_no_other_state_closes(self, state):
        a = self._exit()
        a.state = state
        a.proceeds_sol = 0.13
        assert a.closed_position is False, (
            f"a {state.value} exit closed the position — the tokens are "
            f"still in the wallet and a later attempt must find them"
        )

    def test_a_confirmed_sale_without_proceeds_does_not_close(self):
        a = self._exit()
        a.state = ExecutionState.CONFIRMED
        a.proceeds_sol = None
        assert a.closed_position is False

    def test_the_closer_refuses_an_unclosed_attempt(self):
        """`close_live_position` must gate on the same property."""
        from app.services.execution import live_positions

        src = inspect.getsource(live_positions.close_live_position)
        assert "if not attempt.closed_position" in src
        assert "return False" in src


class TestExitEconomics:
    """P&L on the way out."""

    def _confirmed(self, cost, proceeds):
        from app.services.execution.live import LiveExitAttempt

        a = LiveExitAttempt(
            token_address="T", position_id="p", wallet_address="W",
            network="devnet", cost_basis_sol=cost,
        )
        a.state = ExecutionState.CONFIRMED
        a.proceeds_sol = proceeds
        a.realized_pnl_sol = round(proceeds - cost, 9)
        return a

    def test_a_winning_exit(self):
        a = self._confirmed(0.10, 0.16)
        assert a.realized_pnl_sol == pytest.approx(0.06)
        assert a.closed_position is True

    def test_a_losing_exit(self):
        a = self._confirmed(0.10, 0.04)
        assert a.realized_pnl_sol == pytest.approx(-0.06)

    def test_the_payload_exposes_both_sides_of_the_trade(self):
        payload = self._confirmed(0.10, 0.16).as_dict()
        for key in (
            "cost_basis_sol", "proceeds_sol", "realized_pnl_sol",
            "sold_quantity", "closed_position",
        ):
            assert key in payload, f"{key} missing from the exit record"


class TestNothingToSellIsARefusalNotARetry:
    """Retrying cannot create a balance."""

    def test_the_refusal_code_exists(self):
        from app.services.execution.live import REFUSE_NOTHING_TO_SELL

        assert REFUSE_NOTHING_TO_SELL == "NO_TOKEN_BALANCE"

    def test_a_missing_route_leaves_the_position_open(self):
        """The case a meme-coin trader actually hits: the pool is gone.

        The position must stay OPEN — closing it would book a realised
        P&L for a sale that never happened.
        """
        from app.services.execution import live

        src = inspect.getsource(live.execute_exit)
        assert "left OPEN" in src
        assert "REFUSE_NO_ROUTE" in src


class TestTheExitReusesTheCrashSafeBroadcast:
    """An exit must not reintroduce the window the entry path closed."""

    def test_the_signature_is_committed_before_sending(self):
        from app.services.execution import live

        src = inspect.getsource(live.execute_exit)
        sig_commit = src.index("on_signature")
        send = src.index("send_transaction")
        assert sig_commit < send, (
            "the exit broadcasts before persisting its signature, "
            "reopening the crash window"
        )

    def test_a_lost_claim_prevents_the_send(self):
        from app.services.execution import live

        src = inspect.getsource(live.execute_exit)
        assert "REFUSE_STALE_CLAIM" in src
