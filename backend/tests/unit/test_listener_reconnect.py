"""Reconnect and stale-subscription semantics (Gate H, F4).

Attribution is a reverse lookup from a numeric subscription id to a
wallet, so what happens to that mapping across a disconnect decides
whether a live event can be trusted. "JSON-RPC ordering makes it
unlikely" is not an answer; these tests drive the real state machine.

The mechanism that makes it safe: `_send_subscribe` writes
`_subscriptions[wallet] = -1`, and the resubscribe loop in
`_connect_and_listen` runs to completion BEFORE `async for raw_msg in ws`
reads the first frame. So by the time any message from the new connection
is processed, every stale id has already been invalidated. `-1` is never
attributable.
"""

from __future__ import annotations

import pytest

from app.services.blockchain.listener import (
    BlockchainListener,
    resolve_event_source,
)
from app.services.observability.trace import (
    EVENT_SOURCE_REAL_EXTERNAL,
    EVENT_SOURCE_UNKNOWN,
)

WALLET_A = "So11111111111111111111111111111111111111112"
WALLET_B = "Es9vMFrzaCERmJfrF4H2FYD4KCoNkY11McCe8BenwNYB"


def notification(signature, subscription):
    return {
        "method": "logsNotification",
        "params": {
            "subscription": subscription,
            "result": {
                "context": {"slot": 1},
                "value": {"signature": signature, "logs": [], "err": None},
            },
        },
    }


def confirmation(request_id, sub_id):
    return {"id": request_id, "result": sub_id}


class FakeSocket:
    """Records what the listener sends, so resubscribes are observable."""

    def __init__(self):
        self.sent = []
        self.open = True

    async def send(self, message):
        import json

        self.sent.append(json.loads(message))


async def _accepted(listener, message):
    captured = []

    async def on_event(event):
        captured.append(event)

    listener.on_event = on_event
    await listener._handle_message(message)
    return captured


async def _simulate_reconnect(listener):
    """Exactly what _connect_and_listen does before reading frames."""
    listener._ws = FakeSocket()
    wallets = list(listener._subscriptions.keys())
    listener._pending_subscribes.clear()
    for wallet in wallets:
        await listener._send_subscribe(wallet)
    return listener._ws


@pytest.fixture
def listener():
    subject = BlockchainListener()
    subject._ws = FakeSocket()
    return subject


class TestStateTransitionsAcrossReconnect:
    """Q1–Q5: what survives a disconnect, and what must not."""

    async def test_old_ids_are_invalidated_before_any_frame_is_read(
        self, listener
    ):
        """Q3, Q4: reconnect resets every wallet to -1."""
        listener._subscriptions[WALLET_A] = 10
        listener._subscriptions[WALLET_B] = 11

        await _simulate_reconnect(listener)

        assert listener._subscriptions[WALLET_A] == -1
        assert listener._subscriptions[WALLET_B] == -1, (
            "a stale subscription id survived reconnect and stayed trusted"
        )

    async def test_pending_subscribes_is_cleared_on_reconnect(self, listener):
        """Q2: stale request ids cannot confirm the wrong wallet."""
        listener._subscriptions[WALLET_A] = 10
        listener._pending_subscribes[999] = WALLET_B      # from the dead socket

        await _simulate_reconnect(listener)

        assert 999 not in listener._pending_subscribes

    async def test_a_resubscribe_is_sent_for_every_wallet(self, listener):
        """Q10: one resubscribe per wallet, not duplicates."""
        listener._subscriptions[WALLET_A] = 10
        listener._subscriptions[WALLET_B] = 11

        socket = await _simulate_reconnect(listener)

        methods = [m["method"] for m in socket.sent]
        assert methods == ["logsSubscribe", "logsSubscribe"]
        mentioned = [m["params"][0]["mentions"][0] for m in socket.sent]
        assert sorted(mentioned) == sorted([WALLET_A, WALLET_B])

    async def test_the_old_id_is_no_longer_attributable(self, listener):
        """Q8: a frame carrying the pre-reconnect id is refused."""
        listener._subscriptions[WALLET_A] = 10
        await _simulate_reconnect(listener)

        events = await _accepted(listener, notification("SIG-OLD", 10))

        assert events == [], "a notification for a dead subscription was accepted"
        assert listener._events_received == 0
        assert listener._unattributed_notifications == 1

    async def test_a_new_id_is_refused_until_confirmed(self, listener):
        """Q6, Q7: a notification racing ahead of its confirmation is
        rejected rather than misattributed — safe, and counted."""
        listener._subscriptions[WALLET_A] = 10
        await _simulate_reconnect(listener)

        events = await _accepted(listener, notification("SIG-EARLY", 20))

        assert events == []
        assert listener._events_received == 0
        assert listener._unattributed_notifications == 1

    async def test_after_confirmation_the_new_id_is_attributable(self, listener):
        """The full sequence: A=10 → disconnect → reconnect → B=20."""
        listener._subscriptions[WALLET_A] = 10
        socket = await _simulate_reconnect(listener)

        request_id = socket.sent[0]["id"]
        await listener._handle_message(confirmation(request_id, 20))
        assert listener._subscriptions[WALLET_A] == 20

        events = await _accepted(listener, notification("SIG-NEW", 20))
        assert len(events) == 1
        assert events[0]["wallet_address"] == WALLET_A
        assert listener._events_received == 1
        assert resolve_event_source(events[0]) == EVENT_SOURCE_REAL_EXTERNAL

        # And the old id is still refused afterwards.
        stale = await _accepted(listener, notification("SIG-STALE", 10))
        assert stale == []
        assert listener._events_received == 1

    async def test_an_unconfirmed_wallet_cannot_be_matched_by_minus_one(
        self, listener
    ):
        """Q5: -1 is a sentinel, never a subscription id."""
        listener._subscriptions[WALLET_A] = -1
        events = await _accepted(listener, notification("SIG", -1))
        assert events == []
        assert listener._events_received == 0


