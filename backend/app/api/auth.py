"""A gate on the routes that can move money or mint a key.

WHAT THIS IS, AND WHAT IT IS NOT

This is a shared-secret bearer token, not authentication. There are no
users, no sessions, no roles — `services/scope.py` is explicit that
single-tenant is the deliberate seam and that real authentication
attaches to it later. This does not change that.

What it does change is the security boundary. Before it, the boundary
was the TCP port: anything that could reach :8000 could

    POST /api/execution-wallet/signer   mint a signing wallet
    POST /api/trading/mode              switch the system to LIVE
    POST /api/execution-wallet/{id}/deactivate

with no credential of any kind. On a laptop behind a firewall that is
survivable. The moment this is deployed — and the project's own docs
name Railway as the target — a port is not a boundary, and a system
holding a funded signing key needs more than one.

WHY A SHARED SECRET RATHER THAN REAL AUTH

Because the honest scope of this change is "stop an unauthenticated
request from spending money", and a token does that completely. Building
user accounts, password storage and session management to protect a
single-tenant system would be a larger surface than the one it defends,
and every part of it would be a new place to get wrong. When
`TenantContext` grows real identities, this becomes one more way to
authenticate rather than something to tear out.

FAIL CLOSED, EXCEPT WHERE THAT BREAKS DEVELOPMENT

    production / staging, no token set   -> every guarded route 503s
    development, no token set            -> allowed, and LOGGED each time

The development exemption is deliberate and narrow. Requiring a token on
a developer's laptop means it ends up committed in a `.env.example` or
pasted into a shell history, which is worse than not having one. The
exemption is keyed on `ENVIRONMENT`, which a deployment sets explicitly,
and it warns on every use so it can never be silently relied upon.

WHAT IS DELIBERATELY LEFT OPEN

Every read-only route. The dashboard polls activity, health and
portfolio every few seconds; putting a token in the browser bundle to
read them would leak the token to anyone who loads the page while
protecting nothing — those endpoints return no secrets and change no
state. The gate is on WRITES that touch execution, and only those.
"""

from __future__ import annotations

import hmac
import os
from typing import Optional

from fastapi import Header, HTTPException

from app.core.config import Environment, settings
from app.core.logging import get_logger

logger = get_logger(__name__)

#: Read from the environment, not from `Settings`, for the same reason
#: the key-encryption secret is: settings objects get repr'd into
#: tracebacks, dumped by debug helpers and serialised by test fixtures.
ENV_TOKEN_NAME = "EXECUTION_API_TOKEN"

#: Minimum length for a token to be accepted at all. A three-character
#: secret is not a secret, and silently honouring one would be worse
#: than refusing it.
MIN_TOKEN_LENGTH = 16


def configured_token() -> Optional[str]:
    value = (os.environ.get(ENV_TOKEN_NAME) or "").strip()
    return value or None


def token_is_configured() -> bool:
    """Whether a usable token exists. Never raises."""
    token = configured_token()
    return bool(token) and len(token) >= MIN_TOKEN_LENGTH


def _development() -> bool:
    return settings.ENVIRONMENT is Environment.DEVELOPMENT


async def require_execution_token(
    authorization: Optional[str] = Header(default=None),
) -> None:
    """FastAPI dependency guarding any route that can move money.

    Compared with `hmac.compare_digest`, so a wrong token takes the same
    time to reject regardless of how many leading characters matched. A
    plain `==` on a secret is a timing oracle; it is a small one over a
    network, and it costs nothing to not have it.
    """
    token = configured_token()

    if not token:
        if _development():
            # Loud on purpose. A developer must never be able to forget
            # that this route is unguarded right now.
            logger.warning(
                "Execution route reached with NO token configured. "
                "Allowed because ENVIRONMENT=development; this would be "
                "refused in staging or production.",
                env_var=ENV_TOKEN_NAME,
            )
            return
        raise HTTPException(
            503,
            f"{ENV_TOKEN_NAME} is not configured, so execution routes "
            f"are closed. This endpoint can move funds or create a "
            f"signing key and will not serve unauthenticated requests "
            f"outside development.",
        )

    if len(token) < MIN_TOKEN_LENGTH:
        raise HTTPException(
            503,
            f"{ENV_TOKEN_NAME} is shorter than {MIN_TOKEN_LENGTH} "
            f"characters and is refused rather than honoured.",
        )

    if not authorization:
        raise HTTPException(
            401,
            "This endpoint can move funds and requires an "
            "Authorization: Bearer <token> header.",
        )

    scheme, _, presented = authorization.partition(" ")
    if scheme.lower() != "bearer" or not presented:
        raise HTTPException(
            401, "Expected an Authorization: Bearer <token> header."
        )

    if not hmac.compare_digest(presented.strip(), token):
        logger.warning("Execution route rejected: bad token")
        raise HTTPException(403, "Invalid token.")


def auth_status() -> dict:
    """Serialisable state for the health panel.

    An operator has to be able to see that the gate is OPEN, because a
    deployment that forgot the token in development mode looks identical
    to a secured one from the outside.
    """
    configured = token_is_configured()
    if configured:
        return {
            "status": "healthy",
            "detail": "Execution routes require a bearer token.",
            "enforced": True,
        }
    if _development():
        return {
            "status": "disabled",
            "detail": (
                f"{ENV_TOKEN_NAME} is not set. Execution routes are "
                f"UNAUTHENTICATED — allowed only because "
                f"ENVIRONMENT=development."
            ),
            "enforced": False,
        }
    return {
        "status": "unavailable",
        "detail": (
            f"{ENV_TOKEN_NAME} is not set outside development, so every "
            f"execution route refuses with 503."
        ),
        "enforced": True,
    }
