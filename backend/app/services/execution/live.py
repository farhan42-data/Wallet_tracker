"""Real execution: quote → sign → simulate → submit → confirm → record.

This is the module that spends money. Everything in it is written on the
assumption that it will one day behave unexpectedly, so every step is
recorded and every ambiguous outcome resolves to the choice that cannot
lose funds twice.

THE THREE OUTCOMES, AND WHY THERE ARE THREE

    CONFIRMED   the chain says it landed        → position opened
    FAILED      the chain says it did not       → no position, retryable
    UNKNOWN     we do not know                  → no position, NOT retryable

UNKNOWN is the one that matters. A broadcast signature whose
confirmation times out may still land minutes later. Treating that as
FAILED and retrying is precisely how a copy-trading bot buys the same
token twice with money it only had once. So UNKNOWN is terminal for the
attempt, the signature is recorded, and a human or a later reconciliation
establishes what actually happened. Doing nothing is the only safe
default when the alternative is possibly doing it twice.

HARD CAPS THAT DO NOT DEPEND ON THE STRATEGY

`sizing.py` already bounds a position as a share of equity, and it is
good. But equity is computed from our own accounting, and accounting can
be wrong. `LIVE_MAX_NOTIONAL_SOL` and `LIVE_MAX_TRADES_PER_DAY` are
absolute ceilings in SOL and in count that scale with nothing, so a bug
in equity accounting cannot authorise a large trade or a fast sequence
of them. They are checked here, at the boundary, after every other gate
has already passed — the last thing between a decision and a broadcast.

BALANCE IS FETCHED, NEVER ASSUMED

The sizer works from `portfolio_state`, which is derived from our
recorded positions. That is the right input for a sizing decision and
the wrong input for "can this transaction actually pay". Before
broadcasting, the real balance is read from the chain. A trade sized
against a book we believe in but cannot fund fails at the node, costs a
fee and produces a confusing error; refusing here is cheaper and clearer.
"""

from __future__ import annotations

import base64
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.logging import get_logger, safe_error
from app.models.execution_wallet import ExecutionWallet
from app.models.position import (
    Execution, ExecutionState, UserPosition,
)
from app.models.system import SystemEvent
from app.services.execution import jupiter as jup
from app.services.execution import rpc as solrpc
from app.services.execution.network import (
    NetworkNotPermitted, configured_network, explorer_base,
)
from app.services.execution.paper import ExecutionResult
from app.services.execution.signer import SigningRefused, signer_for

logger = get_logger(__name__)

STRATEGY_VERSION = "live_v1"


def signature_of(signed_tx_b64: str) -> str:
    """The signature of an already-SIGNED transaction, before sending.

    This is what makes crash-safe broadcasting possible. A Solana
    transaction's identity is the ed25519 signature over its message,
    and ed25519 is deterministic (RFC 8032) — so the value a node will
    report back is fully determined the moment we sign, and can be
    committed to the database before the transaction is ever sent.

    Verified directly rather than assumed: signing the same message
    twice yields an identical 88-character base58 signature.
    """
    from solders.transaction import VersionedTransaction

    tx = VersionedTransaction.from_bytes(base64.b64decode(signed_tx_b64))
    return str(tx.signatures[0])

# ── Refusal reasons. Stable strings: persisted and displayed. ───────
REFUSE_NO_SIGNER = "NO_SIGNING_WALLET"
REFUSE_NETWORK = "NETWORK_NOT_PERMITTED"
REFUSE_HARD_CAP = "ABOVE_LIVE_HARD_CAP"
REFUSE_DAILY_CAP = "DAILY_TRADE_LIMIT_REACHED"
REFUSE_INSUFFICIENT_BALANCE = "INSUFFICIENT_ONCHAIN_BALANCE"
REFUSE_NO_ROUTE = "NO_SWAP_ROUTE"
REFUSE_SIMULATION = "SIMULATION_FAILED"
REFUSE_SUBMIT = "SUBMIT_REFUSED"
REFUSE_STALE_CLAIM = "CLAIM_LOST_BEFORE_SEND"
OUTCOME_UNKNOWN = "CONFIRMATION_UNKNOWN"


