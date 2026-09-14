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


class TestWrappedExceptionsAreUnwrapped:
    """A wrapped exception defeated this entire taxonomy, and it did.

    The provider retries with tenacity, which on exhaustion raises
    `RetryError` carrying the real failure in a Future. Every rule in
    `classify` inspects the OUTER type, so it saw `RetryError`, matched
    nothing, and fell through to UNKNOWN — which gets the smaller
    attempt budget and then poisons the observation.

    When this deployment's provider credits ran out, every fetch
    returned 429 — the most transient failure there is, and the one the
    classifier is most explicit about — and 33,288 observations were
    poisoned as UNCLASSIFIED_RetryError rather than waiting for the
    quota to reset. Durable evidence destroyed by a rate limit.
    """

    def _rate_limited(self):
        import httpx

        request = httpx.Request("POST", "https://provider.example")
        response = httpx.Response(429, request=request)
        return httpx.HTTPStatusError(
            "rate limited", request=request, response=response,
        )

    def test_a_bare_rate_limit_is_retryable(self):
        """The baseline the wrapper was hiding."""
        from app.services.inbox.failure import FailureClass, classify

        cls, label = classify(self._rate_limited())
        assert cls is FailureClass.RETRYABLE
        assert label == "HTTP_RATE_LIMITED"

    def test_a_retry_wrapper_around_a_rate_limit_is_still_retryable(self):
        from app.services.inbox.failure import FailureClass, classify

        inner = self._rate_limited()

        class _Attempt:
            def exception(self):
                return inner

        class _RetryError(Exception):
            last_attempt = _Attempt()

        cls, label = classify(_RetryError("exhausted"))
        assert cls is FailureClass.RETRYABLE, (
            "A retry wrapper around a 429 is still a 429. Classifying it "
            "UNKNOWN is how a rate limit becomes permanent data loss."
        )
        assert label == "HTTP_RATE_LIMITED"

    def test_an_explicit_cause_is_followed(self):
        from app.services.inbox.failure import FailureClass, classify

        wrapper = RuntimeError("provider call failed")
        wrapper.__cause__ = self._rate_limited()

        cls, _ = classify(wrapper)
        assert cls is FailureClass.RETRYABLE

    def test_a_permanent_failure_survives_wrapping(self):
        """Unwrapping must not make permanent failures retryable."""
        from app.services.inbox.failure import (
            FailureClass, PermanentFailure, classify,
        )

        wrapper = RuntimeError("outer")
        wrapper.__cause__ = PermanentFailure("the wallet no longer exists")

        cls, _ = classify(wrapper)
        assert cls is FailureClass.PERMANENT

    def test_a_self_referential_chain_terminates(self):
        """A cycle must not spin the classifier."""
        from app.services.inbox.failure import classify

        a = RuntimeError("a")
        b = RuntimeError("b")
        a.__cause__ = b
        b.__cause__ = a

        classify(a)  # must return

    def test_an_unwrappable_exception_keeps_its_own_identity(self):
        """An unwrap that loses the error is worse than no unwrap."""
        from app.services.inbox.failure import classify

        _, label = classify(RuntimeError("nothing inside"))
        assert "RuntimeError" in label


class TestEvmRpcErrors:
    """Robinhood Chain's RPC failures had no rule and fell to UNKNOWN."""

    def _rpc(self, msg):
        from app.services.blockchain.evm_rpc import RpcError

        return RpcError(msg)

    def test_an_exhausted_rate_limit_is_retryable(self):
        exc = self._rpc(
            "eth_getBlockByNumber failed after 3 attempts: "
            "eth_getBlockByNumber: HTTP 429 from the node"
        )
        assert classify(exc) == (FailureClass.RETRYABLE, "RPC_ERROR")

    def test_a_server_error_is_retryable(self):
        exc = self._rpc("eth_call failed after 3 attempts: eth_call: HTTP 503 from the node")
        assert classify(exc)[0] is FailureClass.RETRYABLE

    def test_a_refused_request_is_permanent(self):
        exc = self._rpc("eth_getLogs: HTTP 400 from the node: up to a 10 block range")
        assert classify(exc) == (FailureClass.PERMANENT, "RPC_HTTP_400")

    def test_a_json_rpc_error_is_retryable(self):
        """Includes node lag ("header not found"), which clears itself."""
        exc = self._rpc("eth_getBalance failed: header not found")
        assert classify(exc)[0] is FailureClass.RETRYABLE

    def test_it_is_never_unknown(self):
        for msg in ("x", "eth_call failed: execution reverted", ""):
            assert classify(self._rpc(msg))[0] is not FailureClass.UNKNOWN
