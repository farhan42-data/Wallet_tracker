#!/usr/bin/env bash
#
# Remote acceptance run against Supabase. NOT the ordinary regression.
#
# The full suite must never depend on this: a ~940ms round trip turns it
# into a 27-50 minute run whose failures are transport symptoms rather
# than defects. What genuinely needs the real environment is agreement —
# does the deployed schema match the repository — and that is a small
# read-only subset.
#
#   WALLET_AUTOPILOT_ACCEPTANCE=1 ./scripts/test-supabase.sh
#
# The default subset performs SELECTs only. Running anything that writes
# to the real database needs a SECOND, separate opt-in:
#
#   WALLET_AUTOPILOT_ACCEPTANCE=1 \
#   WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION=1 \
#   ACCEPTANCE_TESTS=tests/acceptance/test_remote_mutating.py \
#   ./scripts/test-supabase.sh
#
# Two gates rather than one, because "I want to check the remote schema"
# and "I accept that this writes to production data" are different
# decisions and must not share a switch.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKEND="$ROOT/backend"
PYTHON="$BACKEND/venv/bin/python"
[ -x "$PYTHON" ] || PYTHON="python3"

#: SELECT-only, and on the allowlist in tests/database.py. An array, so
#: no word splitting or globbing can widen it.
READONLY_TESTS=("tests/acceptance/test_remote_readonly.py")

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }

if [ "${WALLET_AUTOPILOT_ACCEPTANCE:-0}" != "1" ]; then
  cat >&2 <<'MSG'
Refusing to run against the remote database without explicit opt-in.

  WALLET_AUTOPILOT_ACCEPTANCE=1 ./scripts/test-supabase.sh

For ordinary development use ./scripts/test-local.sh
MSG
  exit 2
fi

cd "$BACKEND"

# 1 — Resolve the target ONCE, in Python, and hand that exact string to
#     everything downstream. Alembic runs as a subprocess and reads
#     os.getenv("DATABASE_URL") before falling back to alembic.ini's
#     localhost default, so relying on pydantic's .env loading being
#     inherited would silently migrate-check the wrong database.
say "1/5  Target"
TARGET_URL="$("$PYTHON" - <<'PY'
import sys
sys.path.insert(0, ".")
from app.core.config import settings
print(settings.DATABASE_URL, end="")
PY
)"

if [ -z "$TARGET_URL" ]; then
  echo "Could not resolve DATABASE_URL from application settings." >&2
  exit 1
fi

# 2 — It must actually BE remote. A local target here means the
#     configuration is wrong; failing is the only honest outcome, because
#     a green run would otherwise claim the remote environment was
#     verified when it never was touched.
"$PYTHON" - "$TARGET_URL" <<'PY' || exit 1
import sys
sys.path.insert(0, ".")
from app.core.config import settings
from tests.database import (
    WrongRemoteTarget, assert_is_intended_supabase, parse_host, redact,
)

url = sys.argv[1]
print(f"     url:  {redact(url)}")
print(f"     host: {parse_host(url)}")

# Being remote is not enough — an unrelated production database is also
# remote. The DSN must identify the project the application is
# configured for. Compares project references only; no secret is read
# and none is printed.
try:
    ref = assert_is_intended_supabase(url, settings.SUPABASE_URL)
except WrongRemoteTarget as exc:
    print(f"\nFAIL: {exc}", file=sys.stderr)
    raise SystemExit(1)

print(f"     project:  {ref[:4]}…{ref[-2:]} (matches SUPABASE_URL)")
print("     confirmed: intended Supabase project")
PY

export DATABASE_URL="$TARGET_URL"
export PYTHONPATH="$BACKEND"

# 3 — RTT, the number that motivated separating local from remote.
say "2/5  Connectivity"
"$PYTHON" - <<'PY'
import asyncio, os, sys, time
sys.path.insert(0, ".")
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

async def main():
    engine = create_async_engine(os.environ["DATABASE_URL"])
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))          # warm
            samples = []
            for _ in range(5):
                t0 = time.perf_counter()
                await conn.execute(text("SELECT 1"))
                samples.append((time.perf_counter() - t0) * 1000)
        samples.sort()
        print(f"     RTT p50={samples[2]:.1f}ms  min={samples[0]:.1f}ms  max={samples[-1]:.1f}ms")
    finally:
        await engine.dispose()

asyncio.run(main())
PY

# 4 — Schema agreement, against the SAME url exported above.
say "3/5  Migration head"
# Same interpreter as everything else in this script.
current=$("$PYTHON" -m alembic current 2>/dev/null | grep -v '^INFO' | tr -d ' \n')
head=$("$PYTHON" -m alembic heads 2>/dev/null | grep -v '^INFO' | tr -d ' \n')
echo "     remote current:  ${current:-none}"
echo "     repository head: ${head:-none}"
if [ -z "$current" ] || [ "$current" != "$head" ]; then
  echo "Remote database is NOT at the repository head." >&2
  exit 1
fi

# 5 — The subset. Held in an array and validated target by target
#     against the allowlist in tests/database.py, so neither word
#     splitting nor a glob can broaden what runs against real data.
say "4/5  Acceptance subset"

TEST_ARGS=()
if [ -n "${ACCEPTANCE_TESTS:-}" ]; then
  # Split a caller-supplied list exactly once, then validate every
  # element below. Nothing reaches pytest unchecked.
  read -r -a TEST_ARGS <<< "$ACCEPTANCE_TESTS"
else
  TEST_ARGS=("${READONLY_TESTS[@]}")
fi

"$PYTHON" - "${TEST_ARGS[@]}" <<'VALIDATE' || exit 3
import sys
sys.path.insert(0, ".")
from tests.database import (
    approved_remote_tests, is_approved_remote_test, remote_mutation_allowed,
)

mutating = remote_mutation_allowed()
requested = sys.argv[1:]
rejected = [
    t for t in requested
    if not is_approved_remote_test(t.split("::", 1)[0], mutating)
]

if rejected:
    approved = "\n  ".join(sorted(approved_remote_tests(mutating))) or "(none)"
    print(
        "\nRefusing to run these against the remote database:\n  "
        + "\n  ".join(rejected)
        + "\n\nApproved"
        + (" (including mutating)" if mutating else "")
        + ":\n  " + approved + "\n\n"
        "The allowlist lives in tests/database.py and grants access per "
        "FILE. WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION=1 authorises the "
        "approved mutating tests -- not arbitrary paths.\n",
        file=sys.stderr,
    )
    raise SystemExit(1)

if mutating:
    print("     MUTATING category authorised")
for target in requested:
    print("     " + target)
VALIDATE

set +e
WALLET_AUTOPILOT_ACCEPTANCE=1 "$PYTHON" -m pytest "${TEST_ARGS[@]}" -v -p no:cacheprovider
CODE=$?
set -e

say "5/5  Result"
echo "     target:    remote (see above)"
echo "     suite:     ${TEST_ARGS[*]}"
echo "     exit code: $CODE"
exit $CODE