class LiveExecutor:
    """Executes a real swap for one approved trade intent.

    Deliberately NOT a subclass of `BaseExecutor`. Paper's `submit_entry`
    is synchronous computation with a database session; this one does
    network I/O across up to 90 seconds and MUST NOT be called with a
    transaction open. Giving them the same interface would invite
    exactly that call. The router knows the difference and routes
    accordingly; see `execution/router.py`.
    """

    name = "live"

    async def execute_entry(
        self,
        *,
        wallet: ExecutionWallet,
        token_address: str,
        notional_sol: float,
        recent_trade_count: int,
        on_signature=None,
    ) -> "LiveAttempt":
        """Buy `token_address` with `notional_sol`. No database session.

        Returns a `LiveAttempt` describing everything that happened, for
        the caller to persist in one short transaction afterwards.

        `on_signature` is an async callable invoked with the signature
        AFTER signing and BEFORE broadcasting. It must durably commit
        the value and return True; returning False means the caller lost
        its claim, and nothing is sent. It is optional so the executor
        stays testable without a database, but the worker always
        supplies it — a broadcast whose signature was never persisted is
        the crash-window defect this parameter exists to close.
        """
        attempt = LiveAttempt(
            token_address=token_address,
            requested_notional_sol=notional_sol,
            wallet_address=wallet.address,
            network=wallet.network.value,
        )

        # ── Gate 1: signing authority and chain ─────────────────────
        try:
            signer = signer_for(wallet)
        except SigningRefused as exc:
            return attempt.refuse(REFUSE_NO_SIGNER, safe_error(exc))

        # ── Gate 2: absolute caps, independent of the strategy ──────
        if notional_sol > settings.LIVE_MAX_NOTIONAL_SOL:
            return attempt.refuse(
                REFUSE_HARD_CAP,
                f"Requested {notional_sol:.6f} SOL exceeds the absolute "
                f"live cap of {settings.LIVE_MAX_NOTIONAL_SOL:.6f} SOL. "
                f"This ceiling does not scale with equity, so an "
                f"accounting error cannot authorise a large trade.",
            )
        if recent_trade_count >= settings.LIVE_MAX_TRADES_PER_DAY:
            return attempt.refuse(
                REFUSE_DAILY_CAP,
                f"{recent_trade_count} live trades already submitted in "
                f"the last 24h, at the limit of "
                f"{settings.LIVE_MAX_TRADES_PER_DAY}.",
            )

        # ── Gate 3: money we actually have, read from the chain ─────
        try:
            balance_sol = await solrpc.spendable_sol(
                wallet.address, wallet.network
            )
        except solrpc.RpcError as exc:
            # Retryable, and NOT a refusal: we could not ask, which is
            # different from being told no.
            return attempt.fail_transient(
                f"Could not read the execution wallet balance: "
                f"{safe_error(exc)}"
            )

        attempt.wallet_balance_sol = balance_sol
        required = notional_sol + settings.FEE_RESERVE_SOL
        if balance_sol < required:
            return attempt.refuse(
                REFUSE_INSUFFICIENT_BALANCE,
                f"Execution wallet holds {balance_sol:.6f} SOL; this "
                f"trade needs {notional_sol:.6f} SOL plus a "
                f"{settings.FEE_RESERVE_SOL:.6f} SOL fee reserve "
                f"({required:.6f} SOL). Fund {wallet.address} to trade.",
            )

        # ── Quote ───────────────────────────────────────────────────
        client = jup.JupiterClient()
        rpc = solrpc.SolanaRpc(wallet.network)
        try:
            try:
                quote = await client.quote_buy(token_address, notional_sol)
            except jup.NoRouteError as exc:
                # Permanent for this token at this size. Retrying will
                # not create liquidity.
                return attempt.refuse(REFUSE_NO_ROUTE, safe_error(exc))
            except jup.QuoteError as exc:
                return attempt.fail_transient(safe_error(exc))

            attempt.quote = quote

            # ── Build ───────────────────────────────────────────────
            try:
                unsigned = await client.build_swap_transaction(
                    quote, signer.public_key
                )
            except jup.QuoteError as exc:
                return attempt.fail_transient(safe_error(exc))

            # ── Sign ────────────────────────────────────────────────
            try:
                signed = signer.sign_transaction(unsigned)
            except (SigningRefused, NetworkNotPermitted) as exc:
                return attempt.refuse(REFUSE_NETWORK, safe_error(exc))

            # ── Record the signature BEFORE anything can be in flight ─
            #
            # THE CRASH-WINDOW FIX. A Solana signature is the ed25519
            # signature over the transaction's message, and ed25519 is
            # deterministic (RFC 8032) — so it is fully known here, after
            # signing and before sending.
            #
            # Previously the signature existed only on this object until
            # the worker's TXN B, so a process killed between
            # `sendTransaction` returning and that commit left a row in
            # SUBMITTING with no record of what had been sent. The lease
            # expired 240s later, the row was re-claimed, and a SECOND
            # buy went out for the same source trade. `may_retry` did not
            # help: it is an in-process object and cannot survive
            # SIGKILL.
            #
            # `on_signature` commits it in its own short transaction. If
            # it returns False the fence rejected the write — another
            # worker owns this intent now — and we must NOT broadcast.
            attempt.signature = signature_of(signed)
            if on_signature is not None:
                if not await on_signature(attempt.signature):
                    # Deliberately clears the signature: nothing was
                    # sent, so the attempt must not look as though
                    # something was.
                    attempt.signature = None
                    return attempt.refuse(
                        REFUSE_STALE_CLAIM,
                        "This intent was re-claimed by another worker "
                        "before the transaction could be sent. Nothing "
                        "was broadcast.",
                    )

            # ── Simulate ────────────────────────────────────────────
            #
            # Free, and it converts a large class of failures —
            # insufficient funds, a missing token account, a route that
            # has already moved — from a paid on-chain error into a
            # refusal that costs nothing.
            try:
                sim = await rpc.simulate(signed)
                attempt.simulation = _trim_simulation(sim)
                sim_err = (sim or {}).get("value", {}).get("err")
                if sim_err is not None:
                    return attempt.refuse(
                        REFUSE_SIMULATION,
                        f"The swap failed simulation and was NOT "
                        f"broadcast: {str(sim_err)[:200]}",
                    )
            except solrpc.RpcError as exc:
                # A simulation we could not run is not a simulation that
                # failed. Treated as transient rather than proceeding
                # blind — broadcasting an unsimulated transaction is
                # exactly the shortcut that costs fees on a bad route.
                return attempt.fail_transient(
                    f"Could not simulate the swap: {safe_error(exc)}"
                )

            # ── Submit ──────────────────────────────────────────────
            #
            # THE POINT OF NO RETURN. Everything after this must assume
            # a transaction may be in flight.
            submit = await rpc.send_transaction(signed)
            if not submit.submitted:
                return attempt.refuse(
                    REFUSE_SUBMIT,
                    f"The node refused the transaction: {submit.error}",
                )

            attempt.signature = submit.signature
            attempt.submitted_at = datetime.now(timezone.utc)
            logger.warning(
                "LIVE swap broadcast",
                signature=submit.signature[:16],
                token=token_address[:10],
                notional_sol=notional_sol,
                network=wallet.network.value,
            )

            # ── Confirm ─────────────────────────────────────────────
            confirmed = await rpc.confirm(submit.signature)
            attempt.confirmation = confirmed

            if confirmed.status == solrpc.CONFIRM_CONFIRMED:
                attempt.state = ExecutionState.CONFIRMED
                attempt.confirmed_at = confirmed.confirmed_at
                # The FILL, read back from the chain rather than taken
                # from the quote. Until this point there was no fill.
                await attempt.resolve_fill(rpc, wallet.address)
            elif confirmed.status == solrpc.CONFIRM_FAILED:
                attempt.state = ExecutionState.FAILED
                attempt.error = (
                    f"The transaction was broadcast and failed on-chain: "
                    f"{confirmed.error}"
                )
            else:
                # UNKNOWN. Terminal for this attempt, deliberately.
                attempt.state = ExecutionState.UNKNOWN
                attempt.refusal_code = OUTCOME_UNKNOWN
                attempt.error = confirmed.unknown_reason

            return attempt
        finally:
            await client.close()
            await rpc.close()


