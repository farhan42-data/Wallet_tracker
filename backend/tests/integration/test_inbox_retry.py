"""Durable failure, retry and recovery (Milestone 3).

Real PostgreSQL. Failures are INJECTED into a real pipeline stage rather
than simulated by calling transition helpers directly — a state machine
that only ever moves when a test moves it has not been shown to work.

The representative stage is provider fetch + raw persistence
(`app.services.inbox.runner.run_once`), chosen because it does real
work, fails deterministically when the provider raises, and normally
writes a durable `wallet_transactions` row.

Recovery is proven by ending the session entirely and starting a fresh
worker, so nothing carries over in memory.
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import func, select, text

import app.core.database as db_module
from app.models.inbox import EventObservation, ObservationState
from app.models.transaction import WalletTransaction
from app.services.inbox.claim import (
    Claim, cancel_for_wallet, claim_next, complete, new_worker_id,
    record_failure,
)
from app.services.inbox.failure import (
    BACKOFF_BASE_SECONDS, UNKNOWN_MAX_ATTEMPTS, FailureClass, PermanentFailure,
    backoff_seconds, classify, max_attempts_for,
)
from app.services.inbox.runner import run_once
from tests.integration.namespace import create_namespace, destroy_namespace
from tests.integration.test_execution_gate import StubParsed
from tests.integration.test_transaction_identity import _add_wallet

pytestmark = pytest.mark.asyncio


# ── Fixtures that behave like the real provider ─────────────────────

class FailingProvider:
    """Raises a chosen exception from the real fetch call site."""

    def __init__(self, exc, succeed_after=None, parsed=None):
        self.exc = exc
        self.calls = 0
        self.succeed_after = succeed_after
        self.parsed = parsed

    async def get_transaction(self, signature, wallet_address=None):
        self.calls += 1
        if self.succeed_after is not None and self.calls > self.succeed_after:
            return self.parsed
        raise self.exc


class LaggingProvider:
    """Returns None — Helius has no record yet."""

    def __init__(self):
        self.calls = 0

    async def get_transaction(self, signature, wallet_address=None):
        self.calls += 1
        return None


class GoodProvider:
    def __init__(self, parsed):
        self.parsed = parsed
        self.calls = 0

    async def get_transaction(self, signature, wallet_address=None):
        self.calls += 1
        return self.parsed


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://api.helius.xyz/v0/x")
    return httpx.HTTPStatusError(
        f"status {status}", request=request,
        response=httpx.Response(status, request=request),
    )


async def _wallet_id(address) -> uuid.UUID:
    from app.models.wallet import TrackedWallet
    async with db_module.async_session_factory() as db:
        return (await db.execute(
            select(TrackedWallet.id).where(TrackedWallet.address == address)
        )).scalar_one()


async def _observe(wid, address, signature, **kw) -> uuid.UUID:
    async with db_module.async_session_factory() as db:
        obs = EventObservation(
            wallet_id=wid, wallet_address=address, signature=signature,
            detected_at=datetime.now(timezone.utc), event_source="FIXTURE",
            **kw,
        )
        db.add(obs)
        await db.commit()
        return obs.id


async def _row(obs_id) -> dict:
    async with db_module.async_session_factory() as db:
        return dict((await db.execute(text("""
            SELECT state, attempts, max_attempts, claim_generation,
                   next_attempt_at, terminal_reason, last_error, claimed_by
              FROM event_observations WHERE id = :id
        """), {"id": obs_id})).mappings().one())


async def _attempts(obs_id) -> list:
    async with db_module.async_session_factory() as db:
        return [dict(r) for r in (await db.execute(text("""
            SELECT attempt_number, claim_generation, worker_id, outcome,
                   error_class, error_detail, stage
              FROM processing_attempts WHERE observation_id = :id
             ORDER BY attempt_number
        """), {"id": obs_id})).mappings().all()]


async def _make_due(obs_id) -> None:
    """Bring a scheduled retry forward. Real column, no clock mocking."""
    async with db_module.async_session_factory() as db:
        await db.execute(text("""
            UPDATE event_observations
               SET next_attempt_at = now() - interval '1 second'
             WHERE id = :id
        """), {"id": obs_id})
        await db.commit()


# ── I.1/2/3/4. Real-pipeline failure injection ──────────────────────

class TestRepresentativePipelineFailure:
    async def test_retryable_provider_failure_schedules_a_retry(self):
        """TEST 1 and TEST 14 — injected into the real fetch stage."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("net"))
        provider = FailingProvider(httpx.ConnectTimeout("provider down"))
        try:
            out = await run_once(new_worker_id(), provider)
            assert out is not None and out.claimed
            assert provider.calls == 1, "the real fetch stage never ran"
            assert out.final_state == ObservationState.RETRYABLE.value

            row = await _row(obs_id)
            assert row["state"] == ObservationState.RETRYABLE.value
            assert row["attempts"] == 1
            assert row["next_attempt_at"] is not None, (
                "a retry was scheduled with no due time — it would be "
                "claimed immediately in a hot loop"
            )
            assert row["claimed_by"] is None, "ownership was not released"

            att = await _attempts(obs_id)
            assert len(att) == 1
            assert att[0]["outcome"] == "RETRY_SCHEDULED"
            assert att[0]["error_class"] == "TRANSPORT_ConnectTimeout"
            assert att[0]["stage"] == "fetch"
            assert "ConnectTimeout" in att[0]["error_detail"]
        finally:
            await destroy_namespace(ns)

    async def test_provider_lag_is_retryable_and_labelled(self):
        """`get_transaction` returning None is timing, not an error."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("lag"))
        try:
            out = await run_once(new_worker_id(), LaggingProvider())
            assert out.final_state == ObservationState.RETRYABLE.value
            att = await _attempts(obs_id)
            assert att[0]["error_class"] == "PROVIDER_LAG", att
        finally:
            await destroy_namespace(ns)

    async def test_permanent_parse_failure_is_terminal_immediately(self):
        """TEST 3 — no retries burned on bytes that will not improve."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("parse"))
        try:
            out = await run_once(
                new_worker_id(), FailingProvider(ValueError("malformed"))
            )
            assert out.final_state == ObservationState.FAILED.value

            row = await _row(obs_id)
            assert row["state"] == ObservationState.FAILED.value
            assert row["attempts"] == 1, "a permanent failure was retried"
            assert row["next_attempt_at"] is None
            assert row["terminal_reason"] == "MALFORMED_ValueError"

            att = await _attempts(obs_id)
            assert att[0]["outcome"] == "FAILED"
        finally:
            await destroy_namespace(ns)

    async def test_unknown_exception_retries_but_is_flagged(self):
        """TEST 4 — neither discarded nor silently trusted."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("unk"))
        try:
            out = await run_once(
                new_worker_id(), FailingProvider(RuntimeError("???"))
            )
            assert out.final_state == ObservationState.RETRYABLE.value
            att = await _attempts(obs_id)
            assert att[0]["error_class"] == "UNCLASSIFIED_RuntimeError", (
                "an unrecognised exception was not marked unclassified, so "
                "an operator cannot tell it from a decided case"
            )
        finally:
            await destroy_namespace(ns)

    async def test_a_persisted_error_never_carries_a_credential(self):
        """TEST 15's sibling: DB columns are outside the log scrubber."""
        from app.core.config import settings

        sentinel = "sk-INBOX-SENTINEL-0123456789abcdef"
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("leak"))
        original = settings.HELIUS_API_KEY
        settings.HELIUS_API_KEY = sentinel
        try:
            request = httpx.Request(
                "GET", f"https://api.helius.xyz/v0/x?api-key={sentinel}"
            )
            exc = httpx.HTTPStatusError(
                f"boom for url '{request.url}'", request=request,
                response=httpx.Response(500, request=request),
            )
            await run_once(new_worker_id(), FailingProvider(exc))

            row = await _row(obs_id)
            att = await _attempts(obs_id)
            assert sentinel not in (row["last_error"] or ""), (
                "the API key was written into event_observations.last_error"
            )
            assert sentinel not in (att[0]["error_detail"] or ""), (
                "the API key was written into processing_attempts"
            )
        finally:
            settings.HELIUS_API_KEY = original
            await destroy_namespace(ns)


