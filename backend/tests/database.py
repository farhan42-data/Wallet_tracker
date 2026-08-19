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

#: The only FILES that may run against the remote database. A directory
#: is too coarse: dropping a new file into tests/acceptance/ would
#: otherwise gain remote access simply by existing. Adding an entry here
#: is a deliberate, reviewable act.
#:
#: Read-only — every statement is a SELECT.
APPROVED_REMOTE_READONLY_TESTS = frozenset({
    "tests/acceptance/test_remote_readonly.py",
})

#: Approved MUTATING remote tests. Currently empty: nothing has been
#: approved to write to the real database. The category exists so that
#: WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION authorises a reviewed set
#: rather than whatever paths happen to be on the command line.
APPROVED_REMOTE_MUTATING_TESTS = frozenset()

#: The directory the approved files live in.
#: Everything in it is SELECT-only. The restriction is enforced during
#: pytest collection (see tests/conftest.py), not merely by the shell
#: script — a shell check protects only the people who use the shell
#: script, and `WALLET_AUTOPILOT_ACCEPTANCE=1 pytest tests/` bypasses it
#: entirely.
ACCEPTANCE_SUITE_DIR = "tests/acceptance"

#: Endpoints a DESTRUCTIVE operation may target, as (host, port, database).
#:
#: Exactly one, and deliberately so. `_reset` runs pg_terminate_backend,
#: DROP DATABASE and CREATE DATABASE, and the only thing that may receive
#: those is the disposable container published by docker-compose.test.yml.
#:
#: A LITERAL loopback address, not a name. A DNS name is an indirection
#: someone else can redefine — `localhost` can be repointed in
#: /etc/hosts, and a Compose service name resolves to whatever the
#: network says it does. That indirection is acceptable when deciding
#: where to send a SELECT; it is not acceptable when deciding what to
#: DROP.
#:
#: Two entries were removed after checking what actually exists:
#:
#: - `test-db:5432` — the Compose service name. It does NOT resolve on the
#:   host (gaierror), pytest and the bootstrap always run on the host, and
#:   nothing in the repository used it. It was hostname-based identity
#:   trusted by a host-side destructive primitive, for a path that does
#:   not exist. If pytest is ever run inside the network, that needs its
#:   own explicit container boundary, not a shared allowlist.
#: - `::1:5433` — unreachable. The container publishes 127.0.0.1:5433
#:   (IPv4 only), so connecting over IPv6 loopback is refused. It granted
#:   trust to an endpoint that cannot be used.
APPROVED_DESTRUCTIVE_ENDPOINTS = frozenset({
    ("127.0.0.1", 5433, "wallet_autopilot_test"),
})

#: Endpoints the suite may CONNECT to for ordinary local testing.
#:
#: Identical to the destructive set. `localhost:5433` was briefly allowed
#: here on the reasoning that a connection is less dangerous than a DROP,
#: and that reasoning was wrong: the ordinary suite INSERTs, UPDATEs and
#: DELETEs throughout its integration tests. `localhost` is a name, not
#: an identity — /etc/hosts, a resolver or a search domain can point it
#: at a machine that is not this one — so a PostgreSQL instance
#: elsewhere listening on 5433 could have received real test writes with
#: no opt-in at all. That defeats the fail-closed objective just as
#: surely as a misdirected DROP would.
#:
#: A write-capable suite gets the same literal-address requirement as the
#: destructive path.
APPROVED_LOCAL_ENDPOINTS = APPROVED_DESTRUCTIVE_ENDPOINTS

#: Hostnames appearing in an approved endpoint. Derived, never widened
#: independently of the endpoint list.
ALLOWED_TEST_HOSTS = frozenset(host for host, _, _ in APPROVED_LOCAL_ENDPOINTS)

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


def _repo_relative(path: str) -> str:
    """`tests/...` form of an absolute path pytest hands the hook."""
    normalised = os.path.normpath(str(path)).replace(os.sep, "/")
    marker = "/tests/"
    index = normalised.rfind(marker)
    if index != -1:
        return normalised[index + 1:]
    return normalised.lstrip("./")


def approved_remote_tests(include_mutating: bool) -> frozenset:
    """The files permitted to run against the remote database."""
    if include_mutating:
        return APPROVED_REMOTE_READONLY_TESTS | APPROVED_REMOTE_MUTATING_TESTS
    return APPROVED_REMOTE_READONLY_TESTS


