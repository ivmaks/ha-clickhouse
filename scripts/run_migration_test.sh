#!/usr/bin/env bash
# End-to-end migration test: MySQL 8.4 -> ClickHouse 25.8 via import_ha_mysql.py.
#   ./scripts/run_migration_test.sh
# Override images: MYSQL_IMAGE=... CH_IMAGE=... PY_IMAGE=... ./scripts/run_migration_test.sh
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MYSQL_IMAGE="${MYSQL_IMAGE:-docker.io/library/mysql:8.4.6}"
CH_IMAGE="${CH_IMAGE:-docker.io/clickhouse/clickhouse-server:25.8}"
PY_IMAGE="${PY_IMAGE:-python:3.13-slim}"
MYSQL_PASSWORD="${MYSQL_PASSWORD:-ha_migration_test}"
SUFFIX="${SUFFIX:-$$}"
NET="ha-mig-test-${SUFFIX}"
MYSQL_NAME="ha-mig-mysql-${SUFFIX}"
CH_NAME="ha-mig-ch-${SUFFIX}"
WORKDIR=""

cleanup() {
  podman rm -f "${MYSQL_NAME}" "${CH_NAME}" >/dev/null 2>&1 || true
  podman network rm "${NET}" >/dev/null 2>&1 || true
  if [ -n "${WORKDIR}" ]; then rm -rf "${WORKDIR}"; fi
}
trap cleanup EXIT

podman rm -f "${MYSQL_NAME}" "${CH_NAME}" >/dev/null 2>&1 || true
podman network rm "${NET}" >/dev/null 2>&1 || true
podman network create "${NET}" >/dev/null

podman run -d --name "${MYSQL_NAME}" --network "${NET}" --network-alias mysql \
  -e MYSQL_ROOT_PASSWORD="${MYSQL_PASSWORD}" \
  -e MYSQL_ROOT_HOST='%' \
  -e MYSQL_DATABASE=homeassistant \
  "${MYSQL_IMAGE}" >/dev/null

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

# The official image's client default socket path does not always match the
# server socket (and the init server has networking disabled), so probe over
# TCP: it succeeds only once the final server listens on 3306.
mysql_ready=0
for _ in $(seq 1 120); do
  if podman exec "${MYSQL_NAME}" mysql -h 127.0.0.1 -P 3306 --protocol=TCP \
      -uroot -p"${MYSQL_PASSWORD}" -D homeassistant \
      --silent --skip-column-names -e "SELECT 1" >/dev/null 2>&1; then
    mysql_ready=1
    break
  fi
  sleep 1
done
if [ "${mysql_ready}" -ne 1 ]; then
  echo "MySQL did not start" >&2
  podman exec "${MYSQL_NAME}" mysql -h 127.0.0.1 -P 3306 --protocol=TCP \
    -uroot -p"${MYSQL_PASSWORD}" -D homeassistant -e "SELECT 1" >&2 || true
  podman logs "${MYSQL_NAME}" 2>&1 | tail -60 >&2
  exit 1
fi

podman exec -i "${MYSQL_NAME}" mysql -h 127.0.0.1 -P 3306 --protocol=TCP \
  -uroot -p"${MYSQL_PASSWORD}" homeassistant <<'SQL'