# ── I.5/6/7/8. Retry policy and durability ──────────────────────────

class TestRetryPolicy:
    async def test_backoff_is_respected_before_the_next_claim(self):
        """TEST 5 — a scheduled retry is not claimable early."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("bo"))
        try:
            await run_once(new_worker_id(), FailingProvider(httpx.ReadError("x")))
            assert (await _row(obs_id))["state"] == (
                ObservationState.RETRYABLE.value
            )

            async with db_module.async_session_factory() as db:
                early = await claim_next(db, "worker-early")
                await db.commit()
            assert early is None, (
                "a retry scheduled 2s out was claimed immediately"
            )

            await _make_due(obs_id)
            async with db_module.async_session_factory() as db:
                later = await claim_next(db, "worker-later")
                await db.commit()
            assert later is not None, "a due retry was never picked up"
            assert later.attempt_number == 2
            assert later.generation == 2
        finally:
            await destroy_namespace(ns)

    async def test_retry_survives_a_completely_fresh_session(self):
        """TEST 6 — recovery uses no in-memory state whatsoever."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("restart"))
        try:
            await run_once(
                "worker-before-restart",
                FailingProvider(httpx.ConnectTimeout("x")),
            )
            before = await _row(obs_id)
            assert before["next_attempt_at"] is not None

            # Simulate a process restart: dispose the engine so every
            # pooled connection is gone, then work from a new one.
            await db_module.engine.dispose()

            after = await _row(obs_id)
            assert after["next_attempt_at"] == before["next_attempt_at"], (
                "next_attempt_at did not survive; retry scheduling was "
                "being held in memory"
            )
            assert after["state"] == ObservationState.RETRYABLE.value

            await _make_due(obs_id)
            parsed = StubParsed(
                ns.signature("restart"),
                datetime.now(timezone.utc) - timedelta(seconds=1),
                ns.token_address, buy=True,
            )
            out = await run_once("worker-after-restart", GoodProvider(parsed))
            assert out is not None and out.claimed, (
                "a fresh worker could not recover the observation"
            )
        finally:
            await destroy_namespace(ns)

    async def test_max_attempts_leads_to_poisoned(self):
        """TEST 7 — exhaustion is terminal and distinguishable."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(
            wid, ns.wallet_address, ns.signature("poison"), max_attempts=3
        )
        try:
            for expected_attempt in (1, 2, 3):
                out = await run_once(
                    new_worker_id(),
                    FailingProvider(httpx.ConnectTimeout("still down")),
                )
                assert out is not None, f"attempt {expected_attempt} not claimed"
                # Only between attempts. Bringing the due time forward
                # AFTER the final attempt would rewrite the very column
                # the poisoned state is supposed to have cleared.
                if expected_attempt < 3:
                    await _make_due(obs_id)

            row = await _row(obs_id)
            assert row["state"] == ObservationState.POISONED.value, (
                f"after 3 of 3 attempts the state is {row['state']}"
            )
            assert row["attempts"] == 3
            assert row["next_attempt_at"] is None
            assert "MAX_ATTEMPTS_3" in (row["terminal_reason"] or "")

            att = await _attempts(obs_id)
            assert len(att) == 3, f"attempt history has {len(att)} rows"
            assert [a["attempt_number"] for a in att] == [1, 2, 3]
            assert att[-1]["outcome"] == "POISONED"
        finally:
            await destroy_namespace(ns)

    async def test_a_poisoned_event_is_never_claimed_again(self):
        """TEST 8."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(
            wid, ns.wallet_address, ns.signature("dead"), max_attempts=1
        )
        try:
            await run_once(
                new_worker_id(), FailingProvider(httpx.ConnectTimeout("x"))
            )
            assert (await _row(obs_id))["state"] == (
                ObservationState.POISONED.value
            )
            await _make_due(obs_id)
            async with db_module.async_session_factory() as db:
                assert await claim_next(db, "worker-zombie") is None, (
                    "a poisoned event re-entered processing"
                )
                await db.commit()
        finally:
            await destroy_namespace(ns)

    async def test_attempt_numbers_are_never_reused(self):
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(
            wid, ns.wallet_address, ns.signature("nums"), max_attempts=4
        )
        try:
            for _ in range(3):
                await run_once(
                    new_worker_id(), FailingProvider(httpx.ReadError("x"))
                )
                await _make_due(obs_id)
            numbers = [a["attempt_number"] for a in await _attempts(obs_id)]
            assert numbers == [1, 2, 3], numbers
            assert len(set(numbers)) == len(numbers)
        finally:
            await destroy_namespace(ns)

    async def test_recovery_after_transient_failure_completes(self):
        """The whole point: a transient failure must not lose the event."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        sig = ns.signature("recover")
        obs_id = await _observe(wid, ns.wallet_address, sig)
        parsed = StubParsed(
            sig, datetime.now(timezone.utc) - timedelta(seconds=1),
            ns.token_address, buy=True,
        )
        provider = FailingProvider(
            httpx.ConnectTimeout("blip"), succeed_after=1, parsed=parsed
        )
        try:
            first = await run_once(new_worker_id(), provider)
            assert first.final_state == ObservationState.RETRYABLE.value
            await _make_due(obs_id)

            second = await run_once(new_worker_id(), provider)
            assert second.final_state == "COMPLETED", second

            row = await _row(obs_id)
            assert row["state"] == ObservationState.COMPLETED.value

            async with db_module.async_session_factory() as db:
                evidence = (await db.execute(
                    select(func.count()).select_from(WalletTransaction).where(
                        WalletTransaction.wallet_id == wid,
                        WalletTransaction.signature == sig,
                    )
                )).scalar()
            assert evidence == 1, (
                f"{evidence} raw rows after a retry — the retry duplicated "
                f"durable evidence"
            )

            att = await _attempts(obs_id)
            assert [a["outcome"] for a in att] == [
                "RETRY_SCHEDULED", "SUCCEEDED"
            ], att
        finally:
            await destroy_namespace(ns)


# ── I.9/10/11. Stale generation cannot transition ───────────────────

class TestStaleGenerationCannotTransition:
    async def _stale_and_current(self, ns):
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("stale"))
        async with db_module.async_session_factory() as db:
            stale = await claim_next(db, "worker-A")
            await db.commit()
        async with db_module.async_session_factory() as db:
            await db.execute(text("""
                UPDATE event_observations
                   SET lease_expires_at = now() - interval '1 second'
                 WHERE id = :id
            """), {"id": obs_id})
            await db.commit()
        async with db_module.async_session_factory() as db:
            current = await claim_next(db, "worker-B")
            await db.commit()
        return obs_id, stale, current

    async def test_stale_cannot_schedule_a_retry(self):
        """TEST 9."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        try:
            obs_id, stale, current = await self._stale_and_current(ns)
            async with db_module.async_session_factory() as db:
                result = await record_failure(
                    db, stale, httpx.ConnectTimeout("x"), stage="fetch"
                )
                await db.commit()
            assert result == "STALE", result
            row = await _row(obs_id)
            assert row["state"] == ObservationState.PROCESSING.value, (
                f"a stale worker moved the row to {row['state']}"
            )
            assert row["claim_generation"] == current.generation
        finally:
            await destroy_namespace(ns)

    async def test_stale_cannot_mark_failed(self):
        """TEST 10."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        try:
            obs_id, stale, current = await self._stale_and_current(ns)
            async with db_module.async_session_factory() as db:
                result = await record_failure(
                    db, stale, ValueError("malformed"), stage="parse"
                )
                await db.commit()
            assert result == "STALE"
            assert (await _row(obs_id))["state"] == (
                ObservationState.PROCESSING.value
            )
        finally:
            await destroy_namespace(ns)

    async def test_stale_cannot_poison(self):
        """TEST 11."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        try:
            obs_id, stale, current = await self._stale_and_current(ns)
            async with db_module.async_session_factory() as db:
                result = await record_failure(
                    db, stale, httpx.ReadError("x"), stage="fetch",
                    configured_max_attempts=1,
                )
                await db.commit()
            assert result == "STALE"
            row = await _row(obs_id)
            assert row["state"] != ObservationState.POISONED.value
            assert row["claim_generation"] == current.generation
        finally:
            await destroy_namespace(ns)

    async def test_stale_cannot_overwrite_another_workers_error(self):
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        try:
            obs_id, stale, current = await self._stale_and_current(ns)
            async with db_module.async_session_factory() as db:
                await record_failure(
                    db, current, httpx.ReadError("real failure"), stage="fetch"
                )
                await db.commit()
            genuine = (await _row(obs_id))["last_error"]

            async with db_module.async_session_factory() as db:
                await record_failure(
                    db, stale, ValueError("stale nonsense"), stage="parse"
                )
                await db.commit()

            assert (await _row(obs_id))["last_error"] == genuine, (
                "a stale worker overwrote the current owner's error"
            )
        finally:
            await destroy_namespace(ns)

    async def test_stale_cannot_close_another_workers_attempt(self):
        """Attempt rows are per-generation; TEST 13's guarantee."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        try:
            obs_id, stale, current = await self._stale_and_current(ns)
            async with db_module.async_session_factory() as db:
                await record_failure(
                    db, stale, ValueError("x"), stage="parse"
                )
                await db.commit()
            att = await _attempts(obs_id)
            second = next(a for a in att if a["attempt_number"] == 2)
            assert second["outcome"] is None, (
                f"a stale worker closed generation 2's attempt as "
                f"{second['outcome']!r}"
            )
        finally:
            await destroy_namespace(ns)


# ── I.12/13. Crash recovery and history ─────────────────────────────

class TestCrashRecovery:
    async def test_crash_after_claim_recovers_through_lease_expiry(self):
        """TEST 12 — no transition function runs at all.

        The worker simply vanishes: claim committed, then nothing. This
        is the case no application-level error handler can cover.
        """
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        sig = ns.signature("crash")
        obs_id = await _observe(wid, ns.wallet_address, sig)
        try:
            async with db_module.async_session_factory() as db:
                dead = await claim_next(db, "worker-that-dies")
                await db.commit()
            assert dead is not None

            # The process is gone. Nothing marks anything.
            async with db_module.async_session_factory() as db:
                await db.execute(text("""
                    UPDATE event_observations
                       SET lease_expires_at = now() - interval '1 second'
                     WHERE id = :id
                """), {"id": obs_id})
                await db.commit()

            parsed = StubParsed(
                sig, datetime.now(timezone.utc) - timedelta(seconds=1),
                ns.token_address, buy=True,
            )
            out = await run_once("worker-fresh", GoodProvider(parsed))
            assert out is not None and out.final_state == "COMPLETED", out

            att = await _attempts(obs_id)
            assert len(att) == 2, f"history has {len(att)} attempts"
            assert att[0]["worker_id"] == "worker-that-dies"
            assert att[0]["outcome"] == "LEASE_EXPIRED", (
                f"the dead worker's attempt is {att[0]['outcome']!r}; a "
                f"crash must be recorded, not left open forever"
            )
            assert att[0]["claim_generation"] == 1
            assert att[1]["outcome"] == "SUCCEEDED"
            assert att[1]["claim_generation"] == 2

            assert (await _row(obs_id))["state"] == (
                ObservationState.COMPLETED.value
            )
        finally:
            await destroy_namespace(ns)

    async def test_earlier_attempt_evidence_is_never_destroyed(self):
        """TEST 13 — across a mix of outcomes."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        sig = ns.signature("evid")
        obs_id = await _observe(
            wid, ns.wallet_address, sig, max_attempts=5
        )
        parsed = StubParsed(
            sig, datetime.now(timezone.utc) - timedelta(seconds=1),
            ns.token_address, buy=True,
        )
        try:
            await run_once("w1", FailingProvider(httpx.ConnectTimeout("a")))
            await _make_due(obs_id)
            await run_once("w2", FailingProvider(_http_error(503)))
            await _make_due(obs_id)
            await run_once("w3", GoodProvider(parsed))

            att = await _attempts(obs_id)
            assert len(att) == 3
            assert [a["worker_id"] for a in att] == ["w1", "w2", "w3"]
            assert [a["error_class"] for a in att[:2]] == [
                "TRANSPORT_ConnectTimeout", "HTTP_503",
            ], att
            assert att[2]["outcome"] == "SUCCEEDED"
            assert all(a["error_detail"] for a in att[:2]), (
                "an earlier failure's detail was erased"
            )
        finally:
            await destroy_namespace(ns)


