"""Resolving a broadcast the process died in the middle of.

WHERE THIS SITS

`0017` made the worker commit a signature BEFORE it broadcasts, and the
claim query refuses any `SUBMITTING` row that has one. Together those
mean a process killed mid-broadcast can never be re-claimed and
re-broadcast — the double-buy is closed.

But refusing to re-claim is only half an answer. The intent is now
permanently unclaimable with a real transaction possibly in flight, and
something has to go and find out what happened to it. That is
`recovery.py`, and it was written without direct tests.

WHAT THESE TESTS PIN

The three outcomes, and specifically the two ways of being wrong:

  * treating "the chain has never heard of it" as FAILED too early —
    the transaction may still be propagating, and a premature FAILED is
    an invitation to retry a trade that is about to land.

  * treating a CONFIRMED orphan as merely resolved — it is a real
    holding the database does not know about, and an unrecorded
    position can never be exited, which is the same capital trap as
    having no exit path at all.

The RPC is stubbed throughout. These are decision tests, not network
tests, and `jup.ag`/devnet are not reachable from CI anyway.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.models.position import ExecutionState
from app.services.execution import recovery


class FakeRpc:
    """Only the two methods `_resolve_one` uses."""

    def __init__(self, status_value=None, balance=None):
        self._status_value = status_value
        self._balance = balance
        self.calls = []

    async def call(self, method, params):
        self.calls.append((method, params))
        return {"value": [self._status_value]}

    async def get_token_balance(self, owner, mint):
        return self._balance

    async def close(self):
        pass


def orphan_row(*, age_minutes=1, signature="Sig1111111111111111111111"):
    return {
        "id": uuid.uuid4(),
        "submitted_signature": signature,
        "correlation_id": "corr-1",
        "decision_id": uuid.uuid4(),
        "user_id": uuid.uuid4(),
        "token_address": "TokenMint11111111111111111111111111111111",
        "amount_sol": 0.05,
        "claim_generation": 1,
        "attempts": 1,
        "updated_at": datetime.now(timezone.utc)
            - timedelta(minutes=age_minutes),
    }


@pytest.fixture
def captured(monkeypatch):
    """Intercept `_finalise` so no database is required."""
    calls = []

    async def fake_finalise(intent_id, state, signature, detail, row,
                            network, run, outcome=None, slot=None,
                            quantity=None):
        calls.append({
            "state": state, "outcome": outcome, "detail": detail,
            "quantity": quantity, "signature": signature,
        })

    monkeypatch.setattr(recovery, "_finalise", fake_finalise)

    async def fake_signer(user_id, network):
        return "SignerAddr1111111111111111111111111111111"

    monkeypatch.setattr(recovery, "_signer_address", fake_signer)
    return calls


class TestTheChainHasNeverSeenIt:
    """`value is None` — dropped, or still propagating. Indistinguishable."""

    async def test_a_recent_unknown_signature_is_left_alone(self, captured):
        """THE ONE THAT MATTERS.

        A transaction broadcast a minute ago that the node cannot find
        yet is overwhelmingly likely to be in flight. Finalising it now
        — as FAILED or anything else — is how a system decides a trade
        did not happen moments before it does.
        """
        run = recovery.RecoveryRun()
        rpc = FakeRpc(status_value=None)

        await recovery._resolve_one(
            rpc, orphan_row(age_minutes=1), "devnet", run
        )

        assert captured == [], "A recent unknown must not be finalised."
        assert run.still_unknown == 1
        assert run.failed == 0

    async def test_an_old_unknown_signature_becomes_UNKNOWN_not_FAILED(
        self, captured
    ):
        """After the grace period we stop waiting — but never say FAILED.

        UNKNOWN is terminal and unretryable. FAILED means "no funds
        moved", which we have not established and cannot.
        """
        run = recovery.RecoveryRun()
        rpc = FakeRpc(status_value=None)

        await recovery._resolve_one(
            rpc,
            orphan_row(age_minutes=recovery.GIVE_UP_AFTER_MINUTES + 1),
            "devnet", run,
        )

        assert len(captured) == 1
        assert captured[0]["state"] is ExecutionState.UNKNOWN
        assert captured[0]["state"] is not ExecutionState.FAILED
        assert run.abandoned == 1

    async def test_the_lookup_searches_transaction_history(self):
        """An older signature falls out of the recent-status cache.

        Without `searchTransactionHistory` the node answers "never seen
        it" for a transaction that confirmed twenty minutes ago, and the
        pass would abandon a landed trade.
        """
        run = recovery.RecoveryRun()
        rpc = FakeRpc(status_value=None)
        await recovery._resolve_one(rpc, orphan_row(), "devnet", run)

        method, params = rpc.calls[0]
        assert method == "getSignatureStatuses"
        assert params[1]["searchTransactionHistory"] is True


class TestTheChainSaysItFailed:
    async def test_an_on_chain_error_resolves_to_FAILED(self, captured):
        run = recovery.RecoveryRun()
        rpc = FakeRpc(status_value={"err": {"InstructionError": [0, "X"]}})

        await recovery._resolve_one(rpc, orphan_row(), "devnet", run)

        assert captured[0]["state"] is ExecutionState.FAILED
        assert run.failed == 1
        # The operator has to be able to tell that no funds moved.
        assert "no funds moved" in captured[0]["detail"].lower()


class TestTheChainSaysItLanded:
    async def test_a_confirmed_orphan_is_recorded_as_CONFIRMED(
        self, captured
    ):
        run = recovery.RecoveryRun()
        rpc = FakeRpc(
            status_value={
                "err": None, "confirmationStatus": "confirmed", "slot": 42
            },
            balance=1234.5,
        )

        await recovery._resolve_one(rpc, orphan_row(), "devnet", run)

        assert captured[0]["state"] is ExecutionState.CONFIRMED
        assert run.confirmed == 1

    async def test_the_quantity_is_read_from_the_chain(self, captured):
        """The position must reflect what we actually hold."""
        run = recovery.RecoveryRun()
        rpc = FakeRpc(
            status_value={
                "err": None, "confirmationStatus": "finalized", "slot": 9
            },
            balance=777.0,
        )

        await recovery._resolve_one(rpc, orphan_row(), "devnet", run)
        assert captured[0]["quantity"] == 777.0

    async def test_an_unreadable_quantity_is_recorded_as_absent(
        self, captured, monkeypatch
    ):
        """Never an invented figure — the position is still real."""
        from app.services.execution import rpc as solrpc

        run = recovery.RecoveryRun()
        rpc = FakeRpc(
            status_value={
                "err": None, "confirmationStatus": "confirmed", "slot": 1
            },
        )

        async def boom(owner, mint):
            raise solrpc.RpcError("node refused")

        rpc.get_token_balance = boom

        await recovery._resolve_one(rpc, orphan_row(), "devnet", run)

        assert captured[0]["state"] is ExecutionState.CONFIRMED
        assert captured[0]["quantity"] is None
        assert "could not be read" in captured[0]["detail"]

    async def test_a_processed_but_unconfirmed_status_keeps_waiting(
        self, captured
    ):
        """`processed` is not a landing. Do not open a position on it."""
        run = recovery.RecoveryRun()
        rpc = FakeRpc(
            status_value={
                "err": None, "confirmationStatus": "processed", "slot": 3
            },
        )

        await recovery._resolve_one(rpc, orphan_row(), "devnet", run)

        assert captured == []
        assert run.still_unknown == 1


class TestOnlySignedOrphansAreSelected:
    """The SQL is the boundary between recovery and the claim query."""

    def test_orphan_sql_requires_a_signature(self):
        sql = str(recovery._ORPHAN_SQL)
        assert "submitted_signature IS NOT NULL" in sql

    def test_orphan_sql_only_takes_expired_leases(self):
        """A live worker still owns its intent; do not race it."""
        sql = str(recovery._ORPHAN_SQL)
        assert "lease_expires_at < now()" in sql

    def test_orphan_sql_is_live_only(self):
        assert "execution_mode = 'LIVE'" in str(recovery._ORPHAN_SQL)

    def test_terminal_states_are_never_reexamined(self):
        sql = str(recovery._ORPHAN_SQL)
        assert "state IN ('SUBMITTING', 'CONFIRMING')" in sql
        for terminal in ("CONFIRMED", "FAILED", "REJECTED"):
            assert f"'{terminal}'" not in sql


class TestTheWorkerRunsIt:
    """A recovery pass nothing calls recovers nothing."""

    def test_the_execution_worker_reconciles(self):
        import inspect
        from app.services.execution import worker

        src = inspect.getsource(worker)
        assert "reconcile_orphaned_signatures" in src

    def test_a_failed_pass_is_not_fatal_to_the_worker(self):
        """Orphans are already safe; new trades must keep executing."""
        import inspect
        from app.services.execution.worker import ExecutionWorker

        src = inspect.getsource(ExecutionWorker._reconcile)
        assert "except Exception" in src