CREATE TABLE states_meta (
  metadata_id BIGINT NOT NULL AUTO_INCREMENT,
  entity_id VARCHAR(255) NOT NULL,
  PRIMARY KEY (metadata_id)
) ENGINE=InnoDB;
CREATE TABLE state_attributes (
  attributes_id BIGINT NOT NULL AUTO_INCREMENT,
  shared_attrs TEXT,
  PRIMARY KEY (attributes_id)
) ENGINE=InnoDB;
CREATE TABLE event_types (
  event_type_id BIGINT NOT NULL AUTO_INCREMENT,
  event_type VARCHAR(64) NOT NULL,
  PRIMARY KEY (event_type_id)
) ENGINE=InnoDB;
CREATE TABLE event_data (
  data_id BIGINT NOT NULL AUTO_INCREMENT,
  shared_data TEXT,
  PRIMARY KEY (data_id)
) ENGINE=InnoDB;
CREATE TABLE states (
  state_id BIGINT NOT NULL AUTO_INCREMENT,
  metadata_id BIGINT NOT NULL,
  state VARCHAR(255) NULL,
  attributes TEXT NULL,
  attributes_id BIGINT NULL,
  last_updated_ts DOUBLE NOT NULL DEFAULT 0,
  last_changed_ts DOUBLE NULL,
  context_id_bin BINARY(16) NULL,
  context_user_id_bin BINARY(16) NULL,
  context_parent_id_bin BINARY(16) NULL,
  origin_idx TINYINT DEFAULT 0,
  PRIMARY KEY (state_id)
) ENGINE=InnoDB;
CREATE TABLE events (
  event_id BIGINT NOT NULL AUTO_INCREMENT,
  event_type_id BIGINT NULL,
  data_id BIGINT NULL,
  time_fired_ts DOUBLE NULL,
  context_id_bin BINARY(16) NULL,
  context_user_id_bin BINARY(16) NULL,
  context_parent_id_bin BINARY(16) NULL,
  origin_idx TINYINT DEFAULT 0,
  PRIMARY KEY (event_id)
) ENGINE=InnoDB;
CREATE TABLE statistics_meta (
  id BIGINT NOT NULL AUTO_INCREMENT,
  statistic_id VARCHAR(255) NOT NULL,
  source VARCHAR(32) NULL,
  unit_of_measurement VARCHAR(255) NULL,
  unit_class VARCHAR(255) NULL,
  has_mean TINYINT NULL,
  has_sum TINYINT NULL,
  name VARCHAR(255) NULL,
  mean_type SMALLINT NOT NULL DEFAULT 1,
  PRIMARY KEY (id)
) ENGINE=InnoDB;
CREATE TABLE statistics (
  id BIGINT NOT NULL AUTO_INCREMENT,
  metadata_id BIGINT NOT NULL,
  start_ts DOUBLE NOT NULL,
  mean DOUBLE NULL,
  min DOUBLE NULL,
  max DOUBLE NULL,
  state DOUBLE NULL,
  `sum` DOUBLE NULL,
  last_reset_ts DOUBLE NULL,
  mean_weight DOUBLE NULL,
  PRIMARY KEY (id)
) ENGINE=InnoDB;
CREATE TABLE statistics_short_term LIKE statistics;

INSERT INTO states_meta (metadata_id, entity_id) VALUES
  (1, 'sensor.temp'),
  (2, 'binary_sensor.door');
INSERT INTO state_attributes (attributes_id, shared_attrs) VALUES
  (1, '{"unit_of_measurement":"C"}'),
  (2, '{}');
INSERT INTO states (state_id, metadata_id, state, attributes_id,
  last_updated_ts, last_changed_ts, context_id_bin, context_user_id_bin,
  context_parent_id_bin, origin_idx) VALUES
  (1, 1, '21.5', 1, 1797500000.0, NULL,
   UNHEX('01010101010101010101010101010101'), NULL, NULL, 0),
  (2, 1, '22.0', 1, 1797500100.0, NULL,
   UNHEX('02020202020202020202020202020202'), NULL, NULL, 0),
  (3, 1, '22.5', 1, 1797500300.0, 1797500100.0,
   UNHEX('03030303030303030303030303030303'), NULL, NULL, 0),
  (4, 2, 'on', 2, 1797500400.0, NULL,
   UNHEX('04040404040404040404040404040404'), NULL, NULL, 0);
INSERT INTO event_types (event_type_id, event_type) VALUES
  (1, 'call_service'),
  (2, 'state_changed'),
  (3, 'custom_event');
INSERT INTO event_data (data_id, shared_data) VALUES
  (1, '{"domain":"light","service":"turn_on"}'),
  (2, '{}');