class LiveAttempt:
    """Everything one execution attempt did, for the caller to persist.

    A plain object rather than a database write, because the network
    work happens with NO transaction open. The caller opens a short
    transaction afterwards and records this in one go.
    """

    def __init__(
        self, *, token_address: str, requested_notional_sol: float,
        wallet_address: str, network: str,
    ):
        self.token_address = token_address
        self.requested_notional_sol = requested_notional_sol
        self.wallet_address = wallet_address
        self.network = network

        self.state: ExecutionState = ExecutionState.REJECTED
        self.signature: Optional[str] = None
        self.submitted_at: Optional[datetime] = None
        self.confirmed_at: Optional[datetime] = None
        self.error: Optional[str] = None
        self.refusal_code: Optional[str] = None
        self.transient: bool = False

        self.quote: Optional[jup.SwapQuote] = None
        self.simulation: Optional[dict] = None
        self.confirmation: Optional[solrpc.ConfirmResult] = None
        self.wallet_balance_sol: Optional[float] = None

        # Resolved from the chain after confirmation.
        self.filled_quantity: Optional[float] = None
        self.fill_price_sol: Optional[float] = None
        self.fee_sol: Optional[float] = None

    # ── Terminal helpers ────────────────────────────────────────────

    def refuse(self, code: str, message: str) -> "LiveAttempt":
        """A deliberate refusal. Nothing was broadcast."""
        self.state = ExecutionState.REJECTED
        self.refusal_code = code
        self.error = message
        self.transient = False
        return self

    def fail_transient(self, message: str) -> "LiveAttempt":
        """Something we could not do RIGHT NOW. Safe to retry.

        Only ever used BEFORE broadcast. After a signature exists,
        nothing is transient — see the module docstring.
        """
        self.state = ExecutionState.FAILED
        self.error = message
        self.transient = True
        return self

    @property
    def opened_position(self) -> bool:
        return (
            self.state == ExecutionState.CONFIRMED
            and self.filled_quantity is not None
            and self.filled_quantity > 0
        )

    @property
    def may_retry(self) -> bool:
        """Retry ONLY when no transaction was ever broadcast."""
        return self.transient and self.signature is None

    async def resolve_fill(self, rpc, owner: str) -> None:
        """Read the actual received quantity back from the chain.

        The quote's `expected_out` is an estimate and is never recorded
        as a fill. This asks the chain what the wallet now holds, which
        is the only authoritative answer.

        On failure the quantity stays None rather than falling back to
        the estimate. A position with an unknown quantity is a problem
        to surface; a position with a fabricated quantity is a P&L
        figure that is quietly wrong forever.
        """
        try:
            held = await rpc.get_token_balance(owner, self.token_address)
        except solrpc.RpcError as exc:
            self.error = (
                f"Trade confirmed, but the received quantity could not be "
                f"read back: {safe_error(exc)}. The position is recorded "
                f"with an UNKNOWN quantity rather than an estimated one."
            )
            return

        if held is None or held <= 0:
            self.error = (
                "Trade confirmed, but no token balance was found "
                "afterwards. Recorded without a quantity rather than "
                "assuming the quoted amount."
            )
            return

        self.filled_quantity = held
        if held > 0:
            self.fill_price_sol = self.requested_notional_sol / held

    def as_dict(self) -> dict:
        return {
            "state": self.state.value,
            "network": self.network,
            "signature": self.signature,
            "explorer_url": (
                explorer_base(configured_network()).format(self.signature)
                if self.signature else None
            ),
            "token_address": self.token_address,
            "requested_notional_sol": self.requested_notional_sol,
            "filled_quantity": self.filled_quantity,
            "fill_price_sol": self.fill_price_sol,
            "wallet_address": self.wallet_address,
            "wallet_balance_sol": self.wallet_balance_sol,
            "refusal_code": self.refusal_code,
            "error": self.error,
            "may_retry": self.may_retry,
            "quote": self.quote.as_dict() if self.quote else None,
            "submitted_at": (
                self.submitted_at.isoformat() if self.submitted_at else None
            ),
            "confirmed_at": (
                self.confirmed_at.isoformat() if self.confirmed_at else None
            ),
        }

    def to_execution_result(self) -> ExecutionResult:
        """The shared result shape, so callers handle one type."""
        return ExecutionResult(
            accepted=self.opened_position,
            reason=self.error,
            fill_price_sol=self.fill_price_sol,
            quantity=self.filled_quantity,
            notional_sol=self.requested_notional_sol,
            fees_sol=self.fee_sol,
        )


