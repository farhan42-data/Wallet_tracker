"""The bridge from wallet STATUS to live SUBSCRIPTION.

The defect these exist to keep closed: both ingestion paths set
`wallet.status = MONITORING` when analysis completes, and neither
subscribed. `sync_subscriptions()` ran exactly once, at startup, so a
wallet added while the process was running was never monitored until the
next restart — while the database, the API and the UI all said
MONITORING.

These tests drive the reconciler against a fake manager rather than a
live socket, because what is being asserted is the CONVERGENCE
BEHAVIOUR: that committed database state eventually becomes subscription
state, by a periodic pass that does not depend on any in-process signal
arriving.
"""

from __future__ import annotations

import asyncio

import pytest

from app.services.runtime.reconciler import (
    MonitoringReconciler, request_reconcile,
)


class _FakeListener:
    """Records what was asked of it. No socket, no network."""

    def __init__(self, subscribed=None):
        self._subscribed = set(subscribed or ())

    @property
    def subscribed_wallets(self):
        return list(self._subscribed)

    async def subscribe_wallet(self, address):
        self._subscribed.add(address)

    async def unsubscribe_wallet(self, address):
        self._subscribed.discard(address)


class _FakeManager:
    """Stands in for RuntimeServiceManager.

    `desired` is the stand-in for "MONITORING wallets in the database".
    Mutating it between passes is how these tests simulate ingestion
    completing while the process is already running — the exact case the
    startup-only call could not handle.
    """

    #: Distinguishes "caller passed nothing" from "caller passed None
    #: because it wants a manager with no listener at all".
    _UNSET = object()

    def __init__(self, desired=None, listener=_UNSET):
        self.desired = set(desired or ())
        self._listener = (
            _FakeListener() if listener is _FakeManager._UNSET else listener
        )
        self.sync_calls = 0
        self.raise_on_sync = None

    @property
    def listener(self):
        return self._listener

    async def sync_subscriptions(self):
        self.sync_calls += 1
        if self.raise_on_sync is not None:
            raise self.raise_on_sync
        if self._listener is None:
            return 0
        current = set(self._listener.subscribed_wallets)
        for address in self.desired - current:
            await self._listener.subscribe_wallet(address)
        for address in current - self.desired:
            await self._listener.unsubscribe_wallet(address)
        return len(self.desired)


class TestConvergence:
    """A committed status change must become a live subscription."""

    async def test_wallet_becoming_monitoring_gets_subscribed(self):
        """THE regression. Ingestion finishes; nothing restarts."""
        manager = _FakeManager(desired=set())
        rec = MonitoringReconciler(manager, interval=0.05)

        assert manager.listener.subscribed_wallets == []

        # Ingestion completes and commits status=MONITORING.
        manager.desired.add("WalletA")

        await rec.reconcile_once()

        assert manager.listener.subscribed_wallets == ["WalletA"], (
            "A wallet that reached MONITORING was not subscribed. This is "
            "the defect: status changed and the listener never learned."
        )

    async def test_wallet_leaving_monitoring_gets_unsubscribed(self):
        """Convergence runs in both directions, not just additions."""
        manager = _FakeManager(
            desired={"WalletA"}, listener=_FakeListener({"WalletA", "Stale"})
        )
        rec = MonitoringReconciler(manager, interval=0.05)

        await rec.reconcile_once()

        assert set(manager.listener.subscribed_wallets) == {"WalletA"}

    async def test_reconciliation_is_idempotent(self):
        """A converged system must not churn subscriptions."""
        manager = _FakeManager(desired={"WalletA", "WalletB"})
        rec = MonitoringReconciler(manager, interval=0.05)

        await rec.reconcile_once()
        first = set(manager.listener.subscribed_wallets)
        await rec.reconcile_once()
        await rec.reconcile_once()

        assert set(manager.listener.subscribed_wallets) == first
        assert first == {"WalletA", "WalletB"}

    async def test_no_listener_reports_none_not_zero(self):
        """"Could not run" and "ran, found nothing" are different facts."""
        manager = _FakeManager(desired={"WalletA"}, listener=None)
        rec = MonitoringReconciler(manager, interval=0.05)

        assert await rec.reconcile_once() is None
        assert manager.sync_calls == 0