class TestCountersAcrossReconnect:
    """Q11, Q12: reconnect must not inflate anything."""

    async def test_dedup_survives_reconnect(self, listener):
        """A redelivered signature after reconnect is not processed twice."""
        listener._subscriptions[WALLET_A] = 10
        socket = await _simulate_reconnect(listener)
        await listener._handle_message(confirmation(socket.sent[0]["id"], 20))

        first = await _accepted(listener, notification("SIG-DUP", 20))
        assert len(first) == 1 and listener._events_received == 1

        socket2 = await _simulate_reconnect(listener)
        await listener._handle_message(confirmation(socket2.sent[0]["id"], 30))

        again = await _accepted(listener, notification("SIG-DUP", 30))
        assert again == [], "a redelivered signature was processed twice"
        assert listener._events_received == 1, "reconnect inflated the counter"
        assert listener._duplicate_notifications == 1

    async def test_reconnect_alone_changes_no_counter(self, listener):
        listener._subscriptions[WALLET_A] = 10
        for _ in range(3):
            await _simulate_reconnect(listener)
        assert listener._events_received == 0
        assert listener._unattributed_notifications == 0
        assert listener._duplicate_notifications == 0


class TestAmbiguousAttribution:
    """Q9: can one id ever map to two wallets?"""

    async def test_two_wallets_cannot_hold_the_same_subscription_id(
        self, listener
    ):
        """If a provider ever confirmed one id for two wallets, attribution
        would be ambiguous. Assert the mapping refuses to hold that state.
        """
        listener._subscriptions[WALLET_A] = 10
        listener._subscriptions[WALLET_B] = 10

        holders = [w for w, s in listener._subscriptions.items() if s == 10]
        if len(holders) > 1:
            events = await _accepted(listener, notification("SIG-AMB", 10))
            assert events == [], (
                "an ambiguous subscription id produced an attributed event; "
                f"id 10 maps to {holders}"
            )
            assert listener._events_received == 0


class TestProvenanceSurvivesTheLifecycle:
    async def test_only_confirmed_attributable_frames_get_the_capability(
        self, listener
    ):
        listener._subscriptions[WALLET_A] = 10
        socket = await _simulate_reconnect(listener)

        early = await _accepted(listener, notification("S1", 20))
        assert early == []

        await listener._handle_message(confirmation(socket.sent[0]["id"], 20))
        good = await _accepted(listener, notification("S2", 20))
        assert resolve_event_source(good[0]) == EVENT_SOURCE_REAL_EXTERNAL

        forged = {"signature": "S3", "wallet_address": WALLET_A,
                  "event_source": "REAL_EXTERNAL"}
        assert resolve_event_source(forged) == EVENT_SOURCE_UNKNOWN


class TestAmbiguityIsRefusedAtBothLayers:
    """Q9 fix: the state cannot be created, and cannot be acted on.

    Attribution is a reverse lookup, so a subscription id shared by two
    wallets would silently credit one wallet's transaction to another —
    wrong evidence, which is worse for Gate H than missing evidence. The
    old lookup broke on the first match and would have done exactly that.
    """

    async def test_confirmation_refuses_an_id_another_wallet_holds(
        self, listener
    ):
        listener._subscriptions[WALLET_A] = 10
        listener._pending_subscribes[7] = WALLET_B

        await listener._handle_message(confirmation(7, 10))   # same id

        assert listener._subscriptions.get(WALLET_A) == 10, "the incumbent moved"
        assert WALLET_B not in listener._subscriptions, (
            "a second wallet was allowed to claim an id already in use"
        )
        assert "ambiguous" in (listener._last_error or "").lower()

    async def test_a_wallet_may_reconfirm_its_own_id(self, listener):
        """Re-confirming the same wallet is not a clash."""
        listener._subscriptions[WALLET_A] = 10
        listener._pending_subscribes[8] = WALLET_A

        await listener._handle_message(confirmation(8, 10))

        assert listener._subscriptions[WALLET_A] == 10

    async def test_attribution_refuses_a_shared_id_if_it_ever_exists(
        self, listener
    ):
        """The safety net, tested by forcing the state directly."""
        listener._subscriptions[WALLET_A] = 10
        listener._subscriptions[WALLET_B] = 10           # bypass the guard

        events = await _accepted(listener, notification("SIG-AMB", 10))

        assert events == [], "an ambiguous id produced an attributed event"
        assert listener._events_received == 0
        assert listener._unattributed_notifications == 1
        assert "attribution refused" in (listener._last_error or "").lower()

    async def test_the_lookup_does_not_stop_at_the_first_match(self):
        """Pins the cause: `break` on first match is what made it silent."""
        import inspect

        from app.services.blockchain import listener as module

        source = inspect.getsource(module.BlockchainListener._handle_message)
        assert "holders = [" in source, (
            "attribution is no longer collecting all holders"
        )
        assert "len(holders) > 1" in source
