#!/usr/bin/env bash
# End-to-end migration test: SQLite -> ClickHouse via import_ha_sqlite.py.
#   ./scripts/run_migration_sqlite_test.sh
# Override images: CH_IMAGE=... PY_IMAGE=... ./scripts/run_migration_sqlite_test.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CH_IMAGE="${CH_IMAGE:-docker.io/clickhouse/clickhouse-server:25.8}"
PY_IMAGE="${PY_IMAGE:-python:3.13-slim}"
SUFFIX="${SUFFIX:-$$}"
NET="ha-sqlite-mig-${SUFFIX}"
CH_NAME="ha-sqlite-mig-ch-${SUFFIX}"

cleanup() {
  podman rm -f "${CH_NAME}" >/dev/null 2>&1 || true
  podman network rm "${NET}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

podman rm -f "${CH_NAME}" >/dev/null 2>&1 || true
podman network rm "${NET}" >/dev/null 2>&1 || true
podman network create "${NET}" >/dev/null

podman run -d --name "${CH_NAME}" --network "${NET}" --network-alias clickhouse \
  -e CLICKHOUSE_SKIP_USER_SETUP=1 \
  "${CH_IMAGE}" >/dev/null

ch_ready=0
for _ in $(seq 1 60); do
  if podman exec "${CH_NAME}" clickhouse-client --query "SELECT 1" >/dev/null 2>&1; then
    ch_ready=1
    break
  fi
  sleep 1
done
if [ "${ch_ready}" -ne 1 ]; then
  echo "ClickHouse did not start" >&2
  podman logs "${CH_NAME}" 2>&1 | tail -40 >&2
  exit 1
fi

status=0
for test in integration_migration_sqlite.py integration_roundtrip.py; do
  echo "=== ${test}"
  if ! podman run --rm --network "${NET}" \
      -e PYTHONDONTWRITEBYTECODE=1 \
      -v "${ROOT}":/src:ro \
      "${PY_IMAGE}" \
      python "/src/tests/${test}" \
        --ch-url http://clickhouse:8123; then
    status=1
  fi
done
if [ "${status}" -ne 0 ]; then
  echo "--- ClickHouse log (tail) ---" >&2
  podman logs "${CH_NAME}" 2>&1 | tail -40 >&2
fi
exit "${status}"
