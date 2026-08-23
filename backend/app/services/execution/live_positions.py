"""Finding and closing REAL positions. The mirror of paper's helpers.

`paper.py` owns `find_open_positions_for_token` and `submit_exit` for
`PaperPosition`. This module is the exact counterpart for
`UserPosition`, and it exists as a separate module rather than as more
functions in `paper.py` because that file's name is a promise: nothing
in it touches real money.

THE DEFECT THIS CLOSES

Before this, `pipeline/live.py`'s SELL branch called
`paper_executor.submit_exit` unconditionally, and
`find_open_positions_for_token` queried `PaperPosition` only. Nothing
anywhere set `UserPosition.is_open = False` or wrote
`UserPosition.exit_signature`. In LIVE mode a source sell closed a
*paper* position while the real tokens stayed in the delegated wallet
forever — the system could buy and could never sell. `activity`'s
`LIVE_EXIT_FILLED` status was structurally unreachable.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger
from app.models.position import ExecutionState, UserPosition

logger = get_logger(__name__)

EXIT_MIRROR_SOURCE = "MIRROR_SOURCE"


async def find_open_live_positions_for_token(
    db: AsyncSession,
    user_id: uuid.UUID,
    token_address: str,
    *,
    source_wallet_address: str,
) -> List[UserPosition]:
    """Open REAL positions mirroring ONE source wallet in a token.

    `source_wallet_address` is keyword-only and required, exactly as in
    the paper equivalent and for the same reason: a mirrored position
    copies ONE source, so another tracked wallet selling the same token
    is not this position's exit signal. Making it required means no
    call site can reintroduce token-wide exits by omission.
    """
    return list((await db.execute(
        select(UserPosition).where(
            UserPosition.user_id == user_id,
            UserPosition.token_address == token_address,
            UserPosition.source_wallet_address == source_wallet_address,
            UserPosition.is_open == True,                   # noqa: E712
            UserPosition.is_paper == False,                 # noqa: E712
        ).order_by(UserPosition.entry_time)
    )).scalars().all())


async def close_live_position(
    db: AsyncSession,
    position: UserPosition,
    attempt,
    *,
    exit_reason: str = EXIT_MIRROR_SOURCE,
) -> bool:
    """Record a CONFIRMED sale. Returns False if it did not close.

    Only a confirmed sale closes a position. A failed, refused or
    UNKNOWN exit leaves `is_open` True — deliberately, because the
    tokens are still there. Marking a position closed on an unconfirmed
    sale would book a realised P&L for money that never arrived and
    would hide a holding from every later exit attempt.
    """
    if not attempt.closed_position:
        return False

    now = datetime.now(timezone.utc)
    position.is_open = False
    position.state = ExecutionState.CONFIRMED
    position.exit_signature = attempt.signature
    position.exit_time = attempt.confirmed_at or now
    position.exit_amount = attempt.sold_quantity
    position.exit_value_sol = attempt.proceeds_sol
    position.exit_reason = exit_reason
    position.realized_pnl_sol = attempt.realized_pnl_sol or 0.0
    position.realized_pnl_sol_total = attempt.realized_pnl_sol

    if position.quantity:
        position.exit_price_sol = (
            (attempt.proceeds_sol / position.quantity)
            if attempt.proceeds_sol else None
        )
    if position.notional_sol:
        position.return_pct = round(
            (attempt.realized_pnl_sol or 0.0) / position.notional_sol * 100.0,
            4,
        )
    if position.entry_time:
        position.hold_duration_seconds = int(
            (position.exit_time - position.entry_time).total_seconds()
        )

    # Once closed, an unrealised mark is meaningless — the same rule the
    # paper executor applies.
    position.unrealized_pnl_sol = None
    position.mark_price_sol = None
    position.mark_quality = None

    await db.flush()
    logger.warning(
        "LIVE position closed",
        position=str(position.id),
        token=position.token_address[:10],
        realized_pnl_sol=attempt.realized_pnl_sol,
    )
    return True
