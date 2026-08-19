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
FORBIDDEN='(^|/)\.env$|(^|/)\.env\.(local|production|staging|development|test)$|(^|/)node_modules/|(^|/)venv/|(^|/)\.venv/|(^|/)__MACOSX/|(^|/)\.next/|\.pem$|\.key$|(^|/)id_rsa|(^|/)\.DS_Store$'

cd "$ROOT"

# git archive emits exactly the tracked files at HEAD. Untracked and
# ignored files cannot appear, which is the entire point.
git archive --format=zip --output="$OUT" HEAD

LISTING="$(mktemp -t wa-archive-listing)"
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
set +e
OFFENDERS="$(grep -E "$FORBIDDEN" "$LISTING")"
GREP_STATUS=$?
set -e

if [ "$GREP_STATUS" -gt 1 ]; then
  echo "REFUSING: the archive scan itself failed (grep exit $GREP_STATUS)." >&2
  rm -f "$OUT"
  exit 1
fi

if [ "$GREP_STATUS" -eq 0 ]; then
  # Every offending entry, not just the first. Paths only — file
  # CONTENTS are never read, so no secret can be printed.
  echo "REFUSING: the archive contains files that must never ship:" >&2
  printf '  %s\n' $OFFENDERS >&2
  rm -f "$OUT"
  exit 1
fi

echo "archive:  $OUT"
echo "files:    $(wc -l < "$LISTING" | tr -d ' ')"
echo "verified: no .env (or .local/.production/.staging variants), venv,"
echo "          node_modules, __MACOSX, .next, .pem/.key — listing fully"
echo "          consumed, unzip status checked"
