"""SignalService (§3, §76-2).

Turns a parsed wallet transaction into a persisted `Signal` row. Every live
BUY produces a signal, so the pipeline is auditable from the first stage
rather than starting at the decision.

Idempotent on the source signature: a replayed event returns the existing
signal instead of creating a second one (§51).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy.exc import IntegrityError

from app.core.logging import get_logger
from app.models.decision import Signal
from app.models.wallet import TrackedWallet
from app.services.blockchain.helius_provider import SOL_MINT

logger = get_logger(__name__)


async def _signal_by_key(db: AsyncSession, key: str) -> Optional[Signal]:
    return (await db.execute(
        select(Signal).where(Signal.idempotency_key == key)
    )).scalar_one_or_none()


def signal_idempotency_key(
    signature: str, side: str, wallet_address: str
) -> str:
    """One signal per (wallet, transaction, side) — the §46 identity.

    The wallet is part of the identity because one chain transaction can
    involve several tracked wallets. Without it, the second wallet's
    signal collided with the first wallet's key and was returned as
    "already exists" — the same attribution loss as the global UNIQUE on
    `wallet_transactions.signature`, one layer down.
    """
    return f"signal:{wallet_address}:{side}:{signature}"


def derive_price_sol(parsed) -> Optional[float]:
    """Source's executed price from its own swap amounts."""
    if not parsed.value_sol:
        return None
    if parsed.token_in_address == SOL_MINT and parsed.token_out_amount:
        return parsed.value_sol / parsed.token_out_amount
    if parsed.token_out_address == SOL_MINT and parsed.token_in_amount:
        return parsed.value_sol / parsed.token_in_amount
    return None


async def create_signal(
    db: AsyncSession,
    *,
    wallet: TrackedWallet,
    parsed,
    side: str,
    token_address: str,
    detected_at: datetime,
    current_price_sol: Optional[float] = None,
    liquidity_sol: Optional[float] = None,
    correlation_id: Optional[str] = None,
) -> Tuple[Optional[Signal], bool]:
    """Persist a Signal. Returns (signal, created)."""
    key = signal_idempotency_key(
        parsed.signature, side, wallet_address=wallet.address
    )

    existing = await _signal_by_key(db, key)
    if existing is not None:
        return existing, False

    source_price = derive_price_sol(parsed)
    if source_price is None:
        # No derivable price means no signal — refusing to invent one (§57).
        return None, False

    quantity = (
        parsed.token_out_amount if parsed.token_in_address == SOL_MINT
        else parsed.token_in_amount
    )

    block_time = parsed.block_time or detected_at
    latency_ms = int((detected_at - block_time).total_seconds() * 1000)

    executable = current_price_sol if current_price_sol is not None else source_price
    deviation = (
        (executable - source_price) / source_price * 100.0
        if source_price else None
    )

    signal = Signal(
        # Canonical id for the processing run (G2-B Gate L).
        correlation_id=correlation_id,
        wallet_id=wallet.id,
        wallet_address=wallet.address,
        transaction_signature=parsed.signature,
        detected_at=detected_at,
        source_block_time=block_time,
        detection_latency_ms=latency_ms,
        token_address=token_address,
        side=side,
        source_entry_price_sol=source_price,
        source_quantity=quantity,
        current_price_usd=None,
        entry_deviation_pct=deviation,
        liquidity_usd=None,
        idempotency_key=key,
        processed=False,
    )
    # The database decides, not the SELECT above.
    #
    # The pre-check is a fast path; two concurrent runs both clear it and
    # the loser used to raise IntegrityError straight out of the pipeline.
    # An exception is not an idempotent outcome — the caller asked whether
    # this signal exists and is entitled to the canonical row. The
    # savepoint keeps the surrounding transaction usable after the
    # conflict, so the caller's other work is not lost.
    try:
        async with db.begin_nested():
            db.add(signal)
            await db.flush()
    except IntegrityError:
        existing = await _signal_by_key(db, key)
        if existing is None:
            # Conflict on something OTHER than the identity key — a real
            # error, not a concurrent duplicate. Never swallowed.
            raise
        return existing, False

    logger.info(
        "Signal created",
        signature=parsed.signature[:16],
        side=side,
        wallet=wallet.address[:12],
    )
    return signal, True
