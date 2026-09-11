"""Historical wallet ingestion (§98 steps 6-15).

Fetches a wallet's transaction history from the blockchain data provider,
persists raw evidence, and records ingestion progress on the wallet record.

Idempotent: re-running skips signatures already stored, so a crash or a
manual re-trigger never duplicates transactions or trades.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional, List, Dict

from sqlalchemy import select, func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.logging import get_logger, safe_error
from app.models.transaction import WalletTransaction, TransactionType
from app.models.wallet import TrackedWallet, WalletStatus
from app.models.system import SystemEvent
from app.services.blockchain.helius_provider import HeliusProvider, SOL_MINT
from app.services.blockchain.providers import ParsedTransaction

logger = get_logger(__name__)


@dataclass
class IngestionResult:
    """Outcome of an ingestion run, including data-quality signals (§57)."""

    wallet_address: str
    fetched: int = 0
    inserted: int = 0
    skipped_duplicates: int = 0
    swaps: int = 0
    failed_transactions: int = 0
    # Provider called it a swap but the wallet's own flows were not a clean
    # 1-in/1-out. Usually means the wallet funded or relayed someone else's
    # trade. Counted so the gap is visible instead of silently dropped.
    ambiguous_swaps: int = 0
    #: True when a cancellation/ownership checkpoint stopped pagination
    #: before the provider was exhausted. The cursor is left intact, so
    #: the next attempt resumes rather than restarting.
    stopped_early: bool = False
    #: The ORIGINAL exception, preserved for the caller's classifier.
    #:
    #: `errors` holds scrubbed TEXT, which is right for display and
    #: useless for classification: the worker used to synthesise
    #: `RuntimeError("Ingestion reported errors: …")` from those strings,
    #: and a ConnectTimeout (RETRYABLE, budget 5) then classified as
    #: UNKNOWN (budget 3) and was labelled UNCLASSIFIED_RuntimeError.
    #: Stringifying an exception destroys its meaning; downstream code
    #: cannot reconstruct it. Never serialised — see `as_dict`.
    failure: Optional[BaseException] = None
    oldest_block_time: Optional[datetime] = None
    newest_block_time: Optional[datetime] = None
    # Resumption bookkeeping (G2 §4).
    resumed_from: Optional[str] = None
    complete: bool = False
    errors: List[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "wallet_address": self.wallet_address,
            "fetched": self.fetched,
            "inserted": self.inserted,
            "skipped_duplicates": self.skipped_duplicates,
            "swaps": self.swaps,
            "failed_transactions": self.failed_transactions,
            "ambiguous_swaps": self.ambiguous_swaps,
            "oldest_block_time": (
                self.oldest_block_time.isoformat() if self.oldest_block_time else None
            ),
            "newest_block_time": (
                self.newest_block_time.isoformat() if self.newest_block_time else None
            ),
            "errors": self.errors,
        }


def _to_transaction_type(value: str) -> TransactionType:
    try:
        return TransactionType(value)
    except ValueError:
        return TransactionType.UNKNOWN


def _row_from_parsed(
    tx: ParsedTransaction, wallet_id: uuid.UUID, wallet_address: str
) -> dict:
    """Map a parsed transaction to a wallet_transactions row."""
    return {
        "id": uuid.uuid4(),
        "wallet_id": wallet_id,
        "wallet_address": wallet_address,
        "signature": tx.signature,
        "slot": tx.slot or 0,
        "block_time": tx.block_time,
        "transaction_type": _to_transaction_type(tx.transaction_type),
        "is_swap": tx.is_swap,
        "token_in_address": tx.token_in_address,
        "token_in_amount": tx.token_in_amount,
        "token_out_address": tx.token_out_address,
        "token_out_amount": tx.token_out_amount,
        "value_sol": tx.value_sol,
        "program_id": tx.program_id,
        "dex": tx.dex,
        "success": tx.success,
        "fee_sol": tx.fee_sol,
        "raw_data": tx.raw_data,
    }


async def ingest_wallet_history(
    db: AsyncSession,
    wallet: TrackedWallet,
    max_transactions: int = 1000,
    provider: Optional[HeliusProvider] = None,
    resume: bool = True,
    should_continue=None,
) -> IngestionResult:
    """Pull and persist a wallet's transaction history.

    Writes are chunked per page so partial progress survives an interruption.

    `should_continue` is an optional async predicate consulted BETWEEN
    pages. It exists so a cancelled or reclaimed ingestion job stops
    promptly instead of paginating for another minute (P0-7). It is a
    RESPONSIVENESS mechanism only — correctness comes from the fenced
    terminal transition, which rejects a stale worker's completion
    whatever this predicate returned. Returning False here stops the
    loop and leaves the cursor where it is, so the next attempt resumes
    from the last durably persisted page.
    """
    result = IngestionResult(wallet_address=wallet.address)
    owns_provider = provider is None
    if provider is None:
        from app.services.blockchain.chains import provider_for

        provider = provider_for()

    # Resume from the last successfully persisted page (G2 §4). Replaying
    # the boundary page is harmless: the unique-signature constraint makes
    # re-inserting it a no-op.
    resume_cursor = None if resume is False else wallet.ingestion_cursor
    result.resumed_from = resume_cursor
    wallet.ingestion_started_at = datetime.now(timezone.utc)
    wallet.last_ingestion_error = None
    exhausted = False

    async def _record_progress(cursor, is_exhausted):
        """COMMIT the page's rows and its cursor together.

        This used to be `await db.flush()`, and the docstring claimed a
        crash lost at most one page. That was FALSE: a flush sends the
        statements but commits nothing, and `ingest_wallet_history`
        contained no commit at all — the whole ingestion lived in one
        transaction that the worker committed at the very end. A real
        process death lost every page, and the checkpoint with them.

        The provider invokes this AFTER the consumer has persisted the
        page (see `iter_wallet_history`), so the page's rows are already
        in this session and commit atomically with the cursor that
        describes them. Committing the cursor first would be worse than
        flushing: it would record progress past rows that were never
        written, and the next attempt would skip them.

        `expire_on_commit=False` on the session factory, so `wallet`
        stays usable after this.
        """
        nonlocal exhausted
        exhausted = is_exhausted
        wallet.ingestion_cursor = cursor
        await db.commit()

    try:
        async for page in provider.iter_wallet_history(
            wallet.address,
            max_transactions=max_transactions,
            start_cursor=resume_cursor,
            on_page=_record_progress,
        ):
            # Cancellation / ownership checkpoint, between pages.
            if should_continue is not None and not await should_continue():
                result.stopped_early = True
                logger.info(
                    "Ingestion stopped at a page boundary",
                    wallet=wallet.address[:12], fetched=result.fetched,
                )
                break

            result.fetched += len(page)

            for tx in page:
                if not tx.success:
                    result.failed_transactions += 1
                if tx.is_swap:
                    result.swaps += 1
                elif (tx.raw_data or {}).get("type") == "SWAP":
                    result.ambiguous_swaps += 1

                bt = tx.block_time
                if bt:
                    if result.oldest_block_time is None or bt < result.oldest_block_time:
                        result.oldest_block_time = bt
                    if result.newest_block_time is None or bt > result.newest_block_time:
                        result.newest_block_time = bt

            rows = [_row_from_parsed(tx, wallet.id, wallet.address) for tx in page]

            # ON CONFLICT DO NOTHING on the unique signature gives idempotency
            # without a read-then-write race.
            stmt = (
                pg_insert(WalletTransaction)
                .values(rows)
                .on_conflict_do_nothing(index_elements=["wallet_id", "signature"])
                .returning(WalletTransaction.id)
            )
            inserted_ids = (await db.execute(stmt)).scalars().all()
            result.inserted += len(inserted_ids)
            result.skipped_duplicates += len(rows) - len(inserted_ids)

            await db.flush()

        # Record progress on the wallet.
        wallet.total_transactions = (await db.execute(
            select(func.count()).select_from(WalletTransaction)
            .where(WalletTransaction.wallet_id == wallet.id)
        )).scalar() or 0
        # Completion is only claimed when pagination genuinely exhausted.
        # Stopping at the max_transactions cap leaves history PARTIAL, and
        # a partial wallet must not become research-eligible.
        wallet.history_complete = bool(exhausted)
        wallet.history_ingested = bool(exhausted)
        result.complete = bool(exhausted)
        wallet.last_ingestion_at = datetime.now(timezone.utc)
        if exhausted:
            wallet.ingestion_completed_at = datetime.now(timezone.utc)
            # Nothing left to resume from.
            wallet.ingestion_cursor = None
        if result.oldest_block_time:
            wallet.oldest_transaction_at = result.oldest_block_time
        if result.newest_block_time:
            wallet.newest_transaction_at = result.newest_block_time

        db.add(SystemEvent(
            event_type="WALLET_INGESTED",
            severity="INFO",
            source="ingestion",
            message=(
                f"Ingested {result.inserted} new transaction(s) for "
                f"{wallet.address[:12]}… ({result.swaps} swaps)"
            ),
            details=result.as_dict(),
        ))
        await db.flush()

    except Exception as e:
        result.errors.append(safe_error(e))
        result.failure = e
        wallet.status = WalletStatus.ERROR
        # Recorded so the UI reports FAILED with a reason rather than an
        # ambiguous "not running". The cursor is deliberately KEPT so the
        # next attempt resumes instead of restarting.
        wallet.last_ingestion_error = safe_error(e)
        wallet.history_complete = False
        wallet.history_ingested = False
        db.add(SystemEvent(
            event_type="WALLET_INGEST_FAILED",
            severity="CRITICAL",
            source="ingestion",
            # PERSISTED and operator-visible through the activity API, so
            # it is outside the structlog scrubber's reach. A provider
            # exception embeds the credentialled request URL.
            message=(
                f"Ingestion failed for {wallet.address[:12]}…: "
                f"{safe_error(e)}"
            ),
            details={"error": safe_error(e)},
        ))
        await db.flush()
        logger.error("Ingestion failed", wallet=wallet.address, error=str(e))
    finally:
        if owns_provider:
            await provider.close()

    return result


async def load_swap_transactions(
    db: AsyncSession, wallet_id: uuid.UUID
) -> List[ParsedTransaction]:
    """Load stored swaps back as ParsedTransaction, oldest first.

    Reconstruction and backtesting both run off persisted evidence rather
    than a live API call, so results are reproducible (§58).
    """
    rows = (await db.execute(
        select(WalletTransaction)
        .where(
            WalletTransaction.wallet_id == wallet_id,
            WalletTransaction.is_swap == True,
            WalletTransaction.success == True,
        )
        .order_by(WalletTransaction.block_time.asc())
    )).scalars().all()

    return [
        ParsedTransaction(
            signature=r.signature,
            slot=r.slot,
            block_time=r.block_time,
            success=r.success,
            fee_sol=r.fee_sol or 0.0,
            transaction_type="SWAP",
            is_swap=True,
            token_in_address=r.token_in_address,
            token_in_amount=r.token_in_amount,
            token_out_address=r.token_out_address,
            token_out_amount=r.token_out_amount,
            value_sol=r.value_sol,
            dex=r.dex,
            program_id=r.program_id,
            raw_data=None,
        )
        for r in rows
    ]