class TestLoopDoesNotDependOnTheNudge:
    """Correctness is the periodic pass; the nudge is only latency."""

    async def test_periodic_pass_converges_without_any_nudge(self):
        """No signal is sent at all. The loop must still converge.

        This is the invariant that makes `request_reconcile` safe to lose:
        if the in-process hint were load-bearing, a nudge fired from a
        thread with no running loop, or before the reconciler started,
        would strand the wallet exactly as the original bug did.
        """
        manager = _FakeManager(desired=set())
        rec = MonitoringReconciler(manager, interval=0.05)
        task = rec.start()
        try:
            manager.desired.add("WalletA")          # no request_reconcile()

            for _ in range(100):
                if "WalletA" in manager.listener.subscribed_wallets:
                    break
                await asyncio.sleep(0.01)

            assert manager.listener.subscribed_wallets == ["WalletA"]
        finally:
            await rec.stop()
            assert task.done() or task.cancelled()

    async def test_nudge_converges_faster_than_the_interval(self):
        """The hint must actually shorten the wait, or it is dead code."""
        manager = _FakeManager(desired=set())
        # An interval far longer than the assertion window, so passing
        # can only happen via the nudge.
        rec = MonitoringReconciler(manager, interval=30.0)
        task = rec.start()
        try:
            await asyncio.sleep(0.05)               # let it reach the wait
            manager.desired.add("WalletA")
            assert request_reconcile() is True

            for _ in range(100):
                if "WalletA" in manager.listener.subscribed_wallets:
                    break
                await asyncio.sleep(0.01)

            assert manager.listener.subscribed_wallets == ["WalletA"], (
                "The nudge did not wake the reconciler, so convergence "
                "would have waited the full interval."
            )
        finally:
            await rec.stop()
            assert task.done() or task.cancelled()

    async def test_nudge_with_no_reconciler_running_is_safe(self):
        """Callers must never need to know whether a reconciler exists."""
        assert request_reconcile() is False          # no exception


class TestLoopSurvivesFailure:
    """Drift is a degraded state, never a reason to stop converging."""

    async def test_pass_failure_does_not_kill_the_loop(self):
        manager = _FakeManager(desired={"WalletA"})
        manager.raise_on_sync = RuntimeError("database unreachable")
        # Short backoff: this test is about the loop SURVIVING and
        # recovering, not about how long production waits before retrying.
        rec = MonitoringReconciler(manager, interval=0.05, error_backoff=0.05)
        task = rec.start()
        try:
            for _ in range(100):
                if rec.errors:
                    break
                await asyncio.sleep(0.01)

            assert rec.errors >= 1
            assert not task.done(), "The loop died on a single failed pass."

            # Recovery: once the fault clears, it converges.
            manager.raise_on_sync = None
            for _ in range(200):
                if "WalletA" in manager.listener.subscribed_wallets:
                    break
                await asyncio.sleep(0.01)
            assert manager.listener.subscribed_wallets == ["WalletA"]
        finally:
            await rec.stop()

    async def test_health_never_calls_a_failing_reconciler_healthy(self):
        manager = _FakeManager(desired={"WalletA"})
        manager.raise_on_sync = RuntimeError("boom")
        rec = MonitoringReconciler(manager, interval=0.05, error_backoff=0.05)
        task = rec.start()
        try:
            for _ in range(100):
                if rec.errors:
                    break
                await asyncio.sleep(0.01)
            assert rec.health()["status"] == "DEGRADED"
        finally:
            await rec.stop()

    async def test_stopped_reconciler_reports_stopped(self):
        rec = MonitoringReconciler(_FakeManager(), interval=0.05)
        health = rec.health()
        assert health["status"] == "STOPPED"
        assert health["running"] is False


class TestTheReconcilerIsActuallyWired:
    """A component nobody starts is the bug it was built to fix.

    The original defect was not that `sync_subscriptions()` was wrong —
    it was correct and it existed. The defect was that nothing called it
    after startup. A reconciler that converges perfectly but is never
    started reproduces that failure exactly, and every behavioural test
    above would still pass, because they construct it themselves.

    Structural, in the same spirit as
    `test_execution_gate.py::TestNoAlternateRouteToExecution`.
    """

    def test_startup_starts_the_reconciler(self):
        import inspect

        from app.services.runtime.manager import RuntimeServiceManager

        source = inspect.getsource(RuntimeServiceManager.startup)
        assert "MonitoringReconciler(" in source, (
            "startup() does not construct a MonitoringReconciler, so "
            "subscription drift is never corrected after boot — the "
            "original defect."
        )
        assert ".start()" in source

    def test_shutdown_stops_the_reconciler(self):
        import inspect

        from app.services.runtime.manager import RuntimeServiceManager

        source = inspect.getsource(RuntimeServiceManager.shutdown)
        assert "_reconciler" in source, (
            "shutdown() leaves the reconciler running; it would keep "
            "reconciling against a listener that is being torn down."
        )

    def test_reconciler_is_stopped_before_the_listener(self):
        """Order matters: a pass mid-teardown logs meaningless failures."""
        import inspect

        from app.services.runtime.manager import RuntimeServiceManager

        source = inspect.getsource(RuntimeServiceManager.shutdown)
        assert source.index("self._reconciler.stop()") < source.index(
            "self._listener.stop()"
        ), "the listener is torn down before the reconciler stops"

    def test_both_ingestion_paths_nudge_after_commit(self):
        """Every writer of status=MONITORING must signal convergence.

        Not load-bearing for correctness — the periodic pass covers a
        lost nudge — but a path that never signals makes onboarding wait
        the full interval for no reason, and the omission is invisible.
        """
        import inspect

        from app.services.ingestion import worker as durable_worker
        from app.services.worker import jobs as legacy_worker

        for module in (durable_worker, legacy_worker):
            source = inspect.getsource(module)
            assert "request_reconcile()" in source, (
                f"{module.__name__} sets status=MONITORING but never asks "
                f"for reconciliation"
            )

    def test_the_nudge_is_never_inside_an_open_transaction(self):
        """A nudge inside TXN B would advertise state that can roll back.

        Subscribing is an unrollbackable socket effect. The signal must
        follow the commit, so a rolled-back status change cannot leave a
        live subscription behind.

        Checked by ENCLOSING BLOCK, not by string order. An earlier
        attempt compared `source.index("await db.commit()")` against the
        nudge position; `run_ingestion_once` contains four separate
        commits, `.index` found the first, and a mutation that moved the
        nudge inside the final session block passed the test. Position
        relative to *a* commit says nothing — being outside every session
        block is the actual invariant.
        """
        import inspect

        for module_name, func in (
            ("ingestion.worker", _durable_run_ingestion_once()),
            ("worker.jobs", _legacy_pipeline_func()),
        ):
            lines = inspect.getsource(func).splitlines()
            for i, line in enumerate(lines):
                if "request_reconcile()" not in line or "import" in line:
                    continue
                indent = len(line) - len(line.lstrip())
                # Walk outward: every block that encloses this line.
                enclosing = []
                current = indent
                for prev in reversed(lines[:i]):
                    if not prev.strip():
                        continue
                    prev_indent = len(prev) - len(prev.lstrip())
                    if prev_indent < current and prev.rstrip().endswith(":"):
                        enclosing.append(prev.strip())
                        current = prev_indent
                assert not any(
                    "async_session_factory" in block for block in enclosing
                ), (
                    f"{module_name}: request_reconcile() is inside an open "
                    f"database session {enclosing}. A rollback cannot undo a "
                    f"subscription."
                )


