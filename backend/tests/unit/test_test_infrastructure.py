"""Tests for the test infrastructure itself.

This suite issues real DELETE statements. The guard that decides which
database it may point at is therefore safety-critical code, and it is
tested adversarially: the interesting cases are the hostnames that LOOK
local without being local.

These are behavioural tests. Nothing here asserts on source text — each
case calls the real function and checks what it actually does.
"""

from __future__ import annotations

import os

import pytest

from tests.database import (
    ALLOWED_TEST_HOSTS,
    DEFAULT_TEST_DATABASE_URL,
    ENV_VAR,
    UnsafeTestDatabase,
    acceptance_mode,
    assert_safe_for_tests,
    is_remote_url,
    parse_host,
    redact,
    resolve_test_database_url,
)

D = "postgresql+asyncpg"


class TestLocalUrlsAreAccepted:
    @pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "db", "test-db"])
    def test_known_local_hosts_pass(self, host):
        assert_safe_for_tests(f"{D}://postgres:postgres@{host}:5433/wallet_autopilot_test")

    def test_ipv6_loopback_passes(self):
        assert_safe_for_tests(f"{D}://postgres:postgres@[::1]:5433/wallet_autopilot_test")

    def test_the_default_is_itself_safe(self):
        """The shipped default must satisfy the guard that protects it."""
        assert_safe_for_tests(DEFAULT_TEST_DATABASE_URL)
        assert parse_host(DEFAULT_TEST_DATABASE_URL) == "127.0.0.1"


class TestHostnamesThatMerelyLookLocal:
    """The whole reason the guard parses instead of substring-matching.

    Every URL here contains a local hostname as a substring and resolves
    somewhere else entirely. A substring check would accept all of them.
    """

    @pytest.mark.parametrize("host", [
        "evil-localhost.example.com",
        "localhost.example.com",
        "127.0.0.1.evil.example.com",
        "not-127.0.0.1.attacker.net",
        "localhost.attacker.io",
        "mylocalhost",
        "db.example.com",
        "test-db.example.com",
    ])
    def test_lookalike_hosts_are_refused(self, host):
        with pytest.raises(UnsafeTestDatabase):
            assert_safe_for_tests(f"{D}://postgres:postgres@{host}:5432/x")

    def test_the_parsed_host_is_the_real_one(self):
        """Sanity: the lookalikes really do parse to a non-local host."""
        assert parse_host(f"{D}://u:p@127.0.0.1.evil.example.com/x") == (
            "127.0.0.1.evil.example.com"
        )

    def test_credentials_cannot_smuggle_a_local_host(self):
        """A local name in the userinfo must not fool the guard."""
        url = f"{D}://localhost:127.0.0.1@remote.example.com:5432/x"
        assert parse_host(url) == "remote.example.com"
        with pytest.raises(UnsafeTestDatabase):
            assert_safe_for_tests(url)


class TestRemoteHostsAreRefused:
    @pytest.mark.parametrize("host", [
        "aws-0-ap-northeast-1.pooler.supabase.com",
        "db.abcdefghijkl.supabase.co",
        "some-instance.neon.tech",
        "8.8.8.8",
        "203.0.113.10",
    ])
    def test_remote_hosts_refused(self, host):
        with pytest.raises(UnsafeTestDatabase):
            assert_safe_for_tests(f"{D}://user:pass@{host}:5432/postgres")

    def test_the_supabase_pooler_shape_is_refused(self):
        """The exact URL shape this project's .env uses.

        The project reference is a placeholder on purpose — the real one
        identifies a live environment and does not belong in the repo.
        """
        url = (
            f"{D}://postgres.exampleprojectref:secret"
            "@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres"
        )
        with pytest.raises(UnsafeTestDatabase) as caught:
            assert_safe_for_tests(url)
        # The refusal must not leak the password it was handed.
        assert "secret" not in str(caught.value)

    def test_is_remote_url_agrees(self):
        assert is_remote_url(f"{D}://u:p@aws-0.pooler.supabase.com:5432/db")
        assert not is_remote_url(f"{D}://u:p@127.0.0.1:5433/db")


