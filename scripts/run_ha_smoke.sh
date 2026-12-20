#!/usr/bin/env bash
# Live read-path smoke test against an official Home Assistant image.
#   ./scripts/run_ha_smoke.sh
# Override image/ports: HA_IMAGE=... CH_IMAGE=... CH_PORT=... HA_PORT=... ./scripts/run_ha_smoke.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HA_IMAGE="${HA_IMAGE:-ghcr.io/home-assistant/home-assistant:2026.12.3}"
CH_IMAGE="${CH_IMAGE:-docker.io/clickhouse/clickhouse-server:25.8}"
CH_PORT="${CH_PORT:-18123}"
HA_PORT="${HA_PORT:-18125}"
CH_NAME="${CH_NAME:-ha-clickhouse-smoke-ch}"
HA_NAME="${HA_NAME:-ha-clickhouse-smoke-ha}"
MODE="${SMOKE_MODE:-overlay}"
CFG="$(mktemp -d "${TMPDIR:-/tmp}/ha-ch-smoke.XXXXXX")"

cleanup() {
  podman rm -f "${HA_NAME}" "${CH_NAME}" >/dev/null 2>&1 || true
  podman unshare rm -rf "${CFG}" >/dev/null 2>&1 || rm -rf "${CFG}" >/dev/null 2>&1 || true
}
trap cleanup EXIT

podman rm -f "${HA_NAME}" "${CH_NAME}" >/dev/null 2>&1 || true

if [ "${MODE}" != "overlay" ] && [ "${MODE}" != "shim" ]; then
  echo "SMOKE_MODE must be overlay or shim, got: ${MODE}" >&2
  exit 2
fi

cat > "${CFG}/configuration.yaml" <<EOF
homeassistant:
  name: ClickHouse Smoke
  latitude: 55.75
  longitude: 37.61
  elevation: 150
  unit_system: metric
  currency: RUB
  country: RU
  time_zone: UTC

http:
  server_port: ${HA_PORT}

recorder:
  db_url: clickhouse://default:@127.0.0.1:${CH_PORT}/ha
  purge_keep_days: 1825
  commit_interval: 1
  clickhouse:
    async_insert: true
    downsample_after_days: 30
    statistics_retention_years: 5

input_boolean:
  smoke_test:
    name: Recorder smoke test

input_number:
  smoke_test:
    name: Recorder smoke value
    min: 0
    max: 100
    step: 1
    initial: 10

template:
  - sensor:
      - name: Recorder smoke power
        unique_id: recorder_smoke_power
        unit_of_measurement: W
        state_class: measurement
        state: "{{ states('input_number.smoke_test') | float(0) }}"

history:
logbook:
EOF

podman run -d --name "${CH_NAME}" \
  -p "${CH_PORT}:8123" \
  -e CLICKHOUSE_SKIP_USER_SETUP=1 \
  -v "${ROOT}/deploy/clickhouse/users.d/async-insert.xml:/etc/clickhouse-server/users.d/async-insert.xml:ro" \
  "${CH_IMAGE}" >/dev/null

for _ in $(seq 1 60); do
  if curl -sf "http://127.0.0.1:${CH_PORT}/?query=SELECT%201" >/dev/null 2>&1; then
    break
  fi
  sleep 1
done

podman run --rm -v "${CFG}":/config --entrypoint bash "${HA_IMAGE}" \
  -c 'hass --script auth --config /config add smoke smoke-pass >/dev/null'

if [ "${MODE}" = "shim" ]; then
  # Patch the stock recorder inside the container before HA starts; no overlay
  # custom component is mounted, proving the shim path works standalone.
  podman run -d --name "${HA_NAME}" --network host -e TZ=UTC \
    -v "${CFG}":/config \
    -v "${ROOT}":/src:ro \
    -v "${ROOT}/custom_components":/config/custom_components:ro \
    --entrypoint bash "${HA_IMAGE}" \
    -c 'python -m pip install -q clickhouse-connect==1.14.0 && python /src/scripts/install.py --apply && exec /init' >/dev/null
else
  podman run -d --name "${HA_NAME}" --network host -e TZ=UTC \
    -v "${CFG}":/config \
    -v "${ROOT}":/src:ro \
    -v "${ROOT}/custom_components":/config/custom_components:ro \
    -v "${ROOT}/overlay/recorder":/config/custom_components/recorder:ro \
    "${HA_IMAGE}" >/dev/null
fi

ready=0
for _ in $(seq 1 120); do
  code="$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:${HA_PORT}/api/" || true)"
  if [ "${code}" = "401" ]; then
    ready=1
    break
  fi
  sleep 2
done
if [ "${ready}" -ne 1 ]; then
  echo "Home Assistant HTTP API did not start on port ${HA_PORT}" >&2
  podman logs "${HA_NAME}" 2>&1 | tail -60 >&2
  exit 1
fi

status=0
podman exec "${HA_NAME}" python /src/scripts/smoke_ha_read.py \
  --url "http://127.0.0.1:${HA_PORT}" \
  --username smoke --password smoke-pass \
  --ch-port "${CH_PORT}" --database ha \
  --fill-statistics || status=$?
if [ "${status}" -ne 0 ]; then
  echo "--- HA log (tail) ---" >&2
  podman logs "${HA_NAME}" 2>&1 | tail -80 >&2
fi
exit "${status}"
