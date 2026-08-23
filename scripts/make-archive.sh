#!/usr/bin/env bash
#
# Produce a shareable archive that cannot contain secrets.
#
# The repository's own working-directory ZIPs have contained
# backend/.env, because zipping the working tree picks up files git
# deliberately ignores. This script archives from git's index instead, so
# anything gitignored — .env, venv/, node_modules/, .next/, __pycache__/
# — is absent by construction rather than by remembering to exclude it.
#
#   ./scripts/make-archive.sh [output.zip]
#
# The verification below is deliberately NOT a pipeline. An earlier
# version did:
#
#     if unzip -Z1 "$OUT" | grep -qE "$FORBIDDEN"; then ... fi
#
# which fails OPEN under `set -o pipefail`. grep -q exits at the first
# match, unzip receives SIGPIPE and returns 141, and pipefail makes the
# pipeline non-zero — so the `if` branch is skipped and the archive is
# treated as clean. It breaks exactly when a forbidden file IS present
# and appears early in the listing, and `.env` sorts early. Reproduced
# before this was rewritten: unzip=141, grep=0, verdict "clean".
#
# The listing is now written to a file and fully consumed, unzip's own
# exit status is checked separately, and every offending entry is
# reported rather than just the first.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${1:-$ROOT/wallet-autopilot-$(date +%Y%m%d-%H%M%S).zip}"

#: Never shippable. Environment files are matched by exact basename so
#: that .env.example — which is a template with no real values — still
#: ships, while .env and its per-environment variants never do.
# Environment-file policy: exclude EVERY .env* file except .env.example.
#
# Enumerating variants does not work — .env.production.local,
# .env.test.local and .envrc all carry credentials and were all missed
# by a list of six suffixes. An allowlist of one known-safe template is
# the only version of this rule that a new naming convention cannot
# outgrow.
# ANY path component beginning with .env — so a DIRECTORY is caught
# too. `(^|/)\.env($|\.)` matched `.env` and `.env.local` but sailed
# past `.env/secret.txt` and `frontend/.env/secret.txt`, which is the
# same credential with a slash after it.
ENV_ANY='(^|/)\.env[^/]*(/|$)'
# The single exception, and only as a FILE.
ENV_ALLOWED='(^|/)\.env\.example$'

# Everything else that must never ship, matched on path.
FORBIDDEN_PATHS='(^|/)node_modules/|(^|/)venv/|(^|/)\.venv/|(^|/)__MACOSX/|(^|/)\.next/|\.pem$|\.key$|(^|/)id_rsa|(^|/)\.DS_Store$|\.p12$|\.pfx$|(^|/)\.aws/|(^|/)\.ssh/'

cd "$ROOT"

# git archive emits exactly the tracked files at HEAD. Untracked and
# ignored files cannot appear, which is the entire point.
git archive --format=zip --output="$OUT" HEAD

# X placeholders: GNU mktemp requires them, and macOS accepts the form.
LISTING="$(mktemp "${TMPDIR:-/tmp}/wa-archive-listing.XXXXXX")"
cleanup() { rm -f "$LISTING"; }
trap cleanup EXIT

# Fully consume the listing into a file, and check unzip's own status.
# No pipe, so no SIGPIPE, so no ambiguity about what a non-zero status
# means.
if ! unzip -Z1 "$OUT" > "$LISTING" 2>/dev/null; then
  echo "REFUSING: could not read back the archive listing ($OUT)." >&2
  rm -f "$OUT"
  exit 1
fi

if [ ! -s "$LISTING" ]; then
  echo "REFUSING: the archive listing is empty — nothing was verified." >&2
  rm -f "$OUT"
  exit 1
fi

# grep against a file. Exit status 1 means "no matches", >1 means a real
# error; both are handled explicitly rather than being swallowed by the
# surrounding `set -e`.
scan() {
  # grep against a FILE, never through a pipe: status 1 means "no
  # matches" and >1 means a real error, and both are handled rather than
  # swallowed. Piping made the producer's SIGPIPE ambiguous, which is how
  # this check previously failed open.
  set +e
  local hits
  hits="$(grep -E "$1" "$LISTING")"
  local status=$?
  set -e
  if [ "$status" -gt 1 ]; then
    echo "REFUSING: the archive scan itself failed (grep exit $status)." >&2
    rm -f "$OUT"
    exit 1
  fi
  printf '%s' "$hits"
}

# 1 — environment files: everything except the one approved template.
ENV_HITS="$(scan "$ENV_ANY" | grep -vE "$ENV_ALLOWED" || true)"

# 2 — build artefacts and key material.
PATH_HITS="$(scan "$FORBIDDEN_PATHS")"