class TestMalformedUrlsFailClosed:
    @pytest.mark.parametrize("url", [
        "",
        "not-a-url",
        "postgresql+asyncpg://",
        "postgresql+asyncpg:///only-a-path",
        f"{D}://user:pass@:5432/db",
        f"{D}://u:p@[not-an-ipv6:5432/db",
    ])
    def test_malformed_is_refused_not_accepted(self, url):
        with pytest.raises(UnsafeTestDatabase):
            assert_safe_for_tests(url)

    def test_wrong_driver_is_refused(self):
        """SQLite would silently change the semantics under test."""
        with pytest.raises(UnsafeTestDatabase):
            assert_safe_for_tests("sqlite+aiosqlite:///:memory:")
        with pytest.raises(UnsafeTestDatabase):
            assert_safe_for_tests("postgresql://postgres@127.0.0.1:5433/x")


class TestRedaction:
    def test_password_never_survives_redaction(self):
        out = redact(f"{D}://postgres:sup3rs3cret@127.0.0.1:5433/db")
        assert "sup3rs3cret" not in out
        assert "postgres" in out and "127.0.0.1" in out

    def test_redaction_survives_a_url_with_no_credentials(self):
        assert redact(f"{D}://127.0.0.1:5433/db").endswith("127.0.0.1:5433/db")


class TestResolution:
    def test_env_var_overrides_the_default(self, monkeypatch):
        monkeypatch.setenv(ENV_VAR, f"{D}://postgres:postgres@localhost:5433/other")
        assert resolve_test_database_url().endswith("/other")

    def test_a_remote_env_var_is_refused_not_used(self, monkeypatch):
        """The failure mode this whole module exists to prevent."""
        monkeypatch.setenv(
            ENV_VAR, f"{D}://u:p@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres"
        )
        with pytest.raises(UnsafeTestDatabase):
            resolve_test_database_url()

    def test_default_when_unset(self, monkeypatch):
        monkeypatch.delenv(ENV_VAR, raising=False)
        assert resolve_test_database_url() == DEFAULT_TEST_DATABASE_URL


class TestAcceptanceOptIn:
    """Remote access requires a deliberate act, and only that act."""

    def test_acceptance_is_off_by_default(self, monkeypatch):
        monkeypatch.delenv("WALLET_AUTOPILOT_ACCEPTANCE", raising=False)
        assert acceptance_mode() is False

    def test_only_the_exact_value_enables_it(self, monkeypatch):
        for value in ("0", "", "true", "yes", "TRUE", "2"):
            monkeypatch.setenv("WALLET_AUTOPILOT_ACCEPTANCE", value)
            assert acceptance_mode() is False, value
        monkeypatch.setenv("WALLET_AUTOPILOT_ACCEPTANCE", "1")
        assert acceptance_mode() is True

    def test_acceptance_mode_permits_the_remote_host(self, monkeypatch):
        """The hatch works — and only while it is explicitly open."""
        remote = f"{D}://u:p@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres"
        monkeypatch.setenv("WALLET_AUTOPILOT_ACCEPTANCE", "1")
        assert_safe_for_tests(remote)          # allowed
        monkeypatch.setenv("WALLET_AUTOPILOT_ACCEPTANCE", "0")
        with pytest.raises(UnsafeTestDatabase):
            assert_safe_for_tests(remote)      # refused again

    def test_the_suite_currently_runs_locally(self):
        """Guards against a stray opt-in leaking into an ordinary run."""
        assert os.getenv("WALLET_AUTOPILOT_ACCEPTANCE") != "1"
        assert parse_host(resolve_test_database_url()) in ALLOWED_TEST_HOSTS
