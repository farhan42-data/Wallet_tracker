"""One authoritative answer to "can this event cause execution mutation?"

BLOCKER 0. Two independent switches claim to control execution and they
do not agree:

    .env                     TRADING_MODE=OFF, TRADING_ENABLED=false
    system_runtime_state     trading_mode = 'PAPER'   (what the UI shows)

`execution_enabled()` consults only the DATABASE mode. `TRADING_ENABLED`
is read in exactly one place in the whole application —
`RiskContext.trading_enabled`'s default — and even that is unreachable
from the live path, because `live.py` builds its StrategyContext with a
hardcoded `trading_enabled=True`. So the environment kill switch is
inert: an operator who sets TRADING_ENABLED=false and reads the running
system's own `/api/health/detailed` gets no warning that the database
says PAPER and that paper execution will proceed.

These tests assert DATABASE SIDE EFFECTS across the full matrix, not
return values — a function can report "no_trade" after its callee has
already written the row.

The semantics being enforced (chosen deliberately, see §105 and the
report accompanying this phase):

    TRADING_ENABLED=false  ->  absolute kill switch, no execution-side
                               mutation in ANY database mode.
    database trading_mode  ->  selects the operational mode, and is
                               consulted only once the kill switch allows
                               execution at all.

`TRADING_ENABLED` is deliberately the OUTER gate: it lives in deployment
configuration, cannot be changed by an unauthenticated HTTP route (see
BLOCKER 18), and therefore cannot be cleared by anything that reaches the
API surface.
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select

import app.core.database as db_module
from app.core.config import settings
from app.models.position import PaperPosition
from app.services.runtime import state as runtime_state
from tests.integration.namespace import create_namespace, destroy_namespace
from tests.integration.test_execution_gate import _counts, _drive, _seed

pytestmark = pytest.mark.asyncio

#: Every database mode. LIVE included deliberately: the HTTP route
#: refuses it, but a row can reach that value by migration, manual SQL or
#: a future code path, and the execution boundary must not depend on one
#: route having been the only writer (BLOCKER 0.E).
ALL_DB_MODES = ["OFF", "PAPER", "SHADOW", "LIVE"]


async def _set_mode(ns, mode: str) -> None:
    """Force the database runtime mode, bypassing the HTTP route.

    Deliberately bypasses `set_trading_mode` so the test describes the
    state the ROW can be in, not the states one route permits.
    """
    async with db_module.async_session_factory() as db:
        st = await runtime_state.get_state(db, ns.user_id)
        st.trading_mode = mode
        await db.commit()


class TestEnvKillSwitchIsAbsolute:
    """TRADING_ENABLED=false must stop execution in every database mode."""

    @pytest.mark.parametrize("db_mode", ALL_DB_MODES)
    @pytest.mark.parametrize("buy", [True, False], ids=["BUY", "SELL"])
    async def test_no_execution_mutation_when_env_disabled(
        self, monkeypatch, db_mode, buy
    ):
        monkeypatch.setattr(settings, "TRADING_ENABLED", False)
        ns = await create_namespace()
        # A SELL is only dangerous when there is something to close.
        await _seed(ns, trading_mode=db_mode, with_open_position=not buy)
        await _set_mode(ns, db_mode)
        try:
            before = await _counts(ns)
            result = await _drive(
                ns, monkeypatch, buy=buy, tag=f"env-off-{db_mode.lower()}"
            )
            after = await _counts(ns)

            changed = {
                t: (before[t], after[t]) for t in before if before[t] != after[t]
            }
            assert not changed, (
                f"TRADING_ENABLED=false with database mode {db_mode} and a "
                f"{'BUY' if buy else 'SELL'} mutated execution state: {changed}. "
                f"stage={result.get('stage')}. The environment kill switch "
                f"did not stop execution."
            )
        finally:
            await destroy_namespace(ns)

    async def test_sell_cannot_close_a_position_when_env_disabled(
        self, monkeypatch
    ):
        """The concrete production shape: DB says PAPER, .env says disabled."""
        monkeypatch.setattr(settings, "TRADING_ENABLED", False)
        ns = await create_namespace()
        await _seed(ns, trading_mode="PAPER", with_open_position=True)
        await _set_mode(ns, "PAPER")
        try:
            async with db_module.async_session_factory() as db:
                open_before = (await db.execute(
                    select(func.count()).select_from(PaperPosition).where(
                        PaperPosition.user_id == ns.user_id,
                        PaperPosition.is_open == True,       # noqa: E712
                    )
                )).scalar()
            assert open_before == 1, "fixture has no open position"

            await _drive(ns, monkeypatch, buy=False, tag="envoff-sell")

            async with db_module.async_session_factory() as db:
                open_after = (await db.execute(
                    select(func.count()).select_from(PaperPosition).where(
                        PaperPosition.user_id == ns.user_id,
                        PaperPosition.is_open == True,       # noqa: E712
                    )
                )).scalar()
            assert open_after == 1, (
                "TRADING_ENABLED=false did not prevent a source SELL from "
                "closing a paper position while the database mode was PAPER"
            )
        finally:
            await destroy_namespace(ns)


class TestEnvEnabledStillRespectsDatabaseMode:
    """The kill switch being OPEN must not itself authorise anything."""

    @pytest.mark.parametrize("buy", [True, False], ids=["BUY", "SELL"])
    async def test_db_off_still_blocks_when_env_enabled(self, monkeypatch, buy):
        monkeypatch.setattr(settings, "TRADING_ENABLED", True)
        ns = await create_namespace()
        await _seed(ns, trading_mode="OFF", with_open_position=not buy)
        await _set_mode(ns, "OFF")
        try:
            before = await _counts(ns)
            await _drive(ns, monkeypatch, buy=buy, tag="envon-dboff")
            after = await _counts(ns)
            changed = {
                t: (before[t], after[t]) for t in before if before[t] != after[t]
            }
            assert not changed, (
                f"database mode OFF was overridden by TRADING_ENABLED=true: "
                f"{changed}"
            )
        finally:
            await destroy_namespace(ns)