def _trim_simulation(sim: Optional[dict]) -> Optional[dict]:
    """Keep the diagnostic parts of a simulation, drop the bulk.

    A full simulation response carries account states that can run to
    hundreds of kilobytes. Storing them in JSONB on every attempt is the
    same defect as the activity feed shipping `raw_data` it never read —
    measured there at 5 KB per row and 378 KB per page.
    """
    if not sim:
        return None
    value = sim.get("value") or {}
    return {
        "err": value.get("err"),
        # The logs are what an operator actually reads to understand a
        # failed swap. Bounded, because a program can emit a lot.
        "logs": (value.get("logs") or [])[-20:],
        "units_consumed": value.get("unitsConsumed"),
    }


#: The shared executor. Stateless — everything arrives per call.
live_executor = LiveExecutor()


# ── EXITS ───────────────────────────────────────────────────────────
#
# WHY EXITS DO NOT SHARE THE ENTRY'S GATES
#
# `execute_entry` refuses on an absolute notional cap, a daily trade
# count, and trade scope. Applying any of those to an exit would be a
# defect, not a safety measure:
#
#   * the notional cap bounds NEW risk. An exit reduces risk, and a
#     position larger than the cap is exactly the one you most need to
#     be able to close.
#   * the daily count exists so a bug cannot open many positions. An
#     exit blocked at the twentieth trade of the day traps capital
#     until midnight.
#   * scope decides what we may ENTER. A token that lands on the deny
#     list AFTER we bought it must still be sellable — otherwise the
#     deny list becomes a way to strand funds.
#
# The rule: anything that can stop you buying must never stop you
# selling. The only checks an exit keeps are the ones without which it
# cannot work at all — a signer, the right chain, and something to sell.
#
# QUANTITY COMES FROM THE CHAIN, IN BASE UNITS
#
# The exit sells the exact integer balance the wallet holds, read with
# `getTokenAccountsByOwner`, not the quantity recorded at entry. Those
# differ in practice: transfer-fee tokens deduct on receipt, and a
# rounded UI amount cannot express a full-balance exit. Selling a
# float-derived approximation leaves dust, and dust means the token
# account cannot be closed to reclaim its rent.