def _durable_run_ingestion_once():
    from app.services.ingestion.worker import run_ingestion_once

    return run_ingestion_once


def _legacy_pipeline_func():
    from app.services.worker import jobs

    for name in dir(jobs):
        obj = getattr(jobs, name)
        if callable(obj) and getattr(obj, "__module__", None) == jobs.__name__:
            try:
                import inspect

                if "request_reconcile()" in inspect.getsource(obj):
                    return obj
            except (OSError, TypeError):
                continue
    raise AssertionError("no function in worker.jobs calls request_reconcile()")


class TestAFailingWorkerIsNeverReportedHealthy:
    """Phase 4.11 — a worker that cannot claim work must not read RUNNING.

    Loop-level errors happen BEFORE an attempt exists, so they increment
    neither `processed` nor `failed`. A worker whose claim query raised
    on every single iteration therefore reported "RUNNING, 0 failed".

    Observed against the un-migrated Supabase: 11 `UndefinedTableError`
    loop errors in the log while `/api/health/detailed` showed
    `inbox_worker: RUNNING ... 0 failed`. Same class as the listener
    issue this codebase already fixed — "STOPPED must never read as
    healthy".
    """

    def _manager_with(self, health: dict):
        from app.services.runtime.manager import RuntimeServiceManager

        mgr = RuntimeServiceManager()

        class _Worker:
            def health(self_inner):
                return health

        mgr._worker = _Worker()
        mgr._ingestion_worker = _Worker()
        return mgr

    def _health(self, **over):
        base = dict(
            worker_id="w1", running=True, processed=0, failed=0,
            idle_polls=0, consecutive_loop_errors=0,
            loop_errors_total=0, last_loop_error=None,
        )
        base.update(over)
        return base

    def test_repeated_loop_failures_report_degraded(self):
        from app.services.runtime.manager import DEGRADED_LOOP_ERRORS

        mgr = self._manager_with(self._health(
            consecutive_loop_errors=DEGRADED_LOOP_ERRORS,
            last_loop_error='UndefinedTableError: relation "event_observations" does not exist',
        ))

        for report in (mgr.worker_health(), mgr.ingestion_worker_health()):
            assert report["status"] == "DEGRADED", (
                "a worker failing every claim reported "
                f"{report['status']} — the exact false-green this closes"
            )
            assert "event_observations" in report["detail"]

    def test_a_single_transient_error_does_not_latch_degraded(self):
        """One blip on a ~940ms link is normal and self-healing."""
        mgr = self._manager_with(self._health(consecutive_loop_errors=1))
        assert mgr.worker_health()["status"] == "RUNNING"

    def test_a_healthy_worker_still_reports_running(self):
        mgr = self._manager_with(self._health(processed=5))
        assert mgr.worker_health()["status"] == "RUNNING"

    def test_the_counter_resets_after_recovery(self):
        """Reset is what makes CONSECUTIVE meaningful rather than total."""
        mgr = self._manager_with(self._health(
            consecutive_loop_errors=0, loop_errors_total=11, processed=3,
        ))
        assert mgr.worker_health()["status"] == "RUNNING", (
            "a worker that recovered is still reported degraded; the "
            "counter is behaving as a lifetime total, not a streak"
        )

    def test_a_stopped_worker_is_not_masked_by_the_new_branch(self):
        mgr = self._manager_with(self._health(
            running=False, consecutive_loop_errors=5,
        ))
        assert mgr.worker_health()["status"] == "STOPPED"
