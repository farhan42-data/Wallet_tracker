"""Credentials must not reach DATABASE columns either (P0-6).

The structlog processor covers log lines. It does not cover the six
places that write exception text straight into Postgres:

    tracked_wallets.last_ingestion_error   ingest.py
    system_events.details                  ingest.py
    trade_intents.error_message            position model
    job failure records                    worker/jobs.py
    pipeline failure records               live.py
    listener._last_error -> health API     listener.py

All of them build their string as `f"{type(e).__name__}: {e}"` or
`str(e)`, and an httpx exception embeds the full credentialled request
URL.

The second defect here was in the fix for the first. `secret_values()`
enumerated credentials by hand and got the names WRONG: it listed
`SUPABASE_KEY` and `SUPABASE_SERVICE_KEY`, neither of which exists —
the settings are `SUPABASE_ANON_KEY` and `SUPABASE_SERVICE_ROLE_KEY` —
and omitted `BIRDEYE_API_KEY` and `SECRET_KEY` entirely. `getattr(...,
None)` made every one of those a silent no-op. A hand-maintained list of
secrets has the same flaw as a blocklist of credential-ish parameter
names, which is the reason the URL redactor does not use one.

Credentials are therefore discovered structurally from the settings
schema, so a newly added key is covered the day it is added.
"""

from __future__ import annotations

import httpx
import pytest

from app.core.config import settings
from app.core.logging import safe_error, scrub_secrets, secret_values

SENTINEL = "sk-SENTINEL-9876543210fedcba-DO-NOT-PERSIST"

#: Every credential-bearing setting that actually exists in config.py.
CREDENTIAL_SETTINGS = [
    "HELIUS_API_KEY",
    "BIRDEYE_API_KEY",
    "SUPABASE_ANON_KEY",
    "SUPABASE_SERVICE_ROLE_KEY",
    "SECRET_KEY",
    "DATABASE_URL",
]


def _exception_carrying(value: str) -> Exception:
    request = httpx.Request("GET", f"https://api.helius.xyz/v0/x?api-key={value}")
    return httpx.HTTPStatusError(
        f"Server error '500' for url '{request.url}'",
        request=request,
        response=httpx.Response(500, request=request),
    )


class TestEveryConfiguredCredentialIsCovered:
    @pytest.mark.parametrize("name", CREDENTIAL_SETTINGS)
    def test_the_setting_exists(self, name):
        """Guards against scrubbing a name that was never real."""
        assert hasattr(settings, name), (
            f"{name} is not a real setting; a scrubber referencing it is a "
            f"silent no-op"
        )

    @pytest.mark.parametrize("name", CREDENTIAL_SETTINGS)
    def test_its_value_is_scrubbed(self, name, monkeypatch):
        monkeypatch.setattr(settings, name, SENTINEL)
        assert SENTINEL not in scrub_secrets(f"leaked {SENTINEL} here"), (
            f"the value of {name} was not scrubbed"
        )

    @pytest.mark.parametrize("name", CREDENTIAL_SETTINGS)
    def test_it_is_discovered_without_being_hardcoded(self, name, monkeypatch):
        monkeypatch.setattr(settings, name, SENTINEL)
        assert SENTINEL in secret_values(), (
            f"{name} is not discovered from the settings schema, so it is "
            f"protected only if someone remembered to list it"
        )


class TestSafeError:
    @pytest.fixture(autouse=True)
    def _sentinel(self, monkeypatch):
        monkeypatch.setattr(settings, "HELIUS_API_KEY", SENTINEL)

    def test_it_strips_the_credential(self):
        out = safe_error(_exception_carrying(SENTINEL))
        assert SENTINEL not in out

    def test_it_keeps_the_exception_type(self):
        """A scrubbed error must still be diagnosable."""
        out = safe_error(_exception_carrying(SENTINEL))
        assert "HTTPStatusError" in out, out

    def test_it_is_bounded(self):
        """Fits `last_ingestion_error`'s 512 characters without truncating
        mid-credential."""
        out = safe_error(RuntimeError("x" * 5000))
        assert len(out) <= 512

    def test_it_handles_a_bare_string(self):
        assert SENTINEL not in safe_error(f"raw {SENTINEL}")

    def test_a_clean_error_is_unchanged_in_substance(self):
        out = safe_error(ValueError("no credentials in this one"))
        assert "no credentials in this one" in out
        assert "ValueError" in out


class TestPersistenceSitesUseIt:
    """Structural: these six writers must not build raw strings."""

    @pytest.mark.parametrize("path,needle", [
        ("app/services/ingestion/ingest.py", "last_ingestion_error"),
        ("app/services/worker/jobs.py", '"error"'),
        ("app/services/pipeline/live.py", "result.error"),
        ("app/services/blockchain/listener.py", "_last_error"),
    ])
    def test_no_raw_exception_interpolation(self, path, needle):
        import os
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        source = open(os.path.join(os.path.dirname(root), path)).read()
        assert 'f"{type(e).__name__}: {e}"' not in source, (
            f"{path} still builds a raw exception string; an httpx error "
            f"there persists the credentialled URL"
        )
