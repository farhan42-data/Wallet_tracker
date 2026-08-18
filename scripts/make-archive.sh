#!/usr/bin/env bash
#
# Produce a shareable archive that cannot contain secrets.
#
# The repository's own ZIPs have contained backend/.env, because zipping
# the working directory picks up files git deliberately ignores. This
# script archives from git's index instead, so anything gitignored —
# .env, venv/, node_modules/, .next/, __pycache__/ — is absent by
# construction rather than by remembering to exclude it.
#
#   ./scripts/make-archive.sh [output.zip]
#
# Verified after creation: the script fails if a secret file slipped in.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT="${1:-$ROOT/wallet-autopilot-$(date +%Y%m%d-%H%M%S).zip}"

cd "$ROOT"

# git archive emits exactly the tracked files at HEAD. Untracked and
# ignored files cannot appear, which is the entire point.
git archive --format=zip --output="$OUT" HEAD

# Verify rather than trust. macOS zip listings are checked for the
# patterns that must never ship.
FORBIDDEN='(^|/)\.env$|(^|/)venv/|(^|/)node_modules/|(^|/)__MACOSX/|(^|/)\.next/|\.pem$|\.key$'
if unzip -Z1 "$OUT" | grep -qE "$FORBIDDEN"; then
  echo "REFUSING: the archive contains files that must never ship:" >&2
  unzip -Z1 "$OUT" | grep -E "$FORBIDDEN" >&2
  rm -f "$OUT"
  exit 1
fi

echo "archive:  $OUT"
echo "files:    $(unzip -Z1 "$OUT" | wc -l | tr -d ' ')"
echo "verified: no .env, venv, node_modules, __MACOSX, .next, keys"
