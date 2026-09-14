"""Controlled events through the REAL entry point (G2-B Gates I and L).

Driven through `handle_wallet_event` — the function the listener actually
calls — with a stubbed provider standing in for Helius. Events are
FIXTURE-labelled and must never count toward Gate H.

Isolation comes from `namespace.py`: each test owns a user, and one raw
delete of that user removes exactly its rows through the schema's declared
cascades. See that module for why deletion-order patching was the wrong
approach.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

import app.core.database as db_module
from app.models.decision import Decision, RiskEvent, Signal
from app.models.position import PaperOrder, PaperPosition, TradeIntent
from app.models.system import SystemEvent
from app.models.trace import PipelineTrace
from app.models.transaction import TransactionType, WalletTrade, WalletTransaction
from app.models.wallet import TrackedWallet, WalletMetrics, WalletStatus
from app.services.pipeline import live as live_mod
from app.services.runtime import state as runtime_state
from tests.integration.namespace import (
    create_namespace, destroy_namespace, namespace_is_empty,
)

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _kill_switch_open(monkeypatch):
    """Hold the deployment kill switch OPEN for this module.

    These tests exercise the copy CHAIN, and several call
    `_handle_source_buy` / `_handle_source_sell` directly, bypassing the
    central execution gate in `handle_wallet_event`. Since BLOCKER 0 the
    risk engine also receives the real `trading_enabled` value, so with
    the machine's `.env` (TRADING_ENABLED=false) every one of them would
    stop at a risk veto and prove nothing about the chain. The gate
    itself is covered by test_execution_gate.py and
    test_execution_authority.py.
    """
    from app.core.config import settings

    monkeypatch.setattr(settings, "TRADING_ENABLED", True)



SOL_MINT = "So11111111111111111111111111111111111111112"


class StubParsed:
    """What the provider would return for a controlled SOL->TOKEN buy."""

    def __init__(self, signature, when, token):
        self.signature = signature
        self.block_time = when
        self.is_swap = True
        self.success = True
        self.transaction_type = "SWAP"
        self.token_in_address = SOL_MINT
        self.token_in_amount = 2.0
        self.token_in_symbol = None
        self.token_out_address = token
        self.token_out_amount = 2000.0
        self.token_out_symbol = None
        self.value_sol = 2.0
        self.value_usd = None
        self.fee_sol = 0.000005
        self.slot = 900
        self.dex = "PUMP_AMM"
        self.program_id = None
        self.pool_address = None
        self.instruction_index = 0
        self.raw_data = {}


class StubParsedSell:
    """The mirror of StubParsed: TOKEN->SOL, which classifies as a SELL."""

    def __init__(self, signature, when, token, quantity=2000.0):
        self.signature = signature
        self.block_time = when
        self.is_swap = True
        self.success = True
        self.transaction_type = "SWAP"
        self.token_in_address = token
        self.token_in_amount = quantity
        self.token_in_symbol = None
        self.token_out_address = SOL_MINT
        self.token_out_amount = 2.4
        self.token_out_symbol = None
        self.value_sol = 2.4
        self.value_usd = None
        self.fee_sol = 0.000005
        self.slot = 901
        self.dex = "PUMP_AMM"
        self.program_id = None
        self.pool_address = None
        self.instruction_index = 0
        self.raw_data = {}


class StubProvider:
    def __init__(self, parsed):
        self._parsed = parsed

    async def get_transaction(self, signature, wallet_address=None):
        return self._parsed

    def _parse_helius_transaction(self, raw, wallet_address):
        return self._parsed


async def _seed_copyable_wallet(ns):
    """A wallet the deployed strategy will copy.

    Only fixture DATA is arranged — closed history so the point-in-time
    snapshot is scorable, and real swap prints so the liquidity proxy has
    observations. No strategy threshold is touched.
    """
    async with db_module.async_session_factory() as db:
        wallet = TrackedWallet(
            user_id=ns.user_id, address=ns.wallet_address,
            label="entrypoint-fixture", status=WalletStatus.MONITORING,
            wallet_type="FIXTURE",          # never research evidence
            is_active=True, history_ingested=True, total_transactions=80,
        )
        db.add(wallet)
        await db.flush()
        db.add(WalletMetrics(wallet_id=wallet.id, skill_score=88.0,
                             total_trades=60, win_rate=66.0))

        now = datetime.now(timezone.utc)
        for i in range(10):
            db.add(WalletTransaction(
                wallet_id=wallet.id, wallet_address=ns.wallet_address,
                signature=ns.signature("seed"),
                slot=200 + i, block_time=now - timedelta(minutes=20 - i),
                transaction_type=TransactionType.SWAP, is_swap=True,
                token_in_address=SOL_MINT, token_in_amount=1.0,
                token_out_address=ns.token_address, token_out_amount=1000.0,
                value_sol=8.0, success=True, fee_sol=0.000005,
            ))

        base = now - timedelta(days=90)
        for i in range(24):
            e = base + timedelta(hours=i * 20)
            ret = 52.0 if i % 4 else -9.0
            db.add(WalletTrade(
                wallet_id=wallet.id, wallet_address=ns.wallet_address,
                token_address=f"H{i:02d}", side="BUY",
                entry_signature=ns.signature("hist"),
                entry_time=e, entry_amount=1000.0, entry_value_sol=1.0,
                entry_price_sol=0.001, exit_time=e + timedelta(hours=3),
                exit_price_sol=0.001 * (1 + ret / 100),
                exit_value_sol=1.0 * (1 + ret / 100),
                return_pct=ret, realized_pnl_sol=ret / 100,
                hold_duration_seconds=10800, liquidity_at_entry=300.0,
                is_open=False,
            ))

        st = await runtime_state.get_state(db, ns.user_id)
        st.trading_mode = "PAPER"
        st.is_paused = False
        st.emergency_stop_active = False
        await db.commit()
        return wallet.id


async def _seed_unscorable_wallet(ns):
    """A wallet the deployed strategy will NOT copy.

    Same arrangement as the copyable wallet except the history is still
    OPEN, so the point-in-time snapshot has no settled outcomes to score.
    An unscorable wallet is a real condition — a newly tracked one looks
    exactly like this. No threshold is touched to produce the outcome.
    """
    async with db_module.async_session_factory() as db:
        wallet = TrackedWallet(
            user_id=ns.user_id, address=ns.wallet_address,
            label="entrypoint-fixture-unscorable", status=WalletStatus.MONITORING,
            wallet_type="FIXTURE",          # never research evidence
            is_active=True, history_ingested=True, total_transactions=80,
        )
        db.add(wallet)
        await db.flush()

        now = datetime.now(timezone.utc)
        for i in range(10):
            db.add(WalletTransaction(
                wallet_id=wallet.id, wallet_address=ns.wallet_address,
                signature=ns.signature("seed"),
                slot=200 + i, block_time=now - timedelta(minutes=20 - i),
                transaction_type=TransactionType.SWAP, is_swap=True,
                token_in_address=SOL_MINT, token_in_amount=1.0,
                token_out_address=ns.token_address, token_out_amount=1000.0,
                value_sol=8.0, success=True, fee_sol=0.000005,
            ))

        base = now - timedelta(days=90)
        for i in range(24):
            e = base + timedelta(hours=i * 20)
            db.add(WalletTrade(
                wallet_id=wallet.id, wallet_address=ns.wallet_address,
                token_address=f"U{i:02d}", side="BUY",
                entry_signature=ns.signature("hist"),
                entry_time=e, entry_amount=1000.0, entry_value_sol=1.0,
                entry_price_sol=0.001, liquidity_at_entry=300.0,
                is_open=True,          # nothing has settled → unscorable
            ))

        st = await runtime_state.get_state(db, ns.user_id)
        st.trading_mode = "PAPER"
        st.is_paused = False
        st.emergency_stop_active = False
        await db.commit()
        return wallet.id


@pytest.fixture
async def ns():
    namespace = await create_namespace()
    await _seed_copyable_wallet(namespace)
    yield namespace
    await destroy_namespace(namespace)


async def _drive(ns, monkeypatch, tag="ep"):
    """One controlled event through the REAL entry point."""
    signature = ns.signature(tag)
    parsed = StubParsed(
        signature, datetime.now(timezone.utc) - timedelta(seconds=1),
        ns.token_address,
    )
    monkeypatch.setattr(live_mod, "_get_provider", lambda: StubProvider(parsed))
    result = await live_mod.handle_wallet_event({
        "signature": signature,
        "wallet_address": ns.wallet_address,
        "event_source": "FIXTURE",
    })
    ns.remember(result.get("correlation_id"))
    return result


async def _drive_sell(ns, monkeypatch, tag="sell"):
    """One controlled SELL through the REAL entry point."""
    signature = ns.signature(tag)
    parsed = StubParsedSell(
        signature, datetime.now(timezone.utc), ns.token_address,
    )
    monkeypatch.setattr(live_mod, "_get_provider", lambda: StubProvider(parsed))
    result = await live_mod.handle_wallet_event({
        "signature": signature,
        "wallet_address": ns.wallet_address,
        "event_source": "FIXTURE",
    })
    ns.remember(result.get("correlation_id"))
    return result


async def _records_for(cid):
    async with db_module.async_session_factory() as db:
        async def ids(model):
            return list((await db.execute(
                select(model.id).where(model.correlation_id == cid)
            )).scalars().all())
        return {
            "trace": (await db.execute(
                select(PipelineTrace).where(PipelineTrace.correlation_id == cid)
            )).scalar_one_or_none(),
            "signals": await ids(Signal),
            "decisions": await ids(Decision),
            "risk_events": await ids(RiskEvent),
            "trade_intents": await ids(TradeIntent),
            "paper_orders": await ids(PaperOrder),
            "paper_positions": await ids(PaperPosition),
        }


# ── The COPY chain, asserted unconditionally ─────────────────────────
class TestCopyChainIsComplete:
    async def test_copy_entrypoint_produces_complete_trace_chain(
        self, ns, monkeypatch
    ):
        """All seven records, one correlation id, hard assertions."""
        result = await _drive(ns, monkeypatch, "copychain")
        cid = result["correlation_id"]

        assert result["stage"] == "paper_filled", (
            f"expected a paper fill, got stage={result['stage']} "
            f"decision={result.get('decision')} "
            f"reason={result.get('skipped_reason')}"
        )

        found = await _records_for(cid)
        assert found["trace"] is not None, "no PipelineTrace"
        assert found["signals"], "no Signal"
        assert found["decisions"], "no Decision"
        assert found["risk_events"], "no RiskEvent"
        assert found["trade_intents"], "no TradeIntent"
        assert found["paper_orders"], "no PaperOrder"
        assert found["paper_positions"], "no PaperPosition"

        trace = found["trace"]
        assert trace.correlation_id == cid
        assert trace.outcome_stage == "paper_filled"
        assert trace.event_source == "FIXTURE"
        assert trace.source_signature != cid

        async with db_module.async_session_factory() as db:
            for model in (Signal, Decision, RiskEvent, TradeIntent,
                          PaperOrder, PaperPosition):
                rows = list((await db.execute(
                    select(model.correlation_id)
                    .where(model.correlation_id == cid)
                )).scalars().all())
                assert rows, f"{model.__name__} carried no correlation id"
                assert all(r == cid for r in rows), model.__name__

            decision = (await db.execute(
                select(Decision).where(Decision.correlation_id == cid)
            )).scalars().first()

        outcome = getattr(decision.outcome, "value", str(decision.outcome))
        assert outcome == "COPY", f"expected COPY, got {outcome}"

    async def test_stages_that_did_not_run_are_null_not_zero(
        self, ns, monkeypatch
    ):
        """A stage that never ran has no duration — not a duration of 0.

        Asserted as a general invariant over whatever the run produced, so
        it holds for a fill, a skip, or an early exit alike.
        """
        result = await _drive(ns, monkeypatch, "nullstage")
        trace = (await _records_for(result["correlation_id"]))["trace"]
        assert trace is not None

        checked = 0
        for stage in ("fetch", "parse", "decision", "risk", "funding",
                      "execution", "persist"):
            status = getattr(trace, f"{stage}_status")
            duration = getattr(trace, f"{stage}_ms")
            if status in (None, "NOT_REACHED", "SKIPPED"):
                assert duration is None, (
                    f"{stage} did not run ({status}) but recorded "
                    f"{duration}ms — an unrun stage must be null, not zero"
                )
                checked += 1
            else:
                assert duration is not None, (
                    f"{stage} reports {status} but has no duration"
                )
        # Sanity: the invariant is only meaningful if some stage ran.
        assert any(
            getattr(trace, f"{s}_ms") is not None
            for s in ("fetch", "parse", "decision")
        )

    async def test_copy_chain_measures_funding_and_execution(
        self, ns, monkeypatch
    ):
        result = await _drive(ns, monkeypatch, "copystages")
        assert result["stage"] == "paper_filled"
        trace = (await _records_for(result["correlation_id"]))["trace"]
        assert trace.funding_status == "COMPLETED"
        assert trace.funding_ms is not None
        assert trace.execution_status == "COMPLETED"
        assert trace.execution_ms is not None


# ── SELL execution timing ────────────────────────────────────────────
class TestSellExecutionIsMeasured:
    """The exit is execution too, and was previously unmeasured.

    The BUY path timed `submit_entry`; the SELL path called `submit_exit`
    with no boundary at all, so every exit reported no execution duration
    and the latency picture covered only half the lifecycle.
    """

    async def test_sell_records_a_real_execution_duration(
        self, ns, monkeypatch
    ):
        # Open a position first — an exit needs something to close.
        buy = await _drive(ns, monkeypatch, "sellsetup")
        assert buy["stage"] == "paper_filled", (
            f"could not open a position to sell: {buy['stage']}"
        )

        sell = await _drive_sell(ns, monkeypatch, "sellexec")
        assert sell["stage"] == "paper_closed", (
            f"the exit did not complete: {sell['stage']} "
            f"({sell.get('skipped_reason')})"
        )

        trace = (await _records_for(sell["correlation_id"]))["trace"]
        assert trace is not None, "the SELL produced no trace"
        assert trace.execution_status == "COMPLETED", (
            f"exit ran but execution status is {trace.execution_status}"
        )
        assert trace.execution_ms is not None, (
            "submit_exit ran but no execution duration was recorded"
        )
        # A real database round trip cannot be free. This is the check that
        # a fabricated zero would fail.
        assert trace.execution_ms > 0, (
            "execution duration is zero — that is a fabricated value, not a "
            "measurement of a real call"
        )
        assert trace.execution_ms <= (trace.end_to_end_ms or 0) + 1, (
            "execution cannot have taken longer than the whole run"
        )

    async def test_sell_with_no_position_skips_execution_with_a_reason(
        self, ns, monkeypatch
    ):
        """Nothing executed, so no duration — not a duration of zero."""
        sell = await _drive_sell(ns, monkeypatch, "sellnopos")
        assert sell["stage"] == "no_position", (
            f"expected no position to close, got {sell['stage']}"
        )

        trace = (await _records_for(sell["correlation_id"]))["trace"]
        assert trace is not None
        assert trace.execution_status in ("SKIPPED", "NOT_REACHED"), (
            f"no exit was submitted but execution reports "
            f"{trace.execution_status}"
        )
        assert trace.execution_ms is None, (
            f"no exit ran but execution recorded {trace.execution_ms}ms"
        )
        if trace.execution_status == "SKIPPED":
            assert trace.execution_note, (
                "a skipped execution must say why it was skipped"
            )


# ── The non-COPY path, asserted unconditionally ──────────────────────
class TestSkipPathIsTracedButFabricatesNothing:
    async def test_non_copy_event_is_traced_and_produces_no_fill(
        self, monkeypatch
    ):
        """A skipped event is still observable, and invents no execution.

        The trace must exist — an event that was decided against is part
        of the latency picture — but nothing downstream of the decision
        may appear, because nothing downstream ran.
        """
        namespace = await create_namespace()
        await _seed_unscorable_wallet(namespace)
        try:
            result = await _drive(namespace, monkeypatch, "skippath")
            cid = result["correlation_id"]

            assert result["stage"] != "paper_filled", (
                "an unscorable wallet was copied — the fixture no longer "
                "exercises the non-COPY path"
            )

            found = await _records_for(cid)
            assert found["trace"] is not None, (
                "a non-COPY event left no trace — it is unobservable"
            )
            assert found["decisions"], "the decision against copying was not recorded"
            assert found["risk_events"], "no RiskEvent for the non-COPY decision"

            assert not found["paper_orders"], "fabricated an order for a non-COPY"
            assert not found["paper_positions"], (
                "fabricated a position for a non-COPY"
            )
            assert not found["trade_intents"], (
                "committed capital for an event that was never executed"
            )

            trace = found["trace"]
            assert trace.event_source == "FIXTURE"
            assert trace.outcome_stage != "paper_filled"
            # Stages that never ran carry no duration.
            for stage in ("funding", "execution"):
                assert getattr(trace, f"{stage}_ms") is None, (
                    f"{stage} never ran but recorded a duration"
                )

            async with db_module.async_session_factory() as db:
                decision = (await db.execute(
                    select(Decision).where(Decision.correlation_id == cid)
                )).scalars().first()
            outcome = getattr(decision.outcome, "value", str(decision.outcome))
            assert outcome != "COPY", f"expected a non-COPY outcome, got {outcome}"
        finally:
            await destroy_namespace(namespace)


# ── Fixture isolation ────────────────────────────────────────────────
class TestFixtureIsolation:
    async def test_same_fixture_runs_twice_cleanly(self, monkeypatch):
        """Create, use, destroy, repeat — no residue, no collisions."""
        for run in (1, 2):
            namespace = await create_namespace()
            await _seed_copyable_wallet(namespace)
            try:
                result = await _drive(namespace, monkeypatch, f"repeat{run}")
                assert result["stage"] == "paper_filled", (
                    f"run {run} did not fill: {result['stage']}"
                )
                found = await _records_for(result["correlation_id"])
                assert found["paper_orders"], f"run {run} produced no order"
                assert found["paper_positions"], f"run {run} produced no position"
            finally:
                await destroy_namespace(namespace)

            remaining = await namespace_is_empty(namespace)
            assert all(v == 0 for v in remaining.values()), (
                f"run {run} left residue: {remaining}"
            )

    async def test_two_namespaces_do_not_collide(self, monkeypatch):
        """Concurrent-safe by construction: nothing is shared."""
        a = await create_namespace()
        b = await create_namespace()
        await _seed_copyable_wallet(a)
        await _seed_copyable_wallet(b)
        try:
            assert a.user_id != b.user_id
            assert a.wallet_address != b.wallet_address

            ra = await _drive(a, monkeypatch, "nsA")
            rb = await _drive(b, monkeypatch, "nsB")
            assert ra["correlation_id"] != rb["correlation_id"]

            # Destroying A must not touch B.
            await destroy_namespace(a)
            still = await _records_for(rb["correlation_id"])
            assert still["trace"] is not None, "cleaning A destroyed B's trace"
            assert still["decisions"], "cleaning A destroyed B's decision"
        finally:
            await destroy_namespace(b)

    async def test_cleanup_leaves_nothing_behind(self, monkeypatch):
        namespace = await create_namespace()
        await _seed_copyable_wallet(namespace)
        await _drive(namespace, monkeypatch, "residue")
        await destroy_namespace(namespace)
        remaining = await namespace_is_empty(namespace)
        assert all(v == 0 for v in remaining.values()), remaining


# ── Uniqueness ───────────────────────────────────────────────────────
class TestCorrelationUniqueness:
    async def test_same_signature_two_runs_two_ids(self, ns, monkeypatch):
        signature = ns.signature("replay")
        parsed = StubParsed(
            signature, datetime.now(timezone.utc) - timedelta(seconds=1),
            ns.token_address,
        )
        monkeypatch.setattr(live_mod, "_get_provider", lambda: StubProvider(parsed))

        event = {
            "signature": signature,
            "wallet_address": ns.wallet_address,
            "event_source": "FIXTURE",
        }
        first = await live_mod.handle_wallet_event(dict(event))
        second = await live_mod.handle_wallet_event(dict(event))
        ns.remember(first.get("correlation_id"))
        ns.remember(second.get("correlation_id"))

        assert first["correlation_id"] != second["correlation_id"]

    async def test_two_events_never_share_an_id(self, ns, monkeypatch):
        a = await _drive(ns, monkeypatch, "uniqA")
        b = await _drive(ns, monkeypatch, "uniqB")
        assert a["correlation_id"] != b["correlation_id"]


# ── Clock domains ────────────────────────────────────────────────────
class TestClockDomains:
    async def test_end_to_end_is_monotonic_and_wall_clock_is_separate(
        self, ns, monkeypatch
    ):
        result = await _drive(ns, monkeypatch, "clock")
        trace = (await _records_for(result["correlation_id"]))["trace"]
        assert trace.end_to_end_ms is not None
        assert trace.wall_clock_span_ms is not None
        assert abs(trace.end_to_end_ms - trace.wall_clock_span_ms) < 500

    async def test_unaccounted_uses_the_monotonic_domain(self, ns, monkeypatch):
        result = await _drive(ns, monkeypatch, "clock2")
        trace = (await _records_for(result["correlation_id"]))["trace"]
        independent = sum(
            getattr(trace, f"{s}_ms") or 0.0
            for s in ("fetch", "parse", "decision", "funding", "execution",
                      "persist")
            if getattr(trace, f"{s}_status") in ("COMPLETED", "FAILED")
        )
        assert trace.unaccounted_ms == pytest.approx(
            trace.end_to_end_ms - independent, abs=0.5
        )

    async def test_risk_is_not_double_subtracted(self, ns, monkeypatch):
        result = await _drive(ns, monkeypatch, "clock3")
        trace = (await _records_for(result["correlation_id"]))["trace"]
        if trace.risk_status == "COMBINED_WITH_DECISION":
            assert trace.risk_ms == trace.decision_ms
            everything = sum(
                getattr(trace, f"{s}_ms") or 0.0
                for s in ("fetch", "parse", "decision", "risk", "funding",
                          "execution", "persist")
            )
            assert trace.unaccounted_ms > trace.end_to_end_ms - everything


# ── Trace failure isolation ──────────────────────────────────────────
class TestTraceFailureIsolation:
    async def test_failure_is_loud_but_not_fatal(self, ns, monkeypatch):
        live_mod.TRACE_PERSISTENCE_FAILURES.clear()
        import app.services.observability.trace as trace_mod

        monkeypatch.setattr(
            trace_mod.EventTrace, "to_row",
            lambda self: (_ for _ in ()).throw(RuntimeError("simulated outage")),
        )
        result = await _drive(ns, monkeypatch, "failiso")
        monkeypatch.undo()

        assert result["stage"] not in (None, "error"), (
            f"a tracing failure broke the pipeline: {result.get('error')}"
        )
        assert live_mod.TRACE_PERSISTENCE_FAILURES, "failed silently"
        failure = live_mod.TRACE_PERSISTENCE_FAILURES[-1]
        assert failure["correlation_id"]
        assert failure["failure_stage"] == "trace_persistence"
        assert failure["exception_type"] == "RuntimeError"

    async def test_failure_is_recorded_as_a_system_event(self, ns, monkeypatch):
        live_mod.TRACE_PERSISTENCE_FAILURES.clear()
        import app.services.observability.trace as trace_mod

        monkeypatch.setattr(
            trace_mod.EventTrace, "to_row",
            lambda self: (_ for _ in ()).throw(RuntimeError("boom")),
        )
        await _drive(ns, monkeypatch, "failevent")
        monkeypatch.undo()

        async with db_module.async_session_factory() as db:
            events = list((await db.execute(
                select(SystemEvent).where(
                    SystemEvent.event_type == "TRACE_PERSISTENCE_FAILED"
                ).limit(5)
            )).scalars().all())
        assert events, "no durable record of the trace-persistence failure"


class TestSessionFactoryBinding:
    async def test_trace_persistence_resolves_the_factory_at_call_time(self):
        import inspect
        src = inspect.getsource(live_mod._persist_trace)
        assert "_db.async_session_factory()" in src

    async def test_swapped_factory_is_actually_used(self, ns, monkeypatch):
        used = {"count": 0}
        real = db_module.async_session_factory

        def counting(*a, **kw):
            used["count"] += 1
            return real(*a, **kw)

        monkeypatch.setattr(db_module, "async_session_factory", counting)
        result = await _drive(ns, monkeypatch, "factory")
        monkeypatch.undo()
        assert used["count"] > 0
        assert result["correlation_id"]
