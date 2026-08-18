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
    RemoteSuiteNotPermitted,
    UnsafeDatabaseName,
    WrongRemoteTarget,
    assert_is_intended_supabase,
    assert_safe_database_name,
    assert_collection_permitted,
    is_acceptance_path,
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


class TestTheRemoteBoundaryIsStructural:
    """The suite must not be able to reach the remote database.

    `assert_collection_permitted` is enforced in `pytest_collection_modifyitems`,
    so it applies to every invocation. These tests call it directly with
    the paths pytest would collect; the subprocess tests below prove the
    hook is actually wired in.
    """

    INTEGRATION = "tests/integration/test_live_to_paper.py"
    ACCEPTANCE = "tests/acceptance/test_remote_readonly.py"

    def test_normal_run_is_unaffected(self, monkeypatch):
        monkeypatch.delenv("WALLET_AUTOPILOT_ACCEPTANCE", raising=False)
        assert_collection_permitted([self.INTEGRATION, self.ACCEPTANCE])

    def test_acceptance_suite_alone_is_permitted(self, monkeypatch):
        monkeypatch.setenv("WALLET_AUTOPILOT_ACCEPTANCE", "1")
        assert_collection_permitted([self.ACCEPTANCE])

    def test_integration_tests_are_refused_remotely(self, monkeypatch):
        monkeypatch.setenv("WALLET_AUTOPILOT_ACCEPTANCE", "1")
        monkeypatch.delenv("WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION", raising=False)
        with pytest.raises(RemoteSuiteNotPermitted):
            assert_collection_permitted([self.INTEGRATION])

    def test_whole_suite_is_refused_remotely(self, monkeypatch):
        """The exact bypass this boundary exists to close."""
        monkeypatch.setenv("WALLET_AUTOPILOT_ACCEPTANCE", "1")
        monkeypatch.delenv("WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION", raising=False)
        with pytest.raises(RemoteSuiteNotPermitted) as caught:
            assert_collection_permitted([self.ACCEPTANCE, self.INTEGRATION])
        assert "tests/acceptance" in str(caught.value)

    def test_mutation_needs_both_switches(self, monkeypatch):
        monkeypatch.setenv("WALLET_AUTOPILOT_ACCEPTANCE", "1")

        monkeypatch.setenv("WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION", "1")
        assert_collection_permitted([self.INTEGRATION])       # both → allowed

        monkeypatch.setenv("WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION", "0")
        with pytest.raises(RemoteSuiteNotPermitted):
            assert_collection_permitted([self.INTEGRATION])   # one → refused

    def test_mutation_switch_alone_grants_nothing(self, monkeypatch):
        """Without the acceptance opt-in the run is local anyway."""
        monkeypatch.delenv("WALLET_AUTOPILOT_ACCEPTANCE", raising=False)
        monkeypatch.setenv("WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION", "1")
        assert not acceptance_mode()
        assert parse_host(resolve_test_database_url()) in ALLOWED_TEST_HOSTS

    @pytest.mark.parametrize("path", [
        "tests/integration/acceptance_helpers.py",
        "tests/unit/test_acceptance_thing.py",
        "tests/integration/acceptance/test_x.py",
    ])
    def test_lookalike_paths_do_not_pass_as_the_acceptance_suite(
        self, monkeypatch, path
    ):
        """Path matching is by segment, so a name cannot smuggle a test in."""
        monkeypatch.setenv("WALLET_AUTOPILOT_ACCEPTANCE", "1")
        monkeypatch.delenv("WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION", raising=False)
        assert not is_acceptance_path(path)
        with pytest.raises(RemoteSuiteNotPermitted):
            assert_collection_permitted([path])

    def test_absolute_acceptance_paths_are_recognised(self):
        """pytest hands the hook absolute paths, not repo-relative ones."""
        assert is_acceptance_path(
            "/Users/someone/proj/backend/tests/acceptance/test_remote_readonly.py"
        )


class TestTheHookIsActuallyWired:
    """Prove the policy holds for a real `pytest` invocation.

    Calling the function directly would pass even if nobody had connected
    it to pytest. These run the real binary in a subprocess.
    """

    @staticmethod
    def _run(args, env_extra):
        import subprocess
        import sys

        env = dict(os.environ)
        env.pop("WALLET_AUTOPILOT_ACCEPTANCE", None)
        env.pop("WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION", None)
        env.update(env_extra)
        return subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", *args],
            capture_output=True, text=True, env=env,
            # backend/, the rootdir pytest expects.
            cwd=os.path.dirname(os.path.dirname(
                os.path.dirname(os.path.abspath(__file__))
            )),
            timeout=120,
        )

    def test_direct_pytest_cannot_bypass_the_policy(self):
        """`WALLET_AUTOPILOT_ACCEPTANCE=1 pytest tests/` must fail."""
        result = self._run(["tests/integration"], {"WALLET_AUTOPILOT_ACCEPTANCE": "1"})
        assert result.returncode != 0, (
            "a direct pytest invocation reached the remote database"
        )
        assert "tests/acceptance" in (result.stdout + result.stderr)

    def test_ordinary_collection_still_works(self):
        result = self._run(["tests/integration"], {})
        assert result.returncode == 0, result.stdout + result.stderr

    def test_both_switches_permit_collection(self):
        result = self._run(["tests/integration"], {
            "WALLET_AUTOPILOT_ACCEPTANCE": "1",
            "WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION": "1",
        })
        assert result.returncode == 0, result.stdout + result.stderr


