"""The real pipeline, under durable ownership and fencing (Milestone 4).

Not a miniature replacement: TXN B calls `_handle_source_buy` /
`_handle_source_sell`, the same functions the live path uses, so these
tests exercise signals, decisions, risk events, trade intents, paper
orders, paper positions and trace rows produced by production code.

THE INVARIANT UNDER TEST

    No downstream side effect may commit unless the worker still owns
    the observation at the same claim_generation at commit time.

The fence is the last statement inside TXN B. A stale worker therefore
leaves ZERO durable rows — not "an orphaned row that a later cleanup
removes", zero, because its transaction never commits.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from sqlalchemy import func, select, text

import app.core.database as db_module
from app.core.config import settings
from app.models.decision import Decision, RiskEvent, Signal
from app.models.inbox import EventObservation, ObservationState
from app.models.position import PaperOrder, PaperPosition, TradeIntent
from app.models.trace import PipelineTrace
from app.models.transaction import WalletTransaction
from app.services.inbox.claim import (
    cancel_for_wallet, claim_next, complete, new_worker_id,
)
from app.services.inbox.runner import (
    _begin_result, run_once, run_pipeline_in_transaction,
)
from app.services.runtime import state as runtime_state
from tests.integration.namespace import (
    create_namespace, destroy_namespace, unique_solana_address,
)
from tests.integration.test_execution_gate import StubParsed, _seed
from tests.integration.test_transaction_identity import _add_wallet

pytestmark = pytest.mark.asyncio

#: Every table TXN B may write. All must move together, or not at all.
DOWNSTREAM = {
    "wallet_transactions": (WalletTransaction, "wallet_address"),
    "signals": (Signal, "wallet_address"),
    "decisions": (Decision, "user_id"),
    "risk_events": (RiskEvent, "user_id"),
    "trade_intents": (TradeIntent, "user_id"),
    "paper_orders": (PaperOrder, "user_id"),
    "paper_positions": (PaperPosition, "user_id"),
}


@pytest.fixture(autouse=True)
def _kill_switch_open(monkeypatch):
    """These tests are about the transaction boundary, not the gate."""
    monkeypatch.setattr(settings, "TRADING_ENABLED", True)


class GoodProvider:
    def __init__(self, parsed):
        self.parsed = parsed
        self.calls = 0

    async def get_transaction(self, signature, wallet_address=None):
        self.calls += 1
        return self.parsed


class RaisingProvider:
    def __init__(self, exc):
        self.exc = exc
        self.calls = 0

    async def get_transaction(self, signature, wallet_address=None):
        self.calls += 1
        raise self.exc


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


async def _counts(ns) -> dict:
    async with db_module.async_session_factory() as db:
        out = {}
        for name, (model, col) in DOWNSTREAM.items():
            value = (
                ns.wallet_address if col == "wallet_address" else ns.user_id
            )
            out[name] = (await db.execute(
                select(func.count()).select_from(model)
                .where(getattr(model, col) == value)
            )).scalar() or 0
        return out


async def _evidence_for(sig) -> int:
    """Raw rows for ONE signature.

    The `_seed` fixture inserts ten historical transactions to make the
    wallet scorable, so a table-wide count answers a different question
    than the one these tests ask.
    """
    async with db_module.async_session_factory() as db:
        return (await db.execute(
            select(func.count()).select_from(WalletTransaction)
            .where(WalletTransaction.signature == sig)
        )).scalar() or 0


async def _obs_state(obs_id) -> dict:
    async with db_module.async_session_factory() as db:
        return dict((await db.execute(text("""
            SELECT state, attempts, claim_generation, next_attempt_at,
                   terminal_reason
              FROM event_observations WHERE id = :id
        """), {"id": obs_id})).mappings().one())


async def _attempts(obs_id) -> list:
    async with db_module.async_session_factory() as db:
        return [dict(r) for r in (await db.execute(text("""
            SELECT attempt_number, claim_generation, worker_id, outcome,
                   error_class, stage
              FROM processing_attempts WHERE observation_id = :id
             ORDER BY attempt_number
        """), {"id": obs_id})).mappings().all()]


async def _expire(obs_id) -> None:
    async with db_module.async_session_factory() as db:
        await db.execute(text("""
            UPDATE event_observations
               SET lease_expires_at = now() - interval '1 second'
             WHERE id = :id
        """), {"id": obs_id})
        await db.commit()


async def _make_due(obs_id) -> None:
    async with db_module.async_session_factory() as db:
        await db.execute(text("""
            UPDATE event_observations
               SET next_attempt_at = now() - interval '1 second'
             WHERE id = :id
        """), {"id": obs_id})
        await db.commit()


async def _setup(ns, *, mode="PAPER", with_open_position=False):
    """A scorable wallet through the real seeding path."""
    await _seed(ns, trading_mode=mode, with_open_position=with_open_position)
    async with db_module.async_session_factory() as db:
        st = await runtime_state.get_state(db, ns.user_id)
        st.trading_mode = mode
        st.is_paused = False
        st.emergency_stop_active = False
        await db.commit()
    return await _wallet_id(ns.wallet_address)


def _parsed_for(ns, sig, buy=True):
    return StubParsed(
        sig, datetime.now(timezone.utc) - timedelta(seconds=1),
        ns.token_address, buy=buy,
    )


# ── TEST 1 ──────────────────────────────────────────────────────────

class TestEndToEndSuccess:
    async def test_full_chain_commits_under_generation_one(self):
        ns = await create_namespace()
        wid = await _setup(ns)
        sig = ns.signature("e2e")
        obs_id = await _observe(wid, ns.wallet_address, sig)
        try:
            out = await run_once(new_worker_id(), GoodProvider(
                _parsed_for(ns, sig)
            ))
            assert out is not None and out.final_state == "COMPLETED", out
            assert out.stage_reached == "paper_filled", (
                f"the real pipeline stopped at {out.stage_reached!r}"
            )

            after = await _counts(ns)
            for table in ("wallet_transactions", "signals", "decisions",
                          "risk_events", "trade_intents", "paper_orders",
                          "paper_positions"):
                assert after[table] >= 1, (
                    f"{table} has no row after a successful end-to-end run: "
                    f"{after}"
                )

            row = await _obs_state(obs_id)
            assert row["state"] == ObservationState.COMPLETED.value
            assert row["claim_generation"] == 1

            att = await _attempts(obs_id)
            assert len(att) == 1 and att[0]["outcome"] == "SUCCEEDED"
        finally:
            await destroy_namespace(ns)

    async def test_the_trace_row_is_written_in_the_same_transaction(self):
        ns = await create_namespace()
        wid = await _setup(ns)
        sig = ns.signature("trace")
        await _observe(wid, ns.wallet_address, sig)
        try:
            out = await run_once(
                new_worker_id(), GoodProvider(_parsed_for(ns, sig))
            )
            assert out.final_state == "COMPLETED"
            async with db_module.async_session_factory() as db:
                trace = (await db.execute(
                    select(PipelineTrace).where(
                        PipelineTrace.source_signature == sig
                    )
                )).scalar_one_or_none()
            assert trace is not None, "no trace row for a completed run"
            assert trace.outcome_stage == "paper_filled", trace.outcome_stage
            ns.remember(trace.correlation_id)
        finally:
            await destroy_namespace(ns)


# ── TEST 2 / 3 / 4 / 5 — failures leave nothing partial ─────────────

class TestFailuresLeaveNoPartialState:
    async def test_fetch_failure_writes_no_downstream_rows(self):
        """TEST 2 — failure before TXN B opens."""
        ns = await create_namespace()
        wid = await _setup(ns)
        sig = ns.signature("nofetch")
        obs_id = await _observe(wid, ns.wallet_address, sig)
        try:
            before = await _counts(ns)
            out = await run_once(
                new_worker_id(),
                RaisingProvider(httpx.ConnectTimeout("provider down")),
            )
            after = await _counts(ns)

            assert out.final_state == ObservationState.RETRYABLE.value
            assert after == before, f"partial rows after fetch failure: {after}"

            att = await _attempts(obs_id)
            assert att[0]["stage"] == "fetch"
            assert att[0]["outcome"] == "RETRY_SCHEDULED"
        finally:
            await destroy_namespace(ns)

    async def test_parse_failure_is_permanent_and_writes_nothing(self):
        """TEST 2 — malformed payload, classified PERMANENT."""
        ns = await create_namespace()
        wid = await _setup(ns)
        sig = ns.signature("badparse")
        obs_id = await _observe(wid, ns.wallet_address, sig)
        try:
            before = await _counts(ns)
            out = await run_once(
                new_worker_id(), RaisingProvider(ValueError("malformed"))
            )
            after = await _counts(ns)

            assert out.final_state == ObservationState.FAILED.value
            assert after == before, f"rows written despite a parse failure: {after}"
            assert (await _obs_state(obs_id))["attempts"] == 1, (
                "a permanent failure was retried"
            )
        finally:
            await destroy_namespace(ns)

    async def test_failure_inside_txn_b_rolls_back_the_whole_chain(self):
        """TEST 3/4/5 — evidence persisted, then the chain raises.

        Injects into the REAL signal stage, after raw evidence is
        already written inside TXN B. Nothing may survive.
        """
        ns = await create_namespace()
        wid = await _setup(ns)
        sig = ns.signature("midfail")
        obs_id = await _observe(wid, ns.wallet_address, sig)
        parsed = _parsed_for(ns, sig)
        try:
            before = await _counts(ns)

            import app.services.signal.service as signal_mod
            original = signal_mod.create_signal

            async def boom(*a, **kw):
                raise httpx.ReadError("signal stage exploded")

            signal_mod.create_signal = boom
            try:
                out = await run_once(new_worker_id(), GoodProvider(parsed))
            finally:
                signal_mod.create_signal = original

            after = await _counts(ns)
            assert out.final_state == ObservationState.RETRYABLE.value, out
            assert after == before, (
                f"TXN B failed mid-chain but left rows behind: "
                f"{ {k: (before[k], after[k]) for k in after if before[k] != after[k]} }"
            )
            assert after["wallet_transactions"] == before["wallet_transactions"], (
                "raw evidence persisted earlier in TXN B survived a later "
                "failure — the transaction did not roll back"
            )

            att = await _attempts(obs_id)
            assert att[0]["outcome"] == "RETRY_SCHEDULED"
            assert att[0]["stage"] == "pipeline"
        finally:
            await destroy_namespace(ns)


# ── TEST 6 — stale worker, FULL pipeline ────────────────────────────

class TestStaleWorkerFullPipeline:
    async def test_stale_generation_commits_no_downstream_rows(self):
        """The mandatory one. Real pipeline writes, then the fence."""
        ns = await create_namespace()
        wid = await _setup(ns)
        sig = ns.signature("stalefull")
        obs_id = await _observe(wid, ns.wallet_address, sig)
        parsed = _parsed_for(ns, sig)
        try:
            before = await _counts(ns)

            # Worker A claims generation 1.
            async with db_module.async_session_factory() as db:
                a = await claim_next(db, "worker-A")
                await db.commit()
            assert a.generation == 1

            # A stalls; its lease expires; B reclaims at generation 2.
            await _expire(obs_id)
            async with db_module.async_session_factory() as db:
                b = await claim_next(db, "worker-B")
                await db.commit()
            assert b.generation == 2

            # A resumes and runs the FULL pipeline, then hits the fence.
            result, trace = _begin_result(a)
            from app.services.pipeline.live import classify_parsed
            classify_parsed(parsed, result)
            async with db_module.async_session_factory() as db:
                await run_pipeline_in_transaction(
                    db, a, parsed, result=result, trace=trace
                )
                # It really did the work.
                assert result.stage == "paper_filled", result.stage
                accepted = await complete(db, a)
                if accepted:
                    await db.commit()
                else:
                    await db.rollback()

            assert accepted is False, "a stale generation completed"

            after = await _counts(ns)
            changed = {
                k: (before[k], after[k]) for k in after if before[k] != after[k]
            }
            assert not changed, (
                f"stale worker A ran the full pipeline and its rows "
                f"survived the fence rejection: {changed}"
            )

            async with db_module.async_session_factory() as db:
                traces = (await db.execute(
                    select(func.count()).select_from(PipelineTrace)
                    .where(PipelineTrace.source_signature == sig)
                )).scalar()
            assert traces == 0, "a stale worker's trace row committed"

            # B is still authoritative and can finish normally.
            row = await _obs_state(obs_id)
            assert row["state"] == ObservationState.PROCESSING.value
            assert row["claim_generation"] == 2
        finally:
            await destroy_namespace(ns)

    async def test_the_reclaiming_worker_can_still_complete(self):
        """Fencing must not poison the observation for its real owner."""
        ns = await create_namespace()
        wid = await _setup(ns)
        sig = ns.signature("bfinish")
        obs_id = await _observe(wid, ns.wallet_address, sig)
        parsed = _parsed_for(ns, sig)
        try:
            async with db_module.async_session_factory() as db:
                await claim_next(db, "worker-A")
                await db.commit()
            await _expire(obs_id)
            async with db_module.async_session_factory() as db:
                b = await claim_next(db, "worker-B")
                await db.commit()

            result, trace = _begin_result(b)
            from app.services.pipeline.live import classify_parsed
            classify_parsed(parsed, result)
            async with db_module.async_session_factory() as db:
                await run_pipeline_in_transaction(
                    db, b, parsed, result=result, trace=trace
                )
                assert await complete(db, b) is True
                await db.commit()
            ns.remember(trace.correlation_id)

            assert (await _obs_state(obs_id))["state"] == (
                ObservationState.COMPLETED.value
            )
            after = await _counts(ns)
            assert after["paper_orders"] >= 1, after
        finally:
            await destroy_namespace(ns)


# ── TEST 7 — retry through the real pipeline ────────────────────────

class TestRetryThroughRealPipeline:
    async def test_recovery_produces_exactly_one_of_each_record(self):
        ns = await create_namespace()
        wid = await _setup(ns)
        sig = ns.signature("retryreal")
        obs_id = await _observe(wid, ns.wallet_address, sig)
        parsed = _parsed_for(ns, sig)
        try:
            first = await run_once(
                new_worker_id(),
                RaisingProvider(httpx.ConnectTimeout("blip")),
            )
            assert first.final_state == ObservationState.RETRYABLE.value
            row = await _obs_state(obs_id)
            assert row["next_attempt_at"] is not None

            await _make_due(obs_id)
            second = await run_once(new_worker_id(), GoodProvider(parsed))
            assert second.final_state == "COMPLETED", second

            after = await _counts(ns)
            assert await _evidence_for(sig) == 1, (
                "the retry duplicated raw evidence for this signature"
            )
            for table in ("signals", "decisions", "risk_events",
                          "trade_intents", "paper_orders", "paper_positions"):
                assert after[table] == 1, (
                    f"{table} has {after[table]} rows after one retry — the "
                    f"retry duplicated durable downstream state"
                )

            att = await _attempts(obs_id)
            assert [a["outcome"] for a in att] == [
                "RETRY_SCHEDULED", "SUCCEEDED"
            ], att
            assert att[0]["claim_generation"] == 1
            assert att[1]["claim_generation"] == 2
        finally:
            await destroy_namespace(ns)

    async def test_a_second_successful_run_does_not_duplicate(self):
        """Belt and braces: replay after COMPLETED must be inert."""
        ns = await create_namespace()
        wid = await _setup(ns)
        sig = ns.signature("replay")
        obs_id = await _observe(wid, ns.wallet_address, sig)
        parsed = _parsed_for(ns, sig)
        try:
            await run_once(new_worker_id(), GoodProvider(parsed))
            after_first = await _counts(ns)

            # COMPLETED is terminal, so nothing may claim it again.
            out = await run_once(new_worker_id(), GoodProvider(parsed))
            assert out is None, "a COMPLETED observation was claimed again"
            assert await _counts(ns) == after_first
        finally:
            await destroy_namespace(ns)


# ── TEST 8 — PAPER vs SHADOW through the durable path ───────────────

class TestModeSemanticsSurviveIntegration:
    async def test_shadow_writes_no_portfolio_effects(self):
        ns = await create_namespace()
        wid = await _setup(ns, mode="SHADOW")
        sig = ns.signature("shadow")
        await _observe(wid, ns.wallet_address, sig)
        try:
            out = await run_once(
                new_worker_id(), GoodProvider(_parsed_for(ns, sig))
            )
            assert out.final_state == "COMPLETED", out
            after = await _counts(ns)
            assert after["paper_orders"] == 0, (
                "SHADOW created a paper order through the durable path"
            )
            assert after["paper_positions"] == 0
            assert after["signals"] >= 1 and after["decisions"] >= 1, (
                f"SHADOW recorded no decision evidence: {after}"
            )
        finally:
            await destroy_namespace(ns)

    async def test_paper_still_creates_portfolio_effects(self):
        ns = await create_namespace()
        wid = await _setup(ns, mode="PAPER")
        sig = ns.signature("paper")
        await _observe(wid, ns.wallet_address, sig)
        try:
            out = await run_once(
                new_worker_id(), GoodProvider(_parsed_for(ns, sig))
            )
            assert out.final_state == "COMPLETED"
            after = await _counts(ns)
            assert after["paper_orders"] == 1 and after["paper_positions"] == 1
        finally:
            await destroy_namespace(ns)

    async def test_off_writes_no_execution_rows(self):
        ns = await create_namespace()
        wid = await _setup(ns, mode="OFF")
        sig = ns.signature("off")
        await _observe(wid, ns.wallet_address, sig)
        try:
            out = await run_once(
                new_worker_id(), GoodProvider(_parsed_for(ns, sig))
            )
            assert out.final_state == "COMPLETED"
            assert out.stage_reached == "no_execution", out.stage_reached
            after = await _counts(ns)
            assert await _evidence_for(sig) == 1, (
                "OFF must still retain raw evidence for the observed event"
            )
            for table in ("signals", "decisions", "risk_events",
                          "trade_intents", "paper_orders", "paper_positions"):
                assert after[table] == 0, f"{table} written while OFF: {after}"
        finally:
            await destroy_namespace(ns)


# ── TEST 9 — multi-wallet, one signature ────────────────────────────

class TestMultiWalletSameSignature:
    async def test_each_observation_completes_independently(self):
        ns = await create_namespace()
        wid_a = await _setup(ns)
        wallet_b = unique_solana_address()
        await _add_wallet(ns, wallet_b)
        wid_b = await _wallet_id(wallet_b)

        shared = ns.signature("shared")
        obs_a = await _observe(wid_a, ns.wallet_address, shared)
        obs_b = await _observe(wid_b, wallet_b, shared)
        try:
            out_a = await run_once(
                new_worker_id(), GoodProvider(_parsed_for(ns, shared))
            )
            assert out_a.final_state == "COMPLETED", out_a

            # A's completion must not touch B.
            state_b = await _obs_state(obs_b)
            assert state_b["state"] == ObservationState.RECEIVED.value, (
                f"processing wallet A's observation moved wallet B's to "
                f"{state_b['state']}"
            )

            out_b = await run_once(
                new_worker_id(), GoodProvider(_parsed_for(ns, shared))
            )
            assert out_b.final_state == "COMPLETED", out_b
            assert out_b.observation_id == str(obs_b)

            async with db_module.async_session_factory() as db:
                owners = (await db.execute(
                    select(WalletTransaction.wallet_address)
                    .where(WalletTransaction.signature == shared)
                )).scalars().all()
            assert set(owners) == {ns.wallet_address, wallet_b}, (
                f"attribution lost: {owners}"
            )
        finally:
            await destroy_namespace(ns)


# ── TEST 10 — cancellation race ─────────────────────────────────────

class TestCancellationRace:
    async def test_cancelled_observation_commits_no_downstream_rows(self):
        ns = await create_namespace()
        wid = await _setup(ns)
        sig = ns.signature("cancelrace")
        obs_id = await _observe(wid, ns.wallet_address, sig)
        parsed = _parsed_for(ns, sig)
        try:
            before = await _counts(ns)

            async with db_module.async_session_factory() as db:
                c = await claim_next(db, "worker-A")
                await db.commit()

            # The wallet is removed while the worker is mid-flight.
            async with db_module.async_session_factory() as db:
                await cancel_for_wallet(db, wid)
                await db.commit()

            result, trace = _begin_result(c)
            from app.services.pipeline.live import classify_parsed
            classify_parsed(parsed, result)
            async with db_module.async_session_factory() as db:
                await run_pipeline_in_transaction(
                    db, c, parsed, result=result, trace=trace
                )
                accepted = await complete(db, c)
                if accepted:
                    await db.commit()
                else:
                    await db.rollback()

            assert accepted is False, (
                "a worker completed an observation cancelled by removal"
            )
            after = await _counts(ns)
            assert after == before, (
                f"a cancelled observation still committed rows: "
                f"{ {k: (before[k], after[k]) for k in after if before[k] != after[k]} }"
            )
            assert (await _obs_state(obs_id))["state"] == (
                ObservationState.CANCELLED.value
            )
        finally:
            await destroy_namespace(ns)


class TestStaleRaceThroughRunOnce:
    """The same race, driven through the REAL entry point.

    `TestStaleWorkerFullPipeline` hand-rolls TXN B to isolate the
    mechanism. That proves the PATTERN is correct but not that
    `run_once` uses it — a mutation that moved the commit before the
    fence left all of those tests green. This class closes that gap by
    making `run_once` itself lose the race mid-flight.

    The reclaim is injected from inside the provider call, which is the
    last moment before TXN B opens, so the worker is genuinely stale by
    the time it reaches the fence. No sleeps, no clock mocking.
    """

    async def test_run_once_commits_nothing_when_it_loses_the_race(self):
        ns = await create_namespace()
        wid = await _setup(ns)
        sig = ns.signature("racerun")
        obs_id = await _observe(wid, ns.wallet_address, sig)
        parsed = _parsed_for(ns, sig)
        before = await _counts(ns)

        class ReclaimingProvider:
            """Hands back a good parse, but steals the lease first."""

            def __init__(self, parsed):
                self.parsed = parsed
                self.reclaimed_by = None

            async def get_transaction(self, signature, wallet_address=None):
                await _expire(obs_id)
                async with db_module.async_session_factory() as db:
                    other = await claim_next(db, "worker-B")
                    await db.commit()
                self.reclaimed_by = other
                return self.parsed

        provider = ReclaimingProvider(parsed)
        try:
            out = await run_once("worker-A", provider)

            assert provider.reclaimed_by is not None, "reclaim never happened"
            assert provider.reclaimed_by.generation == 2
            assert out is not None and out.final_state == "STALE", (
                f"run_once did not detect that it had lost ownership: {out}"
            )

            after = await _counts(ns)
            changed = {
                k: (before[k], after[k]) for k in after if before[k] != after[k]
            }
            assert not changed, (
                f"run_once ran the full pipeline as a stale generation and "
                f"COMMITTED its side effects: {changed}"
            )
            assert await _evidence_for(sig) == 0, (
                "stale raw evidence committed through run_once"
            )

            async with db_module.async_session_factory() as db:
                traces = (await db.execute(
                    select(func.count()).select_from(PipelineTrace)
                    .where(PipelineTrace.source_signature == sig)
                )).scalar()
            assert traces == 0, "a stale trace row committed through run_once"

            row = await _obs_state(obs_id)
            assert row["state"] == ObservationState.PROCESSING.value
            assert row["claim_generation"] == 2, (
                "worker B's ownership was disturbed"
            )
        finally:
            await destroy_namespace(ns)

    async def test_the_winner_can_still_finish_afterwards(self):
        """Losing the race must not damage the observation."""
        ns = await create_namespace()
        wid = await _setup(ns)
        sig = ns.signature("raceok")
        obs_id = await _observe(wid, ns.wallet_address, sig)
        parsed = _parsed_for(ns, sig)

        class ReclaimingProvider:
            def __init__(self, parsed):
                self.parsed = parsed
                self.done = False

            async def get_transaction(self, signature, wallet_address=None):
                if not self.done:
                    self.done = True
                    await _expire(obs_id)
                    async with db_module.async_session_factory() as db:
                        await claim_next(db, "worker-B")
                        await db.commit()
                return self.parsed

        try:
            stale = await run_once("worker-A", ReclaimingProvider(parsed))
            assert stale.final_state == "STALE"

            # B's lease is live; expire it so a fresh worker may finish.
            await _expire(obs_id)
            out = await run_once("worker-C", GoodProvider(parsed))
            assert out.final_state == "COMPLETED", out
            assert await _evidence_for(sig) == 1
            assert (await _obs_state(obs_id))["state"] == (
                ObservationState.COMPLETED.value
            )
        finally:
            await destroy_namespace(ns)