def is_approved_remote_test(path: str, include_mutating: bool = False) -> bool:
    """True only for a file on the explicit remote allowlist."""
    return _repo_relative(path) in approved_remote_tests(include_mutating)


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

    mutating = remote_mutation_allowed()
    permitted = approved_remote_tests(mutating)

    offenders = sorted({
        _repo_relative(p) for p in paths
        if not is_approved_remote_test(p, mutating)
    })
    if not offenders:
        return

    sample = "\n  ".join(offenders[:5])
    more = f"\n  ... and {len(offenders) - 5} more" if len(offenders) > 5 else ""
    approved = "\n  ".join(sorted(permitted)) or "(none)"
    raise RemoteSuiteNotPermitted(
        f"{ACCEPTANCE_ENV_VAR}=1 points the suite at the REMOTE database, "
        f"but {len(offenders)} collected test(s) are not on the remote "
        f"allowlist:\n  {sample}{more}\n\n"
        f"Approved for this run{' (including mutating)' if mutating else ''}:"
        f"\n  {approved}\n\n"
        f"The remote database holds real research data. Access is granted "
        f"per FILE, not per directory or command-line path, so a new test "
        f"cannot gain it by being dropped into the right folder.\n\n"
        f"  read-only acceptance:  {ACCEPTANCE_ENV_VAR}=1 pytest "
        f"tests/acceptance/test_remote_readonly.py\n"
        f"  ordinary testing:      ./scripts/test-local.sh"
    )


#: Query parameters known to be non-sensitive. Everything else is
#: masked.
#:
#: This is an allowlist rather than a list of secret-sounding names,
#: because a blocklist only covers the names someone thought of —
#: `password2` slipped straight through one. Over-masking an unfamiliar
#: parameter costs nothing in a diagnostic; under-masking one costs a
#: credential.
_SAFE_QUERY_KEYS = frozenset({
    "sslmode", "sslrootcert", "connect_timeout", "application_name",
    "target_session_attrs", "options", "client_encoding", "search_path",
    "statement_timeout", "keepalives", "keepalives_idle", "gssencmode",
    "channel_binding", "replication", "fallback_application_name",
})


def redact(url: str) -> str:
    """A representation safe to print: the endpoint, and nothing secret.

    Used on error paths, so it must not become the thing that leaks the
    credential it was called to hide.

    An earlier version only handled `scheme://user:password@host/db` and
    returned anything without an `@` unchanged — so
    `postgresql://host/db?password=SECRET` was emitted verbatim, and even
    a URL whose userinfo was correctly masked still leaked a secret in
    its query string.

    Rebuilt from parsed components rather than patched with string
    surgery: scheme, user, host, port and path identify an endpoint,
    which is all a diagnostic needs. Query parameters are masked unless
    the key is on a short known-safe list — fail closed, because a
    blocklist of secret-sounding names missed `password2`.
    """
    if not isinstance(url, str) or "://" not in url:
        return url if isinstance(url, str) else repr(url)

    try:
        parts = urlsplit(url)
        host = parts.hostname
    except ValueError:
        # Unparseable: reveal only the scheme, never the remainder.
        scheme = url.split("://", 1)[0]
        return f"{scheme}://<unparseable-url>"

    if not host:
        scheme = url.split("://", 1)[0]
        return f"{scheme}://<unparseable-url>"

    authority = host
    if ":" in host:                      # IPv6 literal
        authority = f"[{host}]"
    if parts.port:
        authority = f"{authority}:{parts.port}"
    if parts.username:
        # The password is never echoed, whatever it contains.
        authority = f"{parts.username}:****@{authority}"

    safe = f"{parts.scheme}://{authority}{parts.path}"

    if parts.query:
        from urllib.parse import parse_qsl, urlencode

        kept = []
        for key, value in parse_qsl(parts.query, keep_blank_values=True):
            if key.lower() in _SAFE_QUERY_KEYS:
                kept.append((key, value))
            else:
                kept.append((key, "****"))
        if kept:
            safe = f"{safe}?{urlencode(kept)}"

    return safe


def parse_endpoint(url: str) -> tuple:
    """(host, port, database) for a URL, or raise if it is malformed.

    Fails closed. A URL with no explicit port is refused rather than
    defaulted to 5432, because the default is the DEVELOPMENT database's
    port and guessing it would be the wrong guess.
    """
    host = parse_host(url)
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise UnsafeTestDatabase(
            f"Malformed port in database URL ({exc}): {redact(url)}"
        ) from exc

    if port is None:
        raise UnsafeTestDatabase(
            f"Database URL has no explicit port: {redact(url)}\n"
            "The port is part of the endpoint's identity — the development "
            "database is on the same host at a different port — so it must "
            "be stated rather than assumed."
        )

    database = urlsplit(url).path.lstrip("/")
    if not database:
        raise UnsafeTestDatabase(
            f"Database URL names no database: {redact(url)}"
        )
    return host, port, database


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


