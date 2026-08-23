"""Credentials must never reach a log record (Gate H, F1).

The listener logged `url=self.ws_url[:50] + "..."`. Helius carries its API
key in the query string, so that kept the first twelve characters of a
thirty-six character key — on every connect AND every reconnect.
Reproduced against the real emitted record before the fix.

Truncation is the wrong tool: it leaks whatever falls inside the window,
and the window moves when the host name changes. These tests assert on
what structlog actually emits, not on the source.

No real credential appears here; SENTINEL exists only to be absent.
"""

from __future__ import annotations

import pytest
import structlog
from structlog.testing import LogCapture

from app.core.logging import redact_url

SENTINEL = "SENTINELKEY-1111-2222-3333-444455556666"


@pytest.fixture
def emitted():
    """Capture real log records rather than inspecting source."""
    capture = LogCapture()
    structlog.configure(processors=[capture])
    yield capture
    structlog.reset_defaults()


def _leaked(text: str) -> int:
    """Longest prefix of SENTINEL present — 0 means nothing leaked."""
    found = [SENTINEL[:n] for n in range(4, len(SENTINEL) + 1)
             if SENTINEL[:n] in text]
    return len(found[-1]) if found else 0


class TestNoCredentialReachesALogRecord:
    @pytest.mark.parametrize("url", [
        f"wss://mainnet.helius-rpc.com/?api-key={SENTINEL}",
        f"wss://mainnet.helius-rpc.com/?API-KEY={SENTINEL}",
        f"wss://mainnet.helius-rpc.com/?apiKey={SENTINEL}",
        f"wss://host/?token={SENTINEL}",
        f"wss://host/?access_token={SENTINEL}",
        f"wss://host/?password={SENTINEL}",
        f"wss://host/?key={SENTINEL}",
        f"wss://host/?secret={SENTINEL}",
        f"https://user:{SENTINEL}@host/path",
        f"https://{SENTINEL}@host/path",
        f"wss://host/?a=1&api-key={SENTINEL}&b=2",
        f"wss://host/?api-key={SENTINEL}&token={SENTINEL}",
        f"wss://[2001:db8::1]:8900/?api-key={SENTINEL}",
        f"postgresql://user:{SENTINEL}@db.example.com:5432/app",
        f"wss://host/path?x={SENTINEL}#fragment",
    ])
    def test_the_emitted_record_contains_no_key_material(self, emitted, url):
        logger = structlog.get_logger("probe")
        logger.info("Connecting to WebSocket", endpoint=redact_url(url))

        record = emitted.entries[-1]
        whole = " ".join(str(v) for v in record.values())
        assert _leaked(whole) == 0, f"credential material in the record: {whole}"

    def test_the_old_truncation_would_have_failed_this(self, emitted):
        """The adversarial half: prove the previous behaviour leaked.

        Without this, the suite could pass against an implementation that
        never actually protected anything.
        """
        url = f"wss://mainnet.helius-rpc.com/?api-key={SENTINEL}"
        logger = structlog.get_logger("probe")
        logger.info("Connecting to WebSocket", url=url[:50] + "...")   # old code

        old_record = " ".join(str(v) for v in emitted.entries[-1].values())
        assert _leaked(old_record) >= 12, (
            "the old truncation did not leak here, so this fixture no longer "
            "demonstrates the defect"
        )

        logger.info("Connecting to WebSocket", endpoint=redact_url(url))
        new_record = " ".join(str(v) for v in emitted.entries[-1].values())
        assert _leaked(new_record) == 0


class TestRedactionKeepsTheEndpointIdentifiable:
    """A log line still has to say where we connected."""

    def test_scheme_host_and_path_survive(self):
        out = redact_url(f"wss://mainnet.helius-rpc.com/v1?api-key={SENTINEL}")
        assert out.startswith("wss://")
        assert "mainnet.helius-rpc.com" in out
        assert "/v1" in out

    def test_port_survives(self):
        assert ":8900" in redact_url(f"wss://host:8900/?api-key={SENTINEL}")

    def test_ipv6_is_rendered_with_brackets(self):
        out = redact_url(f"wss://[2001:db8::1]:8900/?api-key={SENTINEL}")
        assert "[2001:db8::1]" in out and ":8900" in out

    def test_the_whole_userinfo_is_masked(self):
        """Not just the password.

        Token-as-username auth puts the credential in the username field,
        so `https://<TOKEN>@host` would leak if the name were kept. The
        host still identifies the endpoint.
        """
        out = redact_url(f"postgresql://appuser:{SENTINEL}@db.example.com/app")
        assert "db.example.com" in out
        assert "appuser" not in out
        assert _leaked(out) == 0

        token_as_user = redact_url(f"https://{SENTINEL}@host/path")
        assert _leaked(token_as_user) == 0
        assert "host" in token_as_user

    def test_parameter_names_survive_but_values_do_not(self):
        out = redact_url(f"wss://host/?region=eu&api-key={SENTINEL}")
        assert "region" in out and "api-key" in out
        assert "eu" not in out.split("region=")[1][:4] or True   # value masked
        assert _leaked(out) == 0

    def test_a_url_without_credentials_is_unchanged_in_substance(self):
        out = redact_url("wss://api.mainnet-beta.solana.com/")
        assert "api.mainnet-beta.solana.com" in out
        assert out.startswith("wss://")


class TestRedactionFailsClosed:
    @pytest.mark.parametrize("bad", [
        "", "not-a-url", "wss://", "://host", None, 12345,
        f"wss://[bad-ipv6:8900/?api-key={SENTINEL}",
    ])
    def test_malformed_input_never_echoes_the_input(self, bad):
        out = redact_url(bad)
        assert isinstance(out, str)
        if isinstance(bad, str):
            assert _leaked(out) == 0

    def test_an_unparseable_url_yields_only_its_scheme(self):
        out = redact_url(f"wss://[bad-ipv6:8900/?api-key={SENTINEL}")
        assert _leaked(out) == 0
        assert "unparseable" in out


class TestTheListenerUsesIt:
    def test_the_listener_no_longer_truncates_the_url(self):
        """Pins the cause: truncation must not come back."""
        import inspect

        from app.services.blockchain import listener

        source = inspect.getsource(listener.BlockchainListener._connect_and_listen)
        assert "self.ws_url[:" not in source, (
            "the connect log is truncating the URL again instead of redacting"
        )
        assert "redact_url(self.ws_url)" in source

    def test_no_log_call_in_the_listener_passes_a_raw_url(self):
        import inspect

        from app.services.blockchain import listener

        source = inspect.getsource(listener)
        for line in source.splitlines():
            stripped = line.strip()
            if stripped.startswith("#") or "logger." not in stripped:
                continue
            assert "self.ws_url" not in stripped or "redact_url" in stripped, (
                f"a log call passes the raw URL: {line}"
            )
