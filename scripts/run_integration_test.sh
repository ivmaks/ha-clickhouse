#!/usr/bin/env bash
# Run the ClickHouse integration test in throwaway containers.
#   ./scripts/run_integration_test.sh
# Override images/port: CH_IMAGE=... PY_IMAGE=... PORT=... ./scripts/run_integration_test.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
CH_IMAGE="${CH_IMAGE:-docker.io/clickhouse/clickhouse-server:25.8}"
PY_IMAGE="${PY_IMAGE:-python:3.13-slim}"
PORT="${PORT:-18123}"
CH_NAME="${CH_NAME:-ha-clickhouse-test}"

cleanup() {
  podman rm -f "${CH_NAME}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

podman rm -f "${CH_NAME}" >/dev/null 2>&1 || true
podman run -d --name "${CH_NAME}" \
  -p "${PORT}:8123" \
  -e CLICKHOUSE_SKIP_USER_SETUP=1 \
  "${CH_IMAGE}" >/dev/null

for _ in $(seq 1 60); do
  if curl -sf "http://127.0.0.1:${PORT}/?query=SELECT%201" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

podman run --rm --network host \
  -e PYTHONPATH=/src \
  -e PYTHONDONTWRITEBYTECODE=1 \
  -v "${ROOT}":/src:ro \
  -v "${ROOT}/tests/integration_clickhouse.py":/test.py:ro \
  "${PY_IMAGE}" \
  bash -c "pip install -q clickhouse-connect==1.14.0 && python /test.py ${PORT}"
