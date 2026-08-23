"""Third-party stdlib loggers must not leak credentials to stdout.

THE DEFECT, OBSERVED ON A LIVE RUN

`_scrub_processor` sits in structlog's processor chain, so it covers
what this application logs. It does not cover what LIBRARIES log, and
httpx logs full request URLs at INFO. The backend log contained:

    HTTP Request: POST
    https://api.helius.xyz/v0/transactions?api-key=<the real key>

once per transaction fetch — the provider credential in plaintext, on
the same stdout a deployment ships to its log aggregator.
`secret_values()` already knew that key; nothing consulted it here.

WHY THE PROPAGATION CASE IS THE WHOLE TEST

The obvious fix — `logging.getLogger().addFilter(...)` — does not work,
and fails in a way that passes a careless test. A filter on a Logger
runs only for records logged through THAT logger. A child logger like
`httpx` propagates to the root logger's HANDLERS via `callHandlers`,
which consults handler-level filters and never the ancestor logger's
own. So a root-logger filter scrubs a record logged directly on the
root, and leaks every httpx line.

`test_child_logger_is_scrubbed` is therefore the test that matters:
it logs through a child logger, exactly as httpx does. The
direct-logging test alone would have passed against the broken fix.
"""

from __future__ import annotations

import io
import logging

import pytest

from app.core.logging import (
    _ScrubbingFilter, _install_stdlib_scrubbing, secret_values,
)


@pytest.fixture
def captured_root():
    """A root logger with one stream handler, scrubbing installed.

    Restores the real handlers afterwards: leaving a test's handler on
    the root logger would silently redirect every later test's output.
    """
    root = logging.getLogger()
    original_handlers = root.handlers[:]
    original_level = root.level

    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(logging.Formatter("%(message)s"))
    root.handlers = [handler]
    root.setLevel(logging.INFO)

    _install_stdlib_scrubbing()

    yield stream

    root.handlers = original_handlers
    root.setLevel(original_level)


def _a_real_secret() -> str:
    secrets = secret_values()
    if not secrets:
        pytest.skip("No credentials configured in this environment.")
    return secrets[0]


def test_child_logger_is_scrubbed(captured_root):
    """The httpx case. This is the one a logger-level filter fails."""
    secret = _a_real_secret()

    logging.getLogger("httpx").info(
        "HTTP Request: POST https://api.helius.xyz/v0/tx?api-key=%s "
        '"HTTP/1.1 200 OK"',
        secret,
    )

    out = captured_root.getvalue()
    assert secret not in out, (
        "A child logger leaked a credential to stdout. If the filter was "
        "attached to the root LOGGER rather than its HANDLERS, this is "
        "exactly the failure: propagated records skip ancestor logger "
        "filters."
    )
    assert "***REDACTED***" in out


def test_lazy_percent_argument_is_scrubbed(captured_root):
    """`log.info("%s", url)` keeps the value in `record.args`.

    Scrubbing `record.msg` alone leaves the credential in the arguments,
    where the formatter interpolates it back in at render time.
    """
    secret = _a_real_secret()

    logging.getLogger("some.library").warning("connecting to %s", secret)

    out = captured_root.getvalue()
    assert secret not in out
    assert "***REDACTED***" in out


def test_exception_text_is_scrubbed(captured_root):
    """A credentialled URL inside an exception message."""
    secret = _a_real_secret()

    try:
        raise ConnectionError(f"failed to reach https://x/?api-key={secret}")
    except ConnectionError:
        logging.getLogger("some.library").exception("request failed")

    out = captured_root.getvalue()
    assert secret not in out


def test_ordinary_messages_are_untouched(captured_root):
    """Scrubbing must not corrupt normal output."""
    logging.getLogger("app").info("Subscription confirmed for wallet Hw6krLf")

    out = captured_root.getvalue()
    assert "Subscription confirmed for wallet Hw6krLf" in out
    assert "***REDACTED***" not in out


def test_install_is_idempotent(captured_root):
    """setup_logging may run more than once; filters must not stack."""
    root = logging.getLogger()
    for _ in range(3):
        _install_stdlib_scrubbing()

    for handler in root.handlers:
        installed = [
            f for f in handler.filters if isinstance(f, _ScrubbingFilter)
        ]
        assert len(installed) == 1, (
            f"{len(installed)} scrubbing filters on one handler. Each "
            f"one re-scans every record; stacking them is pure cost."
        )
