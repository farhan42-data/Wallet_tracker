"""Namespace teardown must stay complete as the schema grows.

Every FK from a test-writable table to `users` cascades except one:
`audit_logs`, whose FK is `NO ACTION` because the model describes an
immutable trail with a nullable `user_id` — a record meant to outlive the
actor. That is a deliberate production property, so the test namespace
works with it rather than changing it.

These tests exist because the failure mode is silent until it isn't: no
test writes an audit log today, so a future pipeline test that changes
trading mode would be the first to discover teardown is broken.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import func, select, text

import app.core.database as db_module
from app.models.system import AuditLog
from tests.integration.namespace import (
    create_namespace, destroy_namespace, namespace_is_empty,
)

pytestmark = pytest.mark.asyncio


async def _add_audit_row(ns, action="TRADING_MODE_CHANGED"):
    """Exactly what runtime/state.py writes when trading mode changes."""
    async with db_module.async_session_factory() as db:
        db.add(AuditLog(
            user_id=ns.user_id, action=action,
            entity_type="system_runtime_state", entity_id=str(ns.user_id),
            details={"from": "OFF", "to": "PAPER"},
        ))
        await db.commit()


class TestAuditLogsDoNotBlockTeardown:
    async def test_namespace_destroys_cleanly_with_audit_rows(self):
        """The regression: teardown completes, nothing is left behind."""
        ns = await create_namespace()
        await _add_audit_row(ns)

        async with db_module.async_session_factory() as db:
            before = (await db.execute(
                select(func.count()).select_from(AuditLog)
                .where(AuditLog.user_id == ns.user_id)
            )).scalar()
        assert before == 1, "the fixture did not create an audit row"

        # Must not raise. Before audit cleanup existed this failed with a
        # ForeignKeyViolation on users.
        await destroy_namespace(ns)

        remaining = await namespace_is_empty(ns)
        assert remaining["audit_logs"] == 0, remaining
        assert all(v == 0 for v in remaining.values()), remaining

    async def test_several_audit_rows_are_all_removed(self):
        ns = await create_namespace()
        for action in ("TRADING_MODE_CHANGED", "PAUSED", "EMERGENCY_STOP"):
            await _add_audit_row(ns, action)
        await destroy_namespace(ns)
        assert (await namespace_is_empty(ns))["audit_logs"] == 0

    async def test_teardown_removes_only_this_namespace_audit_rows(self):
        """Cleanup is scoped: another namespace's audit trail survives."""
        keep = await create_namespace()
        drop = await create_namespace()
        await _add_audit_row(keep)
        await _add_audit_row(drop)
        try:
            await destroy_namespace(drop)
            async with db_module.async_session_factory() as db:
                surviving = (await db.execute(
                    select(func.count()).select_from(AuditLog)
                    .where(AuditLog.user_id == keep.user_id)
                )).scalar()
            assert surviving == 1, "destroying one namespace ate another's audit rows"
        finally:
            await destroy_namespace(keep)


class TestTheConstraintIsRealNotAssumed:
    async def test_audit_logs_fk_does_not_cascade(self):
        """Reads the live schema, so the premise cannot silently change.

        If someone later adds ON DELETE CASCADE, this test fails and the
        explicit cleanup above can be reconsidered deliberately rather
        than left as dead code.
        """
        async with db_module.async_session_factory() as db:
            rule = (await db.execute(text(
                "SELECT rc.delete_rule FROM information_schema.table_constraints tc "
                "JOIN information_schema.referential_constraints rc "
                "  ON tc.constraint_name = rc.constraint_name "
                "JOIN information_schema.constraint_column_usage ccu "
                "  ON ccu.constraint_name = tc.constraint_name "
                "WHERE tc.constraint_type = 'FOREIGN KEY' "
                "  AND tc.table_name = 'audit_logs' AND ccu.table_name = 'users'"
            ))).scalar()
        assert rule == "NO ACTION", (
            f"audit_logs -> users delete rule is now {rule!r}. The namespace "
            f"cleans audit rows explicitly because it was NO ACTION."
        )

    async def test_every_other_user_fk_cascades(self):
        """audit_logs is the only exception; prove it, don't assume it."""
        async with db_module.async_session_factory() as db:
            rows = (await db.execute(text(
                "SELECT tc.table_name, rc.delete_rule "
                "FROM information_schema.table_constraints tc "
                "JOIN information_schema.referential_constraints rc "
                "  ON tc.constraint_name = rc.constraint_name "
                "JOIN information_schema.constraint_column_usage ccu "
                "  ON ccu.constraint_name = tc.constraint_name "
                "WHERE tc.constraint_type = 'FOREIGN KEY' "
                "  AND ccu.table_name = 'users'"
            ))).fetchall()

        non_cascading = {t for t, rule in rows if rule != "CASCADE"}
        assert non_cascading == {"audit_logs"}, (
            f"tables referencing users without CASCADE changed: {non_cascading}. "
            f"Namespace teardown deletes the user directly, so any new "
            f"non-cascading FK needs explicit cleanup in namespace.py."
        )
