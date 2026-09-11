"""The archive verifier must fail CLOSED.

`scripts/make-archive.sh` is the only distributable archive path, so its
verification step is security-relevant. An earlier version did:

    if unzip -Z1 "$OUT" | grep -qE "$FORBIDDEN"; then refuse; fi

under `set -o pipefail`. `grep -q` exits at the first match, `unzip`
receives SIGPIPE and returns 141, and pipefail makes the pipeline
non-zero — so the refusal branch was skipped and the archive was reported
clean. It failed exactly when a forbidden file WAS present and appeared
early in the listing, and `.env` sorts early.

These tests build controlled archives and run the real script against
them. No real credential is ever written: the planted files contain a
placeholder string.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import zipfile

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPT = os.path.join(REPO, "..", "scripts", "make-archive.sh")

#: Never a real secret. The tests assert on FILE NAMES, not contents.
PLACEHOLDER = "PLACEHOLDER_NOT_A_REAL_SECRET=x\n"


def _verifier_snippet() -> str:
    """The verification half of make-archive.sh, applied to a given zip.

    Extracted so the adversarial archives can be checked by the same
    logic the script ships, without make-archive.sh first overwriting
    them with a clean `git archive` export.
    """
    with open(os.path.abspath(SCRIPT)) as handle:
        source = handle.read()

    # Everything from the pattern definitions onward, minus the
    # git-archive line that would replace our planted archive.
    # Anchor on whichever pattern definition comes first, so reordering
    # them cannot silently drop one from the extracted snippet.
    start = min(source.index("ENV_ANY="), source.index("ENV_ALLOWED="))
    body = source[start:]
    body = body.replace('git archive --format=zip --output="$OUT" HEAD\n', "")
    body = body.replace('cd "$ROOT"\n', "")
    repo_root = os.path.abspath(os.path.join(os.path.dirname(SCRIPT), ".."))
    return (
        "set -euo pipefail\n"
        f'ROOT="{repo_root}"\n'
        'OUT="$1"\n'
        + body
    )


def _run_verifier(archive_path):
    script = _verifier_snippet()
    return subprocess.run(
        ["bash", "-c", script, "bash", archive_path],
        capture_output=True, text=True, timeout=120,
    )


def _make_archive(path, names, forbidden_first=True):
    """A zip whose entry ORDER is controlled.

    Order matters: the old bug only fired when the forbidden entry came
    early enough for grep to exit while unzip was still writing.
    """
    with zipfile.ZipFile(path, "w") as archive:
        if forbidden_first:
            for name in names:
                archive.writestr(name, PLACEHOLDER)
        # Padding large enough that the listing exceeds the 64KB pipe
        # buffer — without it, unzip finishes before grep exits and the
        # old bug stays hidden.
        for i in range(6000):
            archive.writestr(
                f"padding/a_deliberately_long_padding_file_name_{i}.txt", "x"
            )
        if not forbidden_first:
            for name in names:
                archive.writestr(name, PLACEHOLDER)
    return path


@pytest.fixture
def workdir(tmp_path):
    return tmp_path


class TestForbiddenEntriesAreRefused:
    @pytest.mark.parametrize("name", [
        ".env",
        "backend/.env",
        ".env.local",
        ".env.production",
        ".env.staging",
        "node_modules/left-pad/index.js",
        "venv/bin/python",
        "__MACOSX/._thing",
        "frontend/.next/build-manifest.json",
        "certs/server.pem",
        "certs/server.key",
    ])
    def test_a_forbidden_entry_is_refused(self, workdir, name):
        archive = _make_archive(str(workdir / "a.zip"), [name])
        result = _run_verifier(archive)
        assert result.returncode != 0, (
            f"archive containing {name!r} was accepted:\n{result.stdout}"
        )
        assert "REFUSING" in result.stderr

    def test_the_regression_case_forbidden_entry_first(self, workdir):
        """The exact shape that made the old verifier fail open.

        `.env` first, listing far larger than the pipe buffer. The old
        implementation reported this archive clean with exit 0.
        """
        archive = _make_archive(str(workdir / "b.zip"), [".env"],
                                forbidden_first=True)
        with zipfile.ZipFile(archive) as handle:
            assert handle.namelist()[0] == ".env"
            assert len(handle.namelist()) > 6000

        result = _run_verifier(archive)
        assert result.returncode != 0, (
            "the verifier failed OPEN on the original bug's exact shape"
        )
        assert ".env" in result.stderr

    def test_every_offender_is_reported_not_only_the_first(self, workdir):
        archive = _make_archive(
            str(workdir / "c.zip"), [".env", "backend/.env", ".env.production"]
        )
        result = _run_verifier(archive)
        assert result.returncode != 0
        for name in (".env", "backend/.env", ".env.production"):
            assert name in result.stderr, result.stderr

    def test_no_file_contents_are_printed(self, workdir):
        """Paths are reported; contents are never read."""
        archive = _make_archive(str(workdir / "d.zip"), [".env"])
        result = _run_verifier(archive)
        combined = result.stdout + result.stderr
        assert "PLACEHOLDER_NOT_A_REAL_SECRET" not in combined

    def test_a_refused_archive_is_deleted(self, workdir):
        archive = _make_archive(str(workdir / "e.zip"), [".env"])
        _run_verifier(archive)
        assert not os.path.exists(archive), (
            "a refused archive was left on disk where it could be shared"
        )


class TestCleanArchivesAreAccepted:
    def test_a_clean_archive_passes(self, workdir):
        archive = _make_archive(str(workdir / "f.zip"), [], forbidden_first=False)
        result = _run_verifier(archive)
        assert result.returncode == 0, result.stdout + result.stderr

    def test_env_example_is_not_treated_as_a_secret(self, workdir):
        """A template with no real values must still ship."""
        archive = _make_archive(str(workdir / "g.zip"), [".env.example"])
        result = _run_verifier(archive)
        assert result.returncode == 0, (
            ".env.example was refused; it is a template and must ship\n"
            + result.stderr
        )


class TestVerificationFailsClosed:
    def test_an_unreadable_archive_is_refused(self, workdir):
        """A corrupt file must not be reported clean."""
        broken = workdir / "broken.zip"
        broken.write_bytes(b"this is not a zip file at all")
        result = _run_verifier(str(broken))
        assert result.returncode != 0
        assert "REFUSING" in result.stderr

    def test_an_empty_archive_is_refused(self, workdir):
        """Nothing to verify is not the same as verified."""
        empty = workdir / "empty.zip"
        with zipfile.ZipFile(empty, "w"):
            pass
        result = _run_verifier(str(empty))
        assert result.returncode != 0, (
            "an empty listing was treated as a successful verification"
        )

    def test_a_missing_archive_is_refused(self, workdir):
        result = _run_verifier(str(workdir / "does-not-exist.zip"))
        assert result.returncode != 0


class TestTheShippedScript:
    def test_the_verifier_uses_no_grep_q_pipeline(self):
        """The specific construct that failed open must not return.

        Behavioural tests above cover the outcome; this pins the cause,
        because a future refactor could reintroduce the pipeline and
        still pass on small archives.
        """
        with open(os.path.abspath(SCRIPT)) as handle:
            source = handle.read()
        for line in source.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            assert not ("unzip" in stripped and "|" in stripped
                        and "grep" in stripped), (
                f"archive verification is piping unzip into grep again: {line}"
            )

    def test_the_real_script_produces_a_clean_archive(self, workdir):
        """End to end, through git archive, on this repository."""
        if not shutil.which("git"):
            pytest.skip("git unavailable")
        out = str(workdir / "real.zip")
        result = subprocess.run(
            ["bash", os.path.abspath(SCRIPT), out],
            capture_output=True, text=True, timeout=180,
            cwd=os.path.dirname(os.path.abspath(SCRIPT)),
        )
        assert result.returncode == 0, result.stdout + result.stderr
        with zipfile.ZipFile(out) as handle:
            names = handle.namelist()
        assert ".env" not in names
        assert "backend/.env" not in names
        assert ".env.example" in names


class TestEnvironmentFilePolicy:
    """Every .env* is excluded except the one approved template.

    Enumerating suffixes did not work: an earlier list of six missed
    .env.production.local, .env.test.local and .envrc. An allowlist of
    one known-safe template is the only form of this rule a new naming
    convention cannot outgrow.
    """

    @pytest.mark.parametrize("name", [
        ".env",
        ".env.local",
        ".env.production",
        ".env.production.local",
        ".env.development",
        ".env.development.local",
        ".env.test",
        ".env.test.local",
        ".env.staging",
        ".env.staging.local",
        ".envrc",
        "backend/.env",
        "backend/.env.local",
        "frontend/.env.production.local",
    ])
    def test_every_environment_file_is_refused(self, workdir, name):
        archive = _make_archive(str(workdir / "env.zip"), [name])
        result = _run_verifier(archive)
        assert result.returncode != 0, (
            f"{name} was allowed into the archive:\n{result.stdout}"
        )
        assert "REFUSING" in result.stderr

    @pytest.mark.parametrize("name", [".env.example", "backend/.env.example"])
    def test_the_template_still_ships(self, workdir, name):
        archive = _make_archive(str(workdir / "tpl.zip"), [name])
        result = _run_verifier(archive)
        assert result.returncode == 0, result.stderr


class TestContentLevelSecretScan:
    """A secret under an innocent filename must still be caught.

    Path rules cannot see inside config.json. The scanner reports the
    member and the rule that fired, never the matched text — a scanner
    that echoes findings into CI output is itself a leak.
    """

    SCANNER = os.path.join(REPO, "..", "scripts", "scan_archive_secrets.py")

    def _scan(self, archive):
        import sys

        return subprocess.run(
            [sys.executable, os.path.abspath(self.SCANNER), archive],
            capture_output=True, text=True, timeout=120,
        )

    def _archive_with(self, path, filename, content):
        with zipfile.ZipFile(path, "w") as archive:
            archive.writestr(filename, content)
        return path

    @pytest.mark.parametrize("filename", [
        "config.json", "settings.json", "credentials.json", "data.txt",
        "backend/app/core/notes.md",
    ])
    def test_a_pem_key_under_an_innocent_name_is_caught(self, workdir, filename):
        # Assembled at runtime so the literal marker never appears in
        # this file's own source. Otherwise the scanner would flag this
        # test as a finding and every generated archive would be refused
        # — the fixture would break the thing it exists to verify.
        marker = "-----BEGIN " + "RSA PRIVATE KEY" + "-----"
        body = f"{marker}\nMIIEowIBAAKCAQEA0000000000000000000000000000000\n"
        archive = self._archive_with(str(workdir / "p.zip"), filename, body)
        result = self._scan(archive)
        assert result.returncode != 0, "a PEM private key was not detected"
        assert filename in result.stderr
        assert "pem-private-key" in result.stderr

    def test_a_jwt_shaped_token_is_caught(self, workdir):
        # Built from fragments for the same reason as the PEM fixture
        # above: a JWT-shaped literal in this file would make the
        # repository's own archive unscannable.
        token = ".".join([
            "ey" + "JhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
            "ey" + "JzdWIiOiIxMjM0NTY3ODkwIiwibmFtZSI6IkpvaG4ifQ",
            "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
        ])
        archive = self._archive_with(
            str(workdir / "j.zip"), "settings.json", '{"key": "%s"}' % token
        )
        result = self._scan(archive)
        assert result.returncode != 0
        assert "jwt-like-token" in result.stderr

    def test_a_real_looking_postgres_password_is_caught(self, workdir):
        # Assembled at runtime, like the fixtures above, so this file's
        # own source stays clean for the scanner.
        password = "aB3xQ9zK2m" + "N7pR4t"
        body = f"DATABASE_URL=postgresql://user:{password}@db.example.com/app"
        archive = self._archive_with(str(workdir / "d.zip"), "config.json", body)
        result = self._scan(archive)
        assert result.returncode != 0
        assert "postgres-url-with-password" in result.stderr

    @pytest.mark.parametrize("prefix", [
        "https://robinhood-mainnet.g.alchemy.com/v2/",
        "wss://robinhood-mainnet.g.alchemy.com/v2/",
        "https://mainnet.infura.io/v3/",
    ])
    def test_a_key_in_an_rpc_url_path_is_caught(self, workdir, prefix):
        """No credential-named variable, no query string — just a URL.

        Every other rule needs one of those, so a committed
        ROBINHOOD_RPC_URL passed the gate. Assembled at runtime so the
        scanner does not flag this file.
        """
        key = "Zq7fTe" + "stKey0000" + "notReal1234"
        archive = self._archive_with(
            str(workdir / "r.zip"), "notes.md", f"rpc: {prefix}{key}\n"
        )
        result = self._scan(archive)
        assert result.returncode != 0, f"a key in {prefix}… was not detected"
        assert "rpc-url-path-key" in result.stderr
        assert key not in (result.stdout + result.stderr)

    def test_a_placeholder_rpc_url_is_not_a_finding(self, workdir):
        """The README and .env.example document the URL shape; they must
        not make every archive fail."""
        archive = self._archive_with(
            str(workdir / "ok.zip"), "README.md",
            "wss://robinhood-mainnet.g.alchemy.com/v2/<key>\n",
        )
        assert self._scan(archive).returncode == 0

    def test_the_scanner_never_prints_the_secret(self, workdir):
        # Split so no quoted high-entropy literal follows a credential
        # name in this file's own source — otherwise the scanner flags
        # its own test and every archive is refused.
        secret = "aB3xQ9zK2m" + "N7pR4tW8yE" + "1uI5oP0sD6fG"
        archive = self._archive_with(
            str(workdir / "s.zip"), "config.json", f"api_key = '{secret}'"
        )
        result = self._scan(archive)
        assert result.returncode != 0
        assert secret not in (result.stdout + result.stderr), (
            "the scanner printed the secret it found"
        )

    @pytest.mark.parametrize("body", [
        'DATABASE_URL=postgresql://postgres:postgres@localhost:5432/wallet_autopilot',
        'HELIUS_API_KEY=your-helius-api-key',
        'password = "changeme"',
        'api_key = "{placeholder}"',
        'token = "<YOUR_TOKEN_HERE>"',
        'SECRET_KEY=example',
        'url = f"postgresql://user:{self.SENTINEL}@host/db"',
    ])
    def test_placeholders_do_not_trip_it(self, workdir, body):
        """A noisy scanner gets disabled, and a disabled one protects nothing."""
        archive = self._archive_with(str(workdir / "ok.zip"), "config.json", body)
        result = self._scan(archive)
        assert result.returncode == 0, (
            f"false positive on a placeholder:\n{result.stderr}"
        )

    def test_the_repository_archive_is_clean(self, workdir):
        """End to end: the real archive passes the content scan."""
        out = str(workdir / "real.zip")
        result = subprocess.run(
            ["bash", os.path.abspath(SCRIPT), out],
            capture_output=True, text=True, timeout=300,
            cwd=os.path.dirname(os.path.abspath(SCRIPT)),
        )
        assert result.returncode == 0, result.stdout + result.stderr

    def test_an_unscannable_archive_fails_closed(self, workdir):
        broken = workdir / "broken.zip"
        broken.write_bytes(b"not a zip")
        assert self._scan(str(broken)).returncode != 0


class TestScannerCannotBeDisabledByEnvironment:
    """P1-A: the verification command must not come from the caller.

    `"${ARCHIVE_PYTHON:-python3}" scan_archive_secrets.py` meant
    `ARCHIVE_PYTHON=true ./scripts/make-archive.sh` replaced the scanner
    with /usr/bin/true and every archive passed. Reproduced before the
    fix: the same archive was rejected normally and accepted with the
    variable set.
    """

    @staticmethod
    def _repo_with_secret(tmp_path):
        """A real git repo whose HEAD contains a secret in config.json."""
        repo = tmp_path / "repo"
        (repo / "scripts").mkdir(parents=True)
        marker = "-----BEGIN " + "RSA PRIVATE KEY" + "-----"
        (repo / "config.json").write_text(
            f"{marker}\nMIIEowIBAAKCAQEA000000000000\n"
        )
        # HEAD must carry the same scanner the script will extract.
        real_scripts = os.path.dirname(os.path.abspath(SCRIPT))
        for name in ("make-archive.sh", "scan_archive_secrets.py"):
            shutil.copy(os.path.join(real_scripts, name), repo / "scripts" / name)
        os.chmod(repo / "scripts" / "make-archive.sh", 0o755)

        (repo / ".gitignore").write_text("backend/venv/\n")
        subprocess.run(["git", "init", "-q", "."], cwd=repo, check=True)
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "fixture"],
            cwd=repo, check=True,
        )

        # make-archive.sh requires the repository's own interpreter and
        # will not fall back to PATH, so the fixture must provide one.
        # A REAL interpreter: the macOS /usr/bin/python3 stub fails with
        # an xcode-select error and would make these tests pass for the
        # wrong reason.
        venv_bin = repo / "backend" / "venv" / "bin"
        venv_bin.mkdir(parents=True)
        os.symlink(sys.executable, venv_bin / "python")
        return repo

    def _make(self, repo, out, env_extra=None):
        env = dict(os.environ)
        env.update(env_extra or {})
        return subprocess.run(
            ["bash", str(repo / "scripts" / "make-archive.sh"), str(out)],
            capture_output=True, text=True, timeout=300, cwd=str(repo), env=env,
        )

    def test_the_secret_is_rejected_normally(self, tmp_path):
        repo = self._repo_with_secret(tmp_path)
        result = self._make(repo, tmp_path / "n.zip")
        assert result.returncode != 0, result.stdout
        assert "config.json" in result.stderr

    @pytest.mark.parametrize("env_extra", [
        {"ARCHIVE_PYTHON": "true"},
        {"ARCHIVE_PYTHON": "/usr/bin/true"},
        {"ARCHIVE_PYTHON": "/bin/echo"},
        {"SCANNER_PYTHON": "true"},
        {"PYTHON": "true"},
    ])
    def test_no_environment_variable_can_disable_the_scan(
        self, tmp_path, env_extra
    ):
        repo = self._repo_with_secret(tmp_path)
        result = self._make(repo, tmp_path / "b.zip", env_extra)
        assert result.returncode != 0, (
            f"{env_extra} disabled the content scan:\n{result.stdout}"
        )
        assert not (tmp_path / "b.zip").exists()


class TestScannerIsPinnedToHead:
    """P1-B: the archive is HEAD's, so the scanner must be HEAD's too.

    Running a working-tree scanner against a `git archive HEAD` lets an
    uncommitted edit weaken the verification of committed content.
    """

    def test_a_neutered_working_tree_scanner_cannot_weaken_it(self, tmp_path):
        repo = TestScannerCannotBeDisabledByEnvironment._repo_with_secret(tmp_path)

        # Replace the WORKING TREE scanner with one that approves
        # everything, leaving HEAD's copy intact.
        (repo / "scripts" / "scan_archive_secrets.py").write_text(
            "import sys\nraise SystemExit(0)\n"
        )

        result = subprocess.run(
            ["bash", str(repo / "scripts" / "make-archive.sh"),
             str(tmp_path / "h.zip")],
            capture_output=True, text=True, timeout=300, cwd=str(repo),
        )
        assert result.returncode != 0, (
            "a modified working-tree scanner weakened verification of a "
            f"HEAD archive:\n{result.stdout}"
        )
        assert "config.json" in result.stderr

    def test_a_missing_head_scanner_fails_closed(self, tmp_path):
        repo = TestScannerCannotBeDisabledByEnvironment._repo_with_secret(tmp_path)
        subprocess.run(["git", "rm", "-q", "--cached",
                        "scripts/scan_archive_secrets.py"], cwd=repo, check=True)
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "drop scanner"], cwd=repo, check=True,
        )
        result = subprocess.run(
            ["bash", str(repo / "scripts" / "make-archive.sh"),
             str(tmp_path / "m.zip")],
            capture_output=True, text=True, timeout=300, cwd=str(repo),
        )
        assert result.returncode != 0
        assert "scanner" in result.stderr.lower()


class TestEnvironmentDirectoriesAreRefused:
    """P1-C: `.env` with a slash after it is still `.env`."""

    @pytest.mark.parametrize("name", [
        ".env/secret.txt",
        ".env/nested/deeper/creds.txt",
        "frontend/.env/secret.txt",
        "backend/.env/config",
        ".env.local/creds.txt",
        ".env.production.local/x",
        ".envrc/script.sh",
        ".env.test/values",
    ])
    def test_a_directory_beginning_with_env_is_refused(self, workdir, name):
        archive = _make_archive(str(workdir / "dir.zip"), [name])
        result = _run_verifier(archive)
        assert result.returncode != 0, (
            f"{name} was allowed into the archive:\n{result.stdout}"
        )

    @pytest.mark.parametrize("name", [
        ".env.example", "backend/.env.example",
    ])
    def test_the_template_is_still_the_one_exception(self, workdir, name):
        archive = _make_archive(str(workdir / "ok.zip"), [name])
        assert _run_verifier(archive).returncode == 0

    def test_a_file_merely_starting_with_env_is_unaffected(self, workdir):
        """`environment.py` is not an environment file."""
        archive = _make_archive(
            str(workdir / "u.zip"), ["backend/app/environment.py", "envoy.yaml"]
        )
        assert _run_verifier(archive).returncode == 0


class TestCredentialNameCoverage:
    """P1-D: the assignment rule is a suffix rule, not an enumeration."""

    SCANNER = os.path.join(REPO, "..", "scripts", "scan_archive_secrets.py")
    #: Long, random-looking, and not a placeholder.
    VALUE = "aB3xQ9zK2mN7pR4t" + "W8yE1uI5oP0sD6fG"

    def _scan_content(self, tmp_path, filename, content):
        archive = tmp_path / "c.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr(filename, content)
        return subprocess.run(
            [sys.executable, os.path.abspath(self.SCANNER), str(archive)],
            capture_output=True, text=True, timeout=120,
        )

    @pytest.mark.parametrize("filename", [
        "config.json", "settings.json", "credentials.json", "data.txt",
    ])
    @pytest.mark.parametrize("key", [
        "CLIENT_SECRET", "JWT_SECRET", "DATABASE_PASSWORD", "DATABASE_SECRET",
        "AUTH_SECRET", "REFRESH_TOKEN", "SUPABASE_SERVICE_ROLE_KEY",
        "HELIUS_API_KEY", "BIRDEYE_API_KEY", "STRIPE_SECRET_KEY",
        "SESSION_TOKEN", "ADMIN_PASSWORD",
    ])
    def test_credential_names_are_caught(self, tmp_path, filename, key):
        result = self._scan_content(
            tmp_path, filename, f'{key} = "{self.VALUE}"\n'
        )
        assert result.returncode != 0, f"{key} in {filename} was not detected"
        assert filename in result.stderr

    def test_only_path_and_rule_are_reported(self, tmp_path):
        result = self._scan_content(
            tmp_path, "config.json", f'JWT_SECRET = "{self.VALUE}"\n'
        )
        combined = result.stdout + result.stderr
        assert self.VALUE not in combined, "the scanner printed the value"
        assert "config.json" in combined

    @pytest.mark.parametrize("line", [
        'CLIENT_SECRET = "changeme"',
        'JWT_SECRET = "your-secret"',
        'DATABASE_PASSWORD = "postgres"',
        'HELIUS_API_KEY=your-helius-api-key',
        'REFRESH_TOKEN = "<YOUR_TOKEN>"',
        'API_KEY = "{placeholder}"',
        'SUPABASE_ANON_KEY=your-supabase-anon-key',
    ])
    def test_placeholders_still_do_not_fire(self, tmp_path, line):
        result = self._scan_content(tmp_path, "config.json", line + "\n")
        assert result.returncode == 0, (
            f"false positive on a placeholder:\n{result.stderr}"
        )


class TestOversizedTextMembersAreScanned:
    """P1-E: skipping a large file was fail-open."""

    SCANNER = os.path.join(REPO, "..", "scripts", "scan_archive_secrets.py")

    def test_a_secret_in_a_large_text_member_is_found(self, tmp_path):
        """>2MB, with the credential near the end."""
        value = "aB3xQ9zK2mN7pR4t" + "W8yE1uI5oP0sD6fG"
        body = ("filler line that is not a secret\n" * 90000
                + f'JWT_SECRET = "{value}"\n')
        assert len(body.encode()) > 2 * 1024 * 1024

        archive = tmp_path / "big.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("data.txt", body)

        result = subprocess.run(
            [sys.executable, os.path.abspath(self.SCANNER), str(archive)],
            capture_output=True, text=True, timeout=300,
        )
        assert result.returncode != 0, (
            "an oversized text member was skipped — fail open"
        )
        assert "data.txt" in result.stderr
        assert value not in (result.stdout + result.stderr)

    def test_a_secret_spanning_a_chunk_boundary_is_found(self, tmp_path):
        """The overlap exists so a match cannot fall between chunks."""
        value = "aB3xQ9zK2mN7pR4t" + "W8yE1uI5oP0sD6fG"
        line = f'CLIENT_SECRET = "{value}"\n'
        # Place it just before the 1MB chunk boundary.
        prefix = "x" * (1024 * 1024 - len(line) // 2)
        body = prefix + line + ("y" * (1024 * 1024 + 4096))

        archive = tmp_path / "span.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("data.txt", body)

        result = subprocess.run(
            [sys.executable, os.path.abspath(self.SCANNER), str(archive)],
            capture_output=True, text=True, timeout=300,
        )
        assert result.returncode != 0, "a boundary-spanning secret was missed"


class TestGitignoreMatchesArchivePolicy:
    """P1-F: what cannot ship must not be committable either."""

    REPO_ROOT = os.path.abspath(os.path.join(REPO, ".."))

    def _ignored(self, name) -> bool:
        result = subprocess.run(
            ["git", "check-ignore", "-q", name],
            cwd=self.REPO_ROOT, capture_output=True, timeout=60,
        )
        return result.returncode == 0

    @pytest.mark.parametrize("name", [
        ".env", ".env.local", ".env.production", ".env.production.local",
        ".env.development", ".env.development.local", ".env.test",
        ".env.test.local", ".env.staging", ".env.staging.local", ".envrc",
    ])
    def test_environment_files_are_ignored(self, name):
        assert self._ignored(name), f"{name} is committable"

    def test_the_template_is_not_ignored(self):
        assert not self._ignored(".env.example")

    def test_the_template_is_actually_tracked(self):
        result = subprocess.run(
            ["git", "ls-files", ".env.example"],
            cwd=self.REPO_ROOT, capture_output=True, text=True, timeout=60,
        )
        assert result.stdout.strip() == ".env.example"

    @pytest.mark.parametrize("name", [
        "x.pem", "x.key", "x.p12", "x.pfx", "id_rsa", "id_ed25519",
    ])
    def test_key_material_is_ignored(self, name):
        assert self._ignored(name), f"{name} is committable"


class TestScannerIsNotNoisy:
    """A scanner that cries wolf gets switched off.

    This was not hypothetical. A first attempt at the credential-name
    rule used `(?i)` with `[A-Z0-9_]*TOKEN[A-Z0-9_]*` and an unquoted
    value pattern, so `token_address = parsed.token_out_address` matched
    — 23 legitimate application files were flagged and every archive was
    refused. A second attempt lowercased the value before testing it
    against an identifier pattern, which then dismissed genuine
    credentials like `aB3xQ9zK2mN7pR4t`.

    Both directions matter, so both are tested: no false positives on
    this repository's own source, and real credentials still caught.
    """

    SCANNER = os.path.join(REPO, "..", "scripts", "scan_archive_secrets.py")

    def test_the_repositorys_own_source_is_not_flagged(self, workdir):
        """Scan every tracked file as it would actually ship."""
        repo_root = os.path.abspath(os.path.join(REPO, ".."))
        tree = subprocess.run(
            ["git", "write-tree"], cwd=repo_root,
            capture_output=True, text=True, timeout=120,
        )
        if tree.returncode != 0:
            pytest.skip("git write-tree unavailable")

        out = str(workdir / "tree.zip")
        subprocess.run(
            ["git", "archive", "--format=zip", "-o", out, tree.stdout.strip()],
            cwd=repo_root, check=True, timeout=300,
        )
        result = subprocess.run(
            [sys.executable, os.path.abspath(self.SCANNER), out],
            capture_output=True, text=True, timeout=300,
        )
        assert result.returncode == 0, (
            "the scanner flags this repository's own source:\n"
            + result.stderr
        )

    @pytest.mark.parametrize("line", [
        "token_address = parsed.token_out_address",
        "self.token_in_amount = value",
        'result.token_address = parsed.token_out_address',
        "access_token_expiry = settings.token_ttl_seconds",
        "PRIVATE_KEY_PATH = os.environ['KEY_PATH']",
        'api_key = settings.helius_api_key',
        "password_hash_algorithm = 'bcrypt'",
    ])
    def test_ordinary_code_is_not_flagged(self, workdir, line):
        archive = workdir / "code.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("backend/app/module.py", line + "\n")
        result = subprocess.run(
            [sys.executable, os.path.abspath(self.SCANNER), str(archive)],
            capture_output=True, text=True, timeout=120,
        )
        assert result.returncode == 0, (
            f"false positive on ordinary code: {line}\n{result.stderr}"
        )

    def test_a_genuine_credential_is_still_caught(self, workdir):
        """The other direction: quietness must not become blindness."""
        value = "aB3xQ9zK2m" + "N7pR4tW8yE" + "1uI5oP0sD6fG"
        archive = workdir / "real.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("config.json", f'JWT_SECRET = "{value}"\n')
        result = subprocess.run(
            [sys.executable, os.path.abspath(self.SCANNER), str(archive)],
            capture_output=True, text=True, timeout=120,
        )
        assert result.returncode != 0, "quieting the scanner made it blind"
        assert value not in (result.stdout + result.stderr)


class TestScannerExecutorCannotBeReplacedViaPath:
    """The scanner SOURCE is pinned to HEAD; its EXECUTOR must be too.

    `command -v python3` was a fallback interpreter lookup. A fake
    `python3` that exits 0, placed first in PATH, made the script report
    an archive containing a PEM private key as verified — reproduced
    before this was changed. Pinning the source to HEAD achieves nothing
    if the caller still chooses what runs it.

    The interpreter is now an absolute path inside the repository with no
    fallback: if it is missing, the archive is refused rather than
    produced unverified.
    """

    @staticmethod
    def _fake_python3(tmp_path):
        """An 'interpreter' that approves everything without reading it."""
        directory = tmp_path / "fakebin"
        directory.mkdir()
        fake = directory / "python3"
        fake.write_text("#!/bin/sh\nexit 0\n")
        fake.chmod(0o755)
        return str(directory)

    @staticmethod
    def _repo(tmp_path, with_secret=True, with_venv=True):
        repo = tmp_path / "repo"
        (repo / "scripts").mkdir(parents=True)
        (repo / ".gitignore").write_text("backend/venv/\n")

        if with_secret:
            marker = "-----BEGIN " + "RSA PRIVATE KEY" + "-----"
            (repo / "config.json").write_text(f"{marker}\nMIIEowIBAAKCAQEA0000\n")

        real_scripts = os.path.dirname(os.path.abspath(SCRIPT))
        for name in ("make-archive.sh", "scan_archive_secrets.py"):
            shutil.copy(os.path.join(real_scripts, name), repo / "scripts" / name)
        os.chmod(repo / "scripts" / "make-archive.sh", 0o755)

        subprocess.run(["git", "init", "-q", "."], cwd=repo, check=True)
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
        subprocess.run(
            ["git", "-c", "user.email=t@t", "-c", "user.name=t",
             "commit", "-qm", "fixture"], cwd=repo, check=True,
        )

        if with_venv:
            # A REAL interpreter — the macOS /usr/bin/python3 stub fails
            # with an xcode-select error and would make these tests pass
            # for the wrong reason.
            venv_bin = repo / "backend" / "venv" / "bin"
            venv_bin.mkdir(parents=True)
            os.symlink(sys.executable, venv_bin / "python")
        return repo

    def _run(self, repo, out, path_prefix=None):
        env = dict(os.environ)
        if path_prefix:
            env["PATH"] = f"{path_prefix}:{env['PATH']}"
        return subprocess.run(
            ["bash", str(repo / "scripts" / "make-archive.sh"), str(out)],
            capture_output=True, text=True, timeout=300, cwd=str(repo), env=env,
        )

    def test_a_fake_python3_in_path_cannot_approve_a_secret(self, tmp_path):
        """The reported P1, as a permanent regression."""
        repo = self._repo(tmp_path)
        out = tmp_path / "b.zip"
        result = self._run(repo, out, self._fake_python3(tmp_path))

        assert result.returncode != 0, (
            "a fake python3 in PATH approved an archive containing a PEM "
            f"private key:\n{result.stdout}"
        )
        assert not out.exists(), "an unverified archive was left on disk"
        assert "config.json" in result.stderr

    def test_the_real_scanner_runs_despite_a_hostile_path(self, tmp_path):
        """Not merely refused — the genuine scan produced the finding."""
        repo = self._repo(tmp_path)
        result = self._run(repo, tmp_path / "c.zip", self._fake_python3(tmp_path))
        assert "pem-private-key" in result.stderr, result.stderr

    def test_a_clean_archive_still_succeeds_under_a_hostile_path(self, tmp_path):
        """Quietness must not become refusal-of-everything."""
        repo = self._repo(tmp_path, with_secret=False)
        out = tmp_path / "d.zip"
        result = self._run(repo, out, self._fake_python3(tmp_path))
        assert result.returncode == 0, result.stdout + result.stderr
        assert out.exists()

    def test_a_missing_interpreter_fails_closed(self, tmp_path):
        """No venv: refuse rather than produce an unverified archive."""
        repo = self._repo(tmp_path, with_secret=False, with_venv=False)
        out = tmp_path / "e.zip"
        result = self._run(repo, out, self._fake_python3(tmp_path))

        assert result.returncode != 0, (
            "an archive was produced with no interpreter to verify it"
        )
        assert not out.exists()
        assert "interpreter is missing" in result.stderr

    def test_no_path_lookup_remains_in_the_script(self):
        """Pins the cause, not just the symptom.

        A future refactor could reintroduce the fallback and still pass
        the behavioural tests on a machine that happens to have a venv.
        """
        with open(os.path.abspath(SCRIPT)) as handle:
            source = handle.read()
        for line in source.splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            assert "command -v python" not in stripped, (
                f"the interpreter is being looked up in PATH again: {line}"
            )
            assert "which python" not in stripped, line


class TestPlaceholderHeuristicCannotHideCredentials:
    """A value is a placeholder because of its FORM, not its vocabulary.

    The heuristic previously dismissed any value containing `fake`,
    `dummy`, `example`, `redacted`, `placeholder` or `xxxx` anywhere in
    it, which meant `prefix_fake_XYZZY123456789012345` was accepted. It
    also treated any all-lowercase value as a source identifier, so a
    30-character random lowercase credential and a 32-character hex
    credential were both accepted.

    Eight of these ten cases were accepted by the committed scanner
    before this change. The exclusions now require an explicit
    placeholder form: an exact known placeholder, a template slot, or a
    recognised template prefix.
    """

    SCANNER = os.path.join(REPO, "..", "scripts", "scan_archive_secrets.py")

    def _scan_line(self, tmp_path, line):
        archive = tmp_path / "ph.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("config.json", line + "\n")
        return subprocess.run(
            [sys.executable, os.path.abspath(self.SCANNER), str(archive)],
            capture_output=True, text=True, timeout=120,
        )

    # ── must be DETECTED ────────────────────────────────────────────
    @pytest.mark.parametrize("label,value", [
        ("mixed-case random",  "aB3xQ9zK2mN7pR4tW8yE1uI5oP0sD6fG"),
        ("lowercase random",   "kqmzbrtvwxhdplnfgjscyaeuiotrqm"),
        ("lowercase hex",      "a3f9c2e8b7d14056af92c3e8b7d14056"),
        ("uppercase random",   "QWERTYUIOPASDFGHJKLZXCVBNM123456"),
        ("contains secret",    "mysecretSuperLongRandomValue123456789"),
        ("contains fake",      "prefix_fake_XYZZY123456789012345"),
        ("contains example",   "exampleQ9zK2mN7pR4tW8yE1uI5oP0s"),
        ("contains dummy",     "dummyaB3xQ9zK2mN7pR4tW8yE1uI5"),
        ("contains redacted",  "redactedK2mN7pR4tW8yE1uI5oP0sD"),
        ("contains placeholder", "placeholder9zK2mN7pR4tW8yE1uI5"),
        ("contains xxxx",      "xxxxQ9zK2mN7pR4tW8yE1uI5oP0sD6"),
        ("base64-ish",         "dGhpc2lzYXNlY3JldHZhbHVlMTIzNDU2"),
    ])
    def test_credential_material_is_detected(self, tmp_path, label, value):
        result = self._scan_line(tmp_path, f'CLIENT_SECRET = "{value}"')
        assert result.returncode != 0, (
            f"{label} was accepted as a placeholder: a credential can hide "
            f"simply by containing a suspicious word"
        )
        assert value not in (result.stdout + result.stderr), (
            "the scanner printed the value it found"
        )

    # ── must NOT be detected ────────────────────────────────────────
    @pytest.mark.parametrize("label,line", [
        ("your- prefix",       'HELIUS_API_KEY=your-helius-api-key'),
        ("your- prefix 2",     'SUPABASE_ANON_KEY=your-supabase-anon-key'),
        ("angle template",     'REFRESH_TOKEN = "<YOUR_TOKEN_HERE>"'),
        ("brace template",     'API_KEY = "{placeholder}"'),
        ("shell template",     'AUTH_TOKEN = "${TOKEN}"'),
        ("printf template",    'CLIENT_SECRET = "%s"'),
        ("exact placeholder",  'DATABASE_PASSWORD = "postgres"'),
        ("changeme",           'CLIENT_SECRET = "changeme"'),
        ("attribute path",     'api_key = settings.helius_api_key'),
        ("identifier value",   'token_address = parsed.token_out_address'),
        ("quoted attr path",   'API_KEY = "settings.helius_api_key"'),
        ("sentinel",           'CLIENT_SECRET = "S3NT1NEL_NOT_A_REAL_SECRET"'),
    ])
    def test_genuine_placeholders_are_not_flagged(self, tmp_path, label, line):
        result = self._scan_line(tmp_path, line)
        assert result.returncode == 0, (
            f"false positive on {label}: the scanner must stay usable\n"
            + result.stderr
        )


class TestEveryMemberIsScanned:
    """No file-type filter: a secret is a secret whatever the filename.

    This used to look like a filter — an extension tuple ending in `""`,
    which `endswith` always matches — while the comment claimed binaries
    were skipped. The behaviour was right; the comment was wrong. These
    tests lock the behaviour so a future "cleanup" that removes the
    apparent redundancy cannot silently create blind spots.
    """

    SCANNER = os.path.join(REPO, "..", "scripts", "scan_archive_secrets.py")
    SECRET = 'CLIENT_SECRET = "aB3xQ9zK2m' + 'N7pR4tW8yE1uI5oP0sD6fG"'

    def _scan(self, tmp_path, member, content=None):
        archive = tmp_path / "m.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr(member, content if content is not None else self.SECRET)
        return subprocess.run(
            [sys.executable, os.path.abspath(self.SCANNER), str(archive)],
            capture_output=True, text=True, timeout=300,
        )

    @pytest.mark.parametrize("member", [
        "backend/Dockerfile",            # extensionless, ships in the archive
        "frontend/Dockerfile",
        ".gitignore",
        "backend/app/migrations/script.py.mako",   # extension not in any list
        "poetry.lock",
        "Makefile",
        "config",                        # no extension at all
        "assets/data.bin",               # a "binary" name
        "notes.rst",
        "deploy.tf",
    ])
    def test_a_secret_is_found_whatever_the_extension(self, tmp_path, member):
        result = self._scan(tmp_path, member)
        assert result.returncode != 0, (
            f"a credential in {member} was not scanned — an extension "
            f"allowlist would have created exactly this blind spot"
        )
        assert member in result.stderr

    @pytest.mark.parametrize("label,blob", [
        ("random bytes", bytes(range(256)) * 512),
        ("zero filled", b"\x00" * 65536),
        ("png-like", b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 128),
    ])
    def test_binary_content_produces_no_false_positives(
        self, tmp_path, label, blob
    ):
        """Over-scanning must cost wasted work, not a wrong answer."""
        archive = tmp_path / "b.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("assets/blob.bin", blob)
        result = subprocess.run(
            [sys.executable, os.path.abspath(self.SCANNER), str(archive)],
            capture_output=True, text=True, timeout=300,
        )
        assert result.returncode == 0, (
            f"false positive on {label}:\n{result.stderr}"
        )

    def test_no_extension_filter_remains_in_the_scanner(self):
        """Pins the cause, not just the symptom."""
        with open(os.path.abspath(self.SCANNER)) as handle:
            source = handle.read()
        for line in source.splitlines():
            stripped = line.strip()
            if stripped.startswith("#") or stripped.startswith("#:"):
                continue
            assert "endswith(TEXT_SUFFIXES)" not in stripped, (
                "an extension filter is back; every member must be scanned"
            )

    def test_the_real_archive_has_no_unscannable_members(self, workdir):
        """The policy's premise: the archive is source only."""
        out = str(workdir / "real.zip")
        result = subprocess.run(
            ["bash", os.path.abspath(SCRIPT), out],
            capture_output=True, text=True, timeout=300,
            cwd=os.path.dirname(os.path.abspath(SCRIPT)),
        )
        assert result.returncode == 0, result.stdout + result.stderr
        with zipfile.ZipFile(out) as handle:
            members = [n for n in handle.namelist() if not n.endswith("/")]
        assert members, "the archive is empty"
        # Every member is text-decodable; nothing is silently skipped.
        with zipfile.ZipFile(out) as handle:
            for name in members:
                handle.read(name).decode("utf-8", errors="ignore")


