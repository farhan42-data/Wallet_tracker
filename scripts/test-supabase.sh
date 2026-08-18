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
#   ACCEPTANCE_TESTS=tests/integration/test_wallet_removal.py::TestProvenanceQueries \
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

#: SELECT-only. Safe to point at the real database.
READONLY_TESTS="tests/acceptance"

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
from tests.database import is_remote_url, parse_host, redact

url = sys.argv[1]
host = parse_host(url)
print(f"     url:  {redact(url)}")
print(f"     host: {host}")
if not is_remote_url(url):
    print(
        f"\nFAIL: {host!r} is not a remote host. This script exists to test "
        "the real Supabase environment; refusing to run and report success "
        "against a local database.",
        file=sys.stderr,
    )
    raise SystemExit(1)
print("     confirmed remote")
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
current=$("$BACKEND/venv/bin/alembic" current 2>/dev/null | grep -v '^INFO' | tr -d ' \n')
head=$("$BACKEND/venv/bin/alembic" heads 2>/dev/null | grep -v '^INFO' | tr -d ' \n')
echo "     remote current:  ${current:-none}"
echo "     repository head: ${head:-none}"
if [ -z "$current" ] || [ "$current" != "$head" ]; then
  echo "Remote database is NOT at the repository head." >&2
  exit 1
fi

# 5 — The subset. Read-only unless a second opt-in says otherwise.
say "4/5  Acceptance subset"
TESTS="${ACCEPTANCE_TESTS:-$READONLY_TESTS}"
if [ "$TESTS" != "$READONLY_TESTS" ]; then
  if [ "${WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION:-0}" != "1" ]; then
    cat >&2 <<MSG

Refusing to run '$TESTS' against the remote database.

Only '$READONLY_TESTS' is known to be SELECT-only. Anything else may
create or delete real records — test_wallet_removal, for instance, writes
and removes wallets.

If you accept that this mutates the real database:

  WALLET_AUTOPILOT_ALLOW_REMOTE_MUTATION=1

MSG
    exit 3
  fi
  echo "     MUTATING SUITE — explicitly authorised"
fi
echo "     $TESTS"

set +e
WALLET_AUTOPILOT_ACCEPTANCE=1 "$PYTHON" -m pytest $TESTS -v -p no:cacheprovider
CODE=$?
set -e

say "5/5  Result"
echo "     target:    remote (see above)"
echo "     suite:     $TESTS"
echo "     exit code: $CODE"
exit $CODE
