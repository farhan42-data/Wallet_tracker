"""Signal lifecycle of the runner lock, tested for real.

An earlier report claimed these cases were "verified". They had been
executed ad hoc, but no permanent test existed — so a regression would
have gone unnoticed. These drive the actual `scripts/test-local.sh` in a
subprocess and send real signals.

The lock lives in `scripts/testlock.py`: a single O_CREAT|O_EXCL write
that stores the owner PID, so a lock that exists always names its holder.
The previous `mkdir` + separate PID write left a window where a crash
produced an ownerless lock that could only be cleared by waiting out the
timeout — which contradicted the claim that a crash cannot leave an
unusable lock.

SIGKILL cannot run a trap, so the property under test is not "SIGKILL
releases" but "SIGKILL leaves recoverable state that the next run
reclaims".
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

import pytest

REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
SCRIPTS = os.path.abspath(os.path.join(REPO, "..", "scripts"))
RUNNER = os.path.join(SCRIPTS, "test-local.sh")
LOCKTOOL = os.path.join(SCRIPTS, "testlock.py")

#: A slow-but-real pytest target, so the runner is still holding the lock
#: when the signal arrives.
SLOW_TARGET = "tests/integration"


def _lock_path(env):
    result = subprocess.run(
        [sys.executable, LOCKTOOL, "status"],
        capture_output=True, text=True, env=env, timeout=60,
    )
    return result.stdout.strip()


def _held(env) -> bool:
    return not _lock_path(env).startswith("free")


@pytest.fixture
def lock_env(tmp_path):
    """An isolated lock path, so these tests cannot disturb a real run."""
    env = dict(os.environ)
    env["WALLET_AUTOPILOT_TEST_LOCK"] = str(tmp_path / "signal-test.lock")
    env["LOCK_TIMEOUT"] = "2"
    yield env
    # Never leave one behind for the next test.
    subprocess.run([sys.executable, LOCKTOOL, "release"],
                   capture_output=True, env=env, timeout=60)


def _start_runner(env):
    """Start a runner and wait until it genuinely owns the lock."""
    process = subprocess.Popen(
        ["bash", RUNNER, SLOW_TARGET, "-q"],
        cwd=os.path.dirname(RUNNER), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        start_new_session=True,          # signal the runner, not this test
    )
    deadline = time.time() + 60
    while time.time() < deadline:
        if _held(env):
            return process
        if process.poll() is not None:
            out = process.stdout.read() if process.stdout else ""
            pytest.fail(f"runner exited before acquiring the lock:\n{out}")
        time.sleep(0.2)
    process.kill()
    pytest.fail("runner never acquired the lock")


def _signal_group(process, sig):
    os.killpg(os.getpgid(process.pid), sig)


@pytest.mark.slow
class TestSignalLifecycle:
    def test_sigint_releases_the_lock(self, lock_env):
        process = _start_runner(lock_env)
        _signal_group(process, signal.SIGINT)
        process.wait(timeout=120)

        deadline = time.time() + 20
        while time.time() < deadline and _held(lock_env):
            time.sleep(0.2)
        assert not _held(lock_env), (
            f"SIGINT left the lock held: {_lock_path(lock_env)}"
        )

    def test_sigterm_releases_the_lock(self, lock_env):
        process = _start_runner(lock_env)
        _signal_group(process, signal.SIGTERM)
        process.wait(timeout=120)

        deadline = time.time() + 20
        while time.time() < deadline and _held(lock_env):
            time.sleep(0.2)
        assert not _held(lock_env), (
            f"SIGTERM left the lock held: {_lock_path(lock_env)}"
        )

    def test_sigkill_leaves_recoverable_state_and_is_reclaimed(self, lock_env):
        """SIGKILL cannot run a trap; the next run must reclaim it."""
        process = _start_runner(lock_env)
        held_by = _lock_path(lock_env)
        _signal_group(process, signal.SIGKILL)
        process.wait(timeout=120)

        # The lock survives, and it names a PID — never an ownerless
        # state that cannot be judged.
        assert _held(lock_env), "expected SIGKILL to leave the lock behind"
        assert "pid=" in held_by, held_by

        # A second runner reclaims it rather than waiting out the timeout.
        result = subprocess.run(
            ["bash", RUNNER, "tests/unit/test_archive_safety.py", "-q"],
            cwd=os.path.dirname(RUNNER), env=lock_env,
            capture_output=True, text=True, timeout=600,
        )
        combined = result.stdout + result.stderr
        assert "reclaiming stale lock" in combined, combined[-1500:]
        assert result.returncode == 0, combined[-1500:]
        assert not _held(lock_env)


class TestLockHelperDirectly:
    """Faster checks of the same properties, without a full runner."""

    @pytest.fixture
    def env(self, tmp_path):
        env = dict(os.environ)
        env["WALLET_AUTOPILOT_TEST_LOCK"] = str(tmp_path / "helper.lock")
        return env

    def _run(self, env, *args):
        return subprocess.run(
            [sys.executable, LOCKTOOL, *args],
            capture_output=True, text=True, env=env, timeout=60,
        )

    def test_acquire_records_an_owner_atomically(self, env):
        """No window in which the lock exists without a PID."""
        result = self._run(env, "acquire", "--timeout", "2", "--pid", "424242")
        assert result.returncode == 0, result.stderr
        path = result.stdout.strip()
        assert os.path.isfile(path), "the lock is a file, created O_EXCL"
        with open(path) as handle:
            assert handle.read().strip() == "424242"

    def test_a_live_owner_is_never_reclaimed(self, env):
        assert self._run(env, "acquire", "--timeout", "1",
                         "--pid", str(os.getpid())).returncode == 0
        second = self._run(env, "acquire", "--timeout", "1")
        assert second.returncode == 75, second.stderr
        assert "holds the test database" in second.stderr

    def test_a_dead_owner_is_reclaimed(self, env):
        assert self._run(env, "acquire", "--timeout", "1",
                         "--pid", "999999").returncode == 0
        second = self._run(env, "acquire", "--timeout", "5")
        assert second.returncode == 0, second.stderr
        assert "reclaiming stale lock" in second.stderr

    def test_a_non_holder_cannot_release(self, env):
        self._run(env, "acquire", "--timeout", "1", "--pid", str(os.getpid()))
        result = self._run(env, "release", "--pid", "111111")
        path = self._run(env, "status").stdout
        assert "held" in path, "a non-holder released a peer's lock"

    def test_release_by_the_holder_frees_it(self, env):
        self._run(env, "acquire", "--timeout", "1", "--pid", "424242")
        self._run(env, "release", "--pid", "424242")
        assert self._run(env, "status").stdout.strip() == "free"


class TestLockPathIsNotCallerControlled:
    """P1-C: the cleanup unlinks this path, so it must be validated."""

    def _run(self, path, *args):
        env = dict(os.environ)
        env["WALLET_AUTOPILOT_TEST_LOCK"] = path
        return subprocess.run(
            [sys.executable, LOCKTOOL, *(args or ("status",))],
            capture_output=True, text=True, env=env, timeout=60,
        )

    @pytest.mark.parametrize("path", [
        "/",
        "/etc/passwd",
        "relative.lock",
        "/tmp/no-suffix",
        "/tmp/../etc/x.lock",
        "/usr/local/x.lock",
        "/var/x.lock",
    ])
    def test_unacceptable_paths_are_refused(self, path):
        result = self._run(path)
        assert result.returncode == 78, (
            f"{path!r} was accepted as a lock path: {result.stdout}{result.stderr}"
        )

    def test_nesting_under_a_temp_root_is_allowed(self, tmp_path):
        """Deliberate: pytest tmp_path and CI job dirs are nested.

        The rule is "under a temp root", not "directly in one". What
        matters is that the path cannot escape into /etc, a home
        directory or the repository, since it is what cleanup unlinks.
        """
        nested = tmp_path / "a" / "b"
        nested.mkdir(parents=True)
        assert self._run(str(nested / "ok.lock")).returncode == 0

    def test_a_home_directory_path_is_refused(self):
        assert self._run(os.path.expanduser("~/x.lock")).returncode == 78

    def test_a_repository_path_is_refused(self):
        assert self._run(os.path.join(REPO, "x.lock")).returncode == 78

    def test_a_directory_is_refused(self, tmp_path):
        target = tmp_path / "already.lock"
        target.mkdir()
        assert self._run(str(target)).returncode == 78

    def test_a_symlink_is_refused(self, tmp_path):
        real = tmp_path / "real.txt"
        real.write_text("x")
        link = "/tmp/wa-symlink-probe.lock"
        try:
            if os.path.lexists(link):
                os.unlink(link)
            os.symlink(str(real), link)
            assert self._run(link).returncode == 78
        finally:
            if os.path.lexists(link):
                os.unlink(link)

    def test_the_default_path_needs_no_environment(self):
        env = dict(os.environ)
        env.pop("WALLET_AUTOPILOT_TEST_LOCK", None)
        result = subprocess.run(
            [sys.executable, LOCKTOOL, "status"],
            capture_output=True, text=True, env=env, timeout=60,
        )
        assert result.returncode == 0, result.stderr
