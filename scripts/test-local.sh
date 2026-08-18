#!/usr/bin/env bash
#
# The ordinary regression: local PostgreSQL, no Supabase, no network.
#
# Against remote Supabase this suite took 27-50 minutes and failed with
# dropped connections and statement timeouts that never reproduced in
# isolation. Locally it is a different kind of tool — fast enough to run
# before every commit.
#
#   ./scripts/test-local.sh                 # whole suite
#   ./scripts/test-local.sh tests/unit -x   # anything after is passed to pytest
#   NO_RESET=1 ./scripts/test-local.sh ...  # keep the current data
#
# The database is dropped and recreated before each run, so a regression
# always starts from an identical schema and cannot inherit residue from
# the run before it. The CONTAINER is left warm — only the database
# inside it is replaced, which takes well under a second.
#
# Exits with pytest's real exit code. Nothing is retried: a failed test
# stays a failed test.

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BACKEND="$ROOT/backend"
COMPOSE_FILE="$ROOT/docker-compose.test.yml"
CONTAINER="wallet_autopilot_test_db"
READY_TIMEOUT=60

PYTHON="$BACKEND/venv/bin/python"
[ -x "$PYTHON" ] || PYTHON="python3"

say() { printf '\n\033[1m%s\033[0m\n' "$*"; }

# 1 — Docker must actually be usable, not merely installed.
say "1/6  Docker"
command -v docker >/dev/null 2>&1 || {
  echo "docker is not installed. Install Docker Desktop and retry." >&2
  exit 127
}
docker info >/dev/null 2>&1 || {
  echo "The Docker daemon is not running. Start Docker Desktop and retry." >&2
  exit 127
}
echo "     daemon ready ($(docker version --format '{{.Server.Version}}' 2>/dev/null))"

# 2 — Start the test database.
say "2/6  Test database"
docker compose -f "$COMPOSE_FILE" up -d >/dev/null
echo "     container $CONTAINER started"

# 3 — Real readiness probe. Not a sleep: pg_isready is asked until it
#     actually answers, so a slow machine waits longer and a fast one
#     does not waste time.
say "3/6  Readiness"
start=$(date +%s)
until docker exec "$CONTAINER" pg_isready -U postgres -d wallet_autopilot_test >/dev/null 2>&1; do
  now=$(date +%s)
  if [ $((now - start)) -ge "$READY_TIMEOUT" ]; then
    echo "PostgreSQL did not become ready within ${READY_TIMEOUT}s." >&2
    docker compose -f "$COMPOSE_FILE" logs --tail 40 >&2
    exit 1
  fi
  sleep 0.5
done
echo "     ready in $(( $(date +%s) - start ))s"

# 4 — Deterministic schema. The database is replaced outright rather
#     than truncated: no constraint is disabled and no table is emptied
#     by hand, so cascade behaviour under test stays exactly as declared.
#     See scripts/bootstrap_test_db.py for why create_all precedes the
#     migration chain.
say "4/6  Schema"
RESET_FLAG="--reset"
if [ "${NO_RESET:-0}" = "1" ]; then
  RESET_FLAG=""
  echo "     NO_RESET=1 — keeping existing data (not a deterministic run)"
fi
( cd "$BACKEND" && "$PYTHON" "$ROOT/scripts/bootstrap_test_db.py" $RESET_FLAG )

# 5 — Confirm the migration head matches the repository.
say "5/6  Migration head"
(
  cd "$BACKEND"
  export PYTHONPATH="$BACKEND"
  export DATABASE_URL="${WALLET_AUTOPILOT_TEST_DATABASE_URL:-postgresql+asyncpg://postgres:postgres@127.0.0.1:5433/wallet_autopilot_test}"
  # Same interpreter chosen above — invoking backend/venv/bin/alembic
  # directly would use a different environment whenever $PYTHON fell back
  # to python3.
  current=$("$PYTHON" -m alembic current 2>/dev/null | grep -v '^INFO' | tr -d ' \n')
  head=$("$PYTHON" -m alembic heads 2>/dev/null | grep -v '^INFO' | tr -d ' \n')
  echo "     current: ${current:-none}"
  echo "     head:    ${head:-none}"
  if [ "$current" != "$head" ]; then
    echo "Test database is not at the repository head." >&2
    exit 1
  fi
)

# 6 — The suite. pytest's exit code is the script's exit code.
say "6/6  pytest"
cd "$BACKEND"
set +e
"$PYTHON" -m pytest "$@"
CODE=$?
set -e

say "Result"
echo "     database:  local test instance (127.0.0.1:5433/wallet_autopilot_test)"
echo "     exit code: $CODE"
# The container is deliberately left running: the next run starts in
# seconds instead of re-pulling and re-migrating. Remove it with
#   docker compose -f docker-compose.test.yml down
echo "     container left running for the next run ('docker compose -f docker-compose.test.yml down' to remove)"
exit $CODE
