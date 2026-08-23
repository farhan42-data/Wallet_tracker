#!/usr/bin/env python3
"""Gate ANY distributable archive, however it was produced.

WHY THIS EXISTS

`make-archive.sh` builds a clean artifact — `git archive HEAD`, so
untracked files like `.env` cannot enter — and verifies what it built.
Measured on this repository: 245 members, 588K, `.env.example` only, no
runtime trees.

But a reviewer received an archive with a real root `.env` and tens of
thousands of files. That artifact was NOT produced by the canonical
process: it was a working-directory ZIP, which captures everything on
disk including `.env` (untracked, 43,904 runtime-tree files here).

So the defect was never in the generator. It was that verification lived
INSIDE the generator, and an artifact produced any other way could be
distributed with nothing able to stop it. This script is the gate that
applies to the artifact rather than to the process:

    python3 scripts/verify_archive.py <archive.zip>

`make-archive.sh` calls it too, so there is one definition of "safe to
distribute" rather than two that can drift.

FAILS CLOSED. Any error — unreadable archive, unparseable member,
unexpected condition — is a failure, never a pass.

Never prints a secret value. Findings are reported by category and
location only.
"""

from __future__ import annotations

import re
import sys
import zipfile
from typing import List, Tuple

#: Any path component beginning with `.env` — so a DIRECTORY is caught
#: too, not just files. `(^|/)\.env($|\.)` matched `.env` and
#: `.env.local` but sailed past `.env/secret.txt`.
ENV_ANY = re.compile(r"(^|/)\.env[^/]*(/|$)")
ENV_ALLOWED = re.compile(r"(^|/)\.env\.example$")

#: Credential material that must never ship, by path.
FORBIDDEN_PATHS = [
    (re.compile(r"\.pem$"), "PEM key material"),
    (re.compile(r"\.p12$|\.pfx$"), "PKCS#12 key material"),
    (re.compile(r"(^|/)id_rsa($|\.)"), "SSH private key"),
    (re.compile(r"(^|/)\.npmrc$"), "npm credentials"),
    (re.compile(r"(^|/)\.pypirc$"), "PyPI credentials"),
    (re.compile(r"(^|/)\.netrc$"), "netrc credentials"),
    (re.compile(r"(^|/)credentials(\.json|\.yml|\.yaml)?$"), "credentials file"),
    (re.compile(r"service[-_]account.*\.json$"), "service-account key"),
]

#: Generated/runtime trees. A distributable SOURCE archive must be
#: reproducible from source plus lockfiles, not ship its own build.
HYGIENE_PATHS = [
    (re.compile(r"(^|/)node_modules/"), "node_modules"),
    (re.compile(r"(^|/)\.?venv/"), "python virtualenv"),
    (re.compile(r"(^|/)__pycache__/"), "__pycache__"),
    (re.compile(r"(^|/)\.pytest_cache/"), ".pytest_cache"),
    (re.compile(r"(^|/)\.next/"), ".next build output"),
    (re.compile(r"(^|/)(build|dist)/"), "build/dist output"),
    (re.compile(r"(^|/)(htmlcov|\.coverage)"), "coverage output"),
    (re.compile(r"(^|/)__MACOSX/"), "__MACOSX"),
    (re.compile(r"(^|/)\.DS_Store$"), ".DS_Store"),
    (re.compile(r"(^|/)\.idea/|(^|/)\.vscode/"), "editor cache"),
    (re.compile(r"\.sqlite3?$|\.db$"), "local database artifact"),
]

def _scan_content(path: str) -> List[str]:
    """Content secrets — DELEGATED to the canonical scanner.

    `scan_archive_secrets.py` already decides what a real embedded
    credential is, including placeholder-detection by FORM and the
    local-development defaults this repository legitimately ships
    (`postgres:postgres@127.0.0.1`, `docker-compose.yml`, test
    fixtures). Re-implementing that here produced 25 false positives on
    a known-clean archive on the first attempt — and a gate that cries
    wolf is a gate people switch off.

    So this module owns PATH and HYGIENE policy, which the scanner does
    not cover, and content detection has exactly one definition.
    """
    import importlib.util
    import os

    scanner_path = os.path.join(os.path.dirname(__file__), "scan_archive_secrets.py")
    spec = importlib.util.spec_from_file_location("scan_archive_secrets", scanner_path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return [str(f) for f in module.scan_archive(path)]


def verify(path: str) -> int:
    problems: List[str] = []

    try:
        zf = zipfile.ZipFile(path)
    except Exception as exc:                              # noqa: BLE001
        print(f"FAIL: cannot open {path}: {type(exc).__name__}")
        return 2

    with zf:
        names = zf.namelist()
        if not names:
            print("FAIL: archive is empty")
            return 2

        for name in names:
            if ENV_ANY.search(name) and not ENV_ALLOWED.search(name):
                problems.append(f"{name}: environment file")
            for pattern, label in FORBIDDEN_PATHS:
                if pattern.search(name):
                    problems.append(f"{name}: {label}")
            for pattern, label in HYGIENE_PATHS:
                if pattern.search(name):
                    problems.append(f"{name}: generated/runtime tree ({label})")


    try:
        problems.extend(_scan_content(path))
    except Exception as exc:                              # noqa: BLE001
        print(f"FAIL: content scan errored ({type(exc).__name__}) — failing closed")
        return 2

    if problems:
        print(f"FAIL: {len(problems)} problem(s) in {path}")
        # Deduplicate hygiene noise: one line per offending tree.
        seen = set()
        for p in problems:
            key = p.split(":")[0].split("/")[0] if "runtime tree" in p else p
            if key in seen:
                continue
            seen.add(key)
            print(f"  {p}")
        return 1

    print(f"OK: {path} — {len(names)} member(s), no secrets, no runtime trees")
    return 0


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: verify_archive.py <archive.zip>")
        return 2
    return verify(sys.argv[1])


if __name__ == "__main__":
    sys.exit(main())
