"""The gate on every route that can move money.

`api/auth.py` guards the endpoints that can spend, mint a signing key or
destroy evidence. It shipped with no tests at all — the newest
security-critical module in a codebase that mutation-tests its execution
path was the one module nothing exercised.

Two kinds of test here, and the second is the one that will actually
catch a regression:

  BEHAVIOUR   what `require_execution_token` does with a good token, a
              bad one, a missing one and a too-short one.

  COVERAGE    which routes carry the dependency. A behavioural test on
              the dependency cannot notice a NEW mutating endpoint added
              without it, and "someone forgot to gate a route" is
              precisely how this file's subject went wrong the first
              time: `wallets.py` had six unguarded mutating routes,
              including an irreversible cascading purge.
"""

from __future__ import annotations

import ast
import pathlib

import pytest
from fastapi import HTTPException

from app.api import auth
from app.core.config import Environment, settings


ROUTES_DIR = pathlib.Path(auth.__file__).resolve().parent / "routes"

GOOD_TOKEN = "a-sufficiently-long-token-value"


@pytest.fixture
def no_token(monkeypatch):
    monkeypatch.delenv(auth.ENV_TOKEN_NAME, raising=False)


@pytest.fixture
def with_token(monkeypatch):
    monkeypatch.setenv(auth.ENV_TOKEN_NAME, GOOD_TOKEN)
    return GOOD_TOKEN


