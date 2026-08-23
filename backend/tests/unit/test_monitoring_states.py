"""Desired monitoring state versus ACTUAL runtime state (P0-7).

Pure functions — no database, no event loop — so they live here rather
than under the integration module's `pytestmark = asyncio`.

The separation these assert is not new: `derive_states` already computes
`monitoring` from the listener's REAL subscription set, and its docstring
says "those two diverging is the exact bug this separation exists to
surface". Milestone 6 verified it behaviourally rather than rebuilding
it, because the domain model was already correct.

What was NOT correct, and is fixed separately, is that adding a wallet
set status=INGESTING without enqueueing any ingestion.
"""

from __future__ import annotations

import pytest

from app.models.wallet import WalletStatus
from app.services.wallets.status import (
    MONITOR_CONNECTED, MONITOR_LISTENER_DOWN, MONITOR_NOT_MONITORED,
    MONITOR_REQUESTED, derive_states,
)


class _FakeWallet:
    def __init__(self, status, is_active=True, **kw):
        self.address = kw.pop("address", "W" * 43)
        self.status = status
        self.is_active = is_active
        self.wallet_type = "FIXTURE"
        self.history_ingested = kw.pop("history_ingested", True)
        self.total_transactions = kw.pop("total_transactions", 10)
        self.last_ingestion_error = None
        self.last_ingestion_at = None


class TestDesiredVersusActualMonitoring:
    """The separation already exists; these prove it is honest.

    `derive_states` computes monitoring from the listener's REAL
    subscription set, so a database row saying MONITORING cannot by
    itself make the UI claim a wallet is being watched.
    """

    def test_monitoring_and_subscribed_reports_connected(self):
        """TEST 1 — desired and actual agree."""
        w = _FakeWallet(WalletStatus.MONITORING)
        states = derive_states(
            w, subscribed_addresses={w.address}, listener_available=True
        )
        assert states.monitoring == MONITOR_CONNECTED

    def test_monitoring_without_listener_is_not_reported_as_connected(self):
        """TEST 2 — the honest answer when the runtime is down."""
        w = _FakeWallet(WalletStatus.MONITORING)
        states = derive_states(
            w, subscribed_addresses=set(), listener_available=False
        )
        assert states.monitoring == MONITOR_LISTENER_DOWN, (
            f"a wallet with no listener reported {states.monitoring!r}; the "
            f"UI would claim it is being monitored when nothing is watching"
        )
        assert states.monitoring != MONITOR_CONNECTED

    def test_monitoring_while_listener_up_but_unsubscribed(self):
        """Desired MONITORING, actual subscription absent."""
        w = _FakeWallet(WalletStatus.MONITORING)
        states = derive_states(
            w, subscribed_addresses=set(), listener_available=True
        )
        assert states.monitoring == MONITOR_REQUESTED, (
            "a wallet the listener does not hold was reported as connected"
        )

    def test_reconciliation_reaches_connected_without_db_repair(self):
        """TEST 3 — the same row becomes CONNECTED once subscribed.

        No database write happens in between: the desired state was
        always MONITORING, and only the ACTUAL runtime changed.
        """
        w = _FakeWallet(WalletStatus.MONITORING)
        down = derive_states(w, subscribed_addresses=set(),
                             listener_available=False)
        up = derive_states(w, subscribed_addresses={w.address},
                           listener_available=True)
        assert down.monitoring == MONITOR_LISTENER_DOWN
        assert up.monitoring == MONITOR_CONNECTED
        assert w.status == WalletStatus.MONITORING, (
            "reconciliation required mutating the desired state"
        )

    def test_a_removed_wallet_is_never_reported_monitored(self):
        w = _FakeWallet(WalletStatus.MONITORING, is_active=False)
        states = derive_states(
            w, subscribed_addresses={w.address}, listener_available=True
        )
        assert states.monitoring == MONITOR_NOT_MONITORED