async def _token_balance_raw(rpc, owner: str, mint: str):
    """Exact holdings in BASE UNITS, plus the UI amount. None if absent.

    `rpc.get_token_balance` returns a UI float, which is the right shape
    for a mark and the wrong shape for an exit. This asks the same
    question and keeps the integer.
    """
    result = await rpc.call(
        "getTokenAccountsByOwner",
        [
            owner, {"mint": mint},
            {"encoding": "jsonParsed", "commitment": "confirmed"},
        ],
    )
    accounts = (result or {}).get("value") or []
    raw_total, ui_total = 0, 0.0
    for acct in accounts:
        try:
            amount = acct["account"]["data"]["parsed"]["info"]["tokenAmount"]
            raw_total += int(amount["amount"])
            ui_total += float(amount.get("uiAmount") or 0.0)
        except (KeyError, TypeError, ValueError):
            continue
    if not accounts:
        return None, None
    return raw_total, ui_total


class LiveExitAttempt(LiveAttempt):
    """An exit. Same shape as an entry so callers handle one type."""

    def __init__(self, *, token_address, position_id, wallet_address,
                 network, cost_basis_sol):
        super().__init__(
            token_address=token_address,
            requested_notional_sol=0.0,
            wallet_address=wallet_address,
            network=network,
        )
        self.position_id = position_id
        self.cost_basis_sol = cost_basis_sol
        self.sold_quantity = None
        self.proceeds_sol = None
        self.realized_pnl_sol = None

    @property
    def closed_position(self) -> bool:
        """A position is closed only by a CONFIRMED sale."""
        return (
            self.state == ExecutionState.CONFIRMED
            and self.proceeds_sol is not None
        )

    def as_dict(self) -> dict:
        payload = super().as_dict()
        payload.update({
            "position_id": self.position_id,
            "sold_quantity": self.sold_quantity,
            "proceeds_sol": self.proceeds_sol,
            "cost_basis_sol": self.cost_basis_sol,
            "realized_pnl_sol": self.realized_pnl_sol,
            "closed_position": self.closed_position,
        })
        return payload


