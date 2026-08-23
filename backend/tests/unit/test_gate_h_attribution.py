"""The runner must prove an event belongs to THIS listener (P0-1).

The dedup cache became `OrderedDict[(wallet_address, signature), None]`
when dedup was made wallet-scoped. `gate_h_run.py` still asked

    signature in listener._seen_signatures

A `str` is never equal to a `(str, str)` tuple, so that test is
permanently False. The consequences are total:

  - `_await_pipeline` never finds a settled trace and always burns its
    full 120-second grace period.
  - `_verify_event` never binds a trace to this run and always returns
    exit code 8.

Gate H could not pass. The direction is fail-closed, which is the right
way to break, but a gate that cannot pass is not a gate.

Nothing caught it because the tests asserted on SOURCE STRINGS —
`assert "_seen_signatures" in source`. That assertion stayed true while
the meaning underneath it inverted. These tests are behavioural: they
drive a real listener with a real notification and ask the question the
runner asks.

The runner also must not know the cache's private representation. It
asks `has_seen_observation(wallet, signature)`, so a future change to
the cache cannot silently break attribution again.
"""

from __future__ import annotations

import importlib.util
import os

import pytest

from app.services.blockchain.listener import BlockchainListener

WALLET_A = "So11111111111111111111111111111111111111112"
WALLET_B = "So11111111111111111111111111111111111111113"
SIG_A = "SIGNATURE-AAAA"
SIG_B = "SIGNATURE-BBBB"

RUNNER_PATH = os.path.abspath(os.path.join(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
    "..", "scripts", "gate_h_run.py",
))


def _load_runner():
    """Import the runner as a module so its helpers can be called."""
    spec = importlib.util.spec_from_file_location("gate_h_run", RUNNER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _notification(signature: str, subscription_id: int) -> dict:
    return {
        "method": "logsNotification",
        "params": {
            "subscription": subscription_id,
            "result": {
                "context": {"slot": 1},
                "value": {"signature": signature, "logs": [], "err": None},
            },
        },
    }


async def _listener_having_seen(wallet: str, signature: str):
    async def on_event(event):
        pass

    listener = BlockchainListener(on_event=on_event)
    listener._subscriptions[wallet] = 500
    await listener._handle_message(_notification(signature, 500))
    return listener


class TestListenerExposesObservationMembership:
    """The exact matrix requested: wallet AND signature must both match."""

    async def test_the_observation_it_saw_is_reported_seen(self):
        listener = await _listener_having_seen(WALLET_A, SIG_A)
        assert listener.has_seen_observation(WALLET_A, SIG_A) is True

    async def test_a_different_wallet_is_not_reported_seen(self):
        listener = await _listener_having_seen(WALLET_A, SIG_A)
        assert listener.has_seen_observation(WALLET_B, SIG_A) is False, (
            "the same signature observed by a DIFFERENT wallet was reported "
            "as this listener's observation; Gate H evidence would be "
            "attributed to the wrong wallet"
        )

    async def test_a_different_signature_is_not_reported_seen(self):
        listener = await _listener_having_seen(WALLET_A, SIG_A)
        assert listener.has_seen_observation(WALLET_A, SIG_B) is False

    async def test_an_unseen_observation_is_not_reported_seen(self):
        listener = await _listener_having_seen(WALLET_A, SIG_A)
        assert listener.has_seen_observation(WALLET_B, SIG_B) is False


class TestTheOldMembershipTestIsGone:
    """Pins the defect so it cannot be reintroduced."""

    async def test_bare_signature_membership_is_false_by_construction(self):
        """Documents WHY the runner must not do this.

        Not a recommendation to keep the private form working — the
        opposite. This asserts the naive test is broken, so anyone who
        writes it again has a test telling them why.
        """
        listener = await _listener_having_seen(WALLET_A, SIG_A)
        assert SIG_A not in listener._seen_signatures, (
            "the cache is keyed by observation; a bare signature must not "
            "match, or the wallet component of the identity means nothing"
        )
        assert listener.has_seen_observation(WALLET_A, SIG_A) is True


class TestRunnerAttributionIsBehavioural:
    def test_runner_binds_using_the_public_api(self):
        runner = _load_runner()
        assert hasattr(runner, "_seen_by_this_listener"), (
            "the runner has no attribution helper; it is reaching into the "
            "listener's private cache and will break again when that "
            "representation changes"
        )

    async def test_runner_recognises_an_observation_this_listener_saw(self):
        runner = _load_runner()
        listener = await _listener_having_seen(WALLET_A, SIG_A)
        assert runner._seen_by_this_listener(listener, WALLET_A, SIG_A) is True

    async def test_runner_rejects_another_wallets_observation(self):
        runner = _load_runner()
        listener = await _listener_having_seen(WALLET_A, SIG_A)
        assert runner._seen_by_this_listener(listener, WALLET_B, SIG_A) is False

    async def test_runner_rejects_a_signature_never_seen(self):
        runner = _load_runner()
        listener = await _listener_having_seen(WALLET_A, SIG_A)
        assert runner._seen_by_this_listener(listener, WALLET_A, SIG_B) is False

    def test_a_listener_without_the_api_fails_closed(self):
        """A stub or an old listener must not be treated as confirmation."""
        runner = _load_runner()

        class Useless:
            pass

        assert runner._seen_by_this_listener(Useless(), WALLET_A, SIG_A) is False
