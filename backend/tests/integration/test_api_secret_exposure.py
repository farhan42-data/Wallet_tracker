"""No credential may leave the process in an HTTP response.

The structlog scrubber protects LOG RECORDS. It does not touch what
FastAPI serialises into a response body, and `safe_error` only helps
where someone remembered to call it. So the response boundary needs its
own tests.

The confirmed exposure: `GET /api/health/detailed` built its Redis
component detail as

    f"{type(e).__name__}: cannot reach {settings.REDIS_URL}"

`REDIS_URL` can carry credentials — `redis://user:password@host:6379/0`
— and Redis being unreachable is the NORMAL state in this deployment, so
the exposure fired on every health poll.

Sentinels are checked against the raw response text, not a parsed field,
because a credential nested anywhere in the payload is still leaked.
"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import settings
from app.main import app

pytestmark = pytest.mark.asyncio

REDIS_SENTINEL = "REDIS_SECRET_SENTINEL"
DATABASE_SENTINEL = "DATABASE_SECRET_SENTINEL"
PROVIDER_SENTINEL = "PROVIDER_SECRET_SENTINEL"


async def _get(path: str):
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        return await c.get(path)


class TestDetailedHealthNeverLeaksCredentials:
    async def test_redis_credentials_are_not_in_the_response(self, monkeypatch):
        """The confirmed exposure. Redis is unreachable here, so the
        failure path this covers is the one that actually runs."""
        monkeypatch.setattr(
            settings, "REDIS_URL",
            f"redis://admin:{REDIS_SENTINEL}@cache.internal:6379/0",
        )
        resp = await _get("/api/health/detailed")
        assert resp.status_code == 200
        assert REDIS_SENTINEL not in resp.text, (
            "the Redis password was returned in the health response"
        )

    async def test_the_redis_diagnostic_is_still_useful(self, monkeypatch):
        """Redaction must not destroy the diagnostic.

        An operator still needs to know WHICH endpoint is unreachable.
        """
        monkeypatch.setattr(
            settings, "REDIS_URL",
            f"redis://admin:{REDIS_SENTINEL}@cache.internal:6379/0",
        )
        resp = await _get("/api/health/detailed")
        detail = resp.json()["components"]["redis"]["detail"] or ""
        if "cannot reach" in detail:
            assert "cache.internal" in detail, (
                f"redaction removed the host too, leaving an unusable "
                f"diagnostic: {detail!r}"
            )
            assert "6379" in detail

    async def test_database_url_is_not_in_the_response(self, monkeypatch):
        monkeypatch.setattr(
            settings, "DATABASE_URL",
            f"postgresql+asyncpg://user:{DATABASE_SENTINEL}@db.internal/x",
        )
        resp = await _get("/api/health/detailed")
        assert DATABASE_SENTINEL not in resp.text

    async def test_provider_key_is_not_in_the_response(self, monkeypatch):
        monkeypatch.setattr(settings, "HELIUS_API_KEY", PROVIDER_SENTINEL)
        resp = await _get("/api/health/detailed")
        assert PROVIDER_SENTINEL not in resp.text, (
            "the Helius API key was returned in the health response"
        )

    async def test_no_credential_shaped_url_appears_anywhere(
        self, monkeypatch
    ):
        """Structural: no userinfo-bearing URL in the payload at all."""
        import re

        monkeypatch.setattr(
            settings, "REDIS_URL",
            f"redis://admin:{REDIS_SENTINEL}@cache.internal:6379/0",
        )
        monkeypatch.setattr(settings, "HELIUS_API_KEY", PROVIDER_SENTINEL)
        resp = await _get("/api/health/detailed")

        # scheme://something:something@host  — credentials in userinfo.
        leaked = re.findall(r"\w+://[^/\s\"]*:[^/\s\"@]+@", resp.text)
        assert not leaked, f"credential-bearing URL(s) in response: {leaked}"


class TestOtherEndpointsDoNotLeak:
    @pytest.mark.parametrize("path", [
        "/api/health",
        "/api/health/detailed",
        "/api/trading/mode",
    ])
    async def test_no_sentinel_in_ordinary_responses(self, path, monkeypatch):
        monkeypatch.setattr(settings, "HELIUS_API_KEY", PROVIDER_SENTINEL)
        monkeypatch.setattr(
            settings, "REDIS_URL",
            f"redis://admin:{REDIS_SENTINEL}@cache.internal:6379/0",
        )
        resp = await _get(path)
        for sentinel in (PROVIDER_SENTINEL, REDIS_SENTINEL):
            assert sentinel not in resp.text, f"{path} leaked a credential"

    async def test_an_invalid_request_error_does_not_leak(self, monkeypatch):
        """Error paths return exception text; it must be scrubbed."""
        monkeypatch.setattr(settings, "HELIUS_API_KEY", PROVIDER_SENTINEL)
        transport = ASGITransport(app=app)
        async with AsyncClient(
            transport=transport, base_url="http://test"
        ) as c:
            resp = await c.post("/api/trading/mode", json={"mode": "NONSENSE"})
        assert resp.status_code >= 400
        assert PROVIDER_SENTINEL not in resp.text
