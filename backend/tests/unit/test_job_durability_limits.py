"""P0-7's durability limitation, pinned (Milestone 6 correction).

Add Wallet now genuinely schedules ingestion — that defect is fixed. The
MECHANISM is not durable: `BackgroundTasks` is an in-memory list
Starlette drains after the response, and `jobs._running` is a
process-local dict. If the process dies between the HTTP response and
the task starting, ingestion never runs and nothing durable records that
it was scheduled.

The durable inbox covers LIVE events. It does not cover historical
ingestion, and this test exists so that gap cannot be quietly forgotten.
"""

from __future__ import annotations


def test_job_state_is_process_local():
    """If this fails, job state became durable — revisit the docs.

    Rewrite deliberately rather than deleting: the failure means the
    documented LIMITATION may no longer be true.
    """
    from app.services.worker import jobs

    assert isinstance(getattr(jobs, "_running", None), dict), (
        "job state is no longer a process-local dict; the P0-7 durability "
        "limitation may no longer apply and MASTER_STATE.md must be updated"
    )


def test_background_tasks_are_in_memory_only():
    """Starlette's BackgroundTasks holds a plain list — no persistence."""
    from starlette.background import BackgroundTasks

    tasks = BackgroundTasks()
    tasks.add_task(lambda: None)
    assert isinstance(tasks.tasks, list), (
        "BackgroundTasks changed shape; the durability claim in "
        "MASTER_STATE.md must be re-verified"
    )
