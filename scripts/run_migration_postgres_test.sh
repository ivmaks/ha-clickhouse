#!/usr/bin/env bash
# End-to-end migration test: PostgreSQL 16 -> ClickHouse 25.8 via import_ha_postgres.py.
#   ./scripts/run_migration_postgres_test.sh
# Override images: PG_IMAGE=... CH_IMAGE=... PY_IMAGE=... ./scripts/run_migration_postgres_test.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PG_IMAGE="${PG_IMAGE:-docker.io/library/postgres:16-alpine}"
CH_IMAGE="${CH_IMAGE:-docker.io/clickhouse/clickhouse-server:25.8}"
PY_IMAGE="${PY_IMAGE:-python:3.13-slim}"
PG_PASSWORD="${PG_PASSWORD:-ha_migration_test}"
SUFFIX="${SUFFIX:-$$}"
NET="ha-pg-mig-test-${SUFFIX}"
PG_NAME="ha-pg-mig-pg-${SUFFIX}"
CH_NAME="ha-pg-mig-ch-${SUFFIX}"
WORKDIR=""

cleanup() {
  podman rm -f "${PG_NAME}" "${CH_NAME}" >/dev/null 2>&1 || true
  podman network rm "${NET}" >/dev/null 2>&1 || true
  if [ -n "${WORKDIR}" ]; then rm -rf "${WORKDIR}"; fi
}
trap cleanup EXIT

podman rm -f "${PG_NAME}" "${CH_NAME}" >/dev/null 2>&1 || true
podman network rm "${NET}" >/dev/null 2>&1 || true
podman network create "${NET}" >/dev/null

podman run -d --name "${PG_NAME}" --network "${NET}" --network-alias postgres \
  -e POSTGRES_USER=ha \
  -e POSTGRES_PASSWORD="${PG_PASSWORD}" \
  -e POSTGRES_DB=homeassistant \
  "${PG_IMAGE}" >/dev/null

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

pg_ready=0
for _ in $(seq 1 60); do
  if podman exec "${PG_NAME}" pg_isready -U ha -d homeassistant >/dev/null 2>&1; then
    pg_ready=1
    break
  fi
  sleep 1
done
if [ "${pg_ready}" -ne 1 ]; then
  echo "PostgreSQL did not start" >&2
  podman logs "${PG_NAME}" 2>&1 | tail -40 >&2
  exit 1
fi

podman exec -i "${PG_NAME}" psql -v ON_ERROR_STOP=1 -U ha -d homeassistant <<'SQL'
CREATE TABLE states_meta (
  metadata_id BIGINT NOT NULL PRIMARY KEY,
  entity_id VARCHAR(255) NOT NULL
);
CREATE TABLE state_attributes (
  attributes_id BIGINT NOT NULL PRIMARY KEY,
  shared_attrs TEXT
);
CREATE TABLE event_types (
  event_type_id BIGINT NOT NULL PRIMARY KEY,
  event_type VARCHAR(64) NOT NULL
);
CREATE TABLE event_data (
  data_id BIGINT NOT NULL PRIMARY KEY,
  shared_data TEXT
);
CREATE TABLE states (
  state_id BIGINT NOT NULL PRIMARY KEY,
  metadata_id BIGINT NOT NULL,
  state VARCHAR(255) NULL,
  attributes TEXT NULL,
  attributes_id BIGINT NULL,
  last_updated_ts DOUBLE PRECISION NOT NULL DEFAULT 0,
  last_changed_ts DOUBLE PRECISION NULL,
  context_id_bin BYTEA NULL,
  context_user_id_bin BYTEA NULL,
  context_parent_id_bin BYTEA NULL,
  origin_idx SMALLINT DEFAULT 0
);
CREATE TABLE events (
  event_id BIGINT NOT NULL PRIMARY KEY,
  event_type_id BIGINT NULL,
  data_id BIGINT NULL,
  time_fired_ts DOUBLE PRECISION NULL,
  context_id_bin BYTEA NULL,
  context_user_id_bin BYTEA NULL,
  context_parent_id_bin BYTEA NULL,
  origin_idx SMALLINT DEFAULT 0
);
CREATE TABLE statistics_meta (
  id BIGINT NOT NULL PRIMARY KEY,
  statistic_id VARCHAR(255) NOT NULL,
  source VARCHAR(32) NULL,
  unit_of_measurement VARCHAR(255) NULL,
  unit_class VARCHAR(255) NULL,
  has_mean BOOLEAN NULL,
  has_sum BOOLEAN NULL,
  name VARCHAR(255) NULL,
  mean_type SMALLINT NOT NULL DEFAULT 1
);
CREATE TABLE statistics (
  id BIGINT NOT NULL PRIMARY KEY,
  metadata_id BIGINT NOT NULL,
  start_ts DOUBLE PRECISION NOT NULL,
  mean DOUBLE PRECISION NULL,
  min DOUBLE PRECISION NULL,
  max DOUBLE PRECISION NULL,
  state DOUBLE PRECISION NULL,
  "sum" DOUBLE PRECISION NULL,
  last_reset_ts DOUBLE PRECISION NULL,
  mean_weight DOUBLE PRECISION NULL
);
CREATE TABLE statistics_short_term (LIKE statistics INCLUDING ALL);

INSERT INTO states_meta (metadata_id, entity_id) VALUES
  (1, 'sensor.temp'),
  (2, 'binary_sensor.door');
