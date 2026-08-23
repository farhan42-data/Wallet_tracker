"""An unsubscribed wallet must stay unsubscribed (BLOCKER 6).

`_subscribe` records the in-flight request:

    self._pending_subscribes[request_id] = wallet

`unsubscribe_wallet` removes `_subscriptions[wallet]` — but not the
pending entry. When the confirmation arrives, `_handle_message` pops the
pending request and writes `_subscriptions[wallet] = sub_id`,
resurrecting a wallet that was explicitly unsubscribed.

That matters beyond tidiness. The Gate H experiment restriction works by
subscribing to exactly one wallet; a resurrected subscription means the
listener is watching a wallet the experiment excluded, and every
notification it produces is evidence attributed to a run that was
supposed to be single-target.

The server-side subscription is real once confirmed, so cancelling the
local record is not enough: the confirmation must also unsubscribe the
id the server just handed us, or it keeps streaming.
"""

from __future__ import annotations

import json

import pytest

from app.services.blockchain.listener import BlockchainListener

WALLET = "So11111111111111111111111111111111111111112"
OTHER = "So11111111111111111111111111111111111111113"


class FakeWebSocket:
    """Records what the listener sent, and stays 'open'."""

    def __init__(self):
        self.sent = []
        self.open = True

    async def send(self, raw):
        self.sent.append(json.loads(raw))

    def methods(self):
        return [m.get("method") for m in self.sent]


async def _listener():
    async def on_event(event):
        pass

    listener = BlockchainListener(on_event=on_event)
    listener._ws = FakeWebSocket()
    return listener


def _confirmation(request_id: int, sub_id: int) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": sub_id}


class TestUnsubscribeBeforeConfirmation:
    async def test_confirmation_does_not_resurrect_the_wallet(self):
        listener = await _listener()
        await listener._send_subscribe(WALLET)
        request_id = next(
            rid for rid, w in listener._pending_subscribes.items() if w == WALLET
        )

        await listener.unsubscribe_wallet(WALLET)
        assert WALLET not in listener._subscriptions

        # The confirmation for the now-cancelled request arrives.
        await listener._handle_message(_confirmation(request_id, 4242))

        assert WALLET not in listener._subscriptions, (
            "a wallet that was explicitly unsubscribed was resurrected by "
            "the confirmation of an in-flight subscribe request"
        )
        assert WALLET not in listener.subscribed_wallets

    async def test_the_server_side_subscription_is_cancelled_too(self):
        """Dropping the local record leaves the server streaming."""
        listener = await _listener()
        await listener._send_subscribe(WALLET)
        request_id = next(iter(listener._pending_subscribes))

        await listener.unsubscribe_wallet(WALLET)
        await listener._handle_message(_confirmation(request_id, 777))

        unsubscribes = [
            m for m in listener._ws.sent if m.get("method") == "logsUnsubscribe"
        ]
        assert any(777 in (m.get("params") or []) for m in unsubscribes), (
            f"subscription id 777 was confirmed after the wallet was "
            f"unsubscribed and was never cancelled server-side; sent: "
            f"{listener._ws.methods()}"
        )

    async def test_a_notification_on_the_stale_id_is_not_attributed(self):
        """Belt and braces: even if one arrives, it must not be evidence."""
        seen = []

        async def on_event(event):
            seen.append(event)

        listener = BlockchainListener(on_event=on_event)
        listener._ws = FakeWebSocket()
        await listener._send_subscribe(WALLET)
        request_id = next(iter(listener._pending_subscribes))
        await listener.unsubscribe_wallet(WALLET)
        await listener._handle_message(_confirmation(request_id, 555))

        await listener._handle_message({
            "method": "logsNotification",
            "params": {
                "subscription": 555,
                "result": {
                    "context": {"slot": 1},
                    "value": {
                        "signature": "GHOST", "logs": [], "err": None,
                    },
                },
            },
        })
        assert seen == [], (
            f"a notification for an unsubscribed wallet was dispatched: {seen}"
        )

    async def test_resubscribing_afterwards_still_works(self):
        """Cancellation must not poison the wallet permanently."""
        listener = await _listener()
        await listener._send_subscribe(WALLET)
        first_id = next(iter(listener._pending_subscribes))
        await listener.unsubscribe_wallet(WALLET)
        await listener._handle_message(_confirmation(first_id, 1))

        await listener._send_subscribe(WALLET)
        second_id = next(
            rid for rid, w in listener._pending_subscribes.items() if w == WALLET
        )
        await listener._handle_message(_confirmation(second_id, 2))

        assert listener._subscriptions.get(WALLET) == 2, (
            "a wallet could not be resubscribed after being cancelled"
        )

    async def test_unsubscribing_one_wallet_leaves_others_pending(self):
        listener = await _listener()
        await listener._send_subscribe(WALLET)
        await listener._send_subscribe(OTHER)
        other_id = next(
            rid for rid, w in listener._pending_subscribes.items() if w == OTHER
        )

        await listener.unsubscribe_wallet(WALLET)
        await listener._handle_message(_confirmation(other_id, 9))

        assert listener._subscriptions.get(OTHER) == 9, (
            "cancelling one wallet's pending subscribe also cancelled another's"
        )
        assert WALLET not in listener._subscriptions


class TestRequestIdsAreUnique:
    """Every JSON-RPC request needs its own id (P0-10).

    `_send_unsubscribe` hardcoded `"id": 2`. Two concurrent unsubscribes
    were therefore indistinguishable in the response stream, and nothing
    ever confirmed that the server actually stopped the subscription —
    the reply carrying id 2 matched no pending request and was dropped.

    It did not collide with subscribes today only because `_request_seq`
    happens to start at 1000. That is an accident of initialisation, not
    a property: one allocator for all request kinds makes it structural.
    """

    async def test_unsubscribes_get_distinct_ids(self):
        listener = await _listener()
        listener._subscriptions[WALLET] = 11
        listener._subscriptions[OTHER] = 12

        await listener.unsubscribe_wallet(WALLET)
        await listener.unsubscribe_wallet(OTHER)

        ids = [
            m["id"] for m in listener._ws.sent
            if m.get("method") == "logsUnsubscribe"
        ]
        assert len(ids) == 2, f"expected two unsubscribes, sent {ids}"
        assert len(set(ids)) == 2, (
            f"two concurrent unsubscribes shared request id {ids[0]}; their "
            f"responses cannot be told apart"
        )

    async def test_unsubscribe_ids_never_collide_with_subscribe_ids(self):
        listener = await _listener()
        await listener._send_subscribe(WALLET)
        listener._subscriptions[OTHER] = 12
        await listener.unsubscribe_wallet(OTHER)
        await listener._send_subscribe("So11111111111111111111111111111111111111114")

        ids = [m["id"] for m in listener._ws.sent]
        assert len(ids) == len(set(ids)), (
            f"request ids collided across subscribe and unsubscribe: {ids}"
        )

    async def test_ids_come_from_one_allocator(self):
        """Structural: one counter, so uniqueness is not an accident."""
        listener = await _listener()
        before = listener._request_seq
        listener._subscriptions[WALLET] = 11
        await listener.unsubscribe_wallet(WALLET)
        assert listener._request_seq > before, (
            "unsubscribe did not consume a request id from the shared "
            "allocator, so its uniqueness depends on initialisation luck"
        )
