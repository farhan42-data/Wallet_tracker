"""Namespaced test isolation for the shared Supabase database.

The integration suite runs against a real, shared database. Cleaning up by
address, or by deleting a wallet and hoping the cascades reach everything,
is fragile in two distinct ways:

1. **Deletion order.** `paper_orders` references `decisions`,
   `paper_positions` AND `trade_intents`, all `ON DELETE NO ACTION`. So a
   wallet delete cascades into `decisions` and collides with orders that
   nothing has removed yet. Patching that one FK at a time produces a
   sequence that breaks again the moment the pipeline writes a new record
   type.

2. **Shared state.** Deleting "the wallet with this address" can destroy
   another concurrently-running test's fixture.

Both disappear if a test owns a USER. The schema already declares
`ON DELETE CASCADE` from `users` to `tracked_wallets`, `decisions`,
`risk_events`, `trade_intents`, `paper_orders` and `paper_positions`, so
one raw delete removes exactly this test's rows and nothing else.

The delete must be RAW SQL. `session.delete(user)` goes through the ORM,
which — lacking `passive_deletes` on those relationships — tries to null
the children's `user_id` instead of letting Postgres cascade, and fails on
the NOT NULL constraint. Verified empirically before this module was
written.

`pipeline_traces` has no foreign key to anything, so it is cleaned
explicitly by `correlation_id`.

`audit_logs` is the one exception to the cascade. Its FK to `users` is
`NO ACTION`, and deliberately so: the model calls it an "immutable audit
trail" and its `user_id` is nullable, which is the shape of a record
meant to outlive the actor it describes. Deleting a production user who
ever changed trading mode would therefore fail on that constraint — a
real property of the schema, not a test problem, and not something the
test suite should paper over by changing the constraint.

So the namespace removes its OWN audit rows explicitly before deleting
its user. That keeps the production retention semantics intact while
letting a disposable test user be removed completely.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import List, Optional

from sqlalchemy import delete, select, text

import app.core.database as db_module
from app.models.trace import PipelineTrace
from app.models.user import User

# base58, so generated addresses are structurally valid Solana keys.
_B58 = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def unique_solana_address(seed: Optional[bytes] = None) -> str:
    """A base58 address that decodes to exactly 32 bytes.

    Real-shaped so provenance classifies it REAL and the pipeline accepts
    it. Tests mark their wallet `wallet_type="FIXTURE"` so it can never
    enter research regardless.
    """
    raw = seed or (uuid.uuid4().bytes + uuid.uuid4().bytes)
    n = int.from_bytes(raw, "big")
    out = ""
    while n:
        n, rem = divmod(n, 58)
        out = _B58[rem] + out
    for byte in raw:
        if byte:
            break
        out = "1" + out
    return out


@dataclass
class TestNamespace:
    """Everything one test owns, so cleanup can be exact.

    Concurrent runs are safe by construction: two namespaces never share a
    user, a wallet address or a signature, so no test can delete another's
    rows or collide on a unique constraint.
    """

    user_id: uuid.UUID = field(default_factory=uuid.uuid4)
    wallet_address: str = field(default_factory=unique_solana_address)
    token_address: str = field(default_factory=unique_solana_address)
    #: Correlation ids produced by this test, cleaned explicitly because
    #: pipeline_traces has no FK to cascade from.
    correlation_ids: List[str] = field(default_factory=list)

    @property
    def email(self) -> str:
        return f"ns-{self.user_id.hex[:12]}@test.local"

    def signature(self, tag: str = "sig") -> str:
        """A unique source signature scoped to this namespace."""
        return f"{tag}-{self.user_id.hex[:8]}-{uuid.uuid4().hex}"

    def remember(self, correlation_id: Optional[str]) -> None:
        if correlation_id:
            self.correlation_ids.append(correlation_id)


async def create_namespace() -> TestNamespace:
    """Create the owning user. Everything else hangs off it."""
    ns = TestNamespace()
    async with db_module.async_session_factory() as db:
        db.add(User(id=ns.user_id, email=ns.email, is_active=True))
        await db.commit()
    return ns


#: The server's default statement_timeout is tuned for API queries. A
#: namespace teardown is a bulk cascade across a ~940ms link and
#: legitimately takes longer. Raised for the cleanup transactions ONLY —
#: this weakens no constraint and suppresses no error; a genuine failure
#: still raises.
_CLEANUP_STATEMENT_TIMEOUT = "180s"


async def _allow_slow_cleanup(db) -> None:
    await db.execute(
        text(f"SET LOCAL statement_timeout = '{_CLEANUP_STATEMENT_TIMEOUT}'")
    )


async def destroy_namespace(ns: TestNamespace) -> None:
    """Remove exactly this namespace's rows.

    Deliberately NOT wrapped in a try/except: a cleanup failure means the
    shared database is being left dirty, and that must fail loudly rather
    than accumulate into the next run.
    """
    # pipeline_traces has no FK, so cascade cannot reach it.
    if ns.correlation_ids:
        async with db_module.async_session_factory() as db:
            await _allow_slow_cleanup(db)
            await db.execute(
                delete(PipelineTrace).where(
                    PipelineTrace.correlation_id.in_(ns.correlation_ids)
                )
            )
            await db.commit()

    # audit_logs does not cascade (see the module docstring). Only this
    # namespace's own rows are removed, by user_id — production audit
    # retention is untouched.
    from app.models.system import AuditLog

    async with db_module.async_session_factory() as db:
        await _allow_slow_cleanup(db)
        await db.execute(delete(AuditLog).where(AuditLog.user_id == ns.user_id))
        await db.commit()

    # The bulk tables are removed first by their own indexed wallet_id.
    # The user cascade would reach them anyway, but sweeping thousands of
    # rows through a cascade across a ~940ms link exceeds the statement
    # timeout. This is a performance measure, not an ordering fix: the
    # cascade still guarantees correctness for everything else.
    from app.models.transaction import WalletTrade, WalletTransaction
    from app.models.wallet import TrackedWallet

    async with db_module.async_session_factory() as db:
        await _allow_slow_cleanup(db)
        wallet_ids = (await db.execute(
            select(TrackedWallet.id).where(TrackedWallet.user_id == ns.user_id)
        )).scalars().all()
        if wallet_ids:
            await db.execute(
                delete(WalletTrade).where(WalletTrade.wallet_id.in_(wallet_ids))
            )
            await db.execute(
                delete(WalletTransaction).where(
                    WalletTransaction.wallet_id.in_(wallet_ids)
                )
            )
            await db.commit()

    # One raw delete; Postgres applies the declared cascades. ORM delete
    # would try to null the children's user_id and violate NOT NULL.
    async with db_module.async_session_factory() as db:
        await _allow_slow_cleanup(db)
        await db.execute(delete(User).where(User.id == ns.user_id))
        await db.commit()


async def namespace_is_empty(ns: TestNamespace) -> dict:
    """Row counts still owned by this namespace. Should be all zero."""
    from sqlalchemy import func

    from app.models.decision import Decision, RiskEvent, Signal
    from app.models.position import PaperOrder, PaperPosition, TradeIntent
    from app.models.system import AuditLog
    from app.models.wallet import TrackedWallet

    async with db_module.async_session_factory() as db:
        counts = {}
        for label, model, col in (
            ("tracked_wallets", TrackedWallet, TrackedWallet.user_id),
            ("decisions", Decision, Decision.user_id),
            ("risk_events", RiskEvent, RiskEvent.user_id),
            ("trade_intents", TradeIntent, TradeIntent.user_id),
            ("paper_orders", PaperOrder, PaperOrder.user_id),
            ("paper_positions", PaperPosition, PaperPosition.user_id),
        ):
            counts[label] = (await db.execute(
                select(func.count()).select_from(model).where(col == ns.user_id)
            )).scalar() or 0

        counts["audit_logs"] = (await db.execute(
            select(func.count()).select_from(AuditLog)
            .where(AuditLog.user_id == ns.user_id)
        )).scalar() or 0

        counts["signals"] = (await db.execute(
            select(func.count()).select_from(Signal)
            .where(Signal.wallet_address == ns.wallet_address)
        )).scalar() or 0

        if ns.correlation_ids:
            counts["pipeline_traces"] = (await db.execute(
                select(func.count()).select_from(PipelineTrace)
                .where(PipelineTrace.correlation_id.in_(ns.correlation_ids))
            )).scalar() or 0
        else:
            counts["pipeline_traces"] = 0
        return counts