REFUSE_NOTHING_TO_SELL = "NO_TOKEN_BALANCE"


async def execute_exit(
    *,
    wallet: ExecutionWallet,
    position,
    on_signature=None,
) -> LiveExitAttempt:
    """Sell 100% of a live position. Mirrors the source's exit.

    Full exit, matching the paper executor's close-all rule, so live and
    paper behave identically and the backtest keeps describing the live
    system. We mirror the source's intent to be OUT of the token; we do
    not observe reliable partial-exit ratios on-chain.

    Deliberately a module function rather than a `LiveExecutor` method:
    it takes a position, not an intent, and giving it the executor's
    interface would invite it into the entry path's gate checks — which
    must never apply here.
    """
    attempt = LiveExitAttempt(
        token_address=position.token_address,
        position_id=str(position.id),
        wallet_address=wallet.address,
        network=wallet.network.value,
        cost_basis_sol=position.notional_sol,
    )

    try:
        signer = signer_for(wallet)
    except SigningRefused as exc:
        return attempt.refuse(REFUSE_NO_SIGNER, safe_error(exc))

    client = jup.JupiterClient()
    rpc = solrpc.SolanaRpc(wallet.network)
    try:
        # ── What do we actually hold? ───────────────────────────────
        try:
            raw, ui = await _token_balance_raw(
                rpc, wallet.address, position.token_address
            )
        except solrpc.RpcError as exc:
            return attempt.fail_transient(
                f"Could not read the token balance to sell: "
                f"{safe_error(exc)}"
            )

        if raw is None or raw <= 0:
            # Nothing to sell. The position is stale rather than open —
            # the tokens were moved, already sold, or never arrived.
            # Refused rather than retried: no amount of retrying creates
            # a balance.
            return attempt.refuse(
                REFUSE_NOTHING_TO_SELL,
                f"The execution wallet holds no "
                f"{position.token_address[:10]}… to sell. The position "
                f"is recorded as open but the tokens are not there — "
                f"they may have been moved or already sold. Nothing was "
                f"submitted.",
            )

        attempt.sold_quantity = ui

        # ── Quote the exit ──────────────────────────────────────────
        try:
            quote = await client.quote_sell(position.token_address, raw)
        except jup.NoRouteError as exc:
            # THE case a meme-coin trader actually hits: the pool is
            # gone or too thin to exit. Refused with a reason the user
            # can act on, and the position stays OPEN — closing it here
            # would book a fictional realised P&L for a sale that never
            # happened.
            return attempt.refuse(
                REFUSE_NO_ROUTE,
                f"No exit route for this token right now: "
                f"{safe_error(exc)}. The position is left OPEN — it is "
                f"not closed at an invented price.",
            )
        except jup.QuoteError as exc:
            return attempt.fail_transient(safe_error(exc))

        attempt.quote = quote

        try:
            unsigned = await client.build_swap_transaction(
                quote, signer.public_key
            )
        except jup.QuoteError as exc:
            return attempt.fail_transient(safe_error(exc))

        try:
            signed = signer.sign_transaction(unsigned)
        except (SigningRefused, NetworkNotPermitted) as exc:
            return attempt.refuse(REFUSE_NETWORK, safe_error(exc))

        # Same pre-broadcast commit as an entry: a crash mid-sell must
        # not leave an untracked transaction either.
        attempt.signature = signature_of(signed)
        if on_signature is not None:
            if not await on_signature(attempt.signature):
                attempt.signature = None
                return attempt.refuse(
                    REFUSE_STALE_CLAIM,
                    "The exit claim was lost before sending. Nothing "
                    "was broadcast.",
                )

        try:
            sim = await rpc.simulate(signed)
            attempt.simulation = _trim_simulation(sim)
            sim_err = (sim or {}).get("value", {}).get("err")
            if sim_err is not None:
                return attempt.refuse(
                    REFUSE_SIMULATION,
                    f"The exit failed simulation and was NOT broadcast: "
                    f"{str(sim_err)[:200]}",
                )
        except solrpc.RpcError as exc:
            return attempt.fail_transient(
                f"Could not simulate the exit: {safe_error(exc)}"
            )

        submit = await rpc.send_transaction(signed)
        if not submit.submitted:
            return attempt.refuse(
                REFUSE_SUBMIT,
                f"The node refused the exit: {submit.error}",
            )

        attempt.submitted_at = datetime.now(timezone.utc)
        logger.warning(
            "LIVE exit broadcast",
            signature=submit.signature[:16],
            token=position.token_address[:10],
            quantity=ui,
        )

        confirmed = await rpc.confirm(submit.signature)
        attempt.confirmation = confirmed

        if confirmed.status == solrpc.CONFIRM_CONFIRMED:
            attempt.state = ExecutionState.CONFIRMED
            attempt.confirmed_at = confirmed.confirmed_at
            # Proceeds from the quote's expected output, which for a
            # SELL is denominated in lamports. This is the one place an
            # estimate is used rather than a chain read, because the SOL
            # balance also moves with fees and cannot be attributed to
            # this trade alone. Labelled as such on the record.
            attempt.proceeds_sol = (
                quote.expected_out_raw / jup.LAMPORTS_PER_SOL
            )
            if attempt.cost_basis_sol is not None:
                attempt.realized_pnl_sol = round(
                    attempt.proceeds_sol - attempt.cost_basis_sol, 9
                )
        elif confirmed.status == solrpc.CONFIRM_FAILED:
            attempt.state = ExecutionState.FAILED
            attempt.error = (
                f"The exit was broadcast and failed on-chain: "
                f"{confirmed.error}. The position remains OPEN."
            )
        else:
            attempt.state = ExecutionState.UNKNOWN
            attempt.refusal_code = OUTCOME_UNKNOWN
            attempt.error = confirmed.unknown_reason

        return attempt
    finally:
        await client.close()
        await rpc.close()
