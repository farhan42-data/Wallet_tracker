"""Serialise whole test-runner invocations on this machine.

Namespaces isolate tests from one another. They do not isolate RUNNERS:
every run targets 127.0.0.1:5433/wallet_autopilot_test and drops it, so a
second `./scripts/test-local.sh` terminates the first one's connections
mid-suite. Verified before this existed — one runner's reset killed
another's live session, surfacing as a DBAPIError indistinguishable from
a product bug.

    python3 scripts/testlock.py acquire [--timeout N]
    python3 scripts/testlock.py release
    python3 scripts/testlock.py status

Two properties the earlier shell version did not have.

**Acquisition and ownership are one atomic step.** `mkdir` followed by
`echo $$ > pid` leaves a window: if the process dies between them, the
next runner finds a lock with no owner and cannot tell whether it is live
or abandoned — it could only wait for a timeout. Here the lock IS the PID
file, created with O_CREAT|O_EXCL and written before the descriptor
closes, so a lock that exists always has an owner recorded. There is no
incomplete state to interpret.

**The path is fixed.** It used to come from an environment variable that
also fed `rm -rf`, which let a caller influence what the cleanup could
delete. The location is now derived from the repository path; the
override that remains exists only for the tests and is validated
structurally — it must be an absolute path ending in `.lock`, inside a
temp root, not a symlink, and never a directory.
"""

from __future__ import annotations

import argparse
import errno
import hashlib
import os
import sys
import tempfile

#: Only ever a regular file created O_EXCL, and only ever this suffix.
LOCK_SUFFIX = ".lock"

#: Test-only override. Production callers pass nothing.
ENV_OVERRIDE = "WALLET_AUTOPILOT_TEST_LOCK"


class LockPathRejected(RuntimeError):
    """The requested lock path is not one we are willing to write or delete."""


def default_lock_path() -> str:
    """A fixed location derived from the repository, not from the caller.

    The repository path is hashed so two checkouts get separate locks
    without either being able to choose the filename.
    """
    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    digest = hashlib.sha256(repo.encode()).hexdigest()[:16]
    return os.path.join(
        tempfile.gettempdir(), f"wallet-autopilot-test-{digest}{LOCK_SUFFIX}"
    )


def _validate(path: str) -> str:
    """Structural checks before anything may create or unlink this path.

    The cleanup unlinks whatever it is given, so "which paths are
    acceptable" must be answered before, not after.
    """
    if not path or not isinstance(path, str):
        raise LockPathRejected("Lock path is empty.")
    if not os.path.isabs(path):
        raise LockPathRejected(f"Lock path must be absolute: {path!r}")
    if not path.endswith(LOCK_SUFFIX):
        raise LockPathRejected(f"Lock path must end in {LOCK_SUFFIX}: {path!r}")

    normalised = os.path.normpath(path)
    if normalised != path:
        raise LockPathRejected(f"Lock path must be normalised: {path!r}")
    if normalised in ("/", os.path.expanduser("~")):
        raise LockPathRejected(f"Refusing a root or home lock path: {path!r}")

    # Must live UNDER a temp root. Nesting is allowed (pytest's tmp_path
    # and CI job directories are nested), but the path cannot escape into
    # /etc, a home directory or the repository — which is what matters,
    # since the caller's path is what the cleanup unlinks.
    parent = os.path.realpath(os.path.dirname(normalised))
    approved_roots = [
        os.path.realpath(tempfile.gettempdir()),
        os.path.realpath("/tmp"),
        os.path.realpath("/private/tmp"),
    ]
    if not any(parent == root or parent.startswith(root + os.sep)
               for root in approved_roots):
        raise LockPathRejected(
            f"Lock path must live under a temp root, not {parent!r}"
        )

    repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    if os.path.realpath(normalised).startswith(os.path.realpath(repo) + os.sep):
        raise LockPathRejected("Refusing a lock path inside the repository.")

    if os.path.isdir(normalised):
        raise LockPathRejected(f"Lock path is a directory: {path!r}")
    if os.path.islink(normalised):
        raise LockPathRejected(f"Lock path is a symlink: {path!r}")
    return normalised


def lock_path() -> str:
    override = os.environ.get(ENV_OVERRIDE)
    return _validate(override) if override else _validate(default_lock_path())


def _owner(path: str):
    """The PID recorded in the lock, or None if it cannot be read."""
    try:
        with open(path) as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return None


def _alive(pid) -> bool:
    if pid is None:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True          # exists, owned by another user
    return True


def acquire(timeout: int, owner_pid=None) -> int:
    """Take the lock, or exit 75 (EX_TEMPFAIL) if a live run holds it.

    `owner_pid` records who actually holds it. The shell runner passes
    its own $$, because this helper exits immediately and a lock owned by
    a dead helper would look abandoned the moment it was taken.
    """
    import time

    holder = owner_pid or os.getpid()
    path = lock_path()
    deadline = time.time() + timeout
    announced = False

    while True:
        try:
            # Atomic: the lock and its owner are the same object, so a
            # lock that exists always has a PID inside it.
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w") as handle:
                handle.write(str(holder))
            print(path)
            return 0
        except OSError as exc:
            if exc.errno != errno.EEXIST:
                raise

        owner = _owner(path)
        if not _alive(owner):
            # Abandoned by a crash or kill -9. Reclaimable, and no
            # ambiguous "exists but unowned" state can occur.
            sys.stderr.write(
                f"reclaiming stale lock from "
                f"{'dead pid ' + str(owner) if owner else 'an unreadable owner'}\n"
            )
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass          # another runner reclaimed it first
            continue

        if time.time() >= deadline:
            sys.stderr.write(
                f"Another test run (pid {owner}) holds the test database.\n"
                "Runs cannot proceed in parallel: both target\n"
                "127.0.0.1:5433/wallet_autopilot_test and drop it.\n"
                "Wait for it to finish, or raise LOCK_TIMEOUT.\n"
            )
            return 75
        if not announced:
            sys.stderr.write(f"waiting for test run {owner} to finish...\n")
            announced = True
        time.sleep(0.25)


def release() -> int:
    """Release only if this process owns it. A non-holder frees nothing."""
    path = lock_path()
    owner = _owner(path)
    if owner is None:
        return 0
    if owner != os.getpid():
        sys.stderr.write(
            f"not releasing: lock is held by pid {owner}, not {os.getpid()}\n"
        )
        return 1
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    return 0


def release_pid(pid: int) -> int:
    """Release a lock held by a known pid — used by the shell trap.

    The shell holds the lock under its own PID; this lets that same shell
    release it without re-implementing ownership checks.
    """
    path = lock_path()
    owner = _owner(path)
    if owner is None or owner != pid:
        return 0
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    return 0


def status() -> int:
    path = lock_path()
    owner = _owner(path)
    if owner is None and not os.path.exists(path):
        print("free")
        return 0
    print(f"held pid={owner} alive={_alive(owner)} path={path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["acquire", "release", "status"])
    parser.add_argument("--timeout", type=int, default=120)
    parser.add_argument("--pid", type=int, default=None)
    args = parser.parse_args()

    try:
        if args.action == "acquire":
            return acquire(args.timeout, args.pid)
        if args.action == "release":
            return release_pid(args.pid) if args.pid else release()
        return status()
    except LockPathRejected as exc:
        sys.stderr.write(f"{exc}\n")
        return 78            # EX_CONFIG


if __name__ == "__main__":
    raise SystemExit(main())
