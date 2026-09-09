"""Activity assembly service (ISSUE-04).

Plain functions with plain parameters so they are callable from tests and
workers, not only from an HTTP request. The route is a thin wrapper.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional, List, Dict, Any

from sqlalchemy import select, func
from sqlalchemy.orm import load_only
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.decision import Signal, Decision, RiskEvent
from app.models.position import (
    Execution, TradeIntent, PaperOrder, PaperPosition, UserPosition,
)
from app.models.transaction import WalletTransaction


def _semantics_for(signal, decision, order, position) -> dict:
    """Explicit spot semantics for one event (gate §2, §13).

    A source SELL is a MIRROR EXIT of inventory we already hold — never an
    independent short signal. The API states this rather than leaving the
    reader to infer it from a bare "SELL / PAPER_FILLED" row.
    """
    if signal.side == "BUY":
        return {
            "source_event": "SOURCE_BUY",
            "action": "COPY_ENTRY" if order else "NO_ACTION",
            "action_label": "PAPER BUY" if order else "NO ACTION",
            "exit_reason": None,
            "position_closed": None,
            "is_short": False,
        }

    # SELL
    closed = bool(position and not position.is_open)
    return {
        "source_event": "SOURCE_SELL",
        "action": "MIRROR_EXIT" if order else "NO_ACTION",
        "action_label": "MIRROR EXIT" if order else "NO POSITION HELD",
        "exit_reason": (position.exit_reason or "SOURCE_SOLD") if closed else (
            "SOURCE_SOLD" if order else None
        ),
        "position_closed": closed if order else False,
        # Spot-only: a sell never opens a short. Stated explicitly so the
        # UI cannot imply otherwise.
        "is_short": False,
    }


def _status_for(
    signal: Signal,
    decision: Optional[Decision],
    order: Optional[PaperOrder],
    live=None,
) -> str:
    """The furthest stage this event actually reached.

    Explicit states rather than an inferred success (Rule 4). SELL events
    get exit-specific statuses so they are never mistaken for entries.

    A LIVE fill outranks a paper one and is reported with its own status.
    "PAPER_FILLED" and "LIVE_FILLED" must never be the same word: one
    spent simulated money and one spent real money, and a user scanning
    a feed should not have to check a second column to tell which.
    """
    if signal.side == "SELL":
        if live is not None and not live.is_open:
            return "LIVE_EXIT_FILLED"
        if order is not None:
            return "MIRROR_EXIT_FILLED"
        # We held nothing, so nothing happened — and no short was opened.
        return "NO_POSITION_HELD"

    if live is not None:
        return "LIVE_FILLED"
    if order is not None:
        return "PAPER_FILLED"
    if decision is None:
        return "AWAITING_DECISION"

    outcome = decision.outcome.value if hasattr(decision.outcome, "value") else decision.outcome
    if decision.risk_verdict is not None:
        verdict = (
            decision.risk_verdict.value
            if hasattr(decision.risk_verdict, "value")
            else decision.risk_verdict
        )
        if verdict == "REJECT" and outcome == "COPY":
            return "RISK_REJECTED"
    if outcome == "SKIP":
        return "SKIPPED"
    if outcome == "WATCH":
        return "WATCHING"
    if outcome == "COPY":
        # Decided to copy but no fill exists — say so rather than imply success.
        return "COPY_NOT_FILLED"
    return "UNKNOWN"


# ── Query builders ──────────────────────────────────────────────────
#
# Every statement names the columns the feed actually reads, via
# `load_only`. This is not micro-optimisation: `select(WalletTransaction)`
# pulled the full row including `raw_data`, the complete Helius payload,
# averaging 5 KB per row — 378 KB per page for two fields (`value_sol`
# and `dex`). Measured server-side execution for that query was 0.3 ms
# against 1.5-2.4 s of wall time, so the entire cost was shipping JSONB
# nobody looked at across the link.
#
# `load_only` restricts the SELECT while keeping ORM objects, so the
# assembly code below is unchanged and attribute access still reads
# exactly as it did. It also FAILS LOUDLY: touching an unloaded column
# raises rather than silently returning None, so a future field added to
# the response cannot quietly start reading a column that was never
# fetched. Each list below is therefore a contract with the assembly
# loop, not a guess.


def _decisions_stmt(signal_ids):
    return select(Decision).where(
        Decision.signal_id.in_(signal_ids)
    ).options(load_only(
        Decision.id, Decision.signal_id, Decision.outcome,
        Decision.copy_score, Decision.confidence,
        Decision.wallet_skill_score, Decision.reasons,
        Decision.risk_verdict, Decision.risk_reasons,
        Decision.decision_latency_ms,
        # Sizing audit (migration 0014) — preserved in full.
        Decision.source_value_sol, Decision.available_capital_sol,
        Decision.requested_notional_sol, Decision.approved_notional_sol,
        Decision.binding_constraint, Decision.sizing_method,
        Decision.liquidity_quality, Decision.sizing_detail,
    ))


def _risk_stmt(decision_ids):
    return select(RiskEvent).where(
        RiskEvent.decision_id.in_(decision_ids)
    ).options(load_only(RiskEvent.id, RiskEvent.decision_id))


def _intents_stmt(decision_ids):
    return select(TradeIntent).where(
        TradeIntent.decision_id.in_(decision_ids)
    ).options(load_only(
        TradeIntent.id, TradeIntent.decision_id,
        TradeIntent.state, TradeIntent.amount_sol,
    ))


def _orders_stmt(signatures):
    return select(PaperOrder).where(
        PaperOrder.source_signature.in_(signatures)
    ).options(load_only(
        PaperOrder.id, PaperOrder.source_signature, PaperOrder.position_id,
        PaperOrder.side, PaperOrder.fill_price_sol,
        PaperOrder.observed_price_sol, PaperOrder.quantity,
        PaperOrder.notional_sol, PaperOrder.fees_sol,
        PaperOrder.price_quality,
    ))


def _positions_stmt(position_ids):
    return select(PaperPosition).where(
        PaperPosition.id.in_(position_ids)
    ).options(load_only(
        PaperPosition.id, PaperPosition.is_open,
        PaperPosition.entry_price_sol, PaperPosition.exit_price_sol,
        PaperPosition.realized_pnl_sol, PaperPosition.return_pct,
        PaperPosition.exit_reason, PaperPosition.unrealized_pnl_sol,
        PaperPosition.mark_quality,
    ))


def _live_positions_stmt(signatures):
    """The REAL positions this feed's source events produced.

    The feed used to read `paper_orders` only, so a live copy trade —
    the thing the product exists to do — would have appeared as
    "NO ACTION" beside its source event. `user_positions` is keyed to
    the source observation by (source_wallet_address, source_signature),
    which is the same identity the paper ledger uses, so one feed can
    answer "what did I do about this?" for both.

    Deliberately a SEPARATE block in the response rather than merged
    into `paper_execution`. A reader must never have to guess whether a
    fill was simulated or real.
    """
    return select(UserPosition).where(
        UserPosition.source_signature.in_(signatures),
        UserPosition.is_paper == False,                    # noqa: E712
    ).options(load_only(
        UserPosition.id, UserPosition.source_signature,
        UserPosition.source_wallet_address, UserPosition.is_open,
        UserPosition.state, UserPosition.entry_signature,
        UserPosition.exit_signature, UserPosition.quantity,
        UserPosition.entry_price_sol, UserPosition.notional_sol,
        UserPosition.entry_fees_sol, UserPosition.realized_pnl_sol,
        UserPosition.unrealized_pnl_sol, UserPosition.mark_price_sol,
        UserPosition.mark_quality, UserPosition.exit_reason,
        UserPosition.return_pct, UserPosition.execution_wallet_id,
    ))


def _executions_stmt(position_ids):
    """Attempts, including the ones that produced no position.

    A refused or failed attempt has no position, and those are exactly
    the rows a user needs to see: "the system tried to copy this and
    could not" is a different fact from "the system did not try".
    """
    return select(Execution).where(
        Execution.position_id.in_(position_ids)
    ).options(load_only(
        Execution.id, Execution.position_id, Execution.state,
        Execution.transaction_signature, Execution.success,
        Execution.error_message, Execution.route, Execution.network,
        Execution.executed_amount, Execution.confirmed_at,
    ))


def _txs_stmt(signatures):
    # THE expensive one before this change. Two fields are read;
    # `signature` is the dict key. `raw_data` is never touched.
    return select(WalletTransaction).where(
        WalletTransaction.signature.in_(signatures)
    ).options(load_only(
        WalletTransaction.signature,
        WalletTransaction.value_sol,
        WalletTransaction.dex,
    ))


async def _fetch(session, stmt):
    """Run one statement on the CALLER'S session.

    Takes the session rather than opening its own. The previous version
    opened `async_session_factory()` per call so queries could be
    gathered concurrently; that cost four connections per request and,
    once the statement cache was fixed, was measurably slower than doing
    the same work on one warm connection.

    Using the caller's session also removes a correctness caveat that
    version had to carry: a sibling session sees only COMMITTED data, so
    it would have silently missed uncommitted writes in the caller's
    transaction. Nothing relies on that now.
    """
    return (await session.execute(stmt)).scalars().all()


async def fetch_activity(
    db: AsyncSession,
    limit: int = 100,
    cursor: Optional[str] = None,
    wallet: Optional[str] = None,
    decision: Optional[str] = None,
    side: Optional[str] = None,
    since: Optional[datetime] = None,
) -> dict:
    """Real pipeline activity, newest first.

    Each row is one detected event traced through every stage it reached.
    """
    q = select(Signal).order_by(Signal.detected_at.desc())

    if wallet:
        q = q.where(Signal.wallet_address == wallet)
    if side:
        q = q.where(Signal.side == side.upper())
    if since:
        q = q.where(Signal.detected_at >= since)
    if cursor:
        try:
            q = q.where(Signal.detected_at < datetime.fromisoformat(cursor))
        except ValueError:
            raise ValueError("cursor must be an ISO 8601 timestamp")

    signals = (await db.execute(q.limit(limit))).scalars().all()

    if not signals:
        return {
            "events": [],
            "total_returned": 0,
            "next_cursor": None,
            # Distinguish "nothing happened" from "we failed to look".
            "status": "NO_DATA",
            "message": (
                "No wallet events have been detected yet. Events appear once a "
                "monitored wallet trades, or when a test fixture is injected."
            ),
        }

    signal_ids = [s.id for s in signals]
    signatures = [s.transaction_signature for s in signals]

    # ── Downstream stages: SEQUENTIAL, on the CALLER'S ONE SESSION ──
    #
    # An earlier revision ran these as two `asyncio.gather` waves of
    # three, each query on its own session. That was written when every
    # query cost ~581 ms, because `_is_transaction_pooler` matched on
    # hostname and disabled the statement cache on a SESSION pooler.
    # With that fixed a query costs ~190 ms, and the fan-out was
    # re-measured rather than kept on the strength of the old numbers:
    #
    #   variant      p50       p95      peak connections   (n=20, real DB)
    #   sequential   1942 ms   2449 ms         1
    #   2-way        2294 ms   2692 ms         2
    #   3-way        2576 ms   3398 ms         4
    #
    # Sequential is FASTER, not merely cheaper. Prepared statements are
    # cached per connection, so spreading six queries across four pooled
    # connections makes each one warm its own cache and contend for the
    # link; reusing a single connection hits a warm cache every time.
    # The concurrency was fighting the statement cache it was added to
    # compensate for.
    #
    # Connections are also a SAFETY boundary here, not just a cost.
    # Supabase's session pooler admits 15 clients per tenant; at four
    # connections per request the dashboard's 2-second poll could
    # saturate it and lock the application — and operators — out. That
    # happened. One connection per request makes it structurally
    # impossible for this endpoint to be the cause.
    #
    # Same statements, same `load_only` column sets, same order, same
    # results — only the session count and the waiting changed.
    decisions_rows = await _fetch(db, _decisions_stmt(signal_ids))
    orders_rows = await _fetch(db, _orders_stmt(signatures))
    txs_rows = await _fetch(db, _txs_stmt(signatures))

    decisions = {d.signal_id: d for d in decisions_rows}
    orders = {o.source_signature: o for o in orders_rows}
    # Keyed on the loaded `signature` column, exactly as before.
    txs = {t.signature: t for t in txs_rows}

    decision_ids = [d.id for d in decisions.values()]
    position_ids = [o.position_id for o in orders.values() if o.position_id]

    risk_rows = await _fetch(db, _risk_stmt(decision_ids)) if decision_ids else []
    intent_rows = await _fetch(db, _intents_stmt(decision_ids)) if decision_ids else []
    position_rows = await _fetch(db, _positions_stmt(position_ids)) if position_ids else []

    # ── The REAL ledger, alongside the simulated one ────────────────
    #
    # Two more queries on the same warm connection. Measured cost of an
    # extra statement here is ~190 ms against a page that already takes
    # ~2 s; the alternative is a feed that cannot show a live copy trade
    # at all, which is the one thing this product exists to display.
    live_rows = await _fetch(db, _live_positions_stmt(signatures))
    live_positions = {p.source_signature: p for p in live_rows}
    live_ids = [p.id for p in live_rows]
    execution_rows = (
        await _fetch(db, _executions_stmt(live_ids)) if live_ids else []
    )
    executions = {e.position_id: e for e in execution_rows}

    risk_events: Dict[uuid.UUID, RiskEvent] = {
        r.decision_id: r for r in risk_rows
    }
    # Last-wins on duplicate decision_id, preserving the previous
    # behaviour exactly. A decision may carry more than one intent
    # (entry and exit), and collapsing them is a pre-existing semantic
    # this change deliberately does not alter.
    intents: Dict[uuid.UUID, TradeIntent] = {
        t.decision_id: t for t in intent_rows
    }
    positions = {p.id: p for p in position_rows}

    events: List[Dict[str, Any]] = []
    for s in signals:
        d = decisions.get(s.id)
        r = risk_events.get(d.id) if d else None
        intent = intents.get(d.id) if d else None
        order = orders.get(s.transaction_signature)
        pos = positions.get(order.position_id) if order and order.position_id else None
        tx = txs.get(s.transaction_signature)
        live = live_positions.get(s.transaction_signature)
        execution = executions.get(live.id) if live else None

        outcome = None
        if d is not None:
            outcome = d.outcome.value if hasattr(d.outcome, "value") else d.outcome

        if decision and outcome != decision.upper():
            continue

        risk_verdict = None
        if d is not None and d.risk_verdict is not None:
            risk_verdict = (
                d.risk_verdict.value
                if hasattr(d.risk_verdict, "value")
                else d.risk_verdict
            )

        events.append({
            # Correlation id for tracing a single event across stages (ISSUE-21).
            "event_id": str(s.id),
            "timestamp": s.detected_at.isoformat() if s.detected_at else None,
            "block_time": s.source_block_time.isoformat() if s.source_block_time else None,
            "wallet": s.wallet_address,
            "signature": s.transaction_signature,
            "token": s.token_address,
            "token_symbol": s.token_symbol,
            "side": s.side,

            "source_price_sol": s.source_entry_price_sol,
            "source_quantity": s.source_quantity,
            "entry_deviation_pct": s.entry_deviation_pct,
            "value_sol": tx.value_sol if tx else None,
            "dex": tx.dex if tx else None,

            # Intelligence as of the decision. null means it was not computed,
            # not that the wallet scored zero.
            "wallet_score": d.wallet_skill_score if d else None,
            "copy_score": d.copy_score if d else None,
            "confidence": d.confidence if d else None,

            "decision": outcome,
            "decision_reasons": (d.reasons if d else None),
            "risk_verdict": risk_verdict,
            "risk_reasons": (d.risk_reasons if d else None),
            "risk_event_id": str(r.id) if r else None,

            # ── Sizing (migration 0014) ─────────────────────────────
            #
            # Present on SKIPs too, which is the point: it separates
            # "this wallet did not earn exposure" from "we could not
            # fund it". null means the decision predates the sizing
            # record, or evaluation stopped before sizing ran — never
            # that the size was zero.
            "sizing": {
                "source_value_sol": d.source_value_sol,
                "available_capital_sol": d.available_capital_sol,
                "requested_notional_sol": d.requested_notional_sol,
                "approved_notional_sol": d.approved_notional_sol,
                "binding_constraint": d.binding_constraint,
                "method": d.sizing_method,
                # Whether depth was measured or substituted for. The UI
                # must be able to mark an uncertain size as uncertain.
                "liquidity_quality": d.liquidity_quality,
                "detail": d.sizing_detail,
            } if d and d.sizing_method else None,

            "trade_intent": {
                "id": str(intent.id),
                "state": intent.state.value if hasattr(intent.state, "value") else intent.state,
                "amount_sol": intent.amount_sol,
            } if intent else None,

            "paper_execution": {
                "order_id": str(order.id),
                "side": order.side,
                "fill_price_sol": order.fill_price_sol,
                "observed_price_sol": order.observed_price_sol,
                "quantity": order.quantity,
                "notional_sol": order.notional_sol,
                "fees_sol": order.fees_sol,
                "price_quality": order.price_quality,
            } if order else None,

            "position": {
                "id": str(pos.id),
                "is_open": pos.is_open,
                "entry_price_sol": pos.entry_price_sol,
                "exit_price_sol": pos.exit_price_sol,
                "realized_pnl_sol": pos.realized_pnl_sol,
                "return_pct": pos.return_pct,
                "exit_reason": pos.exit_reason,
                # UNKNOWN, never 0, when there is no reliable mark.
                "unrealized_pnl_sol": pos.unrealized_pnl_sol,
                "mark_quality": pos.mark_quality or "UNKNOWN",
            } if pos else None,

            # Real measured latency from the event's own timestamps.
            "detection_latency_ms": s.detection_latency_ms,
            "decision_latency_ms": d.decision_latency_ms if d else None,

            # ── MY REAL TRADE ───────────────────────────────────────
            #
            # A separate block from `paper_execution`, never merged into
            # it. A reader must never have to work out whether a fill
            # was simulated or real, and a UI that showed one field for
            # both would make that mistake inevitable.
            "live_execution": {
                "position_id": str(live.id),
                "is_open": live.is_open,
                "state": (
                    live.state.value if hasattr(live.state, "value")
                    else live.state
                ),
                "entry_signature": live.entry_signature,
                "exit_signature": live.exit_signature,
                "quantity": live.quantity,
                "entry_price_sol": live.entry_price_sol,
                "notional_sol": live.notional_sol,
                "fees_sol": live.entry_fees_sol,
                "realized_pnl_sol": live.realized_pnl_sol,
                # UNKNOWN, never 0, when there is no reliable mark.
                "unrealized_pnl_sol": live.unrealized_pnl_sol,
                "mark_price_sol": live.mark_price_sol,
                "mark_quality": live.mark_quality or "UNKNOWN",
                "return_pct": live.return_pct,
                "exit_reason": live.exit_reason,
                "network": execution.network if execution else None,
                "route": execution.route if execution else None,
                "error": execution.error_message if execution else None,
            } if live else None,

            **_semantics_for(s, d, order, pos),
            "status": _status_for(s, d, order, live),
        })

    # Names for the mints on this page, applied after the loop so the
    # lookup is ONE call for the whole feed rather than one per row.
    # `Signal.token_symbol` is NULL on every row, so the stored value is
    # only a fallback for anything the resolver could not name.
    from app.services.tokens.metadata import resolve_tokens

    symbols = await resolve_tokens(db, [e.get("token") for e in events])
    for e in events:
        meta = symbols.get(e.get("token")) or {}
        if meta.get("symbol"):
            e["token_symbol"] = meta["symbol"]
        e["token_icon"] = meta.get("icon")

    return {
        "events": events,
        "total_returned": len(events),
        "next_cursor": (
            signals[-1].detected_at.isoformat() if signals else None
        ),
        "status": "OK",
    }


async def fetch_summary(
    db: AsyncSession, user_id: Optional[uuid.UUID] = None,
) -> dict:
    """Counts by stage, for the Live Activity header.

    USER-SCOPED, which it was not. `open_positions` counted every
    `PaperPosition` row in the table regardless of owner, so this header
    reported 13 while the Trading page and the Overview — both correctly
    scoped — reported 11. Two of the rows belong to other user_ids left
    over from earlier testing.

    The disagreement was the visible symptom; the defect is that a
    single-tenant deployment had one query that quietly aggregated
    across tenants. Scoping it makes the three pages agree because they
    are finally counting the same thing, rather than by coincidence.

    `user_id` defaults to the single-tenant user, so the deployment gets
    the right scope without every caller remembering to pass one. It is
    a PARAMETER rather than a constant read inside because tests build
    their data under a namespaced user, and a function that can only
    ever count one hardcoded user cannot be tested against data it
    created — the alternative was leaving it unscoped, which is the bug.
    """
    from app.services.scope import SINGLE_TENANT_USER_ID

    uid = user_id or SINGLE_TENANT_USER_ID
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)

    # Signals carry no `user_id` of their own — they belong to a user
    # through the tracked wallet that produced them, so the scope is a
    # join rather than a column.
    from app.models.wallet import TrackedWallet

    _signals_for_user = (
        select(func.count()).select_from(Signal)
        .join(TrackedWallet, TrackedWallet.id == Signal.wallet_id)
        .where(TrackedWallet.user_id == uid)
    )
    signals_total = (await db.execute(_signals_for_user)).scalar() or 0
    signals_today = (await db.execute(
        _signals_for_user.where(Signal.detected_at >= today)
    )).scalar() or 0
    decisions_total = (await db.execute(
        select(func.count()).select_from(Decision)
        .where(Decision.user_id == uid)
    )).scalar() or 0
    orders_total = (await db.execute(
        select(func.count()).select_from(PaperOrder)
        .where(PaperOrder.user_id == uid)
    )).scalar() or 0
    open_positions = (await db.execute(
        select(func.count()).select_from(PaperPosition)
        .where(PaperPosition.user_id == uid, PaperPosition.is_open == True)
    )).scalar() or 0
    live_open_positions = (await db.execute(
        select(func.count()).select_from(UserPosition)
        .where(UserPosition.user_id == uid, UserPosition.is_open == True)
    )).scalar() or 0

    return {
        "signals_total": signals_total,
        "signals_today": signals_today,
        "decisions_total": decisions_total,
        "paper_orders_total": orders_total,
        # Named for the ledger it counts. The header labelled this
        # "OPEN POSITIONS" with no ledger, next to LIVE/PAPER panels
        # that each report their own — so a reader had no way to know
        # which book the number described.
        "open_positions": open_positions,
        "paper_open_positions": open_positions,
        "live_open_positions": live_open_positions,
        "status": "OK" if signals_total else "NO_DATA",
    }
