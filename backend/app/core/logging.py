"""Structured logging with structlog."""

from __future__ import annotations

import logging
import os
import sys

import structlog

from app.core.config import settings


def setup_logging() -> None:
    """Configure structured logging for the application."""
    log_level = getattr(logging, settings.LOG_LEVEL.upper(), logging.INFO)

    # Shared processors
    shared_processors: list[structlog.types.Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.processors.add_log_level,
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
    ]

    if settings.ENVIRONMENT == "production":
        # JSON output for production
        renderer = structlog.processors.JSONRenderer()
    else:
        # Human-readable for development
        renderer = structlog.dev.ConsoleRenderer()

    structlog.configure(
        processors=[
            *shared_processors,
            structlog.processors.UnicodeDecoder(),
            # Last before rendering, so it also covers strings the
            # processors above produced (format_exc_info in particular,
            # which renders a traceback that can embed a credentialled URL).
            _scrub_processor,
            renderer,
        ],
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
        context_class=dict,
        logger_factory=structlog.PrintLoggerFactory(file=sys.stdout),
        cache_logger_on_first_use=True,
    )

    # Also configure standard library logging
    logging.basicConfig(
        format="%(message)s",
        stream=sys.stdout,
        level=log_level,
    )

    # The stdlib path needs the SAME scrubbing, and did not have it.
    #
    # `_scrub_processor` sits in structlog's chain, so it covers only
    # what this application logs through structlog. Third-party
    # libraries log through the stdlib root logger, which reached
    # stdout unscrubbed — and one of them logs full request URLs at
    # INFO. Observed on a live run:
    #
    #     HTTP Request: POST
    #     https://api.helius.xyz/v0/transactions?api-key=<the real key>
    #
    # so the provider credential was written in plaintext on every
    # transaction fetch, into the same stdout a deployment ships to its
    # log aggregator. `secret_values()` already knew that key; nothing
    # was consulting it on this path.
    #
    # Attached to the root logger's HANDLERS rather than to httpx by
    # name: the defect is "third-party loggers are unscrubbed", and
    # naming the one library that exposed it would leave the next one
    # to be discovered the same way.
    _install_stdlib_scrubbing()