OFFENDERS="$(printf '%s\n%s' "$ENV_HITS" "$PATH_HITS" | grep -v '^$' || true)"

if [ -n "$OFFENDERS" ]; then
  # Every offending entry, not just the first. Paths only — file
  # CONTENTS are never read here, so no secret can be printed.
  echo "REFUSING: the archive contains files that must never ship:" >&2
  printf '%s\n' "$OFFENDERS" | sed 's/^/  /' >&2
  rm -f "$OUT"
  exit 1
fi

# 3 — content scan. A secret under an innocent filename (config.json,
#     settings.json) would pass every path rule above, so the archive's
#     text is checked as well. Reports the file and the rule that fired,
#     NEVER the matched text.
#
#     Two things about HOW it is invoked are load-bearing.
#
#     The interpreter is NOT caller-selectable. It used to be
#     "${ARCHIVE_PYTHON:-python3}", so `ARCHIVE_PYTHON=true
#     ./scripts/make-archive.sh` replaced the scanner with /usr/bin/true
#     and every archive passed. A security check whose command comes from
#     the environment is not a check.
#
#     The scanner SOURCE comes from HEAD, not the working tree. The
#     archive is `git archive HEAD`, so verifying it with a
#     possibly-modified working-tree scanner would let an uncommitted
#     edit weaken the scan of committed content. Extracting it from the
#     same revision keeps the two aligned by construction.
#     The interpreter is an ABSOLUTE path inside the repository, and
#     there is no fallback. `command -v python3` was one: a fake
#     `python3` that exits 0, placed first in PATH, made the script
#     report an archive containing a PEM private key as verified.
#     Reproduced before this was changed. Pinning the scanner SOURCE to
#     HEAD achieves nothing if the caller still chooses what executes it.
#
#     Refusing is the correct outcome when the venv is absent: an
#     unverified archive must not be produced, and this project already
#     requires that venv to run its tests.
SCANNER_PYTHON="$ROOT/backend/venv/bin/python"
if [ ! -x "$SCANNER_PYTHON" ]; then
  echo "REFUSING: the content scanner's interpreter is missing:" >&2
  echo "  $SCANNER_PYTHON" >&2
  echo >&2
  echo "The archive is only safe to share if it was actually scanned, and" >&2
  echo "the interpreter is deliberately not taken from PATH — a fake" >&2
  echo "python3 earlier in PATH would silently pass every archive." >&2
  echo >&2
  echo "Create the virtualenv first:" >&2
  echo "  python3 -m venv backend/venv && backend/venv/bin/pip install -r backend/requirements.txt" >&2
  rm -f "$OUT"
  exit 1
fi

SCANNER="$(mktemp "${TMPDIR:-/tmp}/wa-archive-scanner.XXXXXX")"
cleanup_scanner() { rm -f "$SCANNER"; }
trap 'cleanup; cleanup_scanner' EXIT

if ! git show HEAD:scripts/scan_archive_secrets.py > "$SCANNER" 2>/dev/null; then
  echo "REFUSING: could not read the content scanner from HEAD." >&2
  echo "The archive is built from HEAD, so it must be verified by HEAD's" >&2
  echo "scanner — a working-tree copy could differ from what is shipped." >&2
  rm -f "$OUT"
  exit 1
fi

if [ ! -s "$SCANNER" ]; then
  echo "REFUSING: the content scanner from HEAD is empty." >&2
  rm -f "$OUT"
  exit 1
fi

if ! "$SCANNER_PYTHON" "$SCANNER" "$OUT"; then
  echo "REFUSING: content scan found probable secrets (see above)." >&2
  rm -f "$OUT"
  exit 1
fi

echo "archive:  $OUT"
echo "files:    $(wc -l < "$LISTING" | tr -d ' ')"
# NOTE ON scripts/verify_archive.py
#
# That script gates an archive produced by ANY means — the actual gap
# this repository hit, where a reviewer received a working-directory ZIP
# containing a real .env. It is deliberately NOT invoked from here.
#
# The checks above are already stronger for THIS path: the interpreter is
# a validated absolute venv python (not PATH-resolved), and the content
# scanner is extracted from `git show HEAD:` so a hostile working-tree
# scanner cannot be substituted. Calling verify_archive.py from the
# working tree would bypass both, which is what an earlier revision of
# this file did — and it broke
# `test_a_clean_archive_still_succeeds_under_a_hostile_path`.
#
# Use it on artifacts you did not build here:
#     backend/venv/bin/python scripts/verify_archive.py <archive.zip>

echo "verified: no .env* except .env.example; no venv, node_modules,"
echo "          __MACOSX, .next, PEM/key material; content scanned for"
echo "          embedded secrets. Listing fully consumed, unzip status"
echo "          checked."
