"""A provider key in a URL's PATH must be scrubbed like any other.

`_url_carries_credentials` recognised a secret in the userinfo or the
query string. Alchemy — this deployment's Robinhood Chain RPC — puts the
key in the path, `https://robinhood-mainnet.g.alchemy.com/v2/<key>`, so
`ROBINHOOD_RPC_URL` was classified as a public endpoint and excluded from
`secret_values()`.

Observed, not hypothesised: an `eth_getLogs` over too wide a block range
returned 400, httpx raised `HTTPStatusError` with the full request URL in
its message, and the traceback printed the key. `safe_error()` on the
same exception returned it unchanged.

Fixtures are assembled at runtime so this file's own source never
contains a key-shaped URL for the archive scanner to flag.
"""

from __future__ import annotations

import httpx
import pytest

from app.core.config import settings
from app.core.logging import _path_credentials, safe_error, secret_values

FAKE_KEY = "Zq7fTe" + "stKey0000" + "notReal1234"
HOST = "robinhood-mainnet.g.alchemy.com"
RPC_URL = f"https://{HOST}/v2/{FAKE_KEY}"
WS_URL = f"wss://{HOST}/v2/{FAKE_KEY}"


def _http_400_for(url: str) -> httpx.HTTPStatusError:
    """The exact exception shape that leaked: httpx quotes the URL."""
    request = httpx.Request("POST", url)
    return httpx.HTTPStatusError(
        f"Client error '400 Bad Request' for url '{url}'",
        request=request,
        response=httpx.Response(400, request=request),
    )


@pytest.fixture
def alchemy_configured(monkeypatch):
    monkeypatch.setattr(settings, "ROBINHOOD_RPC_URL", RPC_URL)
    monkeypatch.setattr(settings, "ROBINHOOD_WS_URL", WS_URL)


class TestThePathKeyIsASecret:
    def test_it_is_discovered(self, alchemy_configured):
        assert FAKE_KEY in secret_values()

    def test_the_leaking_exception_is_scrubbed(self, alchemy_configured):
        out = safe_error(_http_400_for(RPC_URL))
        assert FAKE_KEY not in out, out

    def test_the_websocket_url_is_scrubbed(self, alchemy_configured):
        assert FAKE_KEY not in safe_error(RuntimeError(f"connect {WS_URL}"))

    def test_the_bare_key_is_scrubbed(self, alchemy_configured):
        """A provider error can quote the key without the URL around it —
        which is why the SEGMENT is the secret, not the whole URL."""
        assert FAKE_KEY not in safe_error(f"invalid api key {FAKE_KEY}")

    def test_the_host_stays_readable(self, alchemy_configured):
        """The hostname is what makes the error diagnosable."""
        out = safe_error(_http_400_for(RPC_URL))
        assert HOST in out and "400" in out, out

    def test_the_ws_key_is_found_when_only_the_ws_url_is_set(
        self, monkeypatch,
    ):
        """Discovery is per setting, not inferred from the RPC URL."""
        monkeypatch.setattr(settings, "ROBINHOOD_RPC_URL", "")
        monkeypatch.setattr(settings, "ROBINHOOD_WS_URL", WS_URL)
        assert FAKE_KEY in secret_values()


class TestNoFalsePositives:
    """Redacting ordinary path words would corrupt every log line."""

    @pytest.mark.parametrize("url", [
        "https://rpc.mainnet.chain.robinhood.com",
        "https://api.mainnet-beta.solana.com",
        "https://lite-api.jup.ag/swap/v1",
        "https://api.helius.xyz/v0/addresses/transactions",
        "https://robinhood-mainnet.g.alchemy.com/v2/",
        "https://robinhood-mainnet.g.alchemy.com/v2/<key>",
        "",
    ])
    def test_an_endpoint_without_a_key_yields_nothing(self, url):
        assert _path_credentials(url) == []

    def test_a_public_endpoint_is_not_redacted(self, monkeypatch):
        monkeypatch.setattr(
            settings, "ROBINHOOD_RPC_URL",
            "https://rpc.mainnet.chain.robinhood.com",
        )
        monkeypatch.setattr(settings, "ROBINHOOD_WS_URL", "")
        out = safe_error(RuntimeError(
            "timeout for url 'https://rpc.mainnet.chain.robinhood.com'"
        ))
        assert "rpc.mainnet.chain.robinhood.com" in out


class TestProviderKeyFormats:
    @pytest.mark.parametrize("url, key", [
        (f"https://{HOST}/v2/{FAKE_KEY}", FAKE_KEY),
        # Infura: 32 lowercase hex characters.
        ("https://mainnet.infura.io/v3/" + "0a1b2c3d" * 4, "0a1b2c3d" * 4),
        # QuickNode: key segment followed by a trailing slash.
        ("https://x.quiknode.pro/" + "9f8e7d6c" * 5 + "/", "9f8e7d6c" * 5),
    ])
    def test_the_key_segment_is_extracted(self, url, key):
        assert key in _path_credentials(url)