@pytest.fixture
def production(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", Environment.PRODUCTION)


@pytest.fixture
def development(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", Environment.DEVELOPMENT)


class TestFailsClosedOutsideDevelopment:
    """No token configured must never mean 'allow everything'."""

    async def test_production_without_a_token_refuses(
        self, no_token, production
    ):
        with pytest.raises(HTTPException) as exc:
            await auth.require_execution_token(authorization=None)
        # 503, not 401: the request was fine, the server is not
        # configured to serve it. A 401 would invite a client to go and
        # find a credential that does not exist.
        assert exc.value.status_code == 503

    async def test_production_refuses_even_WITH_a_valid_looking_header(
        self, no_token, production
    ):
        """Nothing a caller sends can substitute for server config."""
        with pytest.raises(HTTPException) as exc:
            await auth.require_execution_token(
                authorization=f"Bearer {GOOD_TOKEN}"
            )
        assert exc.value.status_code == 503

    async def test_development_without_a_token_allows(
        self, no_token, development
    ):
        """The narrow, deliberate exemption. Must stay narrow."""
        assert await auth.require_execution_token(authorization=None) is None


class TestTokenComparison:
    async def test_correct_token_passes(self, with_token, production):
        assert (
            await auth.require_execution_token(
                authorization=f"Bearer {with_token}"
            )
            is None
        )

    async def test_missing_header_is_401(self, with_token, production):
        with pytest.raises(HTTPException) as exc:
            await auth.require_execution_token(authorization=None)
        assert exc.value.status_code == 401

    async def test_wrong_token_is_403(self, with_token, production):
        with pytest.raises(HTTPException) as exc:
            await auth.require_execution_token(
                authorization="Bearer not-the-right-token-at-all"
            )
        assert exc.value.status_code == 403

    async def test_a_correct_PREFIX_is_still_rejected(
        self, with_token, production
    ):
        """Guards against a `startswith` or truncated comparison."""
        with pytest.raises(HTTPException) as exc:
            await auth.require_execution_token(
                authorization=f"Bearer {with_token[:-1]}"
            )
        assert exc.value.status_code == 403

    async def test_the_token_alone_without_the_scheme_is_rejected(
        self, with_token, production
    ):
        with pytest.raises(HTTPException) as exc:
            await auth.require_execution_token(authorization=with_token)
        assert exc.value.status_code == 401

    async def test_scheme_is_case_insensitive(self, with_token, production):
        assert (
            await auth.require_execution_token(
                authorization=f"bEaReR {with_token}"
            )
            is None
        )


class TestAShortTokenIsRefusedNotHonoured:
    """A three-character secret is not a secret."""

    async def test_short_token_refuses_the_request(
        self, monkeypatch, production
    ):
        monkeypatch.setenv(auth.ENV_TOKEN_NAME, "abc")
        with pytest.raises(HTTPException) as exc:
            await auth.require_execution_token(authorization="Bearer abc")
        assert exc.value.status_code == 503

    async def test_short_token_does_not_count_as_configured(
        self, monkeypatch
    ):
        monkeypatch.setenv(auth.ENV_TOKEN_NAME, "abc")
        assert auth.token_is_configured() is False


class TestAuthStatusTellsAnOperatorTheTruth:
    def test_reports_unenforced_when_open_in_development(
        self, no_token, development
    ):
        status = auth.auth_status()
        assert status["enforced"] is False
        # An operator scanning health must be able to see the gate is
        # open without reading the detail string.
        assert status["status"] != "healthy"

    def test_reports_enforced_when_configured(self, with_token, development):
        assert auth.auth_status()["enforced"] is True


# ── Coverage: which routes carry the dependency ─────────────────────

def _mutating_routes():
    """Every POST/PUT/PATCH/DELETE route, with its gate status."""
    found = []
    for path in sorted(ROUTES_DIR.glob("*.py")):
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, (ast.AsyncFunctionDef, ast.FunctionDef)):
                continue
            for dec in node.decorator_list:
                if not isinstance(dec, ast.Call):
                    continue
                fn = dec.func
                if not (
                    isinstance(fn, ast.Attribute)
                    and fn.attr in ("post", "put", "patch", "delete")
                ):
                    continue
                route = (
                    dec.args[0].value
                    if dec.args and isinstance(dec.args[0], ast.Constant)
                    else "?"
                )
                source = ast.unparse(dec) + ast.unparse(node.args)
                found.append((
                    f"{path.stem}{route}",
                    "require_execution_token" in source,
                ))
    return found


#: The ONLY mutating routes permitted to be reachable without a token.
#:
#: They all REDUCE exposure. The asymmetry is the argument: an
#: unauthenticated stop costs missed trades, while an unreachable stop
#: costs an uncontrolled trading bot holding a funded signing key — and
#: a token is least likely to be at hand exactly when the kill switch is
#: most needed. See `_STOPPING_IS_NOT_GATED` in `routes/trading.py`.
UNGATED_BY_DESIGN = {
    "trading/emergency-stop",
    "trading/pause",
    "trading/cancel-pending",
}


class TestEveryRiskTakingRouteIsGated:
    def test_no_ungated_mutating_route_outside_the_allowlist(self):
        ungated = {
            name for name, gated in _mutating_routes() if not gated
        }
        assert ungated == UNGATED_BY_DESIGN, (
            "A mutating route is reachable without a token. Either gate "
            "it, or — if it REDUCES exposure — add it to "
            "UNGATED_BY_DESIGN with the reason. Unexpected: "
            f"{sorted(ungated - UNGATED_BY_DESIGN)}"
        )

    def test_the_stop_controls_are_still_reachable(self):
        """The inverse: gating the kill switch must also fail."""
        gated = {name for name, g in _mutating_routes() if g}
        assert not (gated & UNGATED_BY_DESIGN), (
            "A risk-reducing control has been gated. A safety control "
            "that can refuse its operator is not a safety control: "
            f"{sorted(gated & UNGATED_BY_DESIGN)}"
        )

    def test_the_destructive_wallet_purge_is_gated(self):
        """Named explicitly: it is the one that destroys evidence."""
        routes = dict(_mutating_routes())
        assert routes.get("wallets/{wallet_id}") is True
        assert routes.get("wallets/maintenance/non-evidence/remove") is True


class TestTheTokenIsScrubbedFromLogs:
    """An env-only secret outside the settings schema must be named in
    `_ENV_ONLY_CREDENTIALS` or it is never redacted from anything."""

    def test_token_value_does_not_survive_safe_error(self, monkeypatch):
        from app.core.logging import safe_error

        monkeypatch.setenv(auth.ENV_TOKEN_NAME, GOOD_TOKEN)
        text = safe_error(
            RuntimeError(f"upstream rejected Bearer {GOOD_TOKEN}")
        )
        assert GOOD_TOKEN not in text
        assert "REDACTED" in text

    def test_token_is_declared_env_only(self):
        from app.core.logging import _ENV_ONLY_CREDENTIALS

        assert auth.ENV_TOKEN_NAME in _ENV_ONLY_CREDENTIALS
