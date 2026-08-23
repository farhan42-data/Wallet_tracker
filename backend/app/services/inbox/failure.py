"""Failure classification and retry policy (Milestone 3).

The categories come from the exception paths that actually exist in this
repository, not from a general taxonomy:

  `helius_provider.get_wallet_transactions` raises `httpx.HTTPStatusError`
  explicitly on 429 and then calls `response.raise_for_status()`, so 4xx
  and 5xx both surface as `HTTPStatusError`. `get_transaction` does the
  same and additionally returns `None` when Helius has no record yet —
  provider indexing lags the WebSocket, so that is a TIMING condition,
  not an error. `_parse_helius_transaction` raises `ValueError`/`KeyError`
  on malformed payloads. The database layer raises SQLAlchemy
  `OperationalError`/`InterfaceError` when a connection drops — which
  this project has already seen repeatedly against the ~940ms Supabase
  link.

Three classes, and the boundary between them is one question: **can
running this again produce a different outcome?**

  RETRYABLE  yes — the failure is about the moment, not the event
  PERMANENT  no  — the event itself cannot be processed
  UNKNOWN    unproven — see the policy below

UNKNOWN is not a synonym for RETRYABLE. An unrecognised exception gets a
REDUCED attempt budget and is recorded as `error_class='UNKNOWN'`, so it
is visibly unclassified to an operator rather than quietly treated as a
decided case. Treating it as permanent would discard real events on the
first unfamiliar exception; treating it as fully retryable would let an
unknown bug consume the full budget while looking healthy. Neither is
honest, so it retries a little and then stops, loudly.
"""

from __future__ import annotations

import asyncio
import enum
from typing import Tuple

import httpx
from sqlalchemy.exc import (
    DBAPIError, IntegrityError, InterfaceError, OperationalError,
)


class FailureClass(str, enum.Enum):
    RETRYABLE = "RETRYABLE"
    PERMANENT = "PERMANENT"
    UNKNOWN = "UNKNOWN"


#: Attempts allowed for an unrecognised exception. Lower than the normal
#: budget on purpose: an unknown failure repeating is a signal to look,
#: not to keep trying.
UNKNOWN_MAX_ATTEMPTS = 3

#: Backoff. Deterministic by default — jitter is a parameter, never an
#: ambient `random()` call, so tests assert exact values instead of
#: ranges.
BACKOFF_BASE_SECONDS = 2.0
BACKOFF_CAP_SECONDS = 300.0


class PermanentFailure(Exception):
    """Raised by pipeline code that knows retrying cannot help.

    Explicit beats inferred: a stage that has established the event is
    unprocessable (untracked wallet, structurally invalid transaction)
    should say so rather than leave the classifier guessing from an
    exception type that might mean something else next month.
    """


class ProviderLag(Exception):
    """The provider has no record of this transaction YET.

    Distinct from a permanent 404 because Helius indexing genuinely lags
    the WebSocket notification that told us the transaction exists. The
    event is real; we are early. Retryable, and the reason is recorded
    separately so "we were early" never looks like "the provider failed".
    """


def classify(exc: BaseException) -> Tuple[FailureClass, str]:
    """Map an exception to (class, error_class label).

    The label is stored in `processing_attempts.error_class`, so an
    operator can group failures without parsing message text.
    """
    if isinstance(exc, PermanentFailure):
        return FailureClass.PERMANENT, "PERMANENT_DECLARED"

    if isinstance(exc, ProviderLag):
        return FailureClass.RETRYABLE, "PROVIDER_LAG"

    # HTTP status: the split is 429/5xx (the server's problem, later may
    # differ) versus other 4xx (our request is wrong; it will stay wrong).
    if isinstance(exc, httpx.HTTPStatusError):
        status = exc.response.status_code if exc.response is not None else 0
        if status == 429:
            return FailureClass.RETRYABLE, "HTTP_RATE_LIMITED"
        if 500 <= status < 600:
            return FailureClass.RETRYABLE, f"HTTP_{status}"
        if 400 <= status < 500:
            return FailureClass.PERMANENT, f"HTTP_{status}"
        return FailureClass.UNKNOWN, f"HTTP_{status}"

    # Transport: nothing about the event is wrong.
    if isinstance(exc, (httpx.TimeoutException, httpx.ConnectError,
                        httpx.ReadError, httpx.WriteError,
                        httpx.RemoteProtocolError, httpx.PoolTimeout)):
        return FailureClass.RETRYABLE, f"TRANSPORT_{type(exc).__name__}"

    if isinstance(exc, (asyncio.TimeoutError, ConnectionError)):
        return FailureClass.RETRYABLE, f"TRANSPORT_{type(exc).__name__}"

    # Database transport. IntegrityError is checked FIRST and is NOT
    # retryable: it means a constraint rejected the data, and the same
    # data will be rejected again.
    if isinstance(exc, IntegrityError):
        return FailureClass.PERMANENT, "DB_INTEGRITY"
    if isinstance(exc, (OperationalError, InterfaceError)):
        return FailureClass.RETRYABLE, f"DB_{type(exc).__name__}"
    if isinstance(exc, DBAPIError):
        return (
            (FailureClass.RETRYABLE, "DB_CONNECTION_INVALIDATED")
            if getattr(exc, "connection_invalidated", False)
            else (FailureClass.UNKNOWN, "DB_DBAPIError")
        )

    # Malformed provider payload. The bytes will not improve.
    if isinstance(exc, (ValueError, KeyError, TypeError)):
        return FailureClass.PERMANENT, f"MALFORMED_{type(exc).__name__}"

    return FailureClass.UNKNOWN, f"UNCLASSIFIED_{type(exc).__name__}"


def max_attempts_for(failure: FailureClass, configured: int) -> int:
    """Attempt budget. UNKNOWN gets the smaller of the two."""
    if failure is FailureClass.UNKNOWN:
        return min(configured, UNKNOWN_MAX_ATTEMPTS)
    return configured


def backoff_seconds(attempt: int, jitter: float = 0.0) -> float:
    """Delay before attempt N+1. Deterministic unless jitter is passed.

    Exponential from `BACKOFF_BASE_SECONDS`, capped so a long-broken
    provider does not push the next attempt beyond any useful horizon.
    `attempt` is 1-based, so the first failure waits the base delay —
    never zero, which would be a hot loop.
    """
    if attempt < 1:
        attempt = 1
    delay = BACKOFF_BASE_SECONDS * (2 ** (attempt - 1))
    return min(delay, BACKOFF_CAP_SECONDS) + jitter
