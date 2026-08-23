"""Every mark-quality value must fit the column that stores it.

THE DEFECT THIS LOCKS OUT, WHICH WAS REAL

`marker.py` names four mark-quality values. One of them,
`UNKNOWN_ROUTER_UNAVAILABLE`, is 26 characters and the column was
`String(24)`. It is also the value written whenever the quote router
cannot be reached, so it was not an edge case — it was the common one.

The failure was worse than losing a single row. The marker writes marks
for every open position in one transaction, so one overlong value rolled
back the marks for ALL of them: with 13 open positions the observed
result was `positions_marked = 0` and `errors = 1` on every cycle, and
`mark_price_sol` / `unrealized_pnl_sol` stayed NULL everywhere. The
dashboard therefore could not show the current state of anything held.

WHY A TEST AND NOT JUST A WIDER COLUMN

Widening the column fixes today's value. It does not stop the next
accurate-but-long constant from being added, and the failure mode is
silent until a specific market condition writes that specific value —
the worst kind of latent defect. This asserts the invariant directly:
whatever `marker.py` can write, the schema can hold.

The check reads the constants out of the module rather than repeating
them, so a new value is covered the moment it is defined.
"""

from __future__ import annotations

import pytest
from sqlalchemy import String

from app.models.position import PaperPosition, UserPosition
from app.services.execution import marker


def _mark_quality_values() -> dict:
    """Every MARK_* constant the marker can persist."""
    return {
        name: value
        for name, value in vars(marker).items()
        if name.startswith("MARK_") and isinstance(value, str)
    }


def _column_width(model) -> int:
    column = model.__table__.c["mark_quality"]
    assert isinstance(column.type, String), (
        f"{model.__name__}.mark_quality is {column.type!r}, not String. "
        f"If it became unbounded Text this test should be deleted, not "
        f"weakened."
    )
    return column.type.length


def test_marker_defines_values_at_all():
    """Guards the guard: a rename must not silently empty this suite."""
    values = _mark_quality_values()
    assert values, (
        "No MARK_* constants found in marker.py. If they were renamed, "
        "update this test — an empty check passes vacuously and would "
        "have let the original defect through."
    )


@pytest.mark.parametrize("model", [PaperPosition, UserPosition])
def test_every_mark_quality_value_fits_the_column(model):
    width = _column_width(model)
    too_long = {
        name: (value, len(value))
        for name, value in _mark_quality_values().items()
        if len(value) > width
    }

    assert not too_long, (
        f"{model.__name__}.mark_quality is String({width}), but these "
        f"values do not fit: {too_long}. Writing one raises "
        f"StringDataRightTruncationError and rolls back the marks for "
        f"EVERY open position in that pass, not just this row. Widen the "
        f"column with a migration — do not shorten the constant to fit, "
        f"the name is the honest description of the condition."
    )


@pytest.mark.parametrize("model", [PaperPosition, UserPosition])
def test_both_position_tables_agree_on_width(model):
    """The two tables store the same vocabulary and must hold it equally.

    They drifted apart once already in spirit: the constant outgrew both
    columns simultaneously and only `paper_positions` had rows to prove
    it. A future widening applied to one table and not the other would
    reproduce the bug on whichever table live trading uses.
    """
    assert _column_width(model) == _column_width(PaperPosition), (
        f"{model.__name__}.mark_quality width differs from "
        f"PaperPosition.mark_quality. Both store values from the same "
        f"set of constants, so a value that fits one must fit the other."
    )