INSERT INTO events (event_id, event_type_id, data_id, time_fired_ts,
  context_id_bin, context_user_id_bin, context_parent_id_bin, origin_idx) VALUES
  (1, 1, 1, 1797500050.0,
   UNHEX('05050505050505050505050505050505'), NULL, NULL, 0),
  (2, 2, NULL, 1797500060.0,
   UNHEX('06060606060606060606060606060606'), NULL, NULL, 0),
  (3, 3, 2, 1797500350.0,
   UNHEX('07070707070707070707070707070707'), NULL, NULL, 1);
INSERT INTO statistics_meta (id, statistic_id, source, unit_of_measurement,
  unit_class, has_mean, has_sum, name) VALUES
  (1, 'sensor.temp', 'recorder', 'C', NULL, 1, 0, 'Temp');
INSERT INTO statistics (metadata_id, start_ts, mean, min, max, state, `sum`,
  last_reset_ts, mean_weight) VALUES
  (1, 1797498000.0, 21.0, 20.0, 22.0, 21.5, NULL, NULL, 1.0),
  (1, 1797501600.0, 22.0, 21.0, 23.0, 22.0, NULL, NULL, 1.0);
INSERT INTO statistics_short_term (metadata_id, start_ts, mean, min, max, state,
  `sum`, last_reset_ts, mean_weight) VALUES
  (1, 1797499800.0, 21.2, 21.0, 21.5, 21.3, NULL, NULL, 1.0),
  (1, 1797500100.0, 21.8, 21.5, 22.0, 21.9, NULL, NULL, 1.0);
SQL

status=0
podman run --rm --network "${NET}" \
  -e PYTHONPATH=/src \
  -e PYTHONDONTWRITEBYTECODE=1 \
  -v "${ROOT}":/src:ro \
  "${PY_IMAGE}" \
  python /src/tests/integration_migration.py \
    --mysql-host mysql --mysql-port 3306 \
    --mysql-user root --mysql-password "${MYSQL_PASSWORD}" \
    --ch-url http://clickhouse:8123 || status=$?
if [ "${status}" -eq 0 ]; then
  WORKDIR="$(mktemp -d)"
  echo "=== reverse round-trip (MySQL export)"
  podman run --rm --network "${NET}" \
    -e PYTHONPATH=/src \
    -e PYTHONDONTWRITEBYTECODE=1 \
    -v "${ROOT}":/src:ro \
    -v "${WORKDIR}":/work \
    "${PY_IMAGE}" \
    python /src/tests/integration_roundtrip_sql.py \
      --target mysql --phase prepare \
      --ch-url http://clickhouse:8123 \
      --source-host mysql --source-port 3306 \
      --source-user root --source-password "${MYSQL_PASSWORD}" \
      --sql-path /work/export.sql || status=$?
  if [ "${status}" -eq 0 ]; then
    podman exec "${MYSQL_NAME}" mysql -h 127.0.0.1 -P 3306 --protocol=TCP \
      -uroot -p"${MYSQL_PASSWORD}" \
      -e "DROP DATABASE IF EXISTS exported; CREATE DATABASE exported CHARACTER SET utf8mb4 COLLATE utf8mb4_bin;"
    podman exec -i "${MYSQL_NAME}" mysql -h 127.0.0.1 -P 3306 --protocol=TCP \
      -uroot -p"${MYSQL_PASSWORD}" --default-character-set=utf8mb4 \
      exported < "${WORKDIR}/export.sql"
    podman run --rm --network "${NET}" \
      -e PYTHONPATH=/src \
      -e PYTHONDONTWRITEBYTECODE=1 \
      -v "${ROOT}":/src:ro \
      -v "${WORKDIR}":/work \
      "${PY_IMAGE}" \
      bash -c 'pip install -q PyMySQL==1.1.2 >/dev/null && python /src/tests/integration_roundtrip_sql.py \
        --target mysql --phase verify \
        --source-host mysql --source-port 3306 \
        --source-user root --source-password "'"${MYSQL_PASSWORD}"'" \
        --source-database homeassistant --exported-database exported' || status=$?
  fi
fi
if [ "${status}" -ne 0 ]; then
  echo "--- ClickHouse log (tail) ---" >&2
  podman logs "${CH_NAME}" 2>&1 | tail -40 >&2
fi
exit "${status}"
