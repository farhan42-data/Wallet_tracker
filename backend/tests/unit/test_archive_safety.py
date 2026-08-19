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

    # Everything from the FORBIDDEN definition onward, minus the
    # git-archive line that would replace our planted archive.
    start = source.index("FORBIDDEN=")
    body = source[start:]
    body = body.replace('git archive --format=zip --output="$OUT" HEAD\n', "")
    body = body.replace('cd "$ROOT"\n', "")
    return "set -euo pipefail\nOUT=\"$1\"\n" + body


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
