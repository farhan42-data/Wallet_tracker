#!/usr/bin/env bash
#
# Remote acceptance run against Supabase. NOT the ordinary regression.
#
# The full 662-test suite must never depend on this: a ~940ms round trip
# turns it into a 27-50 minute run whose failures are transport symptoms
# rather than defects. What genuinely needs the real environment is a
# deliberately small subset — schema/migration agreement, connectivity,
# and the handful of checks that only mean something remotely.
#
#   ./scripts/test-supabase.sh
#
# Requires explicit opt-in, so it can never run by accident:
#   WALLET_AUTOPILOT_ACCEPTANCE=1 ./scripts/test-supabase.sh

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKEND="$ROOT/backend"
PYTHON="$BACKEND/venv/bin/python"
[ -x "$PYTHON" ] || PYTHON="python3"

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }

if [ "${WALLET_AUTOPILOT_ACCEPTANCE:-0}" != "1" ]; then
  cat >&2 <<'MSG'
Refusing to run against the remote database without explicit opt-in.

This writes to the real Supabase instance. If that is what you intend:

  WALLET_AUTOPILOT_ACCEPTANCE=1 ./scripts/test-supabase.sh

For ordinary development use ./scripts/test-local.sh
MSG
  exit 2
fi

# 1 — Show which environment, never the credentials.
say "1/5  Target"
cd "$BACKEND"
"$PYTHON" - <<'PY'
import sys
sys.path.insert(0, ".")
from app.core.config import settings
from tests.database import redact

url = settings.DATABASE_URL
print(f"     url:         {redact(url)}")
print(f"     environment: {settings.ENVIRONMENT}")
if "supabase" not in url.lower() and ":6543" not in url:
    print("     WARNING: DATABASE_URL does not look like Supabase.")
PY

# 2 — Connectivity, and the round trip that motivated this whole split.
say "2/5  Connectivity and RTT"
"$PYTHON" - <<'PY'
import asyncio, sys, time
sys.path.insert(0, ".")
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from app.core.config import settings

async def main():
    engine = create_async_engine(settings.DATABASE_URL)
    try:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))      # warm the connection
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

# 3 — Schema agreement is the main thing worth checking remotely.
say "3/5  Migration head"
export PYTHONPATH="$BACKEND"
current=$("$BACKEND/venv/bin/alembic" current 2>/dev/null | grep -v '^INFO' | tr -d ' \n')
head=$("$BACKEND/venv/bin/alembic" heads 2>/dev/null | grep -v '^INFO' | tr -d ' \n')
echo "     remote current: ${current:-none}"
echo "     repository head: ${head:-none}"
if [ "$current" != "$head" ]; then
  echo "Remote database is NOT at the repository head." >&2
  exit 1
fi

# 4 — A deliberately small subset. Read-only/provenance checks that say
#     something about the real environment; not the whole suite.
say "4/5  Acceptance subset"
ACCEPTANCE_TESTS="${ACCEPTANCE_TESTS:-tests/integration/test_wallet_removal.py::TestProvenanceQueries}"
echo "     $ACCEPTANCE_TESTS"
set +e
WALLET_AUTOPILOT_ACCEPTANCE=1 \
  "$PYTHON" -m pytest $ACCEPTANCE_TESTS -v -p no:cacheprovider
CODE=$?
set -e

say "5/5  Result"
echo "     exit code: $CODE"
exit $CODE
