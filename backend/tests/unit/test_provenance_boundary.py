"""REAL_EXTERNAL provenance and listener acceptance (Gate H foundations).

`REAL_EXTERNAL` is the entirety of Gate H's evidence, so two things must
be true and neither used to be:

1. The authority to apply the label must be separate from the label. The
   pipeline read `event["event_source"]`, so anything able to build a
   dict could declare itself a genuine chain event while the docstring
   claimed only the ingestion boundary could.

2. `events_received` must count notifications for wallets we actually
   subscribed to. It incremented before attribution, so an unmapped
   subscription could raise the count and produce a REAL_EXTERNAL event
   with `wallet_address=None` — an event nobody could say whose it was,
   presented as proof the live path works.
"""

from __future__ import annotations

import pytest

from app.services.blockchain import listener as listener_mod
from app.services.blockchain.listener import (
    PROVENANCE_KEY,
    BlockchainListener,
    resolve_event_source,
)
from app.services.observability.trace import (
    EVENT_SOURCE_FIXTURE,
    EVENT_SOURCE_INJECTED,
    EVENT_SOURCE_REAL_EXTERNAL,
    EVENT_SOURCE_UNKNOWN,
)

WALLET = "So11111111111111111111111111111111111111112"
SUB_ID = 42


def _notification(signature="SIG1", subscription=SUB_ID, with_signature=True):
    value = {"logs": ["Program log: swap"], "err": None}
    if with_signature:
        value["signature"] = signature
    params = {"result": {"context": {"slot": 314}, "value": value}}
    if subscription is not None:
        params["subscription"] = subscription
    return {"method": "logsNotification", "params": params}


async def _drive(listener, message):
    captured = []

    async def on_event(event):
        captured.append(event)

    listener.on_event = on_event
    await listener._handle_message(message)
    return captured


@pytest.fixture
def listener():
    subject = BlockchainListener()
    subject._subscriptions[WALLET] = SUB_ID      # confirmed, active
    return subject


# ── Item 2: the label cannot be forged ───────────────────────────────
class TestRealExternalCannotBeForged:
    def test_a_declared_string_is_not_sufficient(self):
        """A: a fixture cannot promote itself with a string."""
        assert resolve_event_source(
            {"event_source": EVENT_SOURCE_REAL_EXTERNAL}
        ) == EVENT_SOURCE_UNKNOWN

    def test_an_injected_event_cannot_promote_itself(self):
        """B."""
        assert resolve_event_source({
            "event_source": EVENT_SOURCE_INJECTED,
            "claimed": EVENT_SOURCE_REAL_EXTERNAL,
        }) == EVENT_SOURCE_INJECTED

    @pytest.mark.parametrize("forged", [
        {"event_source": "REAL_EXTERNAL"},
        {"event_source": "real_external"},
        {"event_source": "REAL_EXTERNAL", PROVENANCE_KEY: "REAL_EXTERNAL"},
        {"event_source": "REAL_EXTERNAL", PROVENANCE_KEY: object()},
        {"event_source": "REAL_EXTERNAL", PROVENANCE_KEY: True},
        {PROVENANCE_KEY: "anything"},
    ])
    def test_no_dict_shape_forges_the_capability(self, forged):
        """A different object is not THE object; identity is the check."""
        assert resolve_event_source(forged) != EVENT_SOURCE_REAL_EXTERNAL

    def test_self_declared_labels_still_work(self):
        """E: fixtures and injected events must keep functioning."""
        assert resolve_event_source(
            {"event_source": EVENT_SOURCE_FIXTURE}
        ) == EVENT_SOURCE_FIXTURE
        assert resolve_event_source(
            {"event_source": EVENT_SOURCE_INJECTED}
        ) == EVENT_SOURCE_INJECTED

    def test_an_unlabelled_event_is_unknown(self):
        assert resolve_event_source({}) == EVENT_SOURCE_UNKNOWN
        assert resolve_event_source({"event_source": "nonsense"}) == (
            EVENT_SOURCE_UNKNOWN
        )

    async def test_the_listener_boundary_does_produce_it(self, listener):
        """D: only the trusted boundary grants the label."""
        events = await _drive(listener, _notification())
        assert len(events) == 1
        assert resolve_event_source(events[0]) == EVENT_SOURCE_REAL_EXTERNAL

    async def test_a_copied_event_without_the_capability_loses_it(
        self, listener
    ):
        """Strip the capability and the claim no longer stands up."""
        events = await _drive(listener, _notification())
        forged = {k: v for k, v in events[0].items() if k != PROVENANCE_KEY}
        assert forged["event_source"] == EVENT_SOURCE_REAL_EXTERNAL
        assert resolve_event_source(forged) == EVENT_SOURCE_UNKNOWN

    async def test_a_json_round_trip_loses_it(self, listener):
        """The capability is an object; it cannot survive serialisation."""
        import json

        events = await _drive(listener, _notification())
        serialisable = {k: v for k, v in events[0].items() if k != PROVENANCE_KEY}
        revived = json.loads(json.dumps(serialisable))
        assert resolve_event_source(revived) == EVENT_SOURCE_UNKNOWN

    def test_the_capability_is_module_private(self):
        assert hasattr(listener_mod, "_REAL_EXTERNAL_CAPABILITY")
        assert "_REAL_EXTERNAL_CAPABILITY" not in getattr(
            listener_mod, "__all__", []
        )

    def test_the_pipeline_does_not_read_the_string_directly(self):
        """C is enforced by the pipeline using the resolver, not the key."""
        import inspect

        from app.services.pipeline import live

        source = inspect.getsource(live._handle_wallet_event_inner)
        assert 'event.get("event_source"' not in source, (
            "the pipeline is trusting a caller-supplied string again"
        )
        assert "_resolve_event_source(event)" in source


