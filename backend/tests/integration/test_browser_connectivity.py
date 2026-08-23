"""The browser must be able to tell an outage from a backend fault.

THE DEFECT
----------
`ServerErrorMiddleware` is the outermost ASGI layer — outside
`CORSMiddleware` — so a 500 from an unhandled exception was emitted with
no `Access-Control-Allow-Origin` header. Measured against the running
backend before the fix:

    GET /api/health          -> 200  access-control-allow-origin: ...
    GET /api/activity        -> 500  <no ACAO header>

A cross-origin response missing that header is rejected by the browser
before JavaScript sees it, and `fetch` rejects with a bare `TypeError` —
byte-for-byte what it throws when nothing is listening. The dashboard's
catch-all therefore printed "Cannot reach the backend at
http://localhost:8000. Is it running?" while the backend was running,
healthy, and answering three of the four endpoints the page uses.

The real fault was a database schema mismatch. It was reported as a
stopped process.

These tests pin the two structural properties that keep the two
distinguishable: errors are produced INSIDE the CORS layer, and normal
local development is not confined to a single port.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from httpx import ASGITransport, AsyncClient

from app.api.errors import ERROR_SOURCE_HEADER, ErrorEnvelopeMiddleware
from app.core.config import (
    Environment, LOCALHOST_ORIGIN_REGEX, cors_settings, settings,
)
from app.main import app

# No module-level asyncio mark: pytest.ini sets `asyncio_mode = auto`,
# so async tests are collected without one. Marking the module would
# also mark the synchronous tests here and emit a warning for each.

DEV_ORIGIN = "http://localhost:3000"


async def _get(path: str, origin: str = DEV_ORIGIN, target=None):
    transport = ASGITransport(app=target or app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        return await c.get(path, headers={"Origin": origin})


def _boom_app() -> FastAPI:
    """A minimal app wired EXACTLY as `main.py` wires the real one.

    Built rather than reused so the raising route is deterministic — the
    property under test is the middleware arrangement, not whichever
    endpoint happens to be broken today.
    """
    test_app = FastAPI()

    @test_app.get("/api/boom")
    async def boom():
        raise RuntimeError("database exploded")

    @test_app.get("/api/fine")
    async def fine():
        return {"ok": True}

    # Order copied from main.py. add_middleware PREPENDS, so the last
    # added is outermost: CORS must wrap the error envelope.
    test_app.add_middleware(ErrorEnvelopeMiddleware)
    test_app.add_middleware(CORSMiddleware, **cors_settings())
    return test_app


class TestErrorsCarryCorsHeaders:
    """The core regression. A 500 must reach JavaScript."""

    async def test_a_500_has_an_allow_origin_header(self):
        res = await _get("/api/boom", target=_boom_app())

        assert res.status_code == 500
        assert res.headers.get("access-control-allow-origin") == DEV_ORIGIN, (
            "the 500 carries no CORS header, so a browser rejects it before "
            "JavaScript can read the status — the failure becomes "
            "indistinguishable from an unreachable backend"
        )

    async def test_a_500_says_the_backend_was_reached(self):
        res = await _get("/api/boom", target=_boom_app())
        body = res.json()

        assert body["backend_reached"] is True
        assert body["error_type"] == "RuntimeError"
        assert body["path"] == "/api/boom"
        assert res.headers.get(ERROR_SOURCE_HEADER) == "application"

    async def test_the_marker_header_is_exposed_to_the_browser(self):
        """A header the browser cannot read might as well not exist."""
        res = await _get("/api/boom", target=_boom_app())
        exposed = res.headers.get("access-control-expose-headers", "")
        assert ERROR_SOURCE_HEADER in exposed.lower()

    async def test_success_responses_are_unaffected(self):
        res = await _get("/api/fine", target=_boom_app())
        assert res.status_code == 200
        assert res.headers.get("access-control-allow-origin") == DEV_ORIGIN

    async def test_no_traceback_is_disclosed(self):
        """Diagnosable, not a stack dump to anyone who loads the page."""
        res = await _get("/api/boom", target=_boom_app())
        raw = res.text
        assert "Traceback" not in raw
        assert "File \"" not in raw


class TestMiddlewareOrderingIsCorrectInTheRealApp:
    """A correct helper wired in the wrong order fixes nothing."""

    def test_cors_is_outside_the_error_envelope(self):
        classes = [m.cls for m in app.user_middleware]

        assert CORSMiddleware in classes, "CORS middleware is not installed"
        assert ErrorEnvelopeMiddleware in classes, (
            "the error envelope is not installed, so unhandled exceptions "
            "still escape past CORS"
        )
        # user_middleware is ordered outermost-first.
        assert classes.index(CORSMiddleware) < classes.index(
            ErrorEnvelopeMiddleware
        ), (
            "the error envelope is OUTSIDE CORS, so its responses are not "
            "decorated and the original defect is reproduced"
        )


class TestLocalDevelopmentIsNotPinnedToOnePort:
    """Next picks 3001 when 3000 is taken; that must not break the app."""

    @pytest.mark.parametrize(
        "origin",
        [
            "http://localhost:3000",
            "http://localhost:3001",
            "http://localhost:3002",
            "http://127.0.0.1:3000",
            "http://127.0.0.1:8080",
        ],
    )
    async def test_any_loopback_port_is_allowed_in_development(self, origin):
        res = await _get("/api/health", origin=origin)
        assert res.headers.get("access-control-allow-origin") == origin, (
            f"{origin} was refused; a developer whose port 3000 was busy "
            f"would see 'cannot reach the backend' with no way to tell why"
        )


class TestCorsIsDeliberateNotAWildcard:
    """Permissive for loopback is not permissive for the internet."""

    @pytest.mark.parametrize(
        "origin",
        [
            "https://evil.example.com",
            "http://evil.example.com",
            # Substring attacks: these CONTAIN "localhost" but are not it.
            "http://localhost.evil.com",
            "http://notlocalhost:3000",
            # https loopback is not matched by the http-only pattern.
            "https://localhost:3000",
        ],
    )
    async def test_non_loopback_origins_are_refused(self, origin):
        res = await _get("/api/health", origin=origin)
        assert res.headers.get("access-control-allow-origin") != origin, (
            f"{origin} was allowed — the dev convenience has become a "
            f"wildcard"
        )

    def test_the_wildcard_is_never_used(self):
        assert "*" not in cors_settings()["allow_origins"]

    def test_the_regex_is_anchored_at_both_ends(self):
        """Unanchored, `localhost.evil.com` would match."""
        assert LOCALHOST_ORIGIN_REGEX.startswith("^")
        assert LOCALHOST_ORIGIN_REGEX.endswith("$")

    def test_production_does_not_get_the_loopback_pattern(self, monkeypatch):
        """A dev convenience must not be inherited by production.

        Gated on the ENVIRONMENT rather than on remembering to unset a
        variable, so the unsafe combination cannot be reached by omission.
        """
        monkeypatch.setattr(
            settings, "ENVIRONMENT", Environment.PRODUCTION, raising=False
        )
        monkeypatch.setattr(
            settings, "CORS_ALLOW_LOCALHOST_ANY_PORT", True, raising=False
        )

        assert "allow_origin_regex" not in cors_settings(), (
            "production inherited the any-localhost-port pattern"
        )

    def test_development_does_get_it(self, monkeypatch):
        monkeypatch.setattr(
            settings, "ENVIRONMENT", Environment.DEVELOPMENT, raising=False
        )
        monkeypatch.setattr(
            settings, "CORS_ALLOW_LOCALHOST_ANY_PORT", True, raising=False
        )
        assert cors_settings()["allow_origin_regex"] == LOCALHOST_ORIGIN_REGEX

    def test_it_can_be_switched_off_entirely(self, monkeypatch):
        monkeypatch.setattr(
            settings, "CORS_ALLOW_LOCALHOST_ANY_PORT", False, raising=False
        )
        assert "allow_origin_regex" not in cors_settings()


class TestHealthIsTheMostRobustEndpoint:
    """Health is what an operator consults when things are broken."""

    async def test_plain_health_needs_no_database(self):
        res = await _get("/api/health")
        assert res.status_code == 200

    async def test_detailed_health_survives_a_websockets_version_change(self):
        """`is_connected` used `self._ws.open`, removed in websockets 14.

        Under the system interpreter (websockets 15.0.1 rather than the
        pinned 10.4) that raised AttributeError and returned 500 — so the
        one endpoint an operator uses to diagnose a sick system was the
        endpoint that broke, and before the error envelope existed it was
        reported to the browser as an outage.
        """
        from app.services.blockchain.listener import BlockchainListener

        listener = BlockchainListener()

        class _V14Connection:
            """No `.open` — the shape that caused the AttributeError."""

            class state:
                name = "OPEN"

        listener._ws = _V14Connection()
        assert listener.is_connected is True

        class _V10Protocol:
            open = False

        listener._ws = _V10Protocol()
        assert listener.is_connected is False

        listener._ws = None
        assert listener.is_connected is False

    async def test_an_unknown_socket_shape_is_not_reported_as_connected(self):
        """Fail closed: unknown must never read as healthy."""
        from app.services.blockchain.listener import BlockchainListener

        listener = BlockchainListener()

        class _Mystery:
            close_code = 1006          # a closed socket

        listener._ws = _Mystery()
        assert listener.is_connected is False