class TestTheRemoteTargetMustBeTheIntendedProject:
    """Being remote is not enough to be the right database.

    Without an identity check the acceptance script would happily report
    success against an unrelated production database that merely happens
    to be remote.
    """

    SUPABASE_URL = "https://abcdefghijklmnopqrst.supabase.co"
    POOLER = (
        f"{D}://postgres.abcdefghijklmnopqrst:pw"
        "@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres"
    )

    def test_the_configured_project_is_accepted(self):
        ref = assert_is_intended_supabase(self.POOLER, self.SUPABASE_URL)
        assert ref == "abcdefghijklmnopqrst"

    def test_a_direct_connection_is_accepted(self):
        direct = f"{D}://postgres:pw@db.abcdefghijklmnopqrst.supabase.co:5432/postgres"
        assert assert_is_intended_supabase(direct, self.SUPABASE_URL)

    def test_a_different_supabase_project_is_refused(self):
        """Remote, genuinely Supabase, and still the wrong database."""
        other = (
            f"{D}://postgres.zzzzzzzzzzzzzzzzzzzz:pw"
            "@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres"
        )
        with pytest.raises(WrongRemoteTarget):
            assert_is_intended_supabase(other, self.SUPABASE_URL)

    def test_a_local_target_is_refused(self):
        with pytest.raises(WrongRemoteTarget):
            assert_is_intended_supabase(DEFAULT_TEST_DATABASE_URL, self.SUPABASE_URL)

    def test_an_unrelated_remote_database_is_refused(self):
        unrelated = f"{D}://postgres:pw@prod-db.someone-else.com:5432/postgres"
        with pytest.raises(WrongRemoteTarget):
            assert_is_intended_supabase(unrelated, self.SUPABASE_URL)

    def test_missing_configuration_is_refused_not_skipped(self):
        for missing in (None, ""):
            with pytest.raises(WrongRemoteTarget):
                assert_is_intended_supabase(self.POOLER, missing)

    def test_malformed_urls_are_refused(self):
        with pytest.raises((WrongRemoteTarget, UnsafeTestDatabase)):
            assert_is_intended_supabase("not-a-url", self.SUPABASE_URL)
        with pytest.raises((WrongRemoteTarget, UnsafeTestDatabase)):
            assert_is_intended_supabase(self.POOLER, "not-a-url")

    def test_the_check_never_reveals_credentials(self):
        other = (
            f"{D}://postgres.zzzzzzzzzzzzzzzzzzzz:sup3rs3cret"
            "@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres"
        )
        with pytest.raises(WrongRemoteTarget) as caught:
            assert_is_intended_supabase(other, self.SUPABASE_URL)
        assert "sup3rs3cret" not in str(caught.value)

    def test_the_real_configuration_agrees_with_itself(self):
        """The live .env must satisfy the check the script performs."""
        from app.core.config import settings

        if not settings.SUPABASE_URL:
            pytest.skip("SUPABASE_URL not configured in this environment")
        ref = assert_is_intended_supabase(
            settings.DATABASE_URL, settings.SUPABASE_URL
        )
        assert ref  # identifier only; never asserted against a literal


class TestDatabaseNameValidation:
    """DROP/CREATE DATABASE cannot be parameterised, so the name is
    validated against an allowlist rather than escaped."""

    def test_the_test_database_is_allowed(self):
        assert assert_safe_database_name("wallet_autopilot_test") == (
            "wallet_autopilot_test"
        )

    @pytest.mark.parametrize("name", [
        'wallet_autopilot_test"; DROP DATABASE postgres; --',
        "wallet_autopilot_test; DROP DATABASE postgres",
        'wallet"; --',
        "wallet autopilot test",
        "wallet\ttest",
        "wallet\ntest",
        "wallet'test",
        "WALLET_AUTOPILOT_TEST",
        "1wallet",
        "",
        "x" * 64,
    ])
    def test_malformed_or_malicious_names_are_refused(self, name):
        with pytest.raises(UnsafeDatabaseName):
            assert_safe_database_name(name)

    @pytest.mark.parametrize("name", ["postgres", "template1", "wallet_autopilot"])
    def test_real_databases_are_refused_even_though_well_formed(self, name):
        """The development and system databases must never be dropped."""
        with pytest.raises(UnsafeDatabaseName):
            assert_safe_database_name(name)

    def test_a_non_string_is_refused(self):
        with pytest.raises(UnsafeDatabaseName):
            assert_safe_database_name(None)

    def test_the_bootstrap_validates_before_interpolating(self):
        """The admin-URL helper must refuse a hostile database name."""
        import importlib.util
        import os

        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__)))),
            "..", "scripts", "bootstrap_test_db.py",
        )
        spec = importlib.util.spec_from_file_location("bootstrap_probe", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        hostile = f"{D}://postgres:postgres@127.0.0.1:5433/evil; DROP DATABASE x"
        with pytest.raises(UnsafeDatabaseName):
            module._admin_url(hostile)

        admin, target = module._admin_url(DEFAULT_TEST_DATABASE_URL)
        assert target == "wallet_autopilot_test"
        assert admin.endswith("/postgres")
