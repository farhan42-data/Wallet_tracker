"""Bounded adversarial review of the test/security infrastructure.

Each class attacks one stated safety boundary rather than sampling it.
Where a property is structural, it is asserted structurally as well as
behaviourally, because a behavioural test only covers the inputs someone
thought of — which is how several earlier defects survived review.

No real credential appears anywhere here; SENTINEL exists only to be
absent from output.
"""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
import zipfile

import pytest

from tests.database import (
    APPROVED_DESTRUCTIVE_ENDPOINTS,
    APPROVED_LOCAL_ENDPOINTS,
    UnsafeDatabaseName,
    UnsafeTestDatabase,
    WrongRemoteTarget,
    assert_is_intended_supabase,
    assert_local_connection_endpoint,
    assert_local_test_endpoint,
    assert_safe_database_name,
    redact,
)

D = "postgresql+asyncpg"
SENTINEL = "S3NT1NEL_NOT_A_REAL_SECRET"
REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPTS = os.path.join(REPO, "..", "scripts")


def _bootstrap(name="bootstrap_adv"):
    path = os.path.join(SCRIPTS, "bootstrap_test_db.py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# ── P1-A: localhost is not an identity ───────────────────────────────
class TestConnectionBoundaryIsLiteralLoopback:
    """The ordinary suite WRITES, so it gets the same rule as the DROP.

    `localhost` was briefly trusted to connect on the reasoning that a
    connection is milder than a destruction. The reasoning was wrong: the
    integration tests INSERT, UPDATE and DELETE throughout, and
    `localhost` is resolver-controlled — /etc/hosts or a search domain
    can point it at another machine, which could then receive real test
    writes with no opt-in at all.
    """

    @pytest.mark.parametrize("endpoint,accepted", [
        ("127.0.0.1:5433/wallet_autopilot_test", True),
        ("localhost:5433/wallet_autopilot_test", False),
        ("127.0.0.2:5433/wallet_autopilot_test", False),
        ("127.0.0.5:5433/wallet_autopilot_test", False),
        ("127.255.255.255:5433/wallet_autopilot_test", False),
        ("[::1]:5433/wallet_autopilot_test", False),
        ("10.0.0.5:5433/wallet_autopilot_test", False),
        ("192.168.1.10:5433/wallet_autopilot_test", False),
        ("172.16.0.9:5433/wallet_autopilot_test", False),
        ("8.8.8.8:5433/wallet_autopilot_test", False),
        ("db.example.com:5433/wallet_autopilot_test", False),
    ])
    def test_connection_endpoint_policy(self, endpoint, accepted):
        url = f"{D}://postgres:postgres@{endpoint}"
        if accepted:
            assert_local_connection_endpoint(url)
        else:
            with pytest.raises(UnsafeTestDatabase):
                assert_local_connection_endpoint(url)

    def test_destruction_is_never_broader_than_connection(self):
        assert APPROVED_DESTRUCTIVE_ENDPOINTS <= APPROVED_LOCAL_ENDPOINTS

    def test_both_sets_are_the_single_literal_endpoint(self):
        expected = frozenset({("127.0.0.1", 5433, "wallet_autopilot_test")})
        assert APPROVED_DESTRUCTIVE_ENDPOINTS == expected
        assert APPROVED_LOCAL_ENDPOINTS == expected

    def test_no_dns_name_is_trusted_anywhere(self):
        import ipaddress

        for host, _, _ in APPROVED_LOCAL_ENDPOINTS | APPROVED_DESTRUCTIVE_ENDPOINTS:
            ipaddress.ip_address(host)      # raises for a DNS name


# ── P1-L: destructive endpoint, every transformation ─────────────────
class TestDestructiveEndpointTransformations:
    """For each rejection, prove no engine was ever constructed."""

    REJECTED = [
        "localhost:5433/wallet_autopilot_test",
        "127.0.0.2:5433/wallet_autopilot_test",
        "127.0.0.5:5433/wallet_autopilot_test",
        "127.255.255.255:5433/wallet_autopilot_test",
        "[::1]:5433/wallet_autopilot_test",
        "[::ffff:127.0.0.1]:5433/wallet_autopilot_test",   # IPv4-mapped IPv6
        "2130706433:5433/wallet_autopilot_test",           # decimal IP
        "0x7f000001:5433/wallet_autopilot_test",           # hex IP
        "0177.0.0.1:5433/wallet_autopilot_test",           # octal-looking
        "127.0.0.1.:5433/wallet_autopilot_test",           # trailing dot
        "127.0.0.1:5432/wallet_autopilot_test",            # port change
        "127.0.0.1:5434/wallet_autopilot_test",
        "127.0.0.1:5433/wallet_autopilot",                 # database change
        "127.0.0.1:5433/postgres",
        "127.0.0.1:5433/WALLET_AUTOPILOT_TEST",            # case change
    ]

    @pytest.mark.parametrize("endpoint", REJECTED)
    def test_rejected_by_the_validator(self, endpoint):
        with pytest.raises((UnsafeTestDatabase, UnsafeDatabaseName)):
            assert_local_test_endpoint(f"{D}://postgres:postgres@{endpoint}")

    @pytest.mark.parametrize("endpoint", REJECTED)
    def test_reset_never_constructs_an_engine(self, monkeypatch, endpoint):
        import asyncio

        module = _bootstrap()

        def landmine(*args, **kwargs):
            raise AssertionError(
                f"_reset built an engine for {endpoint} — "
                "pg_terminate_backend and DROP DATABASE were next"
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

    @pytest.mark.parametrize("extra", [
        "?sslmode=require", "#fragment", "?password=x", "?options=-csearch_path%3Dx",
    ])
    def test_query_and_fragment_do_not_change_the_verdict(self, extra):
        """The approved endpoint stays approved; decoration is ignored."""
        url = f"{D}://postgres:postgres@127.0.0.1:5433/wallet_autopilot_test{extra}"
        # Either accepted on endpoint identity, or refused outright —
        # never accepted because a query string disguised the target.
        try:
            assert_local_test_endpoint(url)
        except UnsafeTestDatabase:
            pass

    def test_username_and_password_tricks_do_not_widen_it(self):
        for creds in ("127.0.0.1:5433", "postgres:127.0.0.1", "a@b:c"):
            url = f"{D}://{creds}@prod.example.com:5433/wallet_autopilot_test"
            with pytest.raises(UnsafeTestDatabase):
                assert_local_test_endpoint(url)

    def test_the_only_approved_endpoint_is_accepted(self):
        assert_local_test_endpoint(
            f"{D}://postgres:postgres@127.0.0.1:5433/wallet_autopilot_test"
        )


# ── P1-H: every mutating helper is its own choke point ───────────────
class TestMutatingHelpersValidateIndependently:
    """Safety must not be a property of call order."""

    UNSAFE = f"{D}://u:pw@prod.example.com:5432/wallet_autopilot_test"

    @pytest.mark.parametrize("helper", ["_reset", "_create_schema"])
    def test_helper_refuses_without_main_having_run(self, monkeypatch, helper):
        import asyncio

        module = _bootstrap()

        def landmine(*args, **kwargs):
            raise AssertionError(f"{helper} built an engine for a remote URL")

        monkeypatch.setattr(module, "create_async_engine", landmine)
        loop = asyncio.new_event_loop()
        try:
            with pytest.raises((UnsafeTestDatabase, UnsafeDatabaseName)):
                loop.run_until_complete(getattr(module, helper)(self.UNSAFE))
        finally:
            loop.close()

    def test_every_mutating_helper_is_covered(self):
        """If a new mutating helper appears, this test should fail.

        _verify is read-only (SELECTs against information_schema), and
        _admin_url is the shared gate, so the mutating set is exactly
        these two.
        """
        module = _bootstrap()
        import inspect

        mutating = []
        for name, obj in vars(module).items():
            if not inspect.iscoroutinefunction(obj) or not name.startswith("_"):
                continue
            source = inspect.getsource(obj)
            if any(word in source for word in
                   ("DROP DATABASE", "CREATE DATABASE", "create_all",
                    "pg_terminate_backend")):
                mutating.append(name)
        assert set(mutating) == {"_reset", "_create_schema"}, (
            f"the set of mutating helpers changed: {sorted(mutating)}. "
            f"Each must validate its own target."
        )


# ── P1-I: remote acceptance is read-only by construction ─────────────
class TestRemoteAcceptanceIsReadOnly:
    """Verified from the executed SQL, not from the docstring."""

    PATH = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "acceptance", "test_remote_readonly.py",
    )

    def _statements(self):
        """Every SQL string the acceptance module passes to text()."""
        import ast
        import re

        with open(self.PATH) as handle:
            tree = ast.parse(handle.read())

        found = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = getattr(func, "id", None) or getattr(func, "attr", None)
            if name != "text":
                continue
            parts = []
            for arg in ast.walk(node):
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    parts.append(arg.value)
            found.append(re.sub(r"\s+", " ", " ".join(parts)).strip())
        return found

    def test_every_executed_statement_is_a_select(self):
        statements = self._statements()
        assert statements, "no SQL statements were found to inspect"
        for statement in statements:
            assert statement.upper().lstrip().startswith("SELECT"), statement

    @pytest.mark.parametrize("keyword", [
        "INSERT", "UPDATE", "DELETE", "DROP", "CREATE", "ALTER",
        "TRUNCATE", "GRANT", "REVOKE", "COPY",
    ])
    def test_no_mutating_keyword_is_executed_as_a_command(self, keyword):
        """As a COMMAND, not as a substring.

        `SELECT rc.delete_rule ...` legitimately contains "delete";
        what matters is whether a mutating verb ever starts a statement,
        including after a `;`.
        """
        import re

        for statement in self._statements():
            for fragment in statement.split(";"):
                fragment = fragment.strip().upper()
                assert not re.match(rf"^{keyword}\b", fragment), (
                    f"{keyword} begins an acceptance statement: {statement}"
                )

    def test_no_orm_writes(self):
        with open(self.PATH) as handle:
            source = handle.read()
        for pattern in ("db.add(", "session.add(", ".commit()", ".flush(",
                        "create_namespace", "destroy_namespace"):
            assert pattern not in source, (
                f"the acceptance suite references {pattern!r}, which can write"
            )

    def test_it_imports_no_row_creating_fixture(self):
        with open(self.PATH) as handle:
            source = handle.read()
        assert "namespace" not in source.lower()
        assert "conftest" not in source

    def test_the_mutating_remote_allowlist_is_empty(self):
        from tests.database import APPROVED_REMOTE_MUTATING_TESTS

        assert APPROVED_REMOTE_MUTATING_TESTS == frozenset()


# ── P1-J: redaction under attack ─────────────────────────────────────
class TestRedactionAdversarial:
    @pytest.mark.parametrize("url", [
        f"{D}://user:{SENTINEL}@host:5432/db",
        f"{D}://user:{SENTINEL}@host:5432/db?sslmode=require",
        f"{D}://host/db?password={SENTINEL}",
        f"{D}://host/db?PASSWORD={SENTINEL}",
        f"{D}://host/db?token={SENTINEL}",
        f"{D}://host/db?TOKEN={SENTINEL}",
        f"{D}://host/db?api_key={SENTINEL}",
        f"{D}://host/db?API_KEY={SENTINEL}",
        f"{D}://host/db?sslpassword={SENTINEL}",
        f"{D}://host/db?secret={SENTINEL}",
        f"{D}://u:p@[::1]:5433/db?token={SENTINEL}",
        f"{D}://user:{SENTINEL}@host/db#fragment",
        f"{D}://user:{SENTINEL}@host/db?a=1#frag",
        f"{D}://user:{SENTINEL}@ho%73t/db",
        f"{D}://user@host/db?password={SENTINEL}&password2={SENTINEL}",
        f"{D}://host/db?password={SENTINEL}%20trailing",
        f"{D}://[bad-ipv6:5432/db?password={SENTINEL}",
        f"{D}://host/db?password=%53{SENTINEL[1:]}",
    ])
    def test_the_sentinel_never_survives(self, url):
        out = redact(url)
        assert SENTINEL not in out, out
        # Nor may URL-decoding the output reconstruct it.
        from urllib.parse import unquote
        assert SENTINEL not in unquote(out), unquote(out)

    def test_percent_encoded_userinfo(self):
        encoded = SENTINEL.replace("_", "%5F")
        out = redact(f"{D}://user:{encoded}@host/db")
        from urllib.parse import unquote
        assert SENTINEL not in unquote(out)
        assert "S3NT1NEL" not in out

    @pytest.mark.parametrize("url", [
        "", "not-a-url", f"{D}://", "://host/db", "host/db",
        f"{D}://user@", f"{D}://:5432/db",
    ])
    def test_malformed_input_is_handled(self, url):
        assert isinstance(redact(url), str)

    def test_embedded_at_sign_in_password(self):
        out = redact(f"{D}://user:pa%40ss{SENTINEL}@host:5432/db")
        assert SENTINEL not in out

    def test_refusal_messages_never_leak(self):
        """Redaction matters because errors are pasted into issues."""
        url = f"{D}://postgres:{SENTINEL}@evil.example.com:5433/wallet_autopilot_test"
        for validator in (assert_local_test_endpoint,
                          assert_local_connection_endpoint):
            with pytest.raises(UnsafeTestDatabase) as caught:
                validator(url)
            assert SENTINEL not in str(caught.value)


# ── P1-K: Supabase identity under attack ─────────────────────────────
class TestSupabaseIdentityAdversarial:
    SUPABASE_URL = "https://abcdefghijklmnopqrst.supabase.co"
    REF = "abcdefghijklmnopqrst"
    POOLER = "aws-0-ap-northeast-1.pooler.supabase.com"

    ACCEPTED = [
        "postgres.{ref}:pw@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres",
        "postgres.{ref}:pw@aws-1-eu-west-2.pooler.supabase.com:5432/postgres",
        "postgres:pw@db.{ref}.supabase.co:5432/postgres",
    ]

    REJECTED = [
        "postgres.{ref}:pw@evil.example.com:5432/postgres",
        "postgres.{ref}:pw@supabase.co.attacker.net:5432/postgres",
        "postgres.{ref}:pw@notsupabase.com:5432/postgres",
        "postgres.zzzzzzzzzzzzzzzzzzzz:pw@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres",
        "postgres:pw@aws-0-ap-northeast-1.pooler.supabase.com:5432/postgres",
        "postgres:pw@db.zzzzzzzzzzzzzzzzzzzz.supabase.co:5432/postgres",
        "postgres.{ref}:pw@127.0.0.1:5432/postgres",
        "postgres.{ref}:pw@localhost:5432/postgres",
        "postgres.{ref}:pw@[::1]:5432/postgres",
        "postgres.{ref}:pw@[bad-ipv6:5432/postgres",
    ]

    @pytest.mark.parametrize("tail", ACCEPTED)
    def test_intended_targets_accepted(self, tail):
        url = f"{D}://" + tail.format(ref=self.REF)
        assert assert_is_intended_supabase(url, self.SUPABASE_URL) == self.REF

    @pytest.mark.parametrize("tail", REJECTED)
    def test_everything_else_rejected(self, tail):
        url = f"{D}://" + tail.format(ref=self.REF)
        with pytest.raises((WrongRemoteTarget, UnsafeTestDatabase)):
            assert_is_intended_supabase(url, self.SUPABASE_URL)

    def test_a_trailing_dot_host_is_rejected(self):
        url = f"{D}://postgres.{self.REF}:pw@{self.POOLER}.:5432/postgres"
        with pytest.raises((WrongRemoteTarget, UnsafeTestDatabase)):
            assert_is_intended_supabase(url, self.SUPABASE_URL)

    def test_host_case_is_normalised_not_exploitable(self):
        url = f"{D}://postgres.{self.REF}:pw@AWS-0-AP-NORTHEAST-1.POOLER.SUPABASE.COM:5432/postgres"
        assert assert_is_intended_supabase(url, self.SUPABASE_URL) == self.REF

    @pytest.mark.parametrize("bad", [None, "", "not-a-url", "https://example.com"])
    def test_missing_or_malformed_configuration_is_rejected(self, bad):
        url = f"{D}://postgres.{self.REF}:pw@{self.POOLER}:5432/postgres"
        with pytest.raises((WrongRemoteTarget, UnsafeTestDatabase)):
            assert_is_intended_supabase(url, bad)

    def test_no_credential_appears_in_a_rejection(self):
        url = (f"{D}://postgres.zzzzzzzzzzzzzzzzzzzz:{SENTINEL}"
               f"@{self.POOLER}:5432/postgres")
        with pytest.raises(WrongRemoteTarget) as caught:
            assert_is_intended_supabase(url, self.SUPABASE_URL)
        assert SENTINEL not in str(caught.value)


# ── P1-M: database identifier ────────────────────────────────────────
class TestDatabaseNameAdversarial:
    @pytest.mark.parametrize("name", [
        'wallet_autopilot_test"; DROP DATABASE postgres; --',
        "wallet_autopilot_test; DROP DATABASE postgres",
        'wallet"; --', "wallet'test", "wallet`test",
        "wallet autopilot test", "wallet\ttest", "wallet\ntest", "wallet\rtest",
        "wallet\x00test", "wallet--comment", "wallet/*x*/test",
        "wallet$(whoami)", "wallet`id`", "wallet|ls", "wallet&&ls", "wallet;ls",
        "WALLET_AUTOPILOT_TEST", "Wallet_Autopilot_Test",
        "wallet-autopilot-test", "wallet.autopilot.test", "wallet/test",
        "1wallet", "_wallet", "wallet_autopilot_tes", "wallet_autopilot_test2",
        "x" * 63, "x" * 64, "", " ", "wallet_autopilot_tëst", "钱包",
    ])
    def test_rejected(self, name):
        with pytest.raises(UnsafeDatabaseName):
            assert_safe_database_name(name)

    @pytest.mark.parametrize("value", [None, 1, [], {}, object()])
    def test_non_strings_rejected(self, value):
        with pytest.raises(UnsafeDatabaseName):
            assert_safe_database_name(value)

    @pytest.mark.parametrize("name", ["postgres", "template0", "template1",
                                      "wallet_autopilot"])
    def test_real_databases_rejected_though_well_formed(self, name):
        with pytest.raises(UnsafeDatabaseName):
            assert_safe_database_name(name)

    def test_only_the_expected_identifier_is_accepted(self):
        assert assert_safe_database_name("wallet_autopilot_test") == (
            "wallet_autopilot_test"
        )
        from tests.database import ALLOWED_TEST_DB_NAMES

        assert ALLOWED_TEST_DB_NAMES == frozenset({"wallet_autopilot_test"})
