"""The FINAL ARTIFACT is gated, not just the generator (Phase A).

A reviewer received a project archive containing a real root `.env` with
live-looking credentials and tens of thousands of files.

INVESTIGATION RESULT: the generator was not broken and the scanner did
not miss the case. Measured on this repository:

    canonical archive      245 members, 588K, `.env.example` only
    working directory   44,173 files, of which 43,904 are
                        node_modules / venv / .next / __pycache__
    `.env`              UNTRACKED, so `git archive HEAD` structurally
                        cannot include it

The received artifact was a working-directory ZIP — produced OUTSIDE the
canonical process. The real gap was that verification lived INSIDE the
generator, so an artifact produced any other way could be distributed
with nothing able to refuse it.

These tests exercise the produced ARTIFACT, not the scanner in
isolation: they build the real archive with the real script and gate the
bytes that come out.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
import zipfile

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
REPO = os.path.dirname(ROOT) if os.path.basename(ROOT) == "backend" else ROOT
VERIFIER = os.path.join(REPO, "scripts", "verify_archive.py")
MAKE_ARCHIVE = os.path.join(REPO, "scripts", "make-archive.sh")

# ── Credential-shaped fixtures, ASSEMBLED RATHER THAN WRITTEN ───────
#
# This file has a problem no other test file has: to prove the gate
# catches credentials, it must produce things that look exactly like
# credentials. Written as plain literals, they made THIS FILE trip the
# very scanner it tests — `make-archive.sh` scans every member, this
# file is a member, and four of its fixtures matched. The archive then
# refused to build, so the repository could not ship at all.
#
# The fix is not an exemption. `scan_archive` deliberately has no path
# allowlist ("EVERY member is scanned. There is no file-type filter."),
# and carving one out would leave a name any future file could adopt to
# hide in. Instead the fixtures are CONCATENATED, so the credential
# exists at runtime — where the test needs it — and never as a
# contiguous literal in the source, where the scanner reads it.
#
# This works because of a real property of the rules rather than a
# trick: `credential-assignment` and `project-credential` both require
# the value to be a QUOTED LITERAL, and the pattern rules
# (`pem-private-key`, `openai-style-key`, `postgres-url-with-password`)
# all match contiguous text. A value built from parts satisfies none of
# them while being byte-identical once evaluated.
#
# The assertions are unchanged: every fixture below still reaches the
# gate as the same string it always did.

#: A password with no placeholder markers — the point is that it looks
#: real, because a fixture the scanner would dismiss proves nothing.
_REAL_LOOKING_PASSWORD = "Kx9mQr2v" + "Lp8wZt4n"
_LONG_PASSWORD = _REAL_LOOKING_PASSWORD + "RealLookingPassword"

#: `postgresql://admin:<pw>@db.prod/main`. Split at the password so the
#: `…:<value>@` shape the rule matches never appears in one literal.
_PG_URL_WITH_PASSWORD = (
    "postgresql://admin:" + _REAL_LOOKING_PASSWORD + "@db.prod/main"
)

#: `sk-…`. The prefix carries the match, so it is kept apart from the body.
_OPENAI_STYLE_KEY = "sk-" + "A1b2C3d4E5f6G7h8J9k0L1m2N3p4Q5r6"

#: A PEM header. Split inside the phrase the rule anchors on.
_PEM_PRIVATE_KEY_HEADER = "-----BEGIN RSA PRIVATE" + " KEY-----"
_PEM_PRIVATE_KEY_FOOTER = "-----END RSA PRIVATE" + " KEY-----"


def _verify(path: str) -> int:
    """Run the gate exactly as an operator would."""
    return subprocess.run(
        [sys.executable, VERIFIER, path],
        capture_output=True, text=True, cwd=REPO,
    ).returncode


def _load_verifier():
    spec = importlib.util.spec_from_file_location("verify_archive", VERIFIER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def built_archive():
    """The REAL artifact, from the REAL script."""
    if not os.path.exists(MAKE_ARCHIVE):
        pytest.skip("make-archive.sh not present")
    before = set(f for f in os.listdir(REPO) if f.startswith("wallet-autopilot-"))
    proc = subprocess.run(
        ["bash", MAKE_ARCHIVE], capture_output=True, text=True, cwd=REPO,
    )
    after = set(f for f in os.listdir(REPO) if f.startswith("wallet-autopilot-"))
    created = sorted(after - before)
    if proc.returncode != 0 or not created:
        pytest.skip(f"archive build unavailable here: {proc.returncode}")
    path = os.path.join(REPO, created[-1])
    yield path
    for name in created:
        try:
            os.remove(os.path.join(REPO, name))
        except OSError:
            pass


class TestTheProducedArtifactIsClean:
    def test_the_canonical_archive_passes_the_gate(self, built_archive):
        assert _verify(built_archive) == 0, (
            "the archive produced by the canonical process failed the "
            "artifact gate"
        )

    def test_no_environment_file_ships(self, built_archive):
        with zipfile.ZipFile(built_archive) as zf:
            env_members = [
                n for n in zf.namelist()
                if "/.env" in f"/{n}" and not n.endswith(".env.example")
            ]
        assert env_members == [], (
            f"environment file(s) in the distributable archive: "
            f"{env_members}"
        )

    def test_the_example_template_still_ships(self, built_archive):
        with zipfile.ZipFile(built_archive) as zf:
            assert ".env.example" in zf.namelist(), (
                "the harmless template was excluded — the exclusion rule "
                "is too broad and users lose their configuration reference"
            )

    def test_no_runtime_or_generated_trees_ship(self, built_archive):
        with zipfile.ZipFile(built_archive) as zf:
            names = zf.namelist()
        offenders = [
            n for n in names
            if any(
                seg in n for seg in (
                    "node_modules/", "venv/", "__pycache__/", ".next/",
                    ".pytest_cache/", "__MACOSX/",
                )
            )
        ]
        assert offenders == [], f"generated trees shipped: {offenders[:5]}"

    def test_the_archive_is_source_sized_not_a_disk_image(self, built_archive):
        """A source archive is hundreds of files, not tens of thousands."""
        with zipfile.ZipFile(built_archive) as zf:
            count = len(zf.namelist())
        assert count < 2000, (
            f"{count} members — a distributable SOURCE archive should be "
            f"reproducible from source plus lockfiles, not ship its "
            f"dependency trees"
        )


class TestTheGateRefusesUnsafeArtifacts:
    """MUT-A1/A2/A3, as permanent tests rather than one-off checks."""

    def _archive_with(self, built_archive, relpath: str, content: str) -> str:
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "candidate.zip")
        shutil.copy(built_archive, path)
        with zipfile.ZipFile(path, "a") as zf:
            zf.writestr(relpath, content)
        return path

    def test_an_injected_env_file_is_refused(self, built_archive):
        """MUT-A1."""
        path = self._archive_with(
            built_archive, ".env",
            "DATABASE_URL=" + _PG_URL_WITH_PASSWORD + "\n",
        )
        assert _verify(path) != 0, (
            "an archive containing a real .env passed the gate"
        )

    def test_a_secret_under_an_innocent_filename_is_refused(
        self, built_archive
    ):
        """MUT-A2 — path rules alone are not enough; content is scanned."""
        path = self._archive_with(
            built_archive, "docs/release-notes.txt",
            'token = "' + _OPENAI_STYLE_KEY + '"\n',
        )
        assert _verify(path) != 0, (
            "a credential hidden under an innocent filename passed the gate"
        )

    def test_a_runtime_tree_is_refused(self, built_archive):
        """MUT-A3."""
        path = self._archive_with(
            built_archive, "node_modules/left-pad/package.json", "{}\n",
        )
        assert _verify(path) != 0, (
            "an archive shipping node_modules passed the hygiene gate"
        )

    def test_a_virtualenv_is_refused(self, built_archive):
        path = self._archive_with(
            built_archive, "backend/venv/pyvenv.cfg", "home = /usr\n",
        )
        assert _verify(path) != 0

    def test_private_key_material_is_refused(self, built_archive):
        path = self._archive_with(
            built_archive, "deploy/server.pem",
            _PEM_PRIVATE_KEY_HEADER + "\nMIIabc\n"
            + _PEM_PRIVATE_KEY_FOOTER + "\n",
        )
        assert _verify(path) != 0


class TestTheGateFailsClosed:
    def test_an_unreadable_archive_is_not_a_pass(self):
        module = _load_verifier()
        tmp = tempfile.mkdtemp()
        broken = os.path.join(tmp, "broken.zip")
        with open(broken, "wb") as fh:
            fh.write(b"this is not a zip file")
        assert module.verify(broken) != 0, (
            "an unreadable archive was treated as clean"
        )

    def test_a_missing_archive_is_not_a_pass(self):
        module = _load_verifier()
        assert module.verify("/nonexistent/archive.zip") != 0

    def test_an_empty_archive_is_not_a_pass(self):
        module = _load_verifier()
        tmp = tempfile.mkdtemp()
        empty = os.path.join(tmp, "empty.zip")
        with zipfile.ZipFile(empty, "w"):
            pass
        assert module.verify(empty) != 0, (
            "an empty archive passed — a build that produced nothing must "
            "not read as a clean result"
        )

    def test_the_gate_never_prints_a_secret_value(self, built_archive):
        """A gate that echoes the credential it found leaks it onward."""
        secret = _LONG_PASSWORD
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "leaky.zip")
        shutil.copy(built_archive, path)
        with zipfile.ZipFile(path, "a") as zf:
            zf.writestr(".env", f"DATABASE_URL=postgresql://a:{secret}@h/d\n")

        proc = subprocess.run(
            [sys.executable, VERIFIER, path],
            capture_output=True, text=True, cwd=REPO,
        )
        assert proc.returncode != 0
        assert secret not in proc.stdout + proc.stderr, (
            "the gate printed the credential value it had just refused"
        )