INSERT INTO state_attributes (attributes_id, shared_attrs) VALUES
  (1, '{"unit_of_measurement":"C"}'),
  (2, '{}');
INSERT INTO states (state_id, metadata_id, state, attributes_id,
  last_updated_ts, last_changed_ts, context_id_bin, context_user_id_bin,
  context_parent_id_bin, origin_idx) VALUES
  (1, 1, '21.5', 1, 1797500000.0, NULL, decode('01010101010101010101010101010101','hex'), NULL, NULL, 0),
  (2, 1, '22.0', 1, 1797500100.0, NULL, decode('02020202020202020202020202020202','hex'), NULL, NULL, 0),
  (3, 1, '22.5', 1, 1797500300.0, 1797500100.0, decode('03030303030303030303030303030303','hex'), NULL, NULL, 0),
  (4, 2, 'on', 2, 1797500400.0, NULL, decode('04040404040404040404040404040404','hex'), NULL, NULL, 0);
INSERT INTO event_types (event_type_id, event_type) VALUES
  (1, 'call_service'),
  (2, 'state_changed'),
  (3, 'custom_event');
INSERT INTO event_data (data_id, shared_data) VALUES
  (1, '{"domain":"light","service":"turn_on"}'),
  (2, '{}');
INSERT INTO events (event_id, event_type_id, data_id, time_fired_ts,
  context_id_bin, context_user_id_bin, context_parent_id_bin, origin_idx) VALUES
  (1, 1, 1, 1797500050.0, decode('05050505050505050505050505050505','hex'), NULL, NULL, 0),
  (2, 2, NULL, 1797500060.0, decode('06060606060606060606060606060606','hex'), NULL, NULL, 0),
  (3, 3, 2, 1797500350.0, decode('07070707070707070707070707070707','hex'), NULL, NULL, 1);
INSERT INTO statistics_meta (id, statistic_id, source, unit_of_measurement,
  unit_class, has_mean, has_sum, name, mean_type) VALUES
  (1, 'sensor.temp', 'recorder', 'C', NULL, true, false, 'Temp', 2);
INSERT INTO statistics (id, metadata_id, start_ts, mean, min, max, state, "sum",
  last_reset_ts, mean_weight) VALUES
  (1, 1, 1797498000.0, 21.0, 20.0, 22.0, 21.5, NULL, NULL, 1.0),
  (2, 1, 1797501600.0, 22.0, 21.0, 23.0, 22.0, NULL, NULL, 1.0);
INSERT INTO statistics_short_term (id, metadata_id, start_ts, mean, min, max, state,
  "sum", last_reset_ts, mean_weight) VALUES
  (1, 1, 1797499800.0, 21.2, 21.0, 21.5, 21.3, NULL, NULL, 1.0),
  (2, 1, 1797500100.0, 21.8, 21.5, 22.0, 21.9, NULL, NULL, 1.0);
SQL

status=0
podman run --rm --network "${NET}" \
  -e PYTHONPATH=/src \
  -e PYTHONDONTWRITEBYTECODE=1 \
  -v "${ROOT}":/src:ro \
  "${PY_IMAGE}" \
  python /src/tests/integration_migration_postgres.py \
    --pg-host postgres --pg-port 5432 \
    --pg-user ha --pg-password "${PG_PASSWORD}" \
    --ch-url http://clickhouse:8123 || status=$?
if [ "${status}" -eq 0 ]; then
  WORKDIR="$(mktemp -d)"
  echo "=== reverse round-trip (PostgreSQL export)"
  podman run --rm --network "${NET}" \
    -e PYTHONPATH=/src \
    -e PYTHONDONTWRITEBYTECODE=1 \
    -v "${ROOT}":/src:ro \
    -v "${WORKDIR}":/work \
    "${PY_IMAGE}" \
    python /src/tests/integration_roundtrip_sql.py \
      --target postgresql --phase prepare \
      --ch-url http://clickhouse:8123 \
      --source-host postgres --source-port 5432 \
      --source-user ha --source-password "${PG_PASSWORD}" \
      --sql-path /work/export.sql || status=$?
  if [ "${status}" -eq 0 ]; then
    podman exec "${PG_NAME}" psql -U ha -d postgres \
      -c "DROP DATABASE IF EXISTS exported;" \
      -c "CREATE DATABASE exported;"
    podman exec -i "${PG_NAME}" psql -v ON_ERROR_STOP=1 -U ha -d exported < "${WORKDIR}/export.sql"
    podman run --rm --network "${NET}" \
      -e PYTHONPATH=/src \
      -e PYTHONDONTWRITEBYTECODE=1 \
      -v "${ROOT}":/src:ro \
      -v "${WORKDIR}":/work \
      "${PY_IMAGE}" \
      bash -c 'pip install -q "psycopg2-binary==2.9.10" >/dev/null && python /src/tests/integration_roundtrip_sql.py \
        --target postgresql --phase verify \
        --source-host postgres --source-port 5432 \
        --source-user ha --source-password "'"${PG_PASSWORD}"'" \
        --source-database homeassistant --exported-database exported' || status=$?
  fi
fi
if [ "${status}" -ne 0 ]; then
  echo "--- ClickHouse log (tail) ---" >&2
  podman logs "${CH_NAME}" 2>&1 | tail -40 >&2
fi
exit "${status}"