def _is_loopback_address(host: str) -> bool:
    """True only for literal LOOPBACK IPs — 127.0.0.0/8 and ::1.

    Deliberately NOT `is_private`. Broadening this to RFC1918 would trust
    every host on the developer's LAN, including a staging database
    someone happens to run at 10.0.0.5. The suite issues real DELETEs;
    the trust boundary stays at the loopback interface.
    """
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

        url = settings.DATABASE_URL
        # Enforced HERE, not in scripts/test-supabase.sh. A direct
        # `WALLET_AUTOPILOT_ACCEPTANCE=1 pytest tests/acceptance/...`
        # never runs the script, so leaving identity to the shell left the
        # real invariant unguarded. The script keeps its own check as a
        # second line of defence, but this is the authoritative one: no
        # connection is opened before the target is proven to be the
        # configured Supabase project.
        assert_is_intended_supabase(url, settings.SUPABASE_URL)
        return url

    url = os.getenv(ENV_VAR) or DEFAULT_TEST_DATABASE_URL
    assert_safe_for_tests(url)
    return url


def assert_local_test_endpoint(url: str) -> None:
    """The endpoint must be the local, disposable test database. Always.

    This is the validator for DESTRUCTIVE operations — DROP DATABASE,
    CREATE DATABASE, pg_terminate_backend — and it deliberately does NOT
    consult `acceptance_mode()`.

    That distinction is the whole point. `assert_safe_for_tests` answers
    "which database may the suite read and write through the ORM", and
    that question legitimately has a different answer in acceptance mode,
    where a read-only subset runs against Supabase. Whether a database may
    be DROPPED is a different question, and its answer never changes: only
    the disposable local instance, ever.

    Deriving the destructive answer from the connection answer meant an
    ambient environment variable could authorise dropping a remote
    database. The two are now separate functions, and the destructive one
    takes no environment input at all — its decision depends solely on the
    URL it is handed, so no caller and no environment can widen it.
    """
    if not url.startswith(REQUIRED_DRIVER + "://"):
        raise UnsafeTestDatabase(
            f"The test database URL must use {REQUIRED_DRIVER}: {redact(url)}\n"
            "PostgreSQL semantics are load-bearing in this project; SQLite "
            "is not a substitute."
        )

    endpoint = parse_endpoint(url)      # raises on anything malformed

    if endpoint in APPROVED_DESTRUCTIVE_ENDPOINTS:
        return

    host, port, database = endpoint
    approved = "\n  ".join(
        f"{h}:{p}/{d}" for h, p, d in sorted(APPROVED_DESTRUCTIVE_ENDPOINTS)
    )
    raise UnsafeTestDatabase(
        f"Refusing to perform a DESTRUCTIVE operation on "
        f"{host}:{port}/{database}.\n\n"
        "The suite issues real DELETE statements through its namespace "
        "teardown, and the bootstrap runs DROP DATABASE. A loopback address "
        "is not sufficient proof of a safe target: the DEVELOPMENT database "
        "is on the same interface at 127.0.0.1:5432/wallet_autopilot, and "
        "dropping it would destroy a developer's own data.\n\n"
        f"Approved endpoints:\n  {approved}\n\n"
        "Only a LITERAL loopback address is accepted here: a DNS name is "
        "an indirection someone else can redefine, which is tolerable for "
        "a SELECT and not for a DROP.\n\n"
        "Start the local test database with:\n"
        "  docker compose -f docker-compose.test.yml up -d\n\n"
        "Remote acceptance testing has its own path: scripts/test-supabase.sh"
    )


def assert_local_connection_endpoint(url: str) -> None:
    """Which local endpoint the suite may CONNECT to.

    Identical to the destructive set: the suite writes, so a connection
    target gets the same literal-address requirement as a DROP target
    (P1-A). Kept as a separate function because the two answer different
    questions and must be free to diverge in the safe direction — the
    destructive set may never be broader than this one.

    Like the destructive validator, this reads no environment.
    """
    if not url.startswith(REQUIRED_DRIVER + "://"):
        raise UnsafeTestDatabase(
            f"The test database URL must use {REQUIRED_DRIVER}: {redact(url)}\n"
            "PostgreSQL semantics are load-bearing in this project; SQLite "
            "is not a substitute."
        )

    endpoint = parse_endpoint(url)
    if endpoint in APPROVED_LOCAL_ENDPOINTS:
        return

    host, port, database = endpoint
    approved = "\n  ".join(
        f"{h}:{p}/{d}" for h, p, d in sorted(APPROVED_LOCAL_ENDPOINTS)
    )
    raise UnsafeTestDatabase(
        f"Refusing to run the test suite against {host}:{port}/{database}\n\n"
        "The suite issues real DELETE statements through its namespace "
        "teardown. The DEVELOPMENT database is on the same interface at "
        "127.0.0.1:5432/wallet_autopilot.\n\n"
        f"Approved endpoints:\n  {approved}\n\n"
        "Start the local test database with:\n"
        "  docker compose -f docker-compose.test.yml up -d\n\n"
        "Remote acceptance testing has its own path: scripts/test-supabase.sh"
    )


