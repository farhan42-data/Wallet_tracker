"""A source SELL closes only that source's positions (P0-11).

`find_open_positions_for_token` selected on `user_id + token_address`.
`PaperPosition` carries `source_wallet_address` — recorded at entry
precisely so a mirrored position knows which wallet it is mirroring —
and the exit path ignored it.

So with two tracked wallets holding the same token, a SELL by wallet A
closed wallet B's mirrored position too. On pump.fun, several tracked
wallets in the same token is the normal case, not the edge case, and the
damage is silent: B's position is marked closed at A's exit price and
B's P&L is attributed to a trade B never made.

Product semantics enforced here: a copy position mirrors ONE source
wallet, so only that wallet's sell may close it. Aggregate-token exits
would make `source_wallet_address` meaningless.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

import app.core.database as db_module
from app.core.config import settings
from app.models.position import PaperPosition
from app.services.execution.paper import find_open_positions_for_token
from app.services.runtime import state as runtime_state
from tests.integration.namespace import (
    create_namespace, destroy_namespace, unique_solana_address,
)
from tests.integration.test_execution_gate import _drive
from tests.integration.test_transaction_identity import _add_wallet

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _kill_switch_open(monkeypatch):
    monkeypatch.setattr(settings, "TRADING_ENABLED", True)


async def _open_position(ns, source_wallet: str, token: str) -> None:
    async with db_module.async_session_factory() as db:
        db.add(PaperPosition(
            user_id=ns.user_id, token_address=token,
            source_wallet_address=source_wallet, is_open=True,
            entry_time=datetime.now(timezone.utc) - timedelta(minutes=5),
            entry_price_sol=0.001, quantity=2000.0, notional_sol=2.0,
        ))
        await db.commit()


async def _open_positions_for(ns, source_wallet: str, token: str) -> int:
    async with db_module.async_session_factory() as db:
        return (await db.execute(
            select(func.count()).select_from(PaperPosition).where(
                PaperPosition.user_id == ns.user_id,
                PaperPosition.source_wallet_address == source_wallet,
                PaperPosition.token_address == token,
                PaperPosition.is_open == True,        # noqa: E712
            )
        )).scalar()


class TestExitIsSourceScoped:
    async def test_lookup_does_not_return_another_sources_position(self):
        ns = await create_namespace()
        wallet_a = ns.wallet_address
        wallet_b = unique_solana_address()
        token = ns.token_address
        await _add_wallet(ns, wallet_a)
        await _add_wallet(ns, wallet_b)
        await _open_position(ns, wallet_a, token)
        await _open_position(ns, wallet_b, token)
        try:
            async with db_module.async_session_factory() as db:
                found = await find_open_positions_for_token(
                    db, ns.user_id, token, source_wallet_address=wallet_a,
                )
            sources = {p.source_wallet_address for p in found}
            assert sources == {wallet_a}, (
                f"a sell by {wallet_a[:8]} would close positions mirroring "
                f"{sources - {wallet_a}}"
            )
        finally:
            await destroy_namespace(ns)

    async def test_a_sell_by_a_leaves_bs_position_open(self, monkeypatch):
        """End to end, through the real pipeline."""
        ns = await create_namespace()
        wallet_a = ns.wallet_address
        wallet_b = unique_solana_address()
        token = ns.token_address
        await _add_wallet(ns, wallet_a)
        await _add_wallet(ns, wallet_b)
        await _open_position(ns, wallet_a, token)
        await _open_position(ns, wallet_b, token)

        async with db_module.async_session_factory() as db:
            st = await runtime_state.get_state(db, ns.user_id)
            st.trading_mode = "PAPER"
            st.is_paused = False
            st.emergency_stop_active = False
            await db.commit()
        try:
            assert await _open_positions_for(ns, wallet_b, token) == 1

            await _drive(ns, monkeypatch, buy=False, tag="scoped-sell")

            assert await _open_positions_for(ns, wallet_b, token) == 1, (
                "wallet A's sell closed wallet B's mirrored position; B's "
                "P&L is now attributed to a trade B never made"
            )
        finally:
            await destroy_namespace(ns)

    async def test_the_selling_wallets_own_position_still_closes(
        self, monkeypatch
    ):
        """Scoping must not break the feature it is scoping."""
        ns = await create_namespace()
        token = ns.token_address
        await _add_wallet(ns, ns.wallet_address)
        await _open_position(ns, ns.wallet_address, token)

        async with db_module.async_session_factory() as db:
            st = await runtime_state.get_state(db, ns.user_id)
            st.trading_mode = "PAPER"
            st.is_paused = False
            st.emergency_stop_active = False
            await db.commit()
        try:
            assert await _open_positions_for(ns, ns.wallet_address, token) == 1
            await _drive(ns, monkeypatch, buy=False, tag="own-sell")
            assert await _open_positions_for(ns, ns.wallet_address, token) == 0, (
                "the source's own sell did not close its mirrored position"
            )
        finally:
            await destroy_namespace(ns)
