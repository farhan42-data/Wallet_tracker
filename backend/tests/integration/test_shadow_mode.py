"""SHADOW is not PAPER (P0-12).

Spec §105:

    PAPER:  real observations, simulated execution
    SHADOW: real decisions and hypothetical executions, no blockchain
            submission

Both routed to `paper_executor`, so SHADOW wrote paper_orders and
paper_positions exactly as PAPER did. Four named modes, three distinct
behaviours — and the one that differed was the one operators would reach
for when they wanted to watch the system decide WITHOUT it keeping a
simulated book.

Enforced semantics:

    OFF     no execution-side mutation at all
    PAPER   decisions AND a simulated portfolio
    SHADOW  decisions, intents, risk events — hypothetical execution,
            so NO paper_orders and NO paper_positions
    LIVE    structurally unavailable until a signer exists

Asserted on DATABASE SIDE EFFECTS. A stage string saying "shadow" while
a paper order sits in the table is exactly the failure this prevents.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

import app.core.database as db_module
from app.core.config import settings
from app.models.decision import Decision, RiskEvent, Signal
from app.models.position import PaperOrder, PaperPosition, TradeIntent
from app.services.runtime import state as runtime_state
from tests.integration.namespace import create_namespace, destroy_namespace
from tests.integration.test_execution_gate import _counts, _drive, _seed

pytestmark = pytest.mark.asyncio

#: What SHADOW may write.
DECISION_TABLES = ("signals", "decisions", "risk_events", "trade_intents")
#: What SHADOW may not.
PORTFOLIO_TABLES = ("paper_orders", "paper_positions")


@pytest.fixture(autouse=True)
def _kill_switch_open(monkeypatch):
    monkeypatch.setattr(settings, "TRADING_ENABLED", True)


async def _set_mode(ns, mode: str) -> None:
    async with db_module.async_session_factory() as db:
        st = await runtime_state.get_state(db, ns.user_id)
        st.trading_mode = mode
        st.is_paused = False
        st.emergency_stop_active = False
        await db.commit()


class TestShadowLeavesThePortfolioAlone:
    async def test_a_buy_writes_no_paper_order_or_position(self, monkeypatch):
        ns = await create_namespace()
        await _seed(ns, trading_mode="SHADOW", with_open_position=False)
        await _set_mode(ns, "SHADOW")
        try:
            before = await _counts(ns)
            result = await _drive(ns, monkeypatch, buy=True, tag="shadow-buy")
            after = await _counts(ns)

            leaked = {
                t: (before[t], after[t])
                for t in PORTFOLIO_TABLES if before[t] != after[t]
            }
            assert not leaked, (
                f"SHADOW mutated the simulated portfolio: {leaked}. "
                f"stage={result.get('stage')}. SHADOW is hypothetical "
                f"execution — it must not keep a book."
            )
        finally:
            await destroy_namespace(ns)

    async def test_a_sell_does_not_close_a_position(self, monkeypatch):
        ns = await create_namespace()
        await _seed(ns, trading_mode="SHADOW", with_open_position=True)
        await _set_mode(ns, "SHADOW")
        try:
            await _drive(ns, monkeypatch, buy=False, tag="shadow-sell")

            async with db_module.async_session_factory() as db:
                still_open = (await db.execute(
                    select(func.count()).select_from(PaperPosition).where(
                        PaperPosition.user_id == ns.user_id,
                        PaperPosition.is_open == True,      # noqa: E712
                    )
                )).scalar()
            assert still_open == 1, (
                "a SHADOW sell closed a paper position — a portfolio "
                "mutation SHADOW is not permitted to make"
            )
        finally:
            await destroy_namespace(ns)


class TestShadowStillProducesDecisions:
    """SHADOW must not become a second OFF."""

    async def test_the_decision_chain_is_still_recorded(self, monkeypatch):
        ns = await create_namespace()
        await _seed(ns, trading_mode="SHADOW", with_open_position=False)
        await _set_mode(ns, "SHADOW")
        try:
            before = await _counts(ns)
            await _drive(ns, monkeypatch, buy=True, tag="shadow-decides")
            after = await _counts(ns)

            grew = [t for t in DECISION_TABLES if after[t] > before[t]]
            assert "signals" in grew and "decisions" in grew, (
                f"SHADOW recorded no decision chain (grew: {grew}); it has "
                f"become indistinguishable from OFF, which defeats its "
                f"purpose as a validation mode"
            )
        finally:
            await destroy_namespace(ns)


class TestPaperIsUnchanged:
    """The mode that IS supposed to keep a book still does."""

    async def test_paper_still_fills_and_opens_a_position(self, monkeypatch):
        ns = await create_namespace()
        await _seed(ns, trading_mode="PAPER", with_open_position=False)
        await _set_mode(ns, "PAPER")
        try:
            before = await _counts(ns)
            await _drive(ns, monkeypatch, buy=True, tag="paper-buy")
            after = await _counts(ns)

            assert after["paper_orders"] > before["paper_orders"], (
                "PAPER stopped simulating execution"
            )
            assert after["paper_positions"] > before["paper_positions"], (
                "PAPER stopped opening simulated positions"
            )
        finally:
            await destroy_namespace(ns)

    async def test_paper_sell_still_closes(self, monkeypatch):
        ns = await create_namespace()
        await _seed(ns, trading_mode="PAPER", with_open_position=True)
        await _set_mode(ns, "PAPER")
        try:
            await _drive(ns, monkeypatch, buy=False, tag="paper-sell")
            async with db_module.async_session_factory() as db:
                still_open = (await db.execute(
                    select(func.count()).select_from(PaperPosition).where(
                        PaperPosition.user_id == ns.user_id,
                        PaperPosition.is_open == True,      # noqa: E712
                    )
                )).scalar()
            assert still_open == 0, "PAPER stopped closing on a source sell"
        finally:
            await destroy_namespace(ns)


class TestTheModesAreActuallyDistinct:
    async def test_shadow_and_paper_differ_in_the_database(self, monkeypatch):
        """The property, stated directly."""
        results = {}
        for mode in ("PAPER", "SHADOW"):
            ns = await create_namespace()
            await _seed(ns, trading_mode=mode, with_open_position=False)
            await _set_mode(ns, mode)
            try:
                before = await _counts(ns)
                await _drive(ns, monkeypatch, buy=True, tag=f"cmp-{mode}")
                after = await _counts(ns)
                results[mode] = {
                    t: after[t] - before[t] for t in PORTFOLIO_TABLES
                }
            finally:
                await destroy_namespace(ns)

        assert results["PAPER"] != results["SHADOW"], (
            f"PAPER and SHADOW produced identical portfolio effects "
            f"({results['PAPER']}); they are the same mode under two names"
        )
        assert all(v == 0 for v in results["SHADOW"].values()), results