# ── Item 3: acceptance before counting ───────────────────────────────
class TestListenerAcceptance:
    async def test_a_valid_subscription_is_accepted(self, listener):
        events = await _drive(listener, _notification())
        assert len(events) == 1
        assert listener._events_received == 1
        assert listener.last_event_at is not None

    async def test_the_wallet_address_is_populated(self, listener):
        events = await _drive(listener, _notification())
        assert events[0]["wallet_address"] == WALLET
        assert events[0]["subscription_id"] == SUB_ID

    async def test_an_unknown_subscription_is_rejected(self, listener):
        events = await _drive(listener, _notification(subscription=999))
        assert events == []
        assert listener._events_received == 0, (
            "an unattributable notification inflated Gate H's headline number"
        )
        assert listener._unattributed_notifications == 1

    async def test_a_missing_subscription_is_rejected(self, listener):
        events = await _drive(listener, _notification(subscription=None))
        assert events == []
        assert listener._events_received == 0

    async def test_a_missing_signature_is_rejected(self, listener):
        events = await _drive(listener, _notification(with_signature=False))
        assert events == []
        assert listener._events_received == 0

    async def test_an_unconfirmed_subscription_is_not_active(self):
        """-1 marks a subscribe sent but not yet confirmed."""
        subject = BlockchainListener()
        subject._subscriptions[WALLET] = -1
        events = await _drive(subject, _notification(subscription=-1))
        assert events == []
        assert subject._events_received == 0

    async def test_a_duplicate_signature_is_counted_once(self, listener):
        first = await _drive(listener, _notification("DUP"))
        second = await _drive(listener, _notification("DUP"))
        assert len(first) == 1 and second == []
        assert listener._events_received == 1, "a replay inflated the count"
        assert listener._duplicate_notifications == 1

    async def test_provenance_does_not_depend_on_signature_shape(self, listener):
        """Provenance comes from ingestion, not from what a signature
        looks like — a real chain signature is not a format we police."""
        for signature in ("5" * 88, "FIXTURE-looking-sig", "x", "abc123"):
            subject = BlockchainListener()
            subject._subscriptions[WALLET] = SUB_ID
            events = await _drive(subject, _notification(signature))
            assert len(events) == 1
            assert resolve_event_source(events[0]) == EVENT_SOURCE_REAL_EXTERNAL

    async def test_a_non_notification_message_is_ignored(self, listener):
        events = await _drive(listener, {"method": "somethingElse"})
        assert events == []
        assert listener._events_received == 0

    async def test_health_reports_the_diagnostics(self, listener):
        await _drive(listener, _notification(subscription=999))
        health = listener.health()
        assert health["events_received"] == 0
        assert health["unattributed_notifications"] == 1


# ── Pre-Gate-H invariants, stated as tests ───────────────────────────
class TestPreGateHInvariants:
    async def test_only_the_boundary_creates_real_external(self, listener):
        forged = {"signature": "S", "wallet_address": WALLET,
                  "event_source": EVENT_SOURCE_REAL_EXTERNAL}
        assert resolve_event_source(forged) == EVENT_SOURCE_UNKNOWN

        genuine = (await _drive(listener, _notification()))[0]
        assert resolve_event_source(genuine) == EVENT_SOURCE_REAL_EXTERNAL

    def test_the_four_public_labels_are_unchanged(self):
        """H: the persisted representation must not move."""
        assert EVENT_SOURCE_REAL_EXTERNAL == "REAL_EXTERNAL"
        assert EVENT_SOURCE_FIXTURE == "FIXTURE"
        assert EVENT_SOURCE_INJECTED == "INJECTED"
        assert EVENT_SOURCE_UNKNOWN == "UNKNOWN"

    def test_events_received_starts_at_zero(self):
        """Gate H remains UNPROVEN until a real event arrives."""
        assert BlockchainListener()._events_received == 0
