#!/usr/bin/env bash
set -euo pipefail

# One-command local PostgreSQL 16 pytest runner matching GitHub Actions CI.
# Starts an ephemeral tmpfs Postgres container (port 5433 by default so it
# never collides with a local Postgres on 5432), waits for readiness, and
# forwards all arguments to `uv run pytest`.

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${SPARK_TEST_PG_PORT:-5433}"
COMPOSE_FILE="${REPO_ROOT}/docker-compose.test.yml"

docker compose -f "${COMPOSE_FILE}" up -d --wait postgres-test

export TEST_DATABASE_URL="postgres://postgres:postgres@127.0.0.1:${PORT}/spark_tests"
export DATABASE_URL="${TEST_DATABASE_URL}"
export SECRET_KEY="${SECRET_KEY:-local-test-secret-key-not-for-production-0123456789abcdef}"
export DEBUG="${DEBUG:-true}"
export ALLOWED_HOSTS="${ALLOWED_HOSTS:-localhost,127.0.0.1}"
export CORS_ALLOWED_ORIGINS="${CORS_ALLOWED_ORIGINS:-http://localhost}"

cd "${REPO_ROOT}"
if [ "$#" -eq 0 ]; then
  exec uv run pytest -q
else
  exec uv run pytest "$@"
fi
