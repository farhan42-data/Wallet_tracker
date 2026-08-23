"""Failure classification and backoff — pure functions (Milestone 3).

Split out of the integration module deliberately. These need no database
and no event loop; leaving them under a module-level
`pytestmark = pytest.mark.asyncio` produced sixteen warnings and, worse,
implied they exercised something they do not.

The classification boundaries here come from the exception paths that
actually exist in `helius_provider.py` and the SQLAlchemy layer — see
`app/services/inbox/failure.py` for which call site raises what.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from app.services.inbox.failure import (
    UNKNOWN_MAX_ATTEMPTS, FailureClass, PermanentFailure, backoff_seconds,
    classify, max_attempts_for,
)


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://api.helius.xyz/v0/x")
    return httpx.HTTPStatusError(
        f"status {status}", request=request,
        response=httpx.Response(status, request=request),
    )


class TestFailureTaxonomy:
    @pytest.mark.parametrize("exc,expected", [
        (httpx.ConnectTimeout("t"), FailureClass.RETRYABLE),
        (httpx.ReadError("r"), FailureClass.RETRYABLE),
        (httpx.RemoteProtocolError("p"), FailureClass.RETRYABLE),
        (_http_error(429), FailureClass.RETRYABLE),
        (_http_error(503), FailureClass.RETRYABLE),
        (asyncio.TimeoutError(), FailureClass.RETRYABLE),
        (_http_error(404), FailureClass.PERMANENT),
        (_http_error(401), FailureClass.PERMANENT),
        (ValueError("malformed"), FailureClass.PERMANENT),
        (KeyError("missing"), FailureClass.PERMANENT),
        (PermanentFailure("declared"), FailureClass.PERMANENT),
        (RuntimeError("never seen before"), FailureClass.UNKNOWN),
    ])
    def test_classification(self, exc, expected):
        assert classify(exc)[0] is expected, classify(exc)

    def test_rate_limit_is_not_lumped_with_other_4xx(self):
        """429 is the server asking us to wait; 404 is a dead end."""
        assert classify(_http_error(429))[0] is FailureClass.RETRYABLE
        assert classify(_http_error(404))[0] is FailureClass.PERMANENT

    def test_unknown_gets_a_reduced_budget(self):
        """Explicit policy: not treated as safely retryable."""
        assert max_attempts_for(FailureClass.UNKNOWN, 8) == UNKNOWN_MAX_ATTEMPTS
        assert max_attempts_for(FailureClass.RETRYABLE, 8) == 8

    def test_backoff_is_deterministic_and_never_zero(self):
        values = [backoff_seconds(n) for n in range(1, 6)]
        assert values == [2.0, 4.0, 8.0, 16.0, 32.0], values
        assert all(v > 0 for v in values), "a zero delay is a hot loop"
        assert backoff_seconds(50) == 300.0, "backoff is not capped"

    def test_jitter_is_injected_not_ambient(self):
        assert backoff_seconds(1) == backoff_seconds(1)
        assert backoff_seconds(1, jitter=0.5) == 2.5