class _ScrubbingFilter(logging.Filter):
    """Redacts credentials from stdlib log records.

    A Filter rather than a Formatter because a Formatter is per-handler
    and per-format-string: anything that adds its own handler silently
    opts out. Filters on the root logger apply to records regardless of
    how they are later rendered.

    `record.getMessage()` is applied FIRST, so a credential passed as a
    lazy `%s` argument is scrubbed too — `log.info("%s", url)` keeps the
    value in `record.args`, where scrubbing `record.msg` alone would
    miss it entirely. The rendered text replaces `msg` and `args` is
    cleared, which is the standard way to rewrite a record in place.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:                              # noqa: BLE001
            # A malformed record must not take the process down on the
            # logging path. Leave it alone rather than raise.
            return True

        scrubbed = scrub_secrets(rendered)
        if scrubbed != rendered:
            record.msg = scrubbed
            record.args = ()

        # Exception text travels separately from the message and can
        # carry a credentialled URL of its own.
        if record.exc_info and record.exc_info[1] is not None:
            exc = record.exc_info[1]
            if scrub_secrets(str(exc)) != str(exc):
                # The rendered traceback is what reaches the stream, and
                # it is produced from this object later. Replacing the
                # message in place keeps the type and the stack.
                record.exc_info = (
                    record.exc_info[0],
                    type(exc)(scrub_secrets(str(exc))),
                    record.exc_info[2],
                )

        return True


def _install_stdlib_scrubbing() -> None:
    """Attach the scrubbing filter to the root HANDLERS, exactly once.

    Handlers, not the root logger itself. A filter on a Logger runs only
    for records logged through THAT logger — `logging.getLogger("httpx")`
    propagates its records to the root logger's handlers via
    `callHandlers`, which consults handler-level filters and never the
    ancestor logger's own. Attaching to the root logger would therefore
    look correct, pass a test that logs on the root, and still leak
    every httpx line: exactly the defect being fixed.
    """
    root = logging.getLogger()
    for handler in root.handlers:
        if not any(isinstance(f, _ScrubbingFilter) for f in handler.filters):
            handler.addFilter(_ScrubbingFilter())


#: Minimum length for a value to be treated as a secret. A one- or
#: two-character setting is either unset or not a credential, and
#: substituting it everywhere would corrupt every message.
_MIN_SECRET_LENGTH = 8


def secret_values() -> tuple:
    """Every configured credential, as literal values.

    Discovered from the settings SCHEMA by field name, not from a
    hand-maintained list. The hand-maintained version listed
    `SUPABASE_KEY` and `SUPABASE_SERVICE_KEY` — neither of which exists;
    the real names are `SUPABASE_ANON_KEY` and
    `SUPABASE_SERVICE_ROLE_KEY` — and omitted `BIRDEYE_API_KEY` and
    `SECRET_KEY`. Because it read them with `getattr(..., None)`, all
    four were silent no-ops. A list of secrets someone has to remember to
    update has the same defect as a blocklist of credential-ish query
    parameter names, which the URL redactor deliberately avoids.

    Value-based rather than pattern-based on the OUTPUT side: the httpx
    exception that started this carried the key inside a prose sentence,
    so the value is what must be searched for.
    """
    from app.core.config import settings

    out = []
    for name in _credential_field_names(settings):
        value = getattr(settings, name, None)
        if not isinstance(value, str) or len(value) < _MIN_SECRET_LENGTH:
            continue
        if name.endswith("_URL") and name not in _CONNECTION_STRING_SETTINGS:
            # A key carried in the PATH is a secret even when the URL
            # has no userinfo and no query string. See _path_credentials.
            out.extend(_path_credentials(value))
            if not _url_carries_credentials(value):
                # A bare endpoint is not a secret, and redacting it would
                # replace a useful hostname with noise in every message.
                continue
        out.append(value)

    # Credentials that are deliberately NOT settings fields.
    #
    # `EXECUTION_KEY_ENCRYPTION_KEY` wraps the delegated signing keys, so
    # it is the most valuable secret this process holds. It is read from
    # `os.environ` at point of use rather than being a `Settings` field
    # precisely because settings objects get repr'd into tracebacks,
    # dumped by debug helpers and serialised by test fixtures — but that
    # same choice puts it outside the schema-driven discovery above, and
    # discovery that silently misses the most important secret is worse
    # than none. It is added here explicitly, and
    # `test_execution_key_secrecy` fails if this stops covering it.
    for name in _ENV_ONLY_CREDENTIALS:
        value = os.environ.get(name)
        if isinstance(value, str) and len(value) >= _MIN_SECRET_LENGTH:
            out.append(value)

    # Longest first, so a key embedded in a connection string is not
    # partially replaced and left recognisable.
    return tuple(sorted(set(out), key=len, reverse=True))


#: Environment-only credentials, absent from the settings schema.
#:
#: Every entry here is a secret that is read from `os.environ` at point
#: of use instead of being a `Settings` field. That choice keeps them out
#: of settings reprs — and out of the schema-driven discovery above, so
#: each one must be named here or it is never redacted from anything.
#:
#: ADDING A NEW ENV-ONLY SECRET MEANS ADDING IT TO THIS TUPLE.
#: `EXECUTION_API_TOKEN` is the worked example of forgetting: it was
#: introduced as the bearer credential guarding every route that can
#: move money, following the same environment-only pattern for the same
#: reason, and was absent from this list — so the one secret that
#: authorises spending was the one secret not scrubbed from logs or from
#: `SystemEvent.details`.
_ENV_ONLY_CREDENTIALS = (
    "EXECUTION_KEY_ENCRYPTION_KEY",
    "EXECUTION_API_TOKEN",
)


#: Connection strings are credentials in their entirety — host, database
#: and password together — regardless of whether userinfo happens to be
#: present in a given deployment's value.
_CONNECTION_STRING_SETTINGS = ("DATABASE_URL", "REDIS_URL")

#: Field-name suffixes that denote a credential.
_CREDENTIAL_SUFFIXES = ("_KEY", "_SECRET", "_TOKEN", "_PASSWORD", "_URL")


def _credential_field_names(settings) -> tuple:
    """Settings whose NAME says they hold a credential."""
    fields = getattr(type(settings), "model_fields", None)
    names = tuple(fields) if fields else tuple(
        getattr(settings, "__fields__", {}) or ()
    )
    if not names:
        names = tuple(n for n in dir(settings) if n.isupper())
    return tuple(
        n for n in names
        if n.endswith(_CREDENTIAL_SUFFIXES) or n == "SECRET_KEY"
    )


def _path_credentials(value: str) -> list:
    """API keys embedded in a URL's PATH, as literal values to redact.

    WHY THIS EXISTS: A KEY THE SCRUBBER COULD NOT SEE.

    `_url_carries_credentials` recognises a secret in the userinfo
    (`user:pass@`) or the query string (`?api-key=`). Several providers
    put the key in the PATH instead — Alchemy is
    `https://robinhood-mainnet.g.alchemy.com/v2/<key>`, Infura is
    `/v3/<key>` — so such a URL was classified as a public endpoint and
    excluded from `secret_values()` entirely.

    That was not theoretical. httpx embeds the request URL in every
    `HTTPStatusError`, so a single failed `eth_getLogs` printed the full
    Alchemy key in a traceback, and `safe_error()` passed it through
    untouched — verified: the key was absent from `secret_values()` and
    survived scrubbing. It is the same class of defect as the Helius key
    once written to logs on every transaction fetch.

    Returns the SEGMENT, not the URL. Redacting the whole URL would also
    catch the key only where the full URL appears; redacting the segment
    catches it anywhere — in a URL, in a bare provider error that quotes
    only the key — and leaves the hostname readable, which is the part
    that makes an error diagnosable.

    A segment counts when it is long, drawn from the key alphabet, and
    mixes letters with digits. That excludes ordinary path words
    (`v2`, `api`, `robinhood-mainnet`, `postgres`) while matching every
    provider key format in use here. Erring toward redaction is the safe
    direction: a false positive costs a readable path segment, a false
    negative costs a credential.
    """
    import re
    from urllib.parse import urlsplit

    try:
        path = urlsplit(value).path
    except ValueError:
        return []

    found = []
    for segment in path.split("/"):
        if (
            len(segment) >= 16
            and re.fullmatch(r"[A-Za-z0-9_\-]+", segment)
            and re.search(r"[A-Za-z]", segment)
            and re.search(r"[0-9]", segment)
        ):
            found.append(segment)
    return found


def _url_carries_credentials(value: str) -> bool:
    """Does this URL actually embed a secret?

    `DATABASE_URL` carries a password in its userinfo and Helius URLs
    carry the key in the query string. `SOLANA_RPC_HTTP_URL` is a public
    endpoint, and scrubbing it would destroy diagnostics for no gain.
    """
    from urllib.parse import urlsplit

    try:
        parts = urlsplit(value)
    except ValueError:
        return True          # unparseable: fail closed
    return bool(parts.username or parts.password or parts.query)


def safe_error(exc) -> str:
    """The one way to turn an exception into text that may be PERSISTED.

    Every `f"{type(e).__name__}: {e}"` in the codebase was a place a
    credentialled provider URL could be written into a database column —
    `tracked_wallets.last_ingestion_error`, `system_events.details`, job
    failure records — where the structlog processor cannot reach it.

    Keeps the exception type, because a scrubbed error still has to be
    diagnosable, and bounds the length to fit the narrowest column that
    stores one (`last_ingestion_error`, 512 chars).
    """
    if isinstance(exc, BaseException):
        text = f"{type(exc).__name__}: {exc}"
    else:
        text = str(exc)
    return scrub_secrets(text)[:512]


def scrub_secrets(obj):
    """Remove every configured credential from `obj`, recursively.

    Handles the shapes credentials actually travel in: log event dicts,
    exception messages, `SystemEvent.details`, trace detail payloads and
    the lists nested inside them. Non-string leaves are returned
    untouched, so numbers and booleans keep their types.
    """
    secrets = secret_values()
    if not secrets:
        return obj
    return _scrub(obj, secrets)


def _scrub(obj, secrets):
    if isinstance(obj, str):
        for secret in secrets:
            if secret in obj:
                obj = obj.replace(secret, "***REDACTED***")
        return obj
    if isinstance(obj, dict):
        return {k: _scrub(v, secrets) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        scrubbed = [_scrub(v, secrets) for v in obj]
        return type(obj)(scrubbed) if isinstance(obj, tuple) else scrubbed
    if isinstance(obj, BaseException):
        return _scrub(str(obj), secrets)
    return obj


def _scrub_processor(logger, method_name, event_dict):
    """structlog processor: no event escapes carrying a credential.

    Placed in the chain rather than at call sites because the call sites
    are the part that keeps being forgotten — `logger.error(...,
    error=str(e))` is the natural thing to write, and it leaked.
    """
    return scrub_secrets(event_dict)


def get_logger(name: str | None = None) -> structlog.stdlib.BoundLogger:
    """Get a structured logger instance."""
    return structlog.get_logger(name)


def redact_url(url: str) -> str:
    """An endpoint identity safe to log: no credential, in any position.

    Provider URLs carry credentials in several places at once. Helius puts
    the API key in the query string, so
    `wss://mainnet.helius-rpc.com/?api-key=<KEY>` was logged as
    `url[:50] + "..."` — which kept the first twelve characters of a
    thirty-six character key, on every connect and every reconnect.
    Truncation is the wrong tool: it leaks whatever happens to fall inside
    the window, and the window moves when the host name changes.

    This parses instead. Scheme, host, port and path identify an endpoint,
    which is all a log line needs. Query VALUES are redacted wholesale
    rather than by name — a blocklist of credential-ish parameter names
    only covers the ones someone thought of — and userinfo is masked
    entirely, because token-as-username auth puts the credential in the
    username field.

    Fails closed: a URL that cannot be parsed yields its scheme and
    nothing else, rather than being echoed in the hope it was harmless.
    """
    from urllib.parse import parse_qsl, urlencode, urlsplit

    if not isinstance(url, str) or "://" not in url:
        return "<unparseable-url>"

    scheme = url.split("://", 1)[0]
    try:
        parts = urlsplit(url)
        host = parts.hostname
        port = parts.port
    except ValueError:
        return f"{scheme}://<unparseable-url>"

    if not host:
        return f"{scheme}://<unparseable-url>"

    authority = f"[{host}]" if ":" in host else host      # IPv6 literal
    if port:
        authority = f"{authority}:{port}"
    if parts.username or parts.password:
        # The WHOLE userinfo is masked, not just the password. A username
        # is not always a name: token-as-username auth puts the credential
        # there, and `https://<TOKEN>@host` would otherwise be logged
        # verbatim. Keeping it was worth a little diagnostic value and was
        # not worth the leak — my own test caught this.
        authority = f"****@{authority}"

    safe = f"{parts.scheme}://{authority}{parts.path}"

    if parts.query:
        # Names kept for diagnostics, every value masked. A credential
        # cannot hide in a parameter nobody thought to blocklist.
        try:
            pairs = [(k, "****") for k, _ in
                     parse_qsl(parts.query, keep_blank_values=True)]
        except Exception:
            return f"{safe}?<unparseable-query>"
        if pairs:
            safe = f"{safe}?{urlencode(pairs)}"

    return safe
