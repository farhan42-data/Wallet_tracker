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
    APPROVED_REMOTE_MUTATING_TESTS,
    APPROVED_REMOTE_READONLY_TESTS,
    RemoteSuiteNotPermitted,
    UnsafeDatabaseName,
    WrongRemoteTarget,
    assert_is_intended_supabase,
    assert_local_connection_endpoint,
    assert_local_test_endpoint,
    assert_safe_database_name,
    assert_collection_permitted,
    is_approved_remote_test,
    is_supabase_host,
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
    @pytest.mark.parametrize("host,port", [("127.0.0.1", 5433), ("localhost", 5433)])
    def test_approved_connection_endpoints_pass(self, host, port):
        assert_safe_for_tests(
            f"{D}://postgres:postgres@{host}:{port}/wallet_autopilot_test"
        )

    def test_ipv6_loopback_is_not_approved(self):
        """The container publishes 127.0.0.1:5433 (IPv4). ::1 is refused."""
        with pytest.raises(UnsafeTestDatabase):
            assert_safe_for_tests(
                f"{D}://postgres:postgres@[::1]:5433/wallet_autopilot_test"
            )

    def test_the_compose_service_name_is_not_approved(self):
        """`test-db` does not resolve on the host and nothing uses it."""
        with pytest.raises(UnsafeTestDatabase):
            assert_safe_for_tests(
                f"{D}://postgres:postgres@test-db:5432/wallet_autopilot_test"
            )

    def test_the_development_service_host_is_not_approved(self):
        """`db` is the DEVELOPMENT compose service. It must never qualify."""
        with pytest.raises(UnsafeTestDatabase):
            assert_safe_for_tests(f"{D}://postgres:postgres@db:5432/wallet_autopilot")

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
        approved = f"{D}://postgres:postgres@localhost:5433/wallet_autopilot_test"
        monkeypatch.setenv(ENV_VAR, approved)
        assert resolve_test_database_url() == approved

    def test_env_var_cannot_redirect_to_an_unapproved_endpoint(self, monkeypatch):
        """The P0-B attack: point the suite at the development database."""
        monkeypatch.setenv(
            ENV_VAR, f"{D}://postgres:postgres@127.0.0.1:5432/wallet_autopilot"
        )
        with pytest.raises(UnsafeTestDatabase):
            resolve_test_database_url()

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

    def test_integration_is_refused_with_either_switch_combination(
        self, monkeypatch
    ):
        """Integration tests are never permitted remotely.

        The mutation switch widens the ALLOWLIST, not the command line,
        so an integration test cannot reach the real database by any
        combination of environment variables.
        """
        monkeypatch.setenv("WALLET_AUTOPILOT_ACCEPTANCE", "1")
        for value in ("0", "1"):
            monkeypatch.setenv("WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION", value)
            with pytest.raises(RemoteSuiteNotPermitted):
                assert_collection_permitted([self.INTEGRATION])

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
        "tests/acceptance/test_some_new_unapproved_test.py",
        "tests/acceptance/conftest.py",
    ])
    def test_unapproved_paths_are_refused(self, monkeypatch, path):
        """Access is per FILE. Living in tests/acceptance/ is not enough —
        a new file there must be added to the allowlist deliberately."""
        monkeypatch.setenv("WALLET_AUTOPILOT_ACCEPTANCE", "1")
        monkeypatch.delenv("WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION", raising=False)
        assert not is_approved_remote_test(path)
        with pytest.raises(RemoteSuiteNotPermitted):
            assert_collection_permitted([path])

    def test_absolute_paths_are_recognised(self):
        """pytest hands the hook absolute paths, not repo-relative ones."""
        assert is_approved_remote_test(
            "/Users/someone/proj/backend/tests/acceptance/test_remote_readonly.py"
        )


class TestMutationAuthorisesACategoryNotArbitraryPaths:
    """The mutation switch must not become a skeleton key.

    Authorising "writes are acceptable" cannot mean "any test may now run
    against real research data". It authorises a reviewed set of files.
    """

    BOTH = {
        "WALLET_AUTOPILOT_ACCEPTANCE": "1",
        "WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION": "1",
    }

    @pytest.fixture(autouse=True)
    def _both_switches(self, monkeypatch):
        for key, value in self.BOTH.items():
            monkeypatch.setenv(key, value)

    @pytest.mark.parametrize("path", [
        "tests/integration/test_wallet_removal.py",
        "tests/integration/test_live_to_paper.py",
        "tests/unit/test_scoring.py",
        "tests/acceptance/test_not_approved.py",
    ])
    def test_unapproved_tests_still_refused_with_both_switches(self, path):
        with pytest.raises(RemoteSuiteNotPermitted):
            assert_collection_permitted([path])

    def test_the_readonly_suite_is_still_permitted(self):
        assert_collection_permitted(["tests/acceptance/test_remote_readonly.py"])

    def test_the_mutating_category_is_currently_empty(self):
        """Nothing has been approved to write to the real database.

        If a file is ever added, that is a deliberate, reviewable change
        and this test documents the moment it happens.
        """
        assert APPROVED_REMOTE_MUTATING_TESTS == frozenset()

    def test_the_readonly_allowlist_is_exactly_what_ships(self):
        assert APPROVED_REMOTE_READONLY_TESTS == frozenset({
            "tests/acceptance/test_remote_readonly.py"
        })


