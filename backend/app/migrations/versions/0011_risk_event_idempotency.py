"""One risk event per decision (Milestone 3 retry safety).

Revision ID: 0011_risk_event_idempotency
Revises: 0010_durable_event_inbox
Create Date: 2026-08-20

`risk_events` was the only downstream table with no idempotency key.
Signals, decisions, trade intents and paper orders all carry one and all
resolve a conflict to the existing row; risk events simply inserted.

That was survivable while nothing retried. Milestone 3 introduces
retries, so it stops being survivable: a second attempt through the
decision path writes a second risk verdict for the same decision, and
the risk record is meant to be the auditable statement of what the
engine decided.

This is not general hardening bolted onto a retry milestone — retrying a
pipeline that can duplicate its own audit record is not a correct retry,
so the fix is inseparable from the feature.

Partial index because `decision_id` is nullable. The model calls this
table "risk engine events: vetoes, limit breaches, alerts", so risk
events NOT tied to a decision are a legitimate future shape and stay
unconstrained. The invariant being enforced is narrower and specific:
one DECISION carries one risk verdict.

PRODUCTION IS NOT CLEAN. A read-only query on 2026-08-20 found **1
decision_id group with two risk events** (two `RISK_APPROVED` rows
written 52 seconds apart on 2026-08-17), out of 59 risk events with 0
NULL decision_ids.

An earlier revision of this docstring claimed "0 decisions have more
than one risk event". That sentence was copied from revision 0009's
pattern and asserted a check that had not been run at the time of
writing — the duplicate query was executed afterwards and returned 1.
The claim was false when written and is corrected here rather than
quietly deleted, because a migration's commentary is repository history
and a false verification claim is worse than no claim.

THIS REVISION THEREFORE CANNOT APPLY TO PRODUCTION AS IT STANDS. The
guard below re-runs the count at upgrade time and refuses. Remediation
is an explicit operator decision — see "RISK EVENT DUPLICATE
REMEDIATION RUNBOOK" in MASTER_STATE.md. This migration deliberately
does not choose which verdict is canonical and deletes nothing.
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011_risk_event_idempotency"
down_revision = "0010_durable_event_inbox"
branch_labels = None
depends_on = None

INDEX_NAME = "uq_risk_events_decision_id"


def upgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text(
        "SELECT 1 FROM pg_indexes WHERE indexname = :n"
    ), {"n": INDEX_NAME}).scalar():
        return

    duplicates = bind.execute(sa.text("""
        SELECT count(*) FROM (
            SELECT decision_id FROM risk_events
             WHERE decision_id IS NOT NULL
             GROUP BY decision_id HAVING count(*) > 1
        ) d
    """)).scalar() or 0
    if duplicates:
        raise RuntimeError(
            f"{duplicates} decision(s) already have more than one risk "
            f"event. Decide which verdict is canonical and remove the "
            f"others before applying this revision."
        )

    op.create_index(
        INDEX_NAME, "risk_events", ["decision_id"], unique=True,
        postgresql_where=sa.text("decision_id IS NOT NULL"),
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(sa.text(
        "SELECT 1 FROM pg_indexes WHERE indexname = :n"
    ), {"n": INDEX_NAME}).scalar():
        op.drop_index(INDEX_NAME, table_name="risk_events")
