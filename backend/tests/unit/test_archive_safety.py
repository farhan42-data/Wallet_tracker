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
    start = source.index("ENV_ALLOWED=")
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

    def test_the_scanner_never_prints_the_secret(self, workdir):
        secret = "aB3xQ9zK2mN7pR4t" + "W8yE1uI5oP0sD6fG"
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
