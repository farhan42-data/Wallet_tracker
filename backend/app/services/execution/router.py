"""Which executor handles an approved intent, and how.

THE ONE PLACE MODE BECOMES BEHAVIOUR.

    OFF     nothing reaches here — `execution_enabled` already stopped it
    PAPER   simulated fill, INLINE, inside the pipeline's transaction
    SHADOW  decision and intent only, no fill of any kind
    LIVE    intent committed APPROVED, executed later by the worker

The asymmetry between PAPER and LIVE is the important part and it is not
an implementation accident. Paper is pure computation — no network, no
key, sub-millisecond — so it belongs inline where the rest of the chain
already is. Live is a quote, a signature, a broadcast and up to ninety
seconds of confirmation polling, and `inbox/runner.py` keeps network
work outside transactions for a documented reason.

So `route_entry` does not "call an executor". It returns a ROUTING
DECISION, and the caller does the one thing that decision names. A
uniform submit-entry interface shared by both executors would read
better and would invite a caller to run a ninety-second network
operation inside TXN B, which is the failure this shape exists to
prevent.

(That interface is named in prose here deliberately, not in call form.
`test_execution_helpers_are_only_called_from_the_gated_path` asserts
that the paper executor's entry and exit methods have exactly one
caller, matching on the shape of a call — so writing one in a comment
would trip a guard that is worth keeping strict.)
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Optional

from app.core.logging import get_logger
from app.services.blockchain.chains import Chain, active_chain
from app.services.execution.network import execution_permitted
from app.services.runtime import state as runtime_state

logger = get_logger(__name__)


def _execution_permitted_for_active_chain() -> tuple:
    """The live-execution gate for whichever chain this deployment trades.

    Keys, balances and the mainnet double-switch are per-chain. A
    Robinhood deployment must be gated by the EVM switches
    (`EXECUTION_EVM_*`), not the Solana ones — reading the Solana gate on
    an EVM deployment would let a Solana `EXECUTION_NETWORK=devnet` decide
    whether real ETH can move, which is the cross-chain confusion the
    separate gates exist to forbid.
    """
    if active_chain() is Chain.ROBINHOOD:
        from app.services.execution.evm_network import evm_execution_permitted

        return evm_execution_permitted()
    return execution_permitted()


# ── Routes. Stable strings: persisted in decision/intent records. ───
ROUTE_PAPER_INLINE = "PAPER_INLINE"
ROUTE_LIVE_DEFERRED = "LIVE_DEFERRED"
ROUTE_NONE = "NO_EXECUTION"


@dataclass
class ExecutionRoute:
    """What the caller should do with an approved intent."""

    route: str
    #: Value written to `trade_intents.execution_mode`. The worker
    #: claims LIVE and nothing else, so this is what makes an intent
    #: reachable by real execution — or permanently not.
    execution_mode: Optional[str] = None
    reasons: List[str] = None                              # type: ignore

    def __post_init__(self):
        if self.reasons is None:
            self.reasons = []

    @property
    def fills_inline(self) -> bool:
        return self.route == ROUTE_PAPER_INLINE

    @property
    def defers_to_worker(self) -> bool:
        return self.route == ROUTE_LIVE_DEFERRED


def route_entry(state) -> ExecutionRoute:
    """Decide how an approved BUY should be executed, from runtime state.

    Takes the already-loaded `SystemRuntimeState` rather than reading it
    again: the caller has it, and re-reading would allow the mode to
    change between the decision and its execution route — the decision
    and the execution must describe the same system.
    """
    mode = state.trading_mode

    if mode == "PAPER":
        return ExecutionRoute(
            route=ROUTE_PAPER_INLINE,
            execution_mode="PAPER",
            reasons=["Trading mode is PAPER: the fill is simulated."],
        )

    if mode == "SHADOW":
        # Unreachable in practice — `portfolio_mutation_allowed` stops
        # the caller earlier — but stated rather than implied, so this
        # function is a total description of the mode space.
        return ExecutionRoute(
            route=ROUTE_NONE,
            execution_mode="SHADOW",
            reasons=[
                "Trading mode is SHADOW: the decision and intent are "
                "recorded, and no fill of any kind is produced."
            ],
        )

    if mode == "LIVE":
        allowed, blocking = _execution_permitted_for_active_chain()
        if not allowed:
            # LIVE selected but the deployment refuses it. The intent is
            # marked so the worker can never claim it — an intent that
            # became executable later, under configuration nobody
            # reviewed, is exactly the accident the double switch exists
            # to prevent.
            return ExecutionRoute(
                route=ROUTE_NONE,
                execution_mode="LIVE_BLOCKED",
                reasons=[
                    "Trading mode is LIVE but real execution is not "
                    "permitted: " + "; ".join(blocking)
                ],
            )
        return ExecutionRoute(
            route=ROUTE_LIVE_DEFERRED,
            execution_mode="LIVE",
            reasons=[
                "Trading mode is LIVE: the intent is committed and "
                "executed by the execution worker, outside this "
                "transaction, because a real swap involves network "
                "calls that must not run inside it."
            ],
        )

    return ExecutionRoute(
        route=ROUTE_NONE,
        execution_mode=None,
        reasons=[f"Trading mode is {mode}: no execution."],
    )


def live_execution_available() -> tuple:
    """Is real execution structurally possible right now?

    Exported so `runtime_state.live_execution_supported()` has exactly
    one thing to call. That function used to `return False`
    unconditionally while three other places asserted the same claim in
    prose; keeping the real answer in one function is what stops them
    drifting again. Chain-aware, so an EVM deployment reports its own
    gate.
    """
    return _execution_permitted_for_active_chain()
