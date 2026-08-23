"""Shared durable-work semantics. No SQL, no table names (Constraint 1).

Two subsystems now own durable work: the event inbox
(`event_observations`) and historical ingestion (`ingestion_jobs`).
They must mean the same thing by PROCESSING, by "terminal", and by
"claimable" — otherwise there are two durability models and an operator
has to learn both.

What is shared is the SEMANTICS, expressed here as pure data and pure
functions. What is NOT shared is the SQL: each resource writes its own
literal statements against its own table, with its own identity.

That split is deliberate. A generic claim function taking
`table_name="ingestion_jobs"` and interpolating it would hide exactly
the schema differences that matter — an observation is identified by
`(wallet_id, signature)` and an ingestion job by `wallet_id`, they have
different columns, and different transitions are legal for each. A
whitelist makes such a function safe from injection; it does not make it
CORRECT. Correctness here means the reader can see which table a
statement touches without tracing a parameter.

So: one vocabulary, one transition table, one backoff policy — and two
explicit adapters, each with SQL you can read.
"""

from __future__ import annotations

import enum
from typing import FrozenSet, Mapping, Tuple


class WorkState(str, enum.Enum):
    """The lifecycle both subsystems speak.

    `event_observations` uses RECEIVED for the initial state because an
    observation is a thing that HAPPENED to us; `ingestion_jobs` uses
    PENDING because a job is work we DECIDED to do. They are the same
    position in the machine, and `initial_state_for` maps them, so the
    shared transition rules apply to both without either name being
    wrong for its domain.
    """

    #: Durably recorded, never attempted. Inbox spelling.
    RECEIVED = "RECEIVED"
    #: Durably recorded, never attempted. Ingestion spelling.
    PENDING = "PENDING"
    #: Owned by a worker under an unexpired lease.
    PROCESSING = "PROCESSING"
    #: Failed transiently; eligible again at `next_attempt_at`.
    RETRYABLE = "RETRYABLE"
    #: Finished successfully. Terminal.
    COMPLETED = "COMPLETED"
    #: Failed for a reason retrying cannot fix. Terminal.
    FAILED = "FAILED"
    #: Retryable failure that exhausted its attempts. Terminal.
    POISONED = "POISONED"
    #: Deliberately stopped — wallet removed. Terminal, and distinct from
    #: FAILED: nothing went wrong, the work stopped being wanted.
    CANCELLED = "CANCELLED"


#: No transition may leave these.
TERMINAL_STATES: FrozenSet[WorkState] = frozenset({
    WorkState.COMPLETED,
    WorkState.FAILED,
    WorkState.POISONED,
    WorkState.CANCELLED,
})

#: A claim may pick these up (RETRYABLE only once due).
CLAIMABLE_STATES: FrozenSet[WorkState] = frozenset({
    WorkState.RECEIVED,
    WorkState.PENDING,
    WorkState.RETRYABLE,
})

#: The two spellings of "durably recorded, never attempted".
INITIAL_STATES: FrozenSet[WorkState] = frozenset({
    WorkState.RECEIVED,
    WorkState.PENDING,
})

#: Every legal transition. A move not listed here is a bug, and the
#: adapters' SQL predicates are written to make each one unreachable
#: rather than merely discouraged.
ALLOWED_TRANSITIONS: Mapping[WorkState, FrozenSet[WorkState]] = {
    WorkState.RECEIVED: frozenset({WorkState.PROCESSING, WorkState.CANCELLED}),
    WorkState.PENDING: frozenset({WorkState.PROCESSING, WorkState.CANCELLED}),
    WorkState.PROCESSING: frozenset({
        WorkState.COMPLETED, WorkState.RETRYABLE, WorkState.FAILED,
        WorkState.POISONED, WorkState.CANCELLED,
        # Reclaim after lease expiry: PROCESSING -> PROCESSING under a
        # NEW generation. Legal, and the generation is what makes it safe.
        WorkState.PROCESSING,
    }),
    WorkState.RETRYABLE: frozenset({WorkState.PROCESSING, WorkState.CANCELLED}),
    WorkState.COMPLETED: frozenset(),
    WorkState.FAILED: frozenset(),
    WorkState.POISONED: frozenset(),
    WorkState.CANCELLED: frozenset(),
}


def is_terminal(state) -> bool:
    return _coerce(state) in TERMINAL_STATES


def is_claimable(state) -> bool:
    """Ignores `next_attempt_at` — that is the adapter's SQL predicate."""
    return _coerce(state) in CLAIMABLE_STATES


def may_transition(current, target) -> bool:
    """Is this move legal at all? Ownership is checked separately."""
    return _coerce(target) in ALLOWED_TRANSITIONS.get(_coerce(current), frozenset())


def initial_state_for(resource: str) -> WorkState:
    """The starting state each resource uses for the same position."""
    if resource == "ingestion_job":
        return WorkState.PENDING
    if resource == "event_observation":
        return WorkState.RECEIVED
    raise ValueError(f"Unknown durable-work resource {resource!r}")


def _coerce(value) -> WorkState:
    if isinstance(value, WorkState):
        return value
    return WorkState(str(getattr(value, "value", value)))


#: SQL literal for a CHECK constraint, so every durable-work table
#: rejects an unrecognised state. Built from the enum rather than typed
#: twice, because a state added here and forgotten in a migration would
#: be neither claimable nor terminal — an event stranded with nothing
#: detecting it.
def state_check_sql(column: str = "state") -> str:
    values = ", ".join(f"'{s.value}'" for s in WorkState)
    return f"{column} IN ({values})"