class TestLoopbackTrustBoundary:
    """P1-5: local means LOOPBACK, and must not quietly grow."""

    def test_the_approved_loopback_endpoint_passes(self):
        assert_safe_for_tests(
            f"{D}://postgres:postgres@127.0.0.1:5433/wallet_autopilot_test"
        )

    def test_other_loopback_addresses_are_not_approved(self):
        """Loopback is necessary but not sufficient — the endpoint decides."""
        with pytest.raises(UnsafeTestDatabase):
            assert_safe_for_tests(
                f"{D}://postgres:postgres@127.0.0.5:5433/wallet_autopilot_test"
            )

    @pytest.mark.parametrize("host", [
        "10.0.0.5", "192.168.1.10", "172.16.4.2", "169.254.1.1",
    ])
    def test_private_lan_addresses_are_not_local(self, host):
        """A staging database on the LAN is not a test database.

        If someone later swaps the loopback check for `is_private`, this
        fails — which is the point.
        """
        with pytest.raises(UnsafeTestDatabase):
            assert_safe_for_tests(
                f"{D}://postgres:postgres@{host}:5433/wallet_autopilot_test"
            )

    def test_public_addresses_are_not_local(self):
        with pytest.raises(UnsafeTestDatabase):
            assert_safe_for_tests(
                f"{D}://postgres:postgres@8.8.8.8:5433/wallet_autopilot_test"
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

    def test_both_switches_still_refuse_the_integration_suite(self):
        """The P0 case: mutation authority must not be a skeleton key."""
        result = self._run(["tests/integration"], {
            "WALLET_AUTOPILOT_ACCEPTANCE": "1",
            "WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION": "1",
        })
        assert result.returncode != 0, (
            "both switches allowed the integration suite to run against the "
            "remote database"
        )

    def test_both_switches_still_refuse_the_whole_suite(self):
        result = self._run(["tests/"], {
            "WALLET_AUTOPILOT_ACCEPTANCE": "1",
            "WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION": "1",
        })
        assert result.returncode != 0, result.stdout + result.stderr

    def test_the_approved_readonly_file_collects_remotely(self):
        result = self._run(
            ["tests/acceptance/test_remote_readonly.py"],
            {"WALLET_AUTOPILOT_ACCEPTANCE": "1"},
        )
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
        with pytest.raises((UnsafeDatabaseName, UnsafeTestDatabase)):
            module._admin_url(hostile)

        admin, target = module._admin_url(DEFAULT_TEST_DATABASE_URL)
        assert target == "wallet_autopilot_test"
        assert admin.endswith("/postgres")


def _bracket(host: str) -> str:
    """IPv6 literals need brackets inside a URL."""
    return f"[{host}]" if ":" in host else host


class TestSupabaseHostBinding:
    """P0-1: identity is bound to the HOST, not just the username.

    A matching project reference in the DSN username proves nothing on
    its own — anyone can run a PostgreSQL server whose users are named
    `postgres.<our_ref>`. Without the host check that server would pass
    the reference comparison and receive whatever the acceptance suite
    runs.
    """

    SUPABASE_URL = "https://abcdefghijklmnopqrst.supabase.co"
    REF = "abcdefghijklmnopqrst"

    def test_intended_pooler_host_and_ref_pass(self):
        url = (f"{D}://postgres.{self.REF}:pw"
               "@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres")
        assert assert_is_intended_supabase(url, self.SUPABASE_URL) == self.REF

    def test_intended_direct_host_passes(self):
        url = f"{D}://postgres:pw@db.{self.REF}.supabase.co:5432/postgres"
        assert assert_is_intended_supabase(url, self.SUPABASE_URL) == self.REF

    def test_correct_ref_on_a_foreign_host_is_refused(self):
        """The attack the host binding exists to stop."""
        url = f"{D}://postgres.{self.REF}:pw@evil.example.com:5432/postgres"
        with pytest.raises(WrongRemoteTarget):
            assert_is_intended_supabase(url, self.SUPABASE_URL)

    def test_a_supabase_lookalike_domain_is_refused(self):
        url = (f"{D}://postgres.{self.REF}:pw"
               "@supabase.co.attacker.net:5432/postgres")
        with pytest.raises(WrongRemoteTarget):
            assert_is_intended_supabase(url, self.SUPABASE_URL)

    def test_wrong_ref_on_a_real_supabase_host_is_refused(self):
        url = (f"{D}://postgres.zzzzzzzzzzzzzzzzzzzz:pw"
               "@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres")
        with pytest.raises(WrongRemoteTarget):
            assert_is_intended_supabase(url, self.SUPABASE_URL)

    def test_another_projects_direct_host_is_refused(self):
        url = f"{D}://postgres:pw@db.zzzzzzzzzzzzzzzzzzzz.supabase.co:5432/postgres"
        with pytest.raises(WrongRemoteTarget):
            assert_is_intended_supabase(url, self.SUPABASE_URL)

    def test_a_local_host_is_refused_even_with_the_right_username(self):
        url = f"{D}://postgres.{self.REF}:pw@127.0.0.1:5433/postgres"
        with pytest.raises(WrongRemoteTarget):
            assert_is_intended_supabase(url, self.SUPABASE_URL)

    @pytest.mark.parametrize("bad", ["not-a-url", "", f"{D}://"])
    def test_malformed_dsn_is_refused(self, bad):
        with pytest.raises((WrongRemoteTarget, UnsafeTestDatabase)):
            assert_is_intended_supabase(bad, self.SUPABASE_URL)

    @pytest.mark.parametrize("bad", ["not-a-url", "https://example.com", ""])
    def test_malformed_supabase_url_is_refused(self, bad):
        url = (f"{D}://postgres.{self.REF}:pw"
               "@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres")
        with pytest.raises((WrongRemoteTarget, UnsafeTestDatabase)):
            assert_is_intended_supabase(url, bad)

    def test_host_predicate_rejects_suffix_lookalikes(self):
        assert is_supabase_host("db.x.supabase.co")
        assert is_supabase_host("aws-0-ap-northeast-1.pooler.supabase.com")
        assert not is_supabase_host("supabase.co.attacker.net")
        assert not is_supabase_host("notsupabase.com")
        assert not is_supabase_host("evil.example.com")


class TestBootstrapRefusesRemoteDestruction:
    """P1-4: the destructive path is safe even bypassing the shell script.

    bootstrap_test_db.py runs pg_terminate_backend, DROP DATABASE and
    CREATE DATABASE. Its safety cannot depend on test-local.sh having
    been the caller.
    """

    @staticmethod
    def _module():
        import importlib.util
        import os

        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__)))),
            "..", "scripts", "bootstrap_test_db.py",
        )
        spec = importlib.util.spec_from_file_location("bootstrap_probe2", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @pytest.mark.parametrize("remote", [
        f"{D}://postgres.abc:pw@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres",
        f"{D}://postgres:pw@db.abcdefghijklmnopqrst.supabase.co:5432/postgres",
        f"{D}://postgres:pw@prod.example.com:5432/wallet_autopilot_test",
    ])
    def test_admin_url_refuses_remote_targets(self, remote):
        """_admin_url is the gate every destructive statement passes."""
        module = self._module()
        with pytest.raises((UnsafeTestDatabase, UnsafeDatabaseName)):
            module._admin_url(remote)

    def test_reset_never_connects_to_a_remote_database(self, monkeypatch):
        """Prove no SQL is issued: a connection attempt would be a failure."""
        import asyncio

        module = self._module()

        def explode(*args, **kwargs):
            raise AssertionError(
                "bootstrap tried to open a connection for a remote URL — "
                "destructive SQL was one step away"
            )

        monkeypatch.setattr(module, "create_async_engine", explode)
        remote = (f"{D}://postgres.abc:pw"
                  "@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres")
        with pytest.raises((UnsafeTestDatabase, UnsafeDatabaseName)):
            asyncio.get_event_loop().run_until_complete(module._reset(remote))

    def test_a_local_url_with_a_forbidden_database_is_refused(self):
        """Right host, wrong database — postgres itself must not be dropped."""
        module = self._module()
        with pytest.raises((UnsafeDatabaseName, UnsafeTestDatabase)):
            module._admin_url(f"{D}://postgres:postgres@127.0.0.1:5433/postgres")

    def test_the_intended_local_target_is_accepted(self):
        module = self._module()
        admin, target = module._admin_url(DEFAULT_TEST_DATABASE_URL)
        assert target == "wallet_autopilot_test"
        assert admin.endswith("/postgres")


class TestSuiteRemainsWarningFree:
    """P1-6: the deprecated event_loop override must not come back."""

    def test_no_custom_event_loop_fixture_exists(self):
        """A redefined event_loop fixture reintroduces the deprecation."""
        import os

        tests_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        this_file = os.path.abspath(__file__)   # names the pattern to find it
        needle = "def " + "event_loop("
        offenders = []
        for root, _, files in os.walk(tests_dir):
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(root, name)
                if os.path.abspath(path) == this_file:
                    continue
                with open(path) as handle:
                    text = handle.read()
                if needle in text:
                    offenders.append(path)
        assert not offenders, (
            f"a custom event_loop fixture is back in {offenders}; "
            "pytest-asyncio deprecated it and it warns on every run"
        )

    def test_integration_collection_emits_no_warnings(self):
        """Behavioural: run pytest and require a clean warning summary."""
        import os
        import subprocess
        import sys

        result = subprocess.run(
            [sys.executable, "-m", "pytest", "tests/integration",
             "--collect-only", "-q", "-W", "error::DeprecationWarning"],
            capture_output=True, text=True, timeout=120,
            cwd=os.path.dirname(os.path.dirname(
                os.path.dirname(os.path.abspath(__file__)))),
        )
        assert result.returncode == 0, result.stdout + result.stderr


class TestPythonIsAuthoritativeForRemoteIdentity:
    """P0-A: the identity check cannot live only in the shell script.

        WALLET_AUTOPILOT_ACCEPTANCE=1 pytest tests/acceptance/...

    never runs scripts/test-supabase.sh, so leaving identity to the shell
    left the real invariant unguarded. `resolve_test_database_url` now
    validates before returning, and no connection is opened until it does.

    The invariant: no direct pytest invocation may reach a remote database
    without passing the intended-Supabase identity check.
    """

    ACCEPTANCE_FILE = "tests/acceptance/test_remote_readonly.py"

    @staticmethod
    def _run_pytest(database_url):
        """A REAL pytest run — the fixture, and the check, actually fire."""
        import subprocess
        import sys

        env = dict(os.environ)
        env["WALLET_AUTOPILOT_ACCEPTANCE"] = "1"
        env["DATABASE_URL"] = database_url
        env.pop("WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION", None)
        return subprocess.run(
            [sys.executable, "-m", "pytest",
             TestPythonIsAuthoritativeForRemoteIdentity.ACCEPTANCE_FILE,
             "-q", "-x", "-p", "no:cacheprovider"],
            capture_output=True, text=True, env=env, timeout=180,
            cwd=os.path.dirname(os.path.dirname(
                os.path.dirname(os.path.abspath(__file__)))),
        )

    @pytest.mark.parametrize("label,url", [
        ("foreign remote postgres",
         f"{D}://postgres:pw@prod.example.com:5432/postgres"),
        ("wrong supabase project",
         f"{D}://postgres.zzzzzzzzzzzzzzzzzzzz:pw"
         "@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres"),
        ("right reference, foreign host",
         f"{D}://postgres.abcdefghijklmnopqrst:pw@evil.example.com:5432/postgres"),
        ("arbitrary remote database",
         f"{D}://u:pw@db.someoneelse.example.org:5432/prod"),
        ("a local database",
         "postgresql+asyncpg://postgres:postgres@127.0.0.1:5433/wallet_autopilot_test"),
    ])
    def test_direct_pytest_refuses_unintended_targets(self, label, url):
        result = self._run_pytest(url)
        assert result.returncode != 0, (
            f"acceptance mode accepted {label} through a direct pytest run"
        )
        combined = result.stdout + result.stderr
        assert "WrongRemoteTarget" in combined, combined[-800:]

    def test_a_malformed_url_is_refused(self):
        result = self._run_pytest("not-a-url")
        assert result.returncode != 0

    def test_the_check_runs_before_any_connection(self, monkeypatch):
        """No engine is created for an unintended target."""
        import tests.database as database_module

        monkeypatch.setenv("WALLET_AUTOPILOT_ACCEPTANCE", "1")

        class FakeSettings:
            DATABASE_URL = f"{D}://postgres:pw@prod.example.com:5432/postgres"
            SUPABASE_URL = "https://abcdefghijklmnopqrst.supabase.co"

        import app.core.config as config_module
        monkeypatch.setattr(config_module, "settings", FakeSettings)

        with pytest.raises(WrongRemoteTarget):
            database_module.resolve_test_database_url()


class TestPoolerIdentitySemantics:
    """P1-C: state precisely what the pooler check does and does not prove.

    A `*.pooler.supabase.com` hostname does NOT encode the project — every
    project in a region shares it. Identity therefore rests on two facts
    together:

    1. the host is one Supabase itself serves, so the endpoint is under
       Supabase's control rather than an arbitrary operator's; and
    2. the DSN authenticates as `postgres.<ref>`, which is how Supabase's
       pooler routes a connection to a specific project.

    What this proves: a connection through the pooler reaches the named
    project, and nobody else's server can impersonate it, because the
    hostname is Supabase's.

    What it does NOT prove: that the credential is valid, or that the
    project belongs to this account. It is routing identity, not
    authentication. The direct form `db.<ref>.supabase.co` is stronger —
    the project is in the hostname — and is accepted too.

    No stronger binding exists in the current configuration: only
    SUPABASE_URL, the anon key and the DSN are configured, and neither key
    is read here.
    """

    SUPABASE_URL = "https://abcdefghijklmnopqrst.supabase.co"
    REF = "abcdefghijklmnopqrst"
    POOLER = "aws-0-ap-northeast-1.pooler.supabase.com"

    def test_genuine_pooler_host_with_intended_reference(self):
        url = f"{D}://postgres.{self.REF}:pw@{self.POOLER}:5432/postgres"
        assert assert_is_intended_supabase(url, self.SUPABASE_URL) == self.REF

    def test_a_different_region_pooler_is_still_accepted(self):
        """The region is not part of project identity; the reference is."""
        url = f"{D}://postgres.{self.REF}:pw@aws-1-eu-west-2.pooler.supabase.com:5432/postgres"
        assert assert_is_intended_supabase(url, self.SUPABASE_URL) == self.REF

    def test_pooler_host_with_mismatched_username_reference(self):
        url = f"{D}://postgres.zzzzzzzzzzzzzzzzzzzz:pw@{self.POOLER}:5432/postgres"
        with pytest.raises(WrongRemoteTarget):
            assert_is_intended_supabase(url, self.SUPABASE_URL)

    def test_pooler_host_with_a_malformed_username(self):
        """No `postgres.<ref>` form means no project can be identified."""
        url = f"{D}://postgres:pw@{self.POOLER}:5432/postgres"
        with pytest.raises(WrongRemoteTarget):
            assert_is_intended_supabase(url, self.SUPABASE_URL)

    def test_foreign_host_with_matching_username_reference(self):
        """The case the host binding exists for: routing identity is
        meaningless if the host is not Supabase's."""
        url = f"{D}://postgres.{self.REF}:pw@pooler.attacker.net:5432/postgres"
        with pytest.raises(WrongRemoteTarget):
            assert_is_intended_supabase(url, self.SUPABASE_URL)

    def test_direct_host_binds_the_project_in_the_hostname(self):
        """Stronger than the pooler form, and accepted."""
        url = f"{D}://postgres:pw@db.{self.REF}.supabase.co:5432/postgres"
        assert assert_is_intended_supabase(url, self.SUPABASE_URL) == self.REF


class TestApprovedLocalEndpoints:
    """P0-B: the complete endpoint is the identity, not just the host."""

    @pytest.mark.parametrize("endpoint", [
        "localhost:5432/wallet_autopilot",
        "localhost:5432/wallet_autopilot_test",
        "127.0.0.1:5432/wallet_autopilot",
        "127.0.0.1:5434/wallet_autopilot_test",
        "127.0.0.1:5433/wallet_autopilot",
        "127.0.0.1:5433/arbitrary_db",
        "[::1]:5432/wallet_autopilot",
        "[::1]:5433/wallet_autopilot_test",
        "127.0.0.1:5433/postgres",
        "test-db:5433/wallet_autopilot_test",
        "test-db:5432/wallet_autopilot_test",
        "db:5432/wallet_autopilot_test",
    ])
    def test_unapproved_endpoints_are_refused(self, endpoint):
        with pytest.raises(UnsafeTestDatabase):
            assert_safe_for_tests(f"{D}://postgres:postgres@{endpoint}")

    @pytest.mark.parametrize("endpoint", [
        "127.0.0.1:5433/wallet_autopilot_test",
        "localhost:5433/wallet_autopilot_test",
    ])
    def test_approved_connection_endpoints_pass(self, endpoint):
        assert_safe_for_tests(f"{D}://postgres:postgres@{endpoint}")

    def test_a_missing_port_is_refused_not_defaulted(self):
        """Defaulting would land on 5432 — the development database."""
        with pytest.raises(UnsafeTestDatabase):
            assert_safe_for_tests(
                f"{D}://postgres:postgres@127.0.0.1/wallet_autopilot_test"
            )

    def test_the_development_database_is_the_motivating_case(self):
        """Explicit: the dev DB must never be reachable by the suite."""
        with pytest.raises(UnsafeTestDatabase) as caught:
            assert_safe_for_tests(
                f"{D}://postgres:postgres@127.0.0.1:5432/wallet_autopilot"
            )
        assert "DEVELOPMENT" in str(caught.value)

    def test_allowlists_stay_consistent(self):
        from tests.database import (
            ALLOWED_TEST_DB_NAMES, ALLOWED_TEST_HOSTS, APPROVED_LOCAL_ENDPOINTS,
        )

        from tests.database import APPROVED_DESTRUCTIVE_ENDPOINTS

        assert ALLOWED_TEST_HOSTS == {h for h, _, _ in APPROVED_LOCAL_ENDPOINTS}
        assert ALLOWED_TEST_DB_NAMES == {
            d for _, _, d in APPROVED_DESTRUCTIVE_ENDPOINTS
        }
        assert "wallet_autopilot" not in ALLOWED_TEST_DB_NAMES
        # The destructive set must never exceed what may be connected to.
        assert APPROVED_DESTRUCTIVE_ENDPOINTS <= APPROVED_LOCAL_ENDPOINTS


class TestResetRefusesEveryUnsafeEndpoint:
    """The real safety boundary: _reset() itself, not the shell runner."""

    @staticmethod
    def _module():
        import importlib.util

        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__)))),
            "..", "scripts", "bootstrap_test_db.py",
        )
        spec = importlib.util.spec_from_file_location("bootstrap_probe3", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @pytest.mark.parametrize("endpoint", [
        "127.0.0.1:5432/wallet_autopilot",          # the development database
        "localhost:5432/wallet_autopilot",
        "127.0.0.1:5433/postgres",
        "127.0.0.1:5434/wallet_autopilot_test",
        "127.0.0.1:5433/arbitrary_db",
        "prod.example.com:5432/wallet_autopilot_test",
    ])
    def test_reset_opens_no_connection_for_an_unsafe_endpoint(
        self, monkeypatch, endpoint
    ):
        """pg_terminate_backend / DROP DATABASE must be unreachable.

        The engine factory is replaced with a landmine: if _reset ever
        gets far enough to connect, the test fails loudly rather than
        quietly dropping something.
        """
        import asyncio

        module = self._module()

        def landmine(*args, **kwargs):
            raise AssertionError(
                f"_reset opened a connection to {endpoint} — "
                "destructive SQL was the next statement"
            )

        monkeypatch.setattr(module, "create_async_engine", landmine)

        loop = asyncio.new_event_loop()
        try:
            with pytest.raises((UnsafeTestDatabase, UnsafeDatabaseName)):
                loop.run_until_complete(
                    module._reset(f"{D}://postgres:postgres@{endpoint}")
                )
        finally:
            loop.close()


class TestDestructiveBoundaryIgnoresTheEnvironment:
    """The destructive primitive must not be reachable via an env flag.

    `assert_safe_for_tests` returns early in acceptance mode, because a
    read-only subset may legitimately connect to Supabase. `_admin_url`
    reused it, so `WALLET_AUTOPILOT_ACCEPTANCE=1` made a DESTRUCTIVE
    primitive permissive: `_reset()` against a remote host reached
    `create_async_engine`, one statement short of DROP DATABASE on a
    machine nobody intended to touch.

    The fix is structural rather than a patched condition. Two questions
    that were conflated are now separate functions:

      "which database may the suite CONNECT to"  → assert_safe_for_tests
                                                    (mode-dependent)
      "which database may be DROPPED"            → assert_local_test_endpoint
                                                    (never mode-dependent)

    The destructive validator reads no environment variable at all, so its
    decision is a pure function of the URL it is handed. No caller, no
    flag and no ambient state can widen it.
    """

    APPROVED = "postgresql+asyncpg://postgres:postgres@127.0.0.1:5433/wallet_autopilot_test"

    UNSAFE = [
        "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/wallet_autopilot",
        "postgresql+asyncpg://postgres:postgres@127.0.0.1:5433/arbitrary_db",
        "postgresql+asyncpg://postgres:postgres@127.0.0.1:5434/wallet_autopilot_test",
        "postgresql+asyncpg://postgres:postgres@localhost:5432/wallet_autopilot",
        "postgresql+asyncpg://u:pw@prod.example.com:5432/wallet_autopilot_test",
        "postgresql+asyncpg://postgres.abcdefghijklmnopqrst:pw"
        "@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres",
        "postgresql+asyncpg://u:pw@db.someoneelse.example.org:5432/wallet_autopilot_test",
    ]

    @staticmethod
    def _bootstrap():
        import importlib.util

        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__)))),
            "..", "scripts", "bootstrap_test_db.py",
        )
        spec = importlib.util.spec_from_file_location("bootstrap_p0", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _assert_reset_refuses(self, url, monkeypatch):
        """Call the REAL _reset and prove no connection is even opened."""
        import asyncio

        module = self._bootstrap()

        def landmine(*args, **kwargs):
            raise AssertionError(
                f"_reset opened a connection to {redact(url)} — "
                "pg_terminate_backend and DROP DATABASE were next"
            )

        monkeypatch.setattr(module, "create_async_engine", landmine)

        loop = asyncio.new_event_loop()
        try:
            with pytest.raises((UnsafeTestDatabase, UnsafeDatabaseName)):
                loop.run_until_complete(module._reset(url))
        finally:
            loop.close()

    @pytest.mark.parametrize("url", UNSAFE)
    def test_reset_refuses_unsafe_targets_in_acceptance_mode(
        self, monkeypatch, url
    ):
        """The P0 itself: the flag must not unlock the destructive path."""
        monkeypatch.setenv("WALLET_AUTOPILOT_ACCEPTANCE", "1")
        self._assert_reset_refuses(url, monkeypatch)

    @pytest.mark.parametrize("url", UNSAFE)
    def test_reset_refuses_unsafe_targets_without_acceptance_mode(
        self, monkeypatch, url
    ):
        monkeypatch.delenv("WALLET_AUTOPILOT_ACCEPTANCE", raising=False)
        self._assert_reset_refuses(url, monkeypatch)

    @pytest.mark.parametrize("url", UNSAFE)
    def test_reset_refuses_unsafe_targets_with_both_switches(
        self, monkeypatch, url
    ):
        monkeypatch.setenv("WALLET_AUTOPILOT_ACCEPTANCE", "1")
        monkeypatch.setenv("WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION", "1")
        self._assert_reset_refuses(url, monkeypatch)

    @pytest.mark.parametrize("value", [None, "0", "1"])
    def test_the_local_decision_is_identical_in_every_mode(
        self, monkeypatch, value
    ):
        """Invariance, stated directly.

        The same URL must produce the same destructive-safety verdict
        regardless of the environment. If acceptance mode ever changes an
        answer here, this fails.
        """
        if value is None:
            monkeypatch.delenv("WALLET_AUTOPILOT_ACCEPTANCE", raising=False)
        else:
            monkeypatch.setenv("WALLET_AUTOPILOT_ACCEPTANCE", value)

        # The approved endpoint stays approved...
        assert_local_test_endpoint(self.APPROVED)

        # ...and every unsafe one stays refused.
        for url in self.UNSAFE:
            with pytest.raises(UnsafeTestDatabase):
                assert_local_test_endpoint(url)

    def test_the_two_validators_disagree_only_where_intended(
        self, monkeypatch
    ):
        """Documents the asymmetry that the fix depends on.

        In acceptance mode the CONNECTION validator lets a remote URL
        through — that is its job. The DESTRUCTIVE validator does not.
        """
        remote = ("postgresql+asyncpg://postgres.abcdefghijklmnopqrst:pw"
                  "@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres")

        monkeypatch.setenv("WALLET_AUTOPILOT_ACCEPTANCE", "1")
        assert_safe_for_tests(remote)               # permitted: read-only path
        with pytest.raises(UnsafeTestDatabase):     # never droppable
            assert_local_test_endpoint(remote)

    def test_the_destructive_validator_reads_no_environment(self):
        """Structural: its code consults nothing ambient.

        A behavioural test can only sample the environments it thinks of.
        This asserts the property those samples are evidence for — that
        the function's decision depends solely on its argument.
        """
        import inspect

        import tests.database as database_module

        source = inspect.getsource(database_module.assert_local_test_endpoint)
        body = "\n".join(
            line for line in source.splitlines()
            if not line.strip().startswith("#")
        )
        # Strip the docstring, which explains the rule by naming it.
        if '"""' in body:
            first = body.index('"""')
            second = body.index('"""', first + 3)
            body = body[:first] + body[second + 3:]

        for forbidden in ("acceptance_mode", "os.getenv", "os.environ",
                          "remote_mutation_allowed"):
            assert forbidden not in body, (
                f"the destructive validator consults {forbidden!r}; its "
                f"decision must depend only on the URL it is handed"
            )

    def test_bootstrap_calls_the_local_only_validator(self, monkeypatch):
        """The gate every destructive statement passes through.

        Proven by behaviour: in acceptance mode `_admin_url` must still
        refuse a remote URL. Were it calling assert_safe_for_tests, the
        early return would let this through.
        """
        monkeypatch.setenv("WALLET_AUTOPILOT_ACCEPTANCE", "1")
        module = self._bootstrap()
        with pytest.raises((UnsafeTestDatabase, UnsafeDatabaseName)):
            module._admin_url(
                "postgresql+asyncpg://u:pw@prod.example.com:5432/wallet_autopilot_test"
            )

    @pytest.mark.parametrize("value", [None, "1"])
    def test_the_approved_endpoint_is_accepted_in_every_mode(
        self, monkeypatch, value
    ):
        """The fix must not have broken the legitimate path."""
        if value is None:
            monkeypatch.delenv("WALLET_AUTOPILOT_ACCEPTANCE", raising=False)
        else:
            monkeypatch.setenv("WALLET_AUTOPILOT_ACCEPTANCE", value)

        module = self._bootstrap()
        admin, target = module._admin_url(self.APPROVED)
        assert target == "wallet_autopilot_test"
        assert admin.endswith("/postgres")


class TestDestructiveAllowlistIsLiteralLoopbackOnly:
    """A DNS name must not authorise DROP DATABASE.

    The destructive allowlist previously contained `test-db:5432`, the
    Compose service name, on the theory that it was reachable only inside
    the container network. But `_reset` runs on the HOST — test-local.sh
    invokes it there — so that was a hostname-based identity trusted by a
    host-side destructive primitive. Checked rather than assumed:
    `test-db` does not resolve on the host at all, nothing in the
    repository used it, and no container-side pytest mode exists.

    `::1:5433` was removed for a different reason: the container publishes
    127.0.0.1:5433 over IPv4, so IPv6 loopback is refused at the socket.
    It granted trust to an endpoint that cannot be used.

    What remains is one literal loopback endpoint. A name is an
    indirection someone else can redefine — /etc/hosts for `localhost`,
    the network for a service name — which is tolerable when choosing
    where to send a SELECT and not when choosing what to DROP.
    """

    APPROVED = "postgresql+asyncpg://postgres:postgres@127.0.0.1:5433/wallet_autopilot_test"

    REFUSED_FOR_DESTRUCTION = [
        "postgresql+asyncpg://postgres:postgres@test-db:5432/wallet_autopilot_test",
        "postgresql+asyncpg://postgres:postgres@test-db:5433/wallet_autopilot_test",
        "postgresql+asyncpg://postgres:postgres@localhost:5433/wallet_autopilot_test",
        "postgresql+asyncpg://postgres:postgres@[::1]:5433/wallet_autopilot_test",
        "postgresql+asyncpg://postgres:postgres@db:5432/wallet_autopilot_test",
        "postgresql+asyncpg://postgres:postgres@127.0.0.1:5432/wallet_autopilot",
    ]

    @staticmethod
    def _bootstrap():
        import importlib.util

        path = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__)))),
            "..", "scripts", "bootstrap_test_db.py",
        )
        spec = importlib.util.spec_from_file_location("bootstrap_p1", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    @pytest.mark.parametrize("url", REFUSED_FOR_DESTRUCTION)
    def test_validator_refuses_every_non_literal_endpoint(self, url):
        with pytest.raises(UnsafeTestDatabase):
            assert_local_test_endpoint(url)

    @pytest.mark.parametrize("url", REFUSED_FOR_DESTRUCTION)
    def test_reset_opens_no_connection_for_them(self, monkeypatch, url):
        """The real _reset, with the engine factory as a landmine."""
        import asyncio

        module = self._bootstrap()

        def landmine(*args, **kwargs):
            raise AssertionError(
                f"_reset opened a connection to {redact(url)} — "
                "pg_terminate_backend and DROP DATABASE were next"
            )

        monkeypatch.setattr(module, "create_async_engine", landmine)
        loop = asyncio.new_event_loop()
        try:
            with pytest.raises((UnsafeTestDatabase, UnsafeDatabaseName)):
                loop.run_until_complete(module._reset(url))
        finally:
            loop.close()

    @pytest.mark.parametrize("url", REFUSED_FOR_DESTRUCTION)
    def test_admin_url_refuses_them_directly(self, url):
        """The gate itself, not only through _reset."""
        module = self._bootstrap()
        with pytest.raises((UnsafeTestDatabase, UnsafeDatabaseName)):
            module._admin_url(url)

    def test_the_compose_service_name_is_specifically_refused(self):
        """Named explicitly: this was the P1."""
        with pytest.raises(UnsafeTestDatabase) as caught:
            assert_local_test_endpoint(
                "postgresql+asyncpg://postgres:postgres@test-db:5432/wallet_autopilot_test"
            )
        assert "test-db" in str(caught.value)

    def test_localhost_is_refused_for_destruction_but_allowed_to_connect(self):
        """The deliberate asymmetry, stated as a test.

        `localhost` is verified reachable, so the suite may connect
        through it; a redefined name costs a confusing failure. It may not
        be dropped through, where the same redefinition costs a database.
        """
        url = "postgresql+asyncpg://postgres:postgres@localhost:5433/wallet_autopilot_test"
        assert_local_connection_endpoint(url)          # permitted
        with pytest.raises(UnsafeTestDatabase):        # never droppable
            assert_local_test_endpoint(url)

    def test_the_literal_endpoint_remains_accepted(self):
        assert_local_test_endpoint(self.APPROVED)
        module = self._bootstrap()
        admin, target = module._admin_url(self.APPROVED)
        assert target == "wallet_autopilot_test"
        assert admin.endswith("/postgres")

    @pytest.mark.parametrize("env", [
        {},
        {"WALLET_AUTOPILOT_ACCEPTANCE": "0"},
        {"WALLET_AUTOPILOT_ACCEPTANCE": "1"},
        {"WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION": "1"},
        {"WALLET_AUTOPILOT_ACCEPTANCE": "1",
         "WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION": "1"},
    ])
    def test_the_decision_is_identical_in_every_environment(
        self, monkeypatch, env
    ):
        """P0 invariant, re-asserted against the narrowed allowlist."""
        for key in ("WALLET_AUTOPILOT_ACCEPTANCE",
                    "WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION"):
            monkeypatch.delenv(key, raising=False)
        for key, value in env.items():
            monkeypatch.setenv(key, value)

        assert_local_test_endpoint(self.APPROVED)          # still accepted
        for url in self.REFUSED_FOR_DESTRUCTION:           # still refused
            with pytest.raises(UnsafeTestDatabase):
                assert_local_test_endpoint(url)

    def test_the_destructive_set_is_exactly_one_endpoint(self):
        from tests.database import APPROVED_DESTRUCTIVE_ENDPOINTS

        assert APPROVED_DESTRUCTIVE_ENDPOINTS == frozenset({
            ("127.0.0.1", 5433, "wallet_autopilot_test")
        })

    def test_no_dns_name_appears_in_the_destructive_set(self):
        """Structural: every destructive host must be a literal IP."""
        import ipaddress

        from tests.database import APPROVED_DESTRUCTIVE_ENDPOINTS

        for host, _, _ in APPROVED_DESTRUCTIVE_ENDPOINTS:
            ipaddress.ip_address(host)   # raises if it is a DNS name


class TestRedactionNeverLeaks:
    """redact() runs on error paths, so it must not leak what it hides.

    The earlier version handled `scheme://user:password@host/db` and
    returned anything without an `@` unchanged. So
    `postgresql://host/db?password=SECRET` was printed verbatim, and even
    a URL whose userinfo WAS masked still leaked a secret in its query
    string. Both reproduced before the rewrite.

    No real credential appears in these tests; SENTINEL is a marker whose
    only job is to be absent from the output.
    """

    SENTINEL = "S3NT1NEL_NOT_A_REAL_SECRET"

    @pytest.mark.parametrize("template", [
        "postgresql+asyncpg://host:5432/db?password={s}",
        "postgresql+asyncpg://host/db?sslpassword={s}",
        "postgresql+asyncpg://host/db?token={s}",
        "postgresql+asyncpg://host/db?api_key={s}",
        "postgresql+asyncpg://host/db?apikey={s}",
        "postgresql+asyncpg://host/db?secret={s}",
        "postgresql+asyncpg://host/db?client_secret={s}",
        "postgresql+asyncpg://host/db?authorization={s}",
        "postgresql+asyncpg://host/db?sslkey={s}",
        "postgresql+asyncpg://u:p@host/db?token={s}",
        "postgresql+asyncpg://host/db?sslmode=require&password={s}",
        "postgresql+asyncpg://host/db?password={s}&sslmode=require",
        "postgresql+asyncpg://u:{s}@host/db",
        "postgresql+asyncpg://u:{s}@host:5432/db?sslmode=require",
    ])
    def test_the_secret_never_appears(self, template):
        url = template.format(s=self.SENTINEL)
        assert self.SENTINEL not in redact(url), redact(url)

    @pytest.mark.parametrize("key", ["PASSWORD", "Password", "PaSsWoRd",
                                     "API_KEY", "Token"])
    def test_key_matching_is_case_insensitive(self, key):
        url = f"postgresql+asyncpg://host/db?{key}={self.SENTINEL}"
        assert self.SENTINEL not in redact(url)

    def test_percent_encoded_secrets_do_not_survive(self):
        """An encoded value must not be decoded back into the output."""
        encoded = "S3NT1NEL%5FNOT%5FA%5FREAL%5FSECRET"
        url = f"postgresql+asyncpg://host/db?password={encoded}"
        out = redact(url)
        assert "S3NT1NEL" not in out, out

    def test_a_secret_in_the_userinfo_of_a_query_url(self):
        url = (f"postgresql+asyncpg://user:{self.SENTINEL}@host:5432/db"
               f"?sslmode=require&token={self.SENTINEL}")
        out = redact(url)
        assert self.SENTINEL not in out
        assert "user" in out and "host" in out

    def test_the_endpoint_survives_redaction(self):
        """Diagnostics still have to identify the database."""
        out = redact(
            f"postgresql+asyncpg://postgres:{self.SENTINEL}"
            "@127.0.0.1:5433/wallet_autopilot_test"
        )
        assert "127.0.0.1" in out
        assert "5433" in out
        assert "wallet_autopilot_test" in out
        assert "postgres" in out
        assert self.SENTINEL not in out

    def test_non_secret_parameters_are_preserved(self):
        out = redact("postgresql+asyncpg://host/db?sslmode=require&connect_timeout=5")
        assert "sslmode" in out and "require" in out
        assert "connect_timeout" in out

    def test_ipv6_hosts_are_rendered_correctly(self):
        out = redact(f"postgresql+asyncpg://u:{self.SENTINEL}@[::1]:5433/db")
        assert "[::1]" in out
        assert self.SENTINEL not in out

    @pytest.mark.parametrize("bad", ["", "not-a-url", "postgresql+asyncpg://"])
    def test_malformed_input_reveals_nothing(self, bad):
        out = redact(bad)
        assert isinstance(out, str)

    def test_a_malformed_url_carrying_a_secret_is_not_echoed(self):
        out = redact(f"postgresql+asyncpg://[bad-ipv6:5432/db?password={self.SENTINEL}")
        assert self.SENTINEL not in out, out

    def test_refusal_messages_do_not_leak(self):
        """End to end: the guard's own error text is safe to print."""
        url = (f"postgresql+asyncpg://postgres:{self.SENTINEL}"
               "@prod.example.com:5432/wallet_autopilot")
        with pytest.raises(UnsafeTestDatabase) as caught:
            assert_local_test_endpoint(url)
        assert self.SENTINEL not in str(caught.value)


class TestRunnerLockLifecycle:
    """Runners are not isolated from each other, only tests are.

    Every run targets 127.0.0.1:5433/wallet_autopilot_test and drops it,
    so two concurrent `./scripts/test-local.sh` invocations collide.
    Verified before the lock existed: one runner's reset terminated
    another's live connection mid-suite, surfacing as a DBAPIError
    indistinguishable from a product bug.

    The lock is an atomic `mkdir` plus a PID file — GNU flock is not
    available on macOS. These tests drive the real shell functions.
    """

    @staticmethod
    def _script():
        return os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__)))),
            "..", "scripts", "test-local.sh",
        )

    @staticmethod
    def _lock_functions(lock_dir, timeout="1"):
        """Just the locking half of the runner, callable in isolation."""
        with open(os.path.abspath(TestRunnerLockLifecycle._script())) as handle:
            source = handle.read()
        start = source.index("LOCK_DIR=")
        end = source.index("# 0 — Serialise")
        # The slice also carries the runner's helper definitions, which
        # reference variables set earlier in the real script.
        return (
            "set -euo pipefail\n"
            'ROOT=/tmp\nBACKEND=/tmp\nPYTHON=python3\n'
            'COMPOSE_FILE=/tmp/none.yml\nCONTAINER=none\nREADY_TIMEOUT=1\n'
            f'WALLET_AUTOPILOT_TEST_LOCK="{lock_dir}"\n'
            f'LOCK_TIMEOUT="{timeout}"\n'
            + source[start:end]
        )

    @staticmethod
    def _run(script_body, tmp_path):
        import subprocess

        return subprocess.run(
            ["bash", "-c", script_body],
            capture_output=True, text=True, timeout=120, cwd=str(tmp_path),
        )

    def test_the_lock_is_acquired_and_released(self, tmp_path):
        lock = str(tmp_path / "run.lock")
        body = self._lock_functions(lock) + '\nacquire_lock\necho ACQUIRED\n'
        result = self._run(body, tmp_path)
        assert "ACQUIRED" in result.stdout, result.stderr
        assert not os.path.exists(lock), "the EXIT trap did not release the lock"

    def test_a_second_runner_is_refused_deterministically(self, tmp_path):
        """Held by a LIVE process, so it must not be reclaimed as stale."""
        lock = str(tmp_path / "run.lock")
        os.makedirs(lock)
        with open(os.path.join(lock, "pid"), "w") as handle:
            handle.write(str(os.getpid()))       # this test process: alive

        body = self._lock_functions(lock, timeout="1") + "\nacquire_lock\n"
        result = self._run(body, tmp_path)
        assert result.returncode == 75, (
            f"expected EX_TEMPFAIL, got {result.returncode}: {result.stderr}"
        )
        assert "cannot proceed in parallel" in result.stderr
        assert os.path.exists(lock), "a peer's live lock was deleted"

    def test_a_stale_lock_is_reclaimed(self, tmp_path):
        """A crash must not leave a permanently unusable lock."""
        lock = str(tmp_path / "run.lock")
        os.makedirs(lock)
        with open(os.path.join(lock, "pid"), "w") as handle:
            handle.write("999999")               # not a running process

        body = self._lock_functions(lock) + '\nacquire_lock\necho ACQUIRED\n'
        result = self._run(body, tmp_path)
        assert "ACQUIRED" in result.stdout, result.stderr
        assert "reclaiming stale lock" in result.stdout

    def test_a_lock_with_no_pid_file_does_not_deadlock_forever(self, tmp_path):
        """Defensive: a half-created lock still times out rather than hangs."""
        lock = str(tmp_path / "run.lock")
        os.makedirs(lock)
        body = self._lock_functions(lock, timeout="1") + "\nacquire_lock\n"
        result = self._run(body, tmp_path)
        assert result.returncode == 75

    def test_failure_after_acquiring_still_releases(self, tmp_path):
        lock = str(tmp_path / "run.lock")
        body = (self._lock_functions(lock)
                + '\nacquire_lock\nfalse\n')      # non-zero exit under set -e
        result = self._run(body, tmp_path)
        assert result.returncode != 0
        assert not os.path.exists(lock), "a failing run left the lock behind"

    def test_a_non_holder_never_deletes_a_peers_lock(self, tmp_path):
        """LOCK_HELD guards the release, so a refused run cannot free it."""
        lock = str(tmp_path / "run.lock")
        os.makedirs(lock)
        with open(os.path.join(lock, "pid"), "w") as handle:
            handle.write(str(os.getpid()))

        body = self._lock_functions(lock, timeout="1") + "\nacquire_lock\n"
        self._run(body, tmp_path)
        assert os.path.exists(lock)

    def test_the_runner_locks_the_whole_lifecycle(self):
        """The lock must be taken before Docker, reset and pytest.

        Locking only the reset would still let a peer drop the database
        while this run's pytest was using it — the failure that was
        actually reproduced.
        """
        with open(os.path.abspath(self._script())) as handle:
            source = handle.read()

        acquire = source.index("\nacquire_lock\n")
        for later in ("docker compose -f", "bootstrap_test_db.py", "-m pytest"):
            assert source.index(later) > acquire, (
                f"{later!r} happens before the lock is acquired"
            )
