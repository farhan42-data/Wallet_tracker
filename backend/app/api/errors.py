"""Unhandled errors must reach the browser AS errors.

THE DEFECT THIS CLOSES
----------------------
Starlette's `ServerErrorMiddleware` is the outermost layer of the ASGI
stack — outside `CORSMiddleware`. When a route raised, the 500 it
produced was therefore emitted *past* CORS, carrying no
`Access-Control-Allow-Origin` header. Measured against the running
backend:

    GET /api/health          -> 200  access-control-allow-origin: ...
    GET /api/activity        -> 500  <no ACAO header>

A cross-origin response without that header is rejected by the browser
before any JavaScript sees it. `fetch` rejects with a bare `TypeError` —
exactly what it throws when the host is unreachable — so the frontend's
catch-all reported "Cannot reach the backend. Is it running?" while the
backend was running, healthy, and answering other endpoints.

Every server-side fault was indistinguishable from an outage, which is
how a database schema problem got reported as a stopped process.

THE FIX
-------
Catch the exception INSIDE the CORS layer and return an ordinary
`JSONResponse`. Because it is an ordinary response, CORSMiddleware
decorates it like any other, the browser delivers it to JavaScript, and
the client can say "the backend returned HTTP 500" instead of guessing.

Ordering is the whole mechanism and is asserted by a regression test:
`add_middleware` prepends, so the LAST middleware added is OUTERMOST.
CORS must therefore be added AFTER this one.

WHAT IS AND IS NOT DISCLOSED
----------------------------
The body carries the exception TYPE and a scrubbed message, never a
traceback. `safe_error` is the same helper the pipeline already uses to
keep credentialled provider URLs out of persisted records — a provider
exception embeds the API key in the request URL, so an unscrubbed
`str(e)` in an HTTP body would publish it to the browser.
"""

from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse

from app.core.logging import get_logger, safe_error

logger = get_logger(__name__)

#: Marks responses this middleware generated, so the frontend can tell a
#: structured backend fault from an opaque proxy or gateway error page.
ERROR_SOURCE_HEADER = "x-wallet-autopilot-error"


class ErrorEnvelopeMiddleware(BaseHTTPMiddleware):
    """Turn an unhandled exception into a CORS-visible JSON 500."""

    async def dispatch(self, request: Request, call_next):
        try:
            return await call_next(request)
        except Exception as exc:                          # noqa: BLE001
            # Logged in full here; disclosed in part below. The server
            # keeps the detail, the browser gets enough to diagnose.
            logger.error(
                "Unhandled application error",
                path=request.url.path,
                method=request.method,
                exception_type=type(exc).__name__,
                error=safe_error(exc),
                exc_info=True,
            )
            return JSONResponse(
                status_code=500,
                headers={ERROR_SOURCE_HEADER: "application"},
                content={
                    # `detail` is what the frontend's ApiError surfaces.
                    # `safe_error` already prefixes the exception type;
                    # adding it again produced "ProgrammingError:
                    # ProgrammingError: ..." in the browser.
                    "detail": safe_error(exc),
                    "error_type": type(exc).__name__,
                    "path": request.url.path,
                    # Says plainly that the server was reached. Without
                    # this the client is left inferring liveness from the
                    # absence of a response it never received.
                    "backend_reached": True,
                },
            )
