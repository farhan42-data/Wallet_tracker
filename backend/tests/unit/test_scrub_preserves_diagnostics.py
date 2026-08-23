"""Scrubbing keeps meaning while removing the credential (Phase B).

Pure functions — no database, no event loop — so they live here rather
than under the integration module's `pytestmark = asyncio`.

The persisted- and remote-sink proofs are in
`tests/integration/test_exception_sink_boundary.py`.
"""

from __future__ import annotations

import httpx
import pytest

SENTINEL = "sk-SINK-SENTINEL-A1b2C3d4E5f6G7h8"


def credentialled_exception() -> Exception:
    request = httpx.Request(
        "GET", f"https://api.helius.xyz/v0/addresses/X/transactions"
                f"?api-key={SENTINEL}"
    )
    return httpx.HTTPStatusError(
        f"Server error '500 Internal Server Error' for url '{request.url}'",
        request=request,
        response=httpx.Response(500, request=request),
    )


@pytest.fixture(autouse=True)
def _sentinel_key(monkeypatch):
    from app.core.config import settings

    monkeypatch.setattr(settings, "HELIUS_API_KEY", SENTINEL)


class TestTheSentinelIsRealisticallyPresent:
    def test_the_exception_really_carries_the_credential(self):
        """Guards the premise. If httpx stops doing this, say so."""
        assert SENTINEL in str(credentialled_exception()), (
            "the exception no longer embeds the URL; the tests below "
            "would prove less than they claim"
        )


class TestDiagnosticsSurviveRedaction:
    """B6 — scrubbing must not destroy the operator's information."""

    def test_the_error_type_survives(self):
        from app.core.logging import safe_error

        out = safe_error(credentialled_exception())
        assert SENTINEL not in out
        assert "HTTPStatusError" in out, (
            f"redaction removed the exception type, leaving an unusable "
            f"diagnostic: {out!r}"
        )

    def test_the_endpoint_host_survives(self):
        from app.core.logging import safe_error

        out = safe_error(credentialled_exception())
        assert "api.helius.xyz" in out, (
            f"redaction removed the host too: {out!r}"
        )
