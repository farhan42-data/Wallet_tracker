"""TRADING_MODE=OFF must be a hard execution boundary (Gate H, Blocker 1).

The Gate H experiment is INGESTION ONLY. It must be impossible for a
real external event to mutate execution state while trading is off.

The gate was not central. `can_open_new_trades` was consulted, but the
SELL branch ran BEFORE the check:

    allowed, reasons = can_open_new_trades(st)
    if classification == "SELL":
        await _handle_source_sell(...)   # ran regardless
        return
    if not allowed:                      # BUY only reached here
        ...

So a SELL under OFF still created a Signal and, where an open paper
position existed for the token, inserted a PaperOrder and closed the
position. Eleven open positions exist in production, so this was live.

These tests assert DATABASE SIDE EFFECTS, not return values: a function
can report "no_trade" while its callee has already written a row.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

import app.core.database as db_module
from app.models.decision import Decision, RiskEvent, Signal
from app.models.position import PaperOrder, PaperPosition, TradeIntent
from app.models.transaction import TransactionType, WalletTrade, WalletTransaction
from app.models.wallet import TrackedWallet, WalletMetrics, WalletStatus
from app.services.pipeline import live as live_mod
from app.services.runtime import state as runtime_state
from tests.integration.namespace import create_namespace, destroy_namespace

pytestmark = pytest.mark.asyncio

SOL_MINT = "So11111111111111111111111111111111111111112"


@pytest.fixture(autouse=True)
def _kill_switch_open(monkeypatch):
    """Hold the deployment kill switch OPEN for this module.

    These tests are about the DATABASE `trading_mode` boundary. The
    machine's `.env` carries TRADING_ENABLED=false, and since BLOCKER 0
    that alone blocks execution — so without this fixture every test here
    would pass without ever exercising the mode it claims to test. The
    kill switch dimension is covered by `test_execution_authority.py`.
    """
    from app.core.config import settings

    monkeypatch.setattr(settings, "TRADING_ENABLED", True)

#: Every table that execution may touch. None may change while OFF.
EXECUTION_TABLES = {
    "signals": Signal,
    "decisions": Decision,
    "risk_events": RiskEvent,
    "trade_intents": TradeIntent,
    "paper_orders": PaperOrder,
    "paper_positions": PaperPosition,
}


class StubParsed:
    def __init__(self, signature, when, token, buy=True):
        self.signature = signature
        self.block_time = when
        self.is_swap = True
        self.success = True
        self.transaction_type = "SWAP"
        if buy:
            self.token_in_address, self.token_in_amount = SOL_MINT, 2.0
            self.token_out_address, self.token_out_amount = token, 2000.0
        else:
            self.token_in_address, self.token_in_amount = token, 2000.0
            self.token_out_address, self.token_out_amount = SOL_MINT, 2.4
        self.token_in_symbol = self.token_out_symbol = None
        self.value_sol, self.value_usd = 2.4, None
        self.fee_sol, self.slot, self.dex = 0.000005, 900, "PUMP_AMM"
        self.program_id = self.pool_address = None
        self.instruction_index, self.raw_data = 0, {}


class StubProvider:
    def __init__(self, parsed):
        self._parsed = parsed

    async def get_transaction(self, signature, wallet_address=None):
        return self._parsed

    def _parse_helius_transaction(self, raw, wallet_address):
        return self._parsed


async def _seed(ns, *, trading_mode, with_open_position):
    """A scorable wallet, optionally already holding a paper position."""
    async with db_module.async_session_factory() as db:
        wallet = TrackedWallet(
            user_id=ns.user_id, address=ns.wallet_address, label="gate-fixture",
            status=WalletStatus.MONITORING, wallet_type="FIXTURE",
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
                signature=ns.signature("seed"), slot=200 + i,
                block_time=now - timedelta(minutes=20 - i),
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
                entry_signature=ns.signature("hist"), entry_time=e,
                entry_amount=1000.0, entry_value_sol=1.0, entry_price_sol=0.001,
                exit_time=e + timedelta(hours=3),
                exit_price_sol=0.001 * (1 + ret / 100),
                exit_value_sol=1.0 * (1 + ret / 100), return_pct=ret,
                realized_pnl_sol=ret / 100, hold_duration_seconds=10800,
                liquidity_at_entry=300.0, is_open=False,
            ))

        if with_open_position:
            # The condition that makes the SELL path dangerous.
            db.add(PaperPosition(
                user_id=ns.user_id, token_address=ns.token_address,
                source_wallet_address=ns.wallet_address, is_open=True,
                entry_time=now - timedelta(minutes=5),
                entry_price_sol=0.001, quantity=2000.0, notional_sol=2.0,
            ))

        st = await runtime_state.get_state(db, ns.user_id)
        st.trading_mode = trading_mode
        st.is_paused = False
        st.emergency_stop_active = False
        await db.commit()


async def _counts(ns):
    async with db_module.async_session_factory() as db:
        out = {}
        for name, model in EXECUTION_TABLES.items():
            if name == "signals":
                stmt = select(func.count()).select_from(model).where(
                    model.wallet_address == ns.wallet_address)
            else:
                stmt = select(func.count()).select_from(model).where(
                    model.user_id == ns.user_id)
            out[name] = (await db.execute(stmt)).scalar() or 0
        return out


async def _drive(ns, monkeypatch, *, buy: bool, tag: str):
    signature = ns.signature(tag)
    parsed = StubParsed(signature, datetime.now(timezone.utc) - timedelta(seconds=1),
                        ns.token_address, buy=buy)
    monkeypatch.setattr(live_mod, "_get_provider", lambda: StubProvider(parsed))
    result = await live_mod.handle_wallet_event({
        "signature": signature,
        "wallet_address": ns.wallet_address,
        "event_source": "FIXTURE",
    })
    ns.remember(result.get("correlation_id"))
    return result


class TestOffBlocksEveryExecutionWrite:
    """The invariant: OFF means no execution-side row changes. Ever."""

    @pytest.mark.parametrize("buy", [True, False], ids=["BUY", "SELL"])
    @pytest.mark.parametrize("mode", ["OFF"])
    async def test_no_execution_table_changes(self, monkeypatch, buy, mode):
        ns = await create_namespace()
        await _seed(ns, trading_mode=mode, with_open_position=not buy)
        try:
            before = await _counts(ns)
            result = await _drive(ns, monkeypatch, buy=buy,
                                  tag="off" + ("buy" if buy else "sell"))
            after = await _counts(ns)

            changed = {t: (before[t], after[t])
                       for t in before if before[t] != after[t]}
            assert not changed, (
                f"TRADING_MODE={mode} with a "
                f"{'BUY' if buy else 'SELL'} mutated execution state: {changed}. "
                f"stage={result.get('stage')}"
            )
        finally:
            await destroy_namespace(ns)

    async def test_sell_with_an_open_position_writes_nothing(self, monkeypatch):
        """The exact reproduction: 11 such positions exist in production."""
        ns = await create_namespace()
        await _seed(ns, trading_mode="OFF", with_open_position=True)
        try:
            before = await _counts(ns)
            assert before["paper_positions"] == 1, "fixture has no open position"

            await _drive(ns, monkeypatch, buy=False, tag="sellopen")
            after = await _counts(ns)

            assert after["paper_orders"] == before["paper_orders"], (
                "a SELL under OFF inserted a paper order"
            )
            assert after["signals"] == before["signals"], (
                "a SELL under OFF created a signal"
            )

            async with db_module.async_session_factory() as db:
                still_open = (await db.execute(
                    select(func.count()).select_from(PaperPosition).where(
                        PaperPosition.user_id == ns.user_id,
                        PaperPosition.is_open == True,        # noqa: E712
                    )
                )).scalar()
            assert still_open == 1, "a SELL under OFF closed a paper position"
        finally:
            await destroy_namespace(ns)

    async def test_raw_observation_persistence_still_happens(self, monkeypatch):
        """OFF blocks execution, not observation — Gate H needs the trace."""
        ns = await create_namespace()
        await _seed(ns, trading_mode="OFF", with_open_position=False)
        try:
            result = await _drive(ns, monkeypatch, buy=True, tag="obs")
            assert result["correlation_id"]

            async with db_module.async_session_factory() as db:
                from app.models.trace import PipelineTrace

                trace = (await db.execute(
                    select(PipelineTrace).where(
                        PipelineTrace.correlation_id == result["correlation_id"])
                )).scalar_one_or_none()
                txn = (await db.execute(
                    select(func.count()).select_from(WalletTransaction).where(
                        WalletTransaction.signature == result["signature"])
                )).scalar()

            assert trace is not None, "no trace persisted — Gate H needs one"
            assert txn == 1, "raw evidence was not persisted"
        finally:
            await destroy_namespace(ns)


class TestTheGateIsCentralNotPerBranch:
    """No classification may route around the boundary."""

    async def test_emergency_stop_still_blocks_opening(self, monkeypatch):
        """Documented product behaviour, unchanged by the Gate H fix.

        Emergency stop blocks OPENING via `can_open_new_trades`. Whether it
        should also block an EXIT is an open risk-policy question — an exit
        reduces risk, and trapping a position during an emergency may be
        worse than closing it. An earlier revision of the execution gate
        blocked exits too; that was a policy decision made while fixing a
        safety bug, and it was withdrawn. This test records the behaviour
        that actually ships.
        """
        ns = await create_namespace()
        await _seed(ns, trading_mode="PAPER", with_open_position=False)
        async with db_module.async_session_factory() as db:
            st = await runtime_state.get_state(db, ns.user_id)
            st.emergency_stop_active = True
            await db.commit()
        try:
            before = await _counts(ns)
            result = await _drive(ns, monkeypatch, buy=True, tag="estop")
            after = await _counts(ns)

            assert result["stage"] == "no_trade"
            assert after["paper_orders"] == before["paper_orders"]
            assert after["trade_intents"] == before["trade_intents"]
            assert after["decisions"] == before["decisions"], (
                "emergency stop allowed a decision to be persisted"
            )
        finally:
            await destroy_namespace(ns)

    async def test_off_is_absolute_regardless_of_other_flags(
        self, monkeypatch
    ):
        """Gate H's invariant: OFF blocks BUY and SELL, always."""
        for buy in (True, False):
            ns = await create_namespace()
            await _seed(ns, trading_mode="OFF", with_open_position=not buy)
            try:
                before = await _counts(ns)
                result = await _drive(ns, monkeypatch, buy=buy, tag="abs")
                assert result["stage"] == "no_execution"
                assert await _counts(ns) == before
            finally:
                await destroy_namespace(ns)

    async def test_an_unknown_classification_writes_nothing(self, monkeypatch):
        """A transfer is not a swap; it must not reach execution."""
        ns = await create_namespace()
        await _seed(ns, trading_mode="OFF", with_open_position=False)
        try:
            before = await _counts(ns)

            class NotASwap(StubParsed):
                def __init__(self, *a, **k):
                    super().__init__(*a, **k)
                    self.is_swap = False
                    self.transaction_type = "TRANSFER"

            signature = ns.signature("transfer")
            parsed = NotASwap(signature, datetime.now(timezone.utc),
                              ns.token_address)
            monkeypatch.setattr(live_mod, "_get_provider",
                                lambda: StubProvider(parsed))
            await live_mod.handle_wallet_event({
                "signature": signature, "wallet_address": ns.wallet_address,
                "event_source": "FIXTURE",
            })

            assert await _counts(ns) == before
        finally:
            await destroy_namespace(ns)

    async def test_a_duplicate_event_writes_nothing_extra(self, monkeypatch):
        ns = await create_namespace()
        await _seed(ns, trading_mode="OFF", with_open_position=False)
        try:
            signature = ns.signature("dup")
            parsed = StubParsed(signature, datetime.now(timezone.utc),
                                ns.token_address, buy=True)
            monkeypatch.setattr(live_mod, "_get_provider",
                                lambda: StubProvider(parsed))
            event = {"signature": signature, "wallet_address": ns.wallet_address,
                     "event_source": "FIXTURE"}

            first = await live_mod.handle_wallet_event(dict(event))
            ns.remember(first.get("correlation_id"))
            mid = await _counts(ns)

            second = await live_mod.handle_wallet_event(dict(event))
            ns.remember(second.get("correlation_id"))

            assert second["stage"] == "duplicate"
            assert await _counts(ns) == mid
        finally:
            await destroy_namespace(ns)

    @pytest.mark.parametrize("source", ["FIXTURE", "INJECTED"])
    async def test_provenance_does_not_change_the_gate(
        self, monkeypatch, source
    ):
        """A REAL_EXTERNAL event gets no execution privileges either.

        Provenance decides what an event IS, never what it may DO.
        """
        ns = await create_namespace()
        await _seed(ns, trading_mode="OFF", with_open_position=True)
        try:
            before = await _counts(ns)
            signature = ns.signature("prov")
            parsed = StubParsed(signature, datetime.now(timezone.utc),
                                ns.token_address, buy=False)
            monkeypatch.setattr(live_mod, "_get_provider",
                                lambda: StubProvider(parsed))
            result = await live_mod.handle_wallet_event({
                "signature": signature, "wallet_address": ns.wallet_address,
                "event_source": source,
            })
            ns.remember(result.get("correlation_id"))

            assert await _counts(ns) == before
        finally:
            await destroy_namespace(ns)

    async def test_a_genuine_capability_event_is_also_gated(self, monkeypatch):
        """The strongest case: a real ingestion-boundary event under OFF."""
        from app.services.blockchain.listener import (
            PROVENANCE_KEY, _REAL_EXTERNAL_CAPABILITY,
        )

        ns = await create_namespace()
        await _seed(ns, trading_mode="OFF", with_open_position=True)
        try:
            before = await _counts(ns)
            signature = ns.signature("realext")
            parsed = StubParsed(signature, datetime.now(timezone.utc),
                                ns.token_address, buy=False)
            monkeypatch.setattr(live_mod, "_get_provider",
                                lambda: StubProvider(parsed))

            result = await live_mod.handle_wallet_event({
                "signature": signature, "wallet_address": ns.wallet_address,
                PROVENANCE_KEY: _REAL_EXTERNAL_CAPABILITY,
            })
            ns.remember(result.get("correlation_id"))

            assert result["stage"] == "no_execution"
            assert await _counts(ns) == before, (
                "a REAL_EXTERNAL event mutated execution state under OFF"
            )

            # ...and it is still recorded as real external observation.
            async with db_module.async_session_factory() as db:
                from app.models.trace import PipelineTrace

                trace = (await db.execute(
                    select(PipelineTrace).where(
                        PipelineTrace.correlation_id == result["correlation_id"])
                )).scalar_one()
            assert trace.event_source == "REAL_EXTERNAL"
        finally:
            await destroy_namespace(ns)