# ── I.15. Rollback protects downstream ──────────────────────────────

class TestFailedTransactionLeavesNothing:
    async def test_stale_worker_raw_evidence_does_not_survive(self):
        """TEST 15 — the durable write and the fence share a transaction."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        sig = ns.signature("rollback")
        obs_id = await _observe(wid, ns.wallet_address, sig)
        parsed = StubParsed(
            sig, datetime.now(timezone.utc) - timedelta(seconds=1),
            ns.token_address, buy=True,
        )
        try:
            async with db_module.async_session_factory() as db:
                stale = await claim_next(db, "worker-A")
                await db.commit()
            async with db_module.async_session_factory() as db:
                await db.execute(text("""
                    UPDATE event_observations
                       SET lease_expires_at = now() - interval '1 second'
                     WHERE id = :id
                """), {"id": obs_id})
                await db.commit()
            async with db_module.async_session_factory() as db:
                await claim_next(db, "worker-B")
                await db.commit()

            # Worker A now runs TXN B: raw insert, then the fence.
            from app.services.inbox.runner import _persist_raw
            async with db_module.async_session_factory() as db:
                await _persist_raw(db, stale, parsed)
                accepted = await complete(db, stale)
                if accepted:
                    await db.commit()
                else:
                    await db.rollback()
            assert accepted is False

            async with db_module.async_session_factory() as db:
                rows = (await db.execute(
                    select(func.count()).select_from(WalletTransaction).where(
                        WalletTransaction.wallet_id == wid,
                        WalletTransaction.signature == sig,
                    )
                )).scalar()
            assert rows == 0, (
                f"{rows} raw evidence row(s) written by a stale worker "
                f"survived the fence rejection"
            )
        finally:
            await destroy_namespace(ns)


# ── Cancellation (P0-8 groundwork, claim-side only) ─────────────────

class TestCancellation:
    async def test_cancelling_a_wallet_terminates_its_queue(self):
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        a = await _observe(wid, ns.wallet_address, ns.signature("c1"))
        b = await _observe(wid, ns.wallet_address, ns.signature("c2"))
        try:
            async with db_module.async_session_factory() as db:
                n = await cancel_for_wallet(db, wid)
                await db.commit()
            assert n == 2, f"cancelled {n} observations, expected 2"
            for obs_id in (a, b):
                row = await _row(obs_id)
                assert row["state"] == ObservationState.CANCELLED.value
                assert row["terminal_reason"] == "WALLET_REMOVED"

            async with db_module.async_session_factory() as db:
                assert await claim_next(db, "worker-X") is None
                await db.commit()
        finally:
            await destroy_namespace(ns)

    async def test_cancellation_does_not_retract_completed_work(self):
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        sig = ns.signature("done")
        obs_id = await _observe(wid, ns.wallet_address, sig)
        parsed = StubParsed(
            sig, datetime.now(timezone.utc) - timedelta(seconds=1),
            ns.token_address, buy=True,
        )
        try:
            await run_once("w", GoodProvider(parsed))
            assert (await _row(obs_id))["state"] == (
                ObservationState.COMPLETED.value
            )
            async with db_module.async_session_factory() as db:
                n = await cancel_for_wallet(db, wid)
                await db.commit()
            assert n == 0, "cancellation retracted completed history"
            assert (await _row(obs_id))["state"] == (
                ObservationState.COMPLETED.value
            )
        finally:
            await destroy_namespace(ns)

    async def test_a_worker_cannot_complete_a_cancelled_observation(self):
        """Removal wins over an in-flight claim, without a race check."""
        ns = await create_namespace()
        await _add_wallet(ns, ns.wallet_address)
        wid = await _wallet_id(ns.wallet_address)
        obs_id = await _observe(wid, ns.wallet_address, ns.signature("inflight"))
        try:
            async with db_module.async_session_factory() as db:
                c = await claim_next(db, "worker-A")
                await db.commit()
            async with db_module.async_session_factory() as db:
                await cancel_for_wallet(db, wid)
                await db.commit()

            async with db_module.async_session_factory() as db:
                accepted = await complete(db, c)
                await db.rollback()
            assert accepted is False, (
                "a worker completed an observation cancelled by wallet "
                "removal"
            )
            assert (await _row(obs_id))["state"] == (
                ObservationState.CANCELLED.value
            )
        finally:
            await destroy_namespace(ns)
