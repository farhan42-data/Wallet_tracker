"""Which database the test suite talks to, and the refusal to get it wrong.

The suite used to inherit `settings.DATABASE_URL`, which in this project
points at remote Supabase. That made every regression depend on a ~940ms
network link: full runs took 27-50 minutes and failed with dropped
connections and statement timeouts that never reproduced in isolation.

Ordinary tests now run against a local PostgreSQL instance. The choice is
explicit and verified rather than assumed:

- `WALLET_AUTOPILOT_TEST_DATABASE_URL` overrides everything.
- Otherwise the local default below is used.
- If the host is not a known local host, the suite REFUSES to start.

The refusal is the point. Silently redirecting a production URL would be
worse than failing: a developer who believes they are testing locally
while writing to Supabase can destroy real research observations, and the
namespace teardown deletes rows for real.

The host is compared against an ALLOWLIST after parsing the URL. Substring
matching would be a hole wide enough to drive real data through:
`evil-localhost.example.com` and `127.0.0.1.evil.example.com` both contain
a local host as a substring while resolving somewhere else entirely.
"""

from __future__ import annotations

import ipaddress
import os
from urllib.parse import urlsplit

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

#: Exact hostnames permitted for the test database. An allowlist, matched
#: whole and case-insensitively — never a substring test.
#:
#: `db` and `test-db` are the Docker Compose service names, needed only
#: when pytest itself runs inside the compose network. They are DNS names
#: private to that network and cannot resolve to a public host from
#: outside it.
ALLOWED_TEST_HOSTS = frozenset({
    "localhost",
    "127.0.0.1",
    "::1",
    "db",
    "test-db",
})

#: Drivers the suite supports. PostgreSQL semantics are load-bearing here
#: (constraints, cascades, JSONB), so SQLite is not an option.
REQUIRED_DRIVER = "postgresql+asyncpg"


class UnsafeTestDatabase(RuntimeError):
    """Raised when the suite is pointed at something it must not touch."""


def acceptance_mode() -> bool:
    """True only when a human explicitly opted into the remote run."""
    return os.getenv(ACCEPTANCE_ENV_VAR) == "1"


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


def parse_host(url: str) -> str:
    """The URL's actual hostname, or raise if the URL is malformed.

    Fails closed: anything that cannot be parsed into a host is refused
    rather than being allowed to fall through to a comparison that might
    accidentally succeed.
    """
    try:
        parts = urlsplit(url)
    except ValueError as exc:
        raise UnsafeTestDatabase(
            f"Malformed database URL ({exc}): {redact(url)}"
        ) from exc

    if not parts.scheme:
        raise UnsafeTestDatabase(f"Database URL has no scheme: {redact(url)}")

    try:
        host = parts.hostname
    except ValueError as exc:
        # urlsplit raises on things like an invalid IPv6 literal.
        raise UnsafeTestDatabase(
            f"Malformed host in database URL ({exc}): {redact(url)}"
        ) from exc

    if not host:
        raise UnsafeTestDatabase(f"Database URL has no host: {redact(url)}")
    return host.lower()


def _is_private_address(host: str) -> bool:
    """True when the host is a literal IP in a private/loopback range."""
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def resolve_test_database_url() -> str:
    """The database tests run against. Verified, not assumed.

    In acceptance mode the application's own DATABASE_URL is used, so the
    subset genuinely exercises the remote environment. Everywhere else the
    local instance is used and anything non-local is refused.
    """
    if acceptance_mode():
        from app.core.config import settings
        return settings.DATABASE_URL

    url = os.getenv(ENV_VAR) or DEFAULT_TEST_DATABASE_URL
    assert_safe_for_tests(url)
    return url


def assert_safe_for_tests(url: str) -> None:
    """Refuse to run the suite against anything but a known local host.

    Loud by design. The namespace fixtures issue real DELETEs, so pointing
    them at a managed database risks destroying real data.
    """
    if acceptance_mode():
        # Deliberate remote run; the caller has already been told what it
        # is pointed at by scripts/test-supabase.sh.
        return

    if not url.startswith(REQUIRED_DRIVER + "://"):
        raise UnsafeTestDatabase(
            f"The test database URL must use {REQUIRED_DRIVER}: {redact(url)}\n"
            "PostgreSQL semantics are load-bearing in this project; SQLite "
            "is not a substitute."
        )

    host = parse_host(url)          # raises on anything malformed

    if host in ALLOWED_TEST_HOSTS or _is_private_address(host):
        return

    raise UnsafeTestDatabase(
        f"Refusing to run the test suite against host {host!r}: "
        f"{redact(url)}\n"
        "Ordinary tests must run against local PostgreSQL. The suite issues "
        "real DELETE statements through its namespace teardown, so a "
        "non-local host is refused rather than redirected.\n"
        f"Permitted hosts: {', '.join(sorted(ALLOWED_TEST_HOSTS))}\n"
        "Start the local database with:\n"
        "  docker compose -f docker-compose.test.yml up -d\n"
        f"or set {ENV_VAR} to a local URL.\n"
        "Remote acceptance testing has its own path: scripts/test-supabase.sh"
    )


def is_remote_url(url: str) -> bool:
    """True when the URL names a host that is definitely not local.

    Used by the acceptance script to confirm it really is pointed at the
    remote environment before it claims to have tested it.
    """
    host = parse_host(url)
    return host not in ALLOWED_TEST_HOSTS and not _is_private_address(host)
