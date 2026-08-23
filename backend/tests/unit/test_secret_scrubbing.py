"""No credential reaches a log line, a trace, or a persisted record.

BLOCKER 11. `redact_url` fixed the one place that logged a URL directly.
It did not fix the exception paths, and those carry the same credential:

    params = {"api-key": self.api_key}
    ...
    except Exception as e:
        logger.warning("Failed to fetch", error=str(e))

httpx builds the request URL from those params and puts it in the
exception's own message, so `str(e)` contains
`?api-key=<THE REAL KEY>`. Every provider failure — a timeout, a 429, a
malformed response — logged the key.

Redacting at each call site is the wrong shape of fix: it protects the
call sites someone remembered, and a new `logger.error(..., error=str(e))`
reintroduces the leak. The scrubber therefore runs as a structlog
processor, so it applies to every event from every logger, and is
exported for the persistence paths (SystemEvent.details, trace details)
which do not pass through the log chain.
"""

from __future__ import annotations

import httpx
import pytest
import structlog

from app.core.config import settings
from app.core.logging import scrub_secrets

SENTINEL = "sk-live-SENTINEL-0123456789abcdef-DO-NOT-LOG"


@pytest.fixture(autouse=True)
def _sentinel_key(monkeypatch):
    monkeypatch.setattr(settings, "HELIUS_API_KEY", SENTINEL)


def _provider_exception() -> Exception:
    """A real httpx error whose message embeds the credentialled URL."""
    request = httpx.Request(
        "GET",
        f"https://api.helius.xyz/v0/addresses/X/transactions?api-key={SENTINEL}",
    )
    return httpx.HTTPStatusError(
        f"Server error '500 Internal Server Error' for url "
        f"'{request.url}'",
        request=request,
        response=httpx.Response(500, request=request),
    )


class TestTheLeakIsReal:
    def test_the_exception_really_does_carry_the_key(self):
        """Guards the premise: if httpx stops doing this, say so loudly."""
        assert SENTINEL in str(_provider_exception()), (
            "the exception no longer embeds the URL; this test's premise "
            "has changed and the scrubbing tests below prove less"
        )


class TestScrubber:
    def test_scrubs_a_plain_string(self):
        out = scrub_secrets(f"boom ?api-key={SENTINEL} while fetching")
        assert SENTINEL not in out
        assert "boom" in out, "scrubbing destroyed the diagnostic message"

    def test_scrubs_an_exception_message(self):
        assert SENTINEL not in scrub_secrets(str(_provider_exception()))

    def test_scrubs_nested_structures(self):
        """SystemEvent.details and trace details are nested dicts."""
        payload = {
            "stage": "fetch",
            "error": str(_provider_exception()),
            "attempts": [{"url": f"https://x/?api-key={SENTINEL}"}],
        }
        assert SENTINEL not in repr(scrub_secrets(payload))

    def test_keeps_non_secret_content_intact(self):
        payload = {"signature": "abc123", "count": 7, "ok": True}
        assert scrub_secrets(payload) == payload

    def test_an_empty_or_absent_key_does_not_scrub_everything(
        self, monkeypatch
    ):
        """A blank secret must not turn into a match-everything rule."""
        monkeypatch.setattr(settings, "HELIUS_API_KEY", "")
        assert scrub_secrets("nothing secret here") == "nothing secret here"


class TestEveryLogEventIsScrubbed:
    """Wiring and logic, proven separately and for a reason.

    `structlog.testing.capture_logs()` REPLACES the configured processor
    chain with its own capturing processor, so a test written against it
    observes neither the scrubber nor its position — it passed against
    the unscrubbed implementation and would have certified the leak as
    fixed. These assert the two things that actually matter: the
    processor is in the real chain, and the processor scrubs.
    """

    def test_the_scrubber_is_in_the_configured_chain(self):
        from app.core.logging import _scrub_processor, setup_logging

        setup_logging()
        processors = structlog.get_config()["processors"]
        assert _scrub_processor in processors, (
            "the scrubbing processor is not installed, so no log line is "
            "protected regardless of what the scrubber does"
        )

    def test_it_runs_after_the_processors_that_render_exceptions(self):
        """format_exc_info renders a traceback that can embed the URL."""
        from app.core.logging import _scrub_processor, setup_logging

        setup_logging()
        processors = structlog.get_config()["processors"]
        assert processors.index(_scrub_processor) == len(processors) - 2, (
            "the scrubber must be the last processor before the renderer, "
            "or a processor after it can reintroduce a credential"
        )

    def test_the_processor_scrubs_a_realistic_event(self):
        from app.core.logging import _scrub_processor

        event = {
            "event": "Failed to fetch transactions",
            "log_level": "warning",
            "error": str(_provider_exception()),
        }
        out = _scrub_processor(None, "warning", event)
        assert SENTINEL not in repr(out)
        assert out["event"] == "Failed to fetch transactions"

    def test_it_covers_a_new_unguarded_call_site(self):
        """The point of doing this in the chain rather than per call."""
        from app.core.logging import _scrub_processor

        out = _scrub_processor(None, "error", {
            "event": "some future call site nobody redacted",
            "detail": f"key={SENTINEL}",
            "nested": {"deep": [f"api-key={SENTINEL}"]},
        })
        assert SENTINEL not in repr(out)
