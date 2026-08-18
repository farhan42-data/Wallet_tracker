"""Which database the test suite talks to, and the refusal to get it wrong.

The suite used to inherit `settings.DATABASE_URL`, which in this project
points at remote Supabase. That made every regression depend on a ~940ms
network link: full runs took 27-50 minutes and failed with dropped
connections and statement timeouts that never reproduced in isolation.

Ordinary tests now run against a local PostgreSQL instance. The choice is
explicit and verified rather than assumed:

- `WALLET_AUTOPILOT_TEST_DATABASE_URL` overrides everything.
- Otherwise the local default below is used.
- If either resolves to a remote/managed host, the suite REFUSES to start.

The refusal is the point. Silently redirecting a production URL would be
worse than failing: a developer who believes they are testing locally
while writing to Supabase can destroy real research observations, and the
namespace teardown deletes rows for real.
"""

from __future__ import annotations

import os

#: Local test database. Port 5433 so it can never be mistaken for the
#: development database on 5432. Credentials are the throwaway container
#: ones from docker-compose.test.yml, not a secret.
DEFAULT_TEST_DATABASE_URL = (
    "postgresql+asyncpg://postgres:postgres@127.0.0.1:5433/wallet_autopilot_test"
)

ENV_VAR = "WALLET_AUTOPILOT_TEST_DATABASE_URL"

#: The single, explicit escape hatch for remote acceptance testing
#: (scripts/test-supabase.sh). Nothing else may reach Supabase. It is an
#: opt-in environment variable rather than a URL check because the point
#: is that a human deliberately asked for it — an accidental remote URL
#: must still be refused.
ACCEPTANCE_ENV_VAR = "WALLET_AUTOPILOT_ACCEPTANCE"


def acceptance_mode() -> bool:
    """True only when a human explicitly opted into the remote run."""
    return os.getenv(ACCEPTANCE_ENV_VAR) == "1"

#: Hosts that indicate a managed/remote database. Matching one is a hard
#: stop, never a redirect.
_REMOTE_MARKERS = (
    "supabase.com",
    "supabase.co",
    "pooler.supabase.com",
    ":6543",              # Supabase transaction pooler
    "amazonaws.com",
    "neon.tech",
    "render.com",
    "railway.app",
)

_LOCAL_HOSTS = ("127.0.0.1", "localhost", "::1", "@db:", "@test-db:")


class UnsafeTestDatabase(RuntimeError):
    """Raised when the suite is pointed at something it must not touch."""


def redact(url: str) -> str:
    """A URL safe to print: identity without the password."""
    if "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    if "@" in rest:
        creds, host = rest.rsplit("@", 1)
        user = creds.split(":", 1)[0]
        return f"{scheme}://{user}:****@{host}"
    return url


def _looks_remote(url: str) -> bool:
    lowered = url.lower()
    return any(marker in lowered for marker in _REMOTE_MARKERS)


def _looks_local(url: str) -> bool:
    lowered = url.lower()
    return any(host in lowered for host in _LOCAL_HOSTS)


def resolve_test_database_url() -> str:
    """The database tests run against. Verified, not assumed.

    In acceptance mode the application's own DATABASE_URL is used, so the
    subset genuinely exercises the remote environment. Everywhere else the
    local instance is used and anything remote is refused.
    """
    if acceptance_mode():
        from app.core.config import settings
        return settings.DATABASE_URL

    url = os.getenv(ENV_VAR) or DEFAULT_TEST_DATABASE_URL
    assert_safe_for_tests(url)
    return url


def assert_safe_for_tests(url: str) -> None:
    """Refuse to run the suite against anything remote.

    Loud by design. The namespace fixtures issue real DELETEs, so pointing
    them at a managed database risks destroying real data.
    """
    if acceptance_mode():
        # Deliberate remote run; the caller has already been told what it
        # is pointed at by scripts/test-supabase.sh.
        return
    if _looks_remote(url):
        raise UnsafeTestDatabase(
            "The test suite was pointed at what appears to be a REMOTE "
            f"database: {redact(url)}\n"
            "Ordinary tests must run against local PostgreSQL. The suite "
            "issues real DELETE statements through its namespace teardown, "
            "so this is refused rather than redirected.\n"
            f"Start the local database with:\n"
            "  docker compose -f docker-compose.test.yml up -d\n"
            f"or set {ENV_VAR} to a local URL.\n"
            "Remote acceptance testing has its own path: "
            "scripts/test-supabase.sh"
        )
    if not _looks_local(url):
        raise UnsafeTestDatabase(
            f"The test database URL is not recognisably local: {redact(url)}\n"
            "Expected a 127.0.0.1 / localhost host. Refusing to run rather "
            f"than guess. Set {ENV_VAR} explicitly if this host is correct."
        )
    if "+asyncpg" not in url:
        raise UnsafeTestDatabase(
            f"The test database URL must use the asyncpg driver: {redact(url)}"
        )
