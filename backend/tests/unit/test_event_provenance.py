"""The real ingestion boundary labels its events (G2-B Gates H, I, L).

`live.py` reads `event.get("event_source", "UNKNOWN")`, so an event that
arrives unlabelled is traced as UNKNOWN. That is correct behaviour for an
unlabelled event and the wrong outcome for a genuine Helius one: the
whole point of Gate H is being able to say a REAL_EXTERNAL event traversed
the pipeline, and an UNKNOWN row cannot say it.

The label is applied explicitly at the boundary and is never inferred. An
inference — from wallet type, address shape, or signature format — could
be satisfied by a fixture, which would let a fixture masquerade as proof
the live path works.
"""

from __future__ import annotations

from app.services.blockchain.listener import BlockchainListener
from app.services.observability.trace import (
    EVENT_SOURCE_FIXTURE,
    EVENT_SOURCE_INJECTED,
    EVENT_SOURCE_REAL_EXTERNAL,
    EVENT_SOURCE_UNKNOWN,
    EventTrace,
    new_correlation_id,
)

WALLET = "So11111111111111111111111111111111111111112"


def _logs_notification(signature: str, subscription_id: int) -> dict:
    """A Helius `logsNotification` shaped like the real one."""
    return {
        "method": "logsNotification",
        "params": {
            "subscription": subscription_id,
            "result": {
                "context": {"slot": 314159},
                "value": {
                    "signature": signature,
                    "logs": ["Program log: instruction: Swap"],
                    "err": None,
                },
            },
        },
    }


async def _capture_event_from_listener(signature: str = "REALSIG0001") -> dict:
    """Drive the listener's real message handler; return the event it built."""
    captured = {}

    async def on_event(event):
        captured.update(event)

    listener = BlockchainListener(on_event=on_event)
    listener._subscriptions[WALLET] = 42
    await listener._handle_message(_logs_notification(signature, 42))
    return captured


class TestListenerLabelsRealExternal:
    async def test_listener_event_is_labelled_real_external(self):
        event = await _capture_event_from_listener()
        assert event, "the listener dispatched no event"
        assert event["event_source"] == EVENT_SOURCE_REAL_EXTERNAL, (
            f"a genuine chain event was labelled {event.get('event_source')!r}; "
            f"it would be traced as UNKNOWN and could not satisfy Gate H"
        )

    async def test_the_label_is_present_not_defaulted(self):
        """`.get(..., 'UNKNOWN')` must not be what supplies the value."""
        event = await _capture_event_from_listener()
        assert "event_source" in event, (
            "the listener omitted event_source entirely, so live.py would "
            "fall back to UNKNOWN"
        )
        assert event.get("event_source", EVENT_SOURCE_UNKNOWN) != (
            EVENT_SOURCE_UNKNOWN
        )

    async def test_a_listener_event_traces_as_real_external(self):
        """End of the wiring: the label reaches the trace unchanged."""
        event = await _capture_event_from_listener()
        trace = EventTrace(
            correlation_id=new_correlation_id(),
            source_signature=event["signature"],
        ).begin(event_source=event.get("event_source", EVENT_SOURCE_UNKNOWN))
        assert trace.event_source == EVENT_SOURCE_REAL_EXTERNAL
        assert trace.to_row()["event_source"] == EVENT_SOURCE_REAL_EXTERNAL


class TestTheLabelIsNotInferred:
    """REAL_EXTERNAL must come from the boundary, never from the data."""

    def test_a_fixture_event_stays_fixture(self):
        trace = EventTrace(correlation_id=new_correlation_id()).begin(
            event_source=EVENT_SOURCE_FIXTURE
        )
        assert trace.event_source == EVENT_SOURCE_FIXTURE
        assert trace.event_source != EVENT_SOURCE_REAL_EXTERNAL

    def test_an_injected_event_stays_injected(self):
        trace = EventTrace(correlation_id=new_correlation_id()).begin(
            event_source=EVENT_SOURCE_INJECTED
        )
        assert trace.event_source == EVENT_SOURCE_INJECTED
        assert trace.event_source != EVENT_SOURCE_REAL_EXTERNAL

    def test_an_unlabelled_event_is_unknown_not_promoted(self):
        """Absence of a label is UNKNOWN — never quietly upgraded."""
        trace = EventTrace(correlation_id=new_correlation_id()).begin(
            event_source={}.get("event_source", EVENT_SOURCE_UNKNOWN)
        )
        assert trace.event_source == EVENT_SOURCE_UNKNOWN

    async def test_listener_does_not_read_wallet_or_signature_to_decide(self):
        """The same label regardless of what the event's contents look like.

        If the label were inferred from address shape or signature format,
        these two would disagree.
        """
        real_looking = await _capture_event_from_listener("5" * 64)
        fixture_looking = await _capture_event_from_listener("FIXTURE-sig-0001")
        assert (
            real_looking["event_source"]
            == fixture_looking["event_source"]
            == EVENT_SOURCE_REAL_EXTERNAL
        )

    def test_categories_keep_their_meanings(self):
        """The three names are fixed; renaming one invalidates old traces."""
        assert EVENT_SOURCE_REAL_EXTERNAL == "REAL_EXTERNAL"
        assert EVENT_SOURCE_FIXTURE == "FIXTURE"
        assert EVENT_SOURCE_INJECTED == "INJECTED"
        assert EVENT_SOURCE_UNKNOWN == "UNKNOWN"
