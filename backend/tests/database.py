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

#: A SECOND, separate opt-in required before anything that writes may run
#: against the remote database. Wanting to check the remote schema and
#: accepting writes to production data are different decisions and must
#: not share a switch.
MUTATION_ENV_VAR = "WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION"

#: The only directory whose tests may run against the remote database.
#: Everything in it is SELECT-only. The restriction is enforced during
#: pytest collection (see tests/conftest.py), not merely by the shell
#: script — a shell check protects only the people who use the shell
#: script, and `WALLET_AUTOPILOT_ACCEPTANCE=1 pytest tests/` bypasses it
#: entirely.
ACCEPTANCE_SUITE_DIR = "tests/acceptance"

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


def remote_mutation_allowed() -> bool:
    """True only when writes against the remote database are authorised."""
    return os.getenv(MUTATION_ENV_VAR) == "1"


def is_acceptance_path(path: str) -> bool:
    """True when a collected test lives in the read-only acceptance suite.

    Compared on normalised path segments rather than by substring, so a
    file called `tests/integration/acceptance_helpers.py` cannot pass as
    a member of the acceptance suite.
    """
    parts = os.path.normpath(str(path)).replace(os.sep, "/").split("/")
    for i in range(len(parts) - 1):
        if parts[i] == "tests" and parts[i + 1] == "acceptance":
            return True
    return False


class RemoteSuiteNotPermitted(RuntimeError):
    """Raised when a non-acceptance test would run against the remote DB."""


def assert_collection_permitted(paths) -> None:
    """Refuse to run destructive tests against the remote database.

    Called during pytest collection, so the boundary holds for ANY
    invocation — a direct `pytest tests/` cannot escape it by not going
    through the shell script.

    Only relevant in acceptance mode; a normal run is already pinned to
    local by `assert_safe_for_tests`.
    """
    if not acceptance_mode():
        return

    offenders = sorted({str(p) for p in paths if not is_acceptance_path(p)})
    if not offenders:
        return

    if remote_mutation_allowed():
        # Deliberately authorised: both switches are on.
        return

    sample = "\n  ".join(offenders[:5])
    more = f"\n  ... and {len(offenders) - 5} more" if len(offenders) > 5 else ""
    raise RemoteSuiteNotPermitted(
        f"{ACCEPTANCE_ENV_VAR}=1 points the suite at the REMOTE database, "
        f"but {len(offenders)} collected test(s) live outside "
        f"{ACCEPTANCE_SUITE_DIR}:\n  {sample}{more}\n\n"
        f"Only {ACCEPTANCE_SUITE_DIR} is SELECT-only. Integration tests "
        f"create and delete records — running them here would mutate real "
        f"data.\n\n"
        f"  read-only acceptance:  {ACCEPTANCE_ENV_VAR}=1 pytest {ACCEPTANCE_SUITE_DIR}\n"
        f"  ordinary testing:      ./scripts/test-local.sh\n\n"
        f"If you genuinely intend to write to the remote database, that is "
        f"a separate decision: also set {MUTATION_ENV_VAR}=1."
    )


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


# ── Remote project identity ──────────────────────────────────────────
#
# "The host is remote" is not enough. It would let the acceptance script
# report success against an unrelated production database that merely
# happens to be remote. The target must be THE configured Supabase
# project.
#
# The project reference appears in both configured values: SUPABASE_URL
# is `https://<ref>.supabase.co`, and the pooler DSN authenticates as
# `postgres.<ref>` (or, direct, `db.<ref>.supabase.co`). Requiring them
# to agree ties the database being tested to the project the application
# is configured for, using no secret and printing none.

class WrongRemoteTarget(RuntimeError):
    """Raised when the remote target is not the configured project."""


def supabase_project_ref(supabase_url: str) -> str:
    """The project reference from `https://<ref>.supabase.co`."""
    host = parse_host(supabase_url)
    if not host.endswith(".supabase.co") and not host.endswith(".supabase.com"):
        raise WrongRemoteTarget(
            f"SUPABASE_URL host {host!r} is not a supabase.co/.com address."
        )
    ref = host.split(".", 1)[0]
    if not ref or ref in ("www", "db", "api"):
        raise WrongRemoteTarget(
            f"Could not read a project reference from SUPABASE_URL host {host!r}."
        )
    return ref


def database_url_project_ref(database_url: str) -> str:
    """The project reference a Supabase DSN identifies itself with.

    Pooler DSNs authenticate as `postgres.<ref>`; direct connections use
    host `db.<ref>.supabase.co`.
    """
    parts = urlsplit(database_url)
    user = (parts.username or "")
    if "." in user:
        return user.split(".", 1)[1].lower()

    host = parse_host(database_url)
    if host.startswith("db.") and ".supabase." in host:
        return host.split(".")[1]

    raise WrongRemoteTarget(
        "The database URL carries no Supabase project reference — it is "
        "neither a pooler DSN (postgres.<ref>) nor db.<ref>.supabase.co."
    )


def assert_is_intended_supabase(database_url: str, supabase_url) -> str:
    """Confirm the DSN points at the configured Supabase project.

    Returns the project reference so the caller can display it; it is an
    identifier, not a credential. Raises on a local target, an unrelated
    remote target, a malformed URL, or missing configuration.
    """
    if not supabase_url:
        raise WrongRemoteTarget(
            "SUPABASE_URL is not configured, so the remote target cannot be "
            "verified as the intended project. Refusing to run rather than "
            "test an unidentified database."
        )

    if not is_remote_url(database_url):        # also rejects malformed
        raise WrongRemoteTarget(
            f"The target is local ({parse_host(database_url)}). This path "
            "exists to test the real Supabase environment."
        )

    expected = supabase_project_ref(supabase_url)
    actual = database_url_project_ref(database_url)
    if actual != expected:
        raise WrongRemoteTarget(
            f"The database belongs to project {actual!r}, but the "
            f"application is configured for {expected!r}. Refusing to test "
            "an unrelated database."
        )
    return expected


# ── Test database identifier ─────────────────────────────────────────
#
# The bootstrap interpolates the database name into DROP/CREATE DATABASE,
# which cannot be parameterised. The host is already constrained to a
# local allowlist, but the identifier needs its own validation: quoting
# alone would turn a malformed name into a valid-but-wrong target rather
# than a refusal.

#: Names the bootstrap may create or drop. An allowlist, because there is
#: no legitimate reason for this to be open-ended.
ALLOWED_TEST_DB_NAMES = frozenset({
    "wallet_autopilot_test",
    "migchain_probe",          # documented throwaway used to verify migrations
})

_IDENTIFIER = __import__("re").compile(r"^[a-z_][a-z0-9_]{0,62}$")


class UnsafeDatabaseName(RuntimeError):
    """Raised when a database identifier is not safe to interpolate."""


def assert_safe_database_name(name: str) -> str:
    """Validate a database identifier before it is interpolated into DDL.

    Validation, not escaping: the name must be a plain lower-case
    PostgreSQL identifier AND one this project expects.
    """
    if not isinstance(name, str) or not name:
        raise UnsafeDatabaseName("Database name is empty.")
    if not _IDENTIFIER.match(name):
        raise UnsafeDatabaseName(
            f"{name!r} is not a plain PostgreSQL identifier "
            "(lower-case letters, digits and underscores; max 63 chars)."
        )
    if name not in ALLOWED_TEST_DB_NAMES:
        raise UnsafeDatabaseName(
            f"Refusing to drop or create {name!r}. The bootstrap may only "
            f"manage: {', '.join(sorted(ALLOWED_TEST_DB_NAMES))}."
        )
    return name