class TestNoAlternateRouteToExecution:
    def test_the_gate_precedes_every_branch(self):
        """Structural: no classification is handled before the check."""
        import inspect

        source = inspect.getsource(live_mod._handle_wallet_event_inner)
        gate = source.index("execution_enabled(st)")
        for later in ('classification == "SELL"', "_handle_source_buy",
                      "_handle_source_sell"):
            assert source.index(later) > gate, (
                f"{later!r} is reachable before the execution gate"
            )

    def test_execution_helpers_are_only_called_from_the_gated_path(self):
        """submit_entry/submit_exit must have no other CALLER.

        Matched on the form of a CALL — `<something>.submit_entry(` —
        rather than on the bare identifier appearing anywhere.

        The identifier version was a vocabulary match: it failed on any
        module that so much as NAMED these methods in a comment, which
        `execution/live.py` and `execution/router.py` legitimately do
        when explaining why live execution deliberately does NOT share
        paper's interface. A guard that fires on documentation trains
        people to weaken it.

        The guarantee is unchanged and is still strict: a real call from
        anywhere but the gated pipeline fails this test.
        """
        import re
        import subprocess

        out = subprocess.run(
            ["grep", "-rn", r"\.submit_entry(\|\.submit_exit(", "app/"],
            capture_output=True, text=True,
        ).stdout

        call_form = re.compile(r"\.\s*submit_(entry|exit)\s*\(")
        callers = [
            line for line in out.splitlines()
            # The executor's own internal delegation (LiveExecutor's
            # disabled submit_exit calls submit_entry) is not an
            # external route to execution.
            if "app/services/execution/paper.py" not in line
            and call_form.search(line)
        ]

        assert callers, (
            "no execution call sites were found at all — the pattern has "
            "probably stopped matching, which would make this guard "
            "silently vacuous"
        )
        for line in callers:
            assert "pipeline/live.py" in line, (
                f"an execution helper is called outside the gated "
                f"pipeline: {line}"
            )