def assert_safe_for_tests(url: str) -> None:
    """Which database the SUITE may connect through.

    Mode-dependent by design: in acceptance mode a read-only subset runs
    against Supabase, and `resolve_test_database_url` has already proven
    that target is the configured project.

    NOT the validator for destructive operations — see
    `assert_local_test_endpoint`, which never consults the environment.
    """
    if acceptance_mode():
        # Deliberate remote run. The target's identity is verified in
        # resolve_test_database_url() before any connection is opened.
        return

    if not url.startswith(REQUIRED_DRIVER + "://"):
        raise UnsafeTestDatabase(
            f"The test database URL must use {REQUIRED_DRIVER}: {redact(url)}\n"
            "PostgreSQL semantics are load-bearing in this project; SQLite "
            "is not a substitute."
        )

    assert_local_connection_endpoint(url)


def is_remote_url(url: str) -> bool:
    """True when the URL names a host that is definitely not local.

    Used by the acceptance path to confirm it really is pointed at the
    remote environment before claiming to have tested it.
    """
    host = parse_host(url)
    return host not in ALLOWED_TEST_HOSTS and not _is_loopback_address(host)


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


#: Domains Supabase actually serves databases from. A host must END with
#: one of these — `supabase.co.attacker.net` ends with `.attacker.net`.
_SUPABASE_DOMAINS = (".supabase.co", ".supabase.com")


def is_supabase_host(host: str) -> bool:
    """True when the hostname belongs to Supabase itself."""
    return any(host.endswith(domain) for domain in _SUPABASE_DOMAINS)


def assert_is_intended_supabase(database_url: str, supabase_url) -> str:
    """Confirm the DSN points at the configured Supabase project.

    BOTH conditions must hold:

    1. the HOSTNAME is a Supabase-served host, in one of the two forms
       this application uses — `db.<ref>.supabase.co` (direct) or
       `*.pooler.supabase.com` (pooler); and
    2. the PROJECT REFERENCE matches the one in SUPABASE_URL.

    The username alone is not proof of identity. Anyone can stand up a
    PostgreSQL server and authenticate its users as `postgres.<our_ref>`;
    without the host check that server would satisfy a reference
    comparison and receive whatever the acceptance suite runs.

    Returns the project reference so the caller can display it — an
    identifier, not a credential. Raises on a local target, a non-Supabase
    host, the wrong project, a malformed URL or missing configuration.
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
    host = parse_host(database_url)

    # 1 — the host must be Supabase's, in a form this application uses.
    if not is_supabase_host(host):
        raise WrongRemoteTarget(
            f"Host {host!r} is not a Supabase host. A matching project "
            "reference in the username proves nothing on its own — any "
            "server can present one — so the hostname is checked first."
        )

    is_pooler = host.endswith(".pooler.supabase.com")
    is_direct = host == f"db.{expected}.supabase.co"
    if not (is_pooler or is_direct):
        raise WrongRemoteTarget(
            f"Host {host!r} is a Supabase domain but not a form this "
            f"application connects through. Expected either "
            f"db.<project>.supabase.co or a *.pooler.supabase.com host."
        )

    # 2 — and the project reference must match.
    actual = database_url_project_ref(database_url)
    if actual != expected:
        raise WrongRemoteTarget(
            f"The database belongs to a different Supabase project than the "
            f"one this application is configured for. Refusing to test an "
            f"unrelated database."
        )
    return expected


# ── Test database identifier ─────────────────────────────────────────
#
# The bootstrap interpolates the database name into DROP/CREATE DATABASE,
# which cannot be parameterised. The host is already constrained to a
# local allowlist, but the identifier needs its own validation: quoting
# alone would turn a malformed name into a valid-but-wrong target rather
# than a refusal.

#: Names the bootstrap may create or drop. Derived from the DESTRUCTIVE
#: endpoints so the two can never disagree.
ALLOWED_TEST_DB_NAMES = frozenset(
    database for _, _, database in APPROVED_DESTRUCTIVE_ENDPOINTS
)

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