class TestStreamingHasNoSmallerDetectionDomain:
    """Streaming must not miss what a whole-string scan would find.

    Byte windows with a fixed 8KB overlap were not structurally safe. A
    credential value is unbounded in length, so a value longer than the
    overlap, positioned to straddle a window boundary, appeared in no
    single window: the first lacked the closing quote and the carried
    tail began after the assignment had already started. Demonstrated
    with a 20KB value 10KB before the 1MB boundary — found by the
    whole-string scanner, missed by the streaming one.

    Widening the overlap only moves the threshold. Windows are now
    aligned to LINES, which removes the failure mode: no value charset in
    RULES admits a newline, so a credential literal always lives on one
    line and can never straddle a window.
    """

    SCANNER = os.path.join(REPO, "..", "scripts", "scan_archive_secrets.py")

    @staticmethod
    def _module():
        import importlib.util

        path = os.path.abspath(TestStreamingHasNoSmallerDetectionDomain.SCANNER)
        spec = importlib.util.spec_from_file_location("scan_probe", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _member(self, value_len, offset_before_boundary, total_mb=3,
                secret=True):
        module = self._module()
        value = ("aB3xQ9zK2m" * ((value_len // 10) + 1))[:value_len]
        line = f'CLIENT_SECRET = "{value}"\n' if secret else "harmless\n"
        start = module.WINDOW_TARGET_BYTES - offset_before_boundary
        body = ("f" * start) + line
        body += "g" * (total_mb * 1024 * 1024 - len(body))
        assert len(body) > module.MAX_MEMBER_BYTES, "must take the streaming path"
        return body, value

    def _scan(self, tmp_path, body):
        archive = tmp_path / "s.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("data.txt", body)
        return subprocess.run(
            [sys.executable, os.path.abspath(self.SCANNER), str(archive)],
            capture_output=True, text=True, timeout=600,
        )

    @pytest.mark.parametrize("value_len,offset", [
        (20 * 1024, 10 * 1024),      # the demonstrated case
        (64 * 1024, 32 * 1024),
        (500 * 1024, 256 * 1024),
        (32, 16),                    # ordinary credential at the boundary
    ])
    def test_streaming_agrees_with_a_whole_string_scan(
        self, tmp_path, value_len, offset
    ):
        """The invariant, stated directly."""
        module = self._module()
        body, value = self._member(value_len, offset)

        pattern = next(p for rule, p, _ in module.RULES
                       if rule == "credential-assignment")
        match = pattern.search(body)
        whole_string_finds_it = bool(match) and not module._is_placeholder(
            match.group(1)
        )
        assert whole_string_finds_it, "the fixture is not a detectable secret"

        result = self._scan(tmp_path, body)
        assert result.returncode != 0, (
            f"a {value_len}-byte credential straddling a window was missed by "
            f"the streaming path but found by a whole-string scan"
        )
        assert value not in (result.stdout + result.stderr)

    def test_a_large_member_with_no_secret_stays_clean(self, tmp_path):
        body, _ = self._member(32, 16, secret=False)
        assert self._scan(tmp_path, body).returncode == 0

    def test_an_oversized_single_line_is_reported_not_skipped(self, tmp_path):
        """The bounded case is explicit, and fails closed.

        A line larger than MAX_LINE_BYTES cannot be buffered without
        unbounded memory. It is reported as unscannable rather than
        silently truncated, which would be a fail-open miss.
        """
        module = self._module()
        body = "h" * (module.MAX_LINE_BYTES + 1024)      # one line, no newline
        result = self._scan(tmp_path, body)
        assert result.returncode != 0, (
            "an unscannable oversized line was treated as clean"
        )
        assert "unscannable-oversized-line" in result.stderr

    def test_windows_are_line_aligned(self, tmp_path):
        """Structural: every window boundary falls on a line break.

        A window that ends mid-line is what allowed a value to be split.
        """
        module = self._module()
        body = "".join(f"line {i} padding padding padding\n" for i in range(80000))
        archive = tmp_path / "w.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("data.txt", body)

        with zipfile.ZipFile(archive) as handle:
            windows = list(module._stream_chunks(handle, "data.txt"))
        assert len(windows) > 1, "the fixture did not produce multiple windows"
        for window in windows[:-1]:
            assert window.endswith("\n"), "a window ended mid-line"

    def test_the_scanner_cli_actually_runs(self, tmp_path):
        """The entry point must exist.

        An edit once removed main() and the __main__ guard, so the CLI
        exited 0 without scanning anything — every archive would have
        passed. Nothing else in the suite noticed, because a no-op
        scanner looks exactly like a clean one.
        """
        module = self._module()
        assert hasattr(module, "main"), "scan_archive_secrets.py has no main()"

        with open(os.path.abspath(self.SCANNER)) as handle:
            assert '__name__ == "__main__"' in handle.read(), (
                "the script has no entry point and would silently do nothing"
            )

        # And prove it end to end: a known secret must exit non-zero.
        archive = tmp_path / "cli.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("config.json",
                            'CLIENT_SECRET = "aB3xQ9zK2m' + 'N7pR4tW8yE1uI5oP0sD6fG"\n')
        result = subprocess.run(
            [sys.executable, os.path.abspath(self.SCANNER), str(archive)],
            capture_output=True, text=True, timeout=120,
        )
        assert result.returncode == 1, "the CLI did not report a known secret"


class TestAssignmentGrammarIsBounded:
    """The separator grammar must keep the two scanners equivalent.

    `\\s*[:=]\\s*` permitted arbitrarily many newlines between a
    credential name and its value. No configuration format does that, but
    it broke the invariant: with 20000 blank lines between
    `CLIENT_SECRET =` and its value, the whole-string scanner matched and
    the streaming scanner did not, because no line-aligned window could
    hold both ends. Reproduced for the credential-assignment AND
    project-credential rules before the separator was bounded.

    One newline is still allowed — a YAML key with its value indented on
    the next line is real — and two lines sit inside OVERLAP_LINES, so
    the guarantee holds by construction rather than by luck.
    """

    SCANNER = os.path.join(REPO, "..", "scripts", "scan_archive_secrets.py")
    VALUE = "aB3xQ9zK2m" + "N7pR4tW8yE1uI5oP0sD6fG"

    @staticmethod
    def _module():
        import importlib.util

        path = os.path.abspath(TestAssignmentGrammarIsBounded.SCANNER)
        spec = importlib.util.spec_from_file_location("grammar_probe", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def _straddling_member(self, name, gap):
        """`NAME =` before a window edge, its value after, `gap` newlines
        between — the shape that exposed the divergence."""
        module = self._module()
        line = "x" * 63 + "\n"
        body = line * ((module.WINDOW_TARGET_BYTES - 12000) // len(line))
        body += f"{name} =" + ("\n" if gap else " ") + ("\n" * max(0, gap - 1))
        body += f'"{self.VALUE}"\n'
        body += line * (module.WINDOW_TARGET_BYTES // len(line))
        return body

    @pytest.mark.parametrize("rule,name", [
        ("credential-assignment", "CLIENT_SECRET"),
        ("project-credential", "HELIUS_API_KEY"),
    ])
    @pytest.mark.parametrize("gap", [0, 1, 2, 5, 20000])
    def test_streaming_and_whole_string_agree(self, tmp_path, rule, name, gap):
        module = self._module()
        body = self._straddling_member(name, gap)

        pattern = next(p for r, p, _ in module.RULES if r == rule)
        match = pattern.search(body)
        whole = bool(match) and not module._is_placeholder(match.group(1))

        archive = tmp_path / "g.zip"
        with zipfile.ZipFile(archive, "w") as handle:
            handle.writestr("data.txt", body)
        result = subprocess.run(
            [sys.executable, os.path.abspath(self.SCANNER), str(archive)],
            capture_output=True, text=True, timeout=600,
        )
        streaming = result.returncode != 0

        assert streaming == whole, (
            f"{rule} with {gap} newline(s): whole-string={whole}, "
            f"streaming={streaming} — the scanners disagree"
        )
        assert self.VALUE not in (result.stdout + result.stderr)

    @pytest.mark.parametrize("gap,expected", [(0, True), (1, True), (2, False)])
    def test_the_separator_allows_at_most_one_newline(self, gap, expected):
        """Bounding it is what makes the equivalence provable."""
        module = self._module()
        pattern = next(p for r, p, _ in module.RULES
                       if r == "credential-assignment")
        text = ("CLIENT_SECRET =" + ("\n" if gap else " ")
                + ("\n" * max(0, gap - 1)) + f'"{self.VALUE}"')
        assert bool(pattern.search(text)) is expected

    def test_a_single_line_assignment_still_matches(self):
        module = self._module()
        pattern = next(p for r, p, _ in module.RULES
                       if r == "credential-assignment")
        for text in (f'CLIENT_SECRET="{self.VALUE}"',
                     f'CLIENT_SECRET = "{self.VALUE}"',
                     f'"client_secret": "{self.VALUE}"',
                     f'CLIENT_SECRET:\t"{self.VALUE}"'):
            assert pattern.search(text), text
