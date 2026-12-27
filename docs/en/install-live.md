# Installing in a live Home Assistant

Tested with HA **2026.12.3 / 2026.12.2 / 2026.12.0 / 2026.11.2** and ClickHouse **25.8.33.6 /
26.4.5.143 / 26.5.7.64 / 26.8.78.4 LTS / 26.10.3.7 / 26.11.32.9 / 26.12.9.19**
(deployed on 26.5.7.64). Both installation
variants (overlay and shim) are verified live on 2026.11.2, 2026.12.0 and
2026.12.3. The backend needs `clickhouse-connect==1.14.0` (installed from
`manifest.json`; in shim mode install it manually). See
[`known-issues.md`](known-issues.md) for limitations.

> This is an unofficial recorder backend. Take an HA snapshot and a backup of
> the current recorder database first. Rollback is described in §8.

## 1. Requirements

| Component | Requirement |
|---|---|
| Home Assistant | 2026.12.x / 2026.11.x (tested 2026.12.3, 2026.12.2 and 2026.11.2), Python 3.14.x (HA 2026.12 requires 3.14.2+) |
| ClickHouse | 25.8 LTS (tests), 26.4 / 26.5 / 26.8 LTS / 26.11 / 26.12 (integration test; deployed on 26.5.7.64) |
| Resources | 2 vCPU / 4 GB RAM for a home install; disk size for the history volume and 5-year TTL |
| Network | HA → CH over HTTP 8123 (or HTTPS); CH must not be public |
| CH user | dedicated (`ha`), password, permissions only on the `ha` database |

## 2. ClickHouse

### 2.1 Compose (recommended)

```bash
cd deploy
export CLICKHOUSE_PASSWORD="$(openssl rand -hex 24)"
podman-compose -f clickhouse-compose.yml up -d
# or: docker compose -f clickhouse-compose.yml up -d
podman exec clickhouse clickhouse-client --user ha --password "$CLICKHOUSE_PASSWORD" \
  -q "SELECT version()"
```

Compose creates the `ha` user and removes `default`, so every command below needs
`--user ha --password "$CLICKHOUSE_PASSWORD"` (or HTTP Basic Auth). The password
is generated in hex: base64 may contain `/`, which breaks `db_url`.

`users.d/async-insert.xml` enables `async_insert` (README §8.0). Ports are bound
to `127.0.0.1`; adjust the bind address and firewall if HA runs elsewhere.

The `ha` user needs schema and system-table grants:

```sql
GRANT ALL ON ha.*;
GRANT SELECT ON system.*;
GRANT SHOW COLUMNS ON ha.*;
```

`GRANT ALL ON ha.*` does not include `SHOW COLUMNS`; without it
`clickhouse-connect` cannot insert rows and fails with
`Not enough privileges: SHOW COLUMNS`. `SELECT ON system.*` is needed for
`system.parts` (downsampling/purge), `system.settings`, `system.tables` and
`system.databases`.

`system.*` also exposes `system.query_log`/`system.query_thread_log`, which
contain SQL from other users and administrators. The backend does not need
them: after granting, revoke query-log access (verified on ClickHouse 25.8; use
an admin user or temporarily re-grant for query diagnostics):

```sql
REVOKE SELECT ON system.query_log FROM ha;
-- if query_thread_log is enabled:
-- REVOKE SELECT ON system.query_thread_log FROM ha;
```

For a user defined in users.xml/`users.d`, add the grants to its block; instead
of `system.*` you can list only the needed tables (`system.parts`,
`system.settings`, `system.tables`, `system.databases`).

For migration, these source grants are required (remove them afterwards):

```sql
GRANT READ ON MYSQL;
GRANT READ ON POSTGRES;
GRANT CREATE TEMPORARY TABLE ON *.*;
```

If the user is defined in `users.d`/`users.xml`, SQL grants will not persist
(`users_xml` is read-only) — add them to the user block:

```xml
<grants>
  <query>GRANT ALL ON ha.*</query>
  <query>GRANT SELECT ON system.*</query>
  <query>GRANT SHOW COLUMNS ON ha.*</query>
  <query>REVOKE SELECT ON system.query_log FROM ha</query>
  <!-- migration only -->
  <query>GRANT READ ON MYSQL</query>
  <query>GRANT READ ON POSTGRES</query>
  <query>GRANT CREATE TEMPORARY TABLE ON *.*</query>
</grants>
```

### 2.2 Check

```bash
curl -s -u "ha:$CLICKHOUSE_PASSWORD" \
  'http://127.0.0.1:8123/?query=SELECT%201'
# expected: 1

# The schema is applied automatically on first HA start; to do it manually
# (from the repository root):
podman exec -i clickhouse clickhouse-client \
  --user ha --password "$CLICKHOUSE_PASSWORD" \
  --multiquery < custom_components/recorder_clickhouse/schema.sql
```

## 3. Install the integration

### Option A — HACS + `recorder` overlay (primary)

HA gives priority to custom integrations with the same domain, so the overlay
takes over `recorder:`. HACS can install only one integration from a repository:
the backend `custom_components/recorder_clickhouse`. The `recorder` overlay is
copied manually.

1. HACS → Integrations → three dots → Custom repositories → add
   `https://github.com/ivmaks/ha-clickhouse`, category **Integration**; install
   **ClickHouse Recorder Backend**.
2. Copy the overlay to `/config/custom_components/recorder`:
   ```bash
   cd /config
   git clone https://github.com/ivmaks/ha-clickhouse.git ha-clickhouse
   mkdir -p custom_components
   cp -r ha-clickhouse/overlay/recorder custom_components/
   ```
3. Restart Home Assistant.

Without HACS (manual install of both directories):

```bash
cd /config
git clone https://github.com/ivmaks/ha-clickhouse.git ha-clickhouse
cp -r ha-clickhouse/custom_components/recorder_clickhouse \
      ha-clickhouse/overlay/recorder custom_components/
```

HAOS: use the Samba/SSH add-on to copy the directories into
`/config/custom_components`. HA Container: mount `/config` (already mounted) or
build an image (§4). With HACS only the backend updates automatically; re-copy
the overlay after upgrades when it changed.

### Option B — shim (if the loader does not override)

```bash
python scripts/install.py                 # dry-run
python scripts/install.py --apply         # inside the HA venv/container
python scripts/install.py --uninstall --apply
```

The shim appends two lines to
`homeassistant/components/recorder/__init__.py`, creates a backup and must be
reapplied after every HA upgrade. `clickhouse-connect` is not installed
automatically in shim mode — install it into the HA venv/container first (the
CI shim smoke does `pip install clickhouse-connect==1.14.0` before applying):

```bash
python -m pip install clickhouse-connect==1.14.0
```

## 4. HA Container: persist the dependency

HA installs manifest `requirements` into its venv at startup, but the container
venv is ephemeral. Build an image:

```dockerfile
FROM ghcr.io/home-assistant/home-assistant:2026.12.0
RUN pip install --no-cache-dir clickhouse-connect==1.14.0
```

and mount `/config` with `custom_components/`. On HAOS/HA Core the dependency
is installed automatically.

## 5. configuration.yaml

```yaml
recorder:
  db_url: clickhouse://ha@127.0.0.1:8123/ha
  purge_keep_days: 1825        # hard TTL, 5 years
  commit_interval: 3           # batch flush, seconds
  auto_purge: true
  exclude:
    domains: [camera]
  clickhouse:
    password: !secret clickhouse_password
    async_insert: true
    downsample_after_days: 30
    statistics_retention_years: 5
    flush_max_rows: 1000
    max_pending_rows: 50000
```

Paste the generated password into `secrets.yaml`:

```yaml
clickhouse_password: "same_password_as_CLICKHOUSE_PASSWORD"
```

Home Assistant does not expand `${VAR}` in `configuration.yaml`. Alternatively,
store the whole URL in secrets and use `db_url: !secret clickhouse_db_url`.
`!env_var CLICKHOUSE_DB_URL` works only on HA Core. `clickhouses://` enables
TLS (port 8443).

## 6. First start and checks

```bash
# HAOS / HA Core
grep -iE 'recorder_clickhouse|ClickHouse' /config/home-assistant.log | tail -20

# HA Container (the container name may differ)
docker logs homeassistant 2>&1 | grep -iE 'recorder_clickhouse|ClickHouse' | tail -20
```

Expected:

* `ClickHouse recorder connected to ...`;
* an `async_insert` warning if it is disabled both in config and on the server,
  or if the server has `wait_for_async_insert=0`;
* no `Too many parts`.

```sql
SELECT count() FROM ha.states;
SELECT table, count(), formatReadableSize(sum(bytes_on_disk))
FROM system.parts WHERE database='ha' AND active GROUP BY table;
```

In the UI: History for 24 h, Energy, Statistics, Logbook. Do **not** run
`recorder.purge` on live data unless needed — TTL and downsampling handle
retention.

## 7. Migrating history (MySQL/PostgreSQL/SQLite)

1. Stop HA (the recorder must not write).
2. If the source MySQL is still available, use it directly and skip to step 4.
3. If MySQL is already gone, restore a previously taken dump into MySQL 8.4:
   ```bash
   # take the dump before decommissioning the old database:
   # mysqldump --single-transaction --quick --no-tablespaces \
   #   -h ... -u ... -p homeassistant > /tmp/ha.sql
   mysql -h 127.0.0.1 -P 3307 -u root -p homeassistant < /tmp/ha.sql
   ```
   Start MySQL 8.4 in a container for the restore, or use any available instance.
4. Import into ClickHouse:
   ```bash
   python3 scripts/import_ha_mysql.py \
     --mysql-host 127.0.0.1 --mysql-port 3306 \
     --mysql-user ha_ro --mysql-password-file /run/secrets/mysql_ha_ro \
     --mysql-database homeassistant \
     --ch-url http://127.0.0.1:8124 \
     --ch-user ha --ch-password-file /run/secrets/ch_ha \
     --state-chunk 2000 --chunk-size 2000000 \
     --import-ha-statistics --no-ttl
   ```
   `--import-ha-statistics` copies HA's hourly/5-minute statistics exactly.
   `--no-ttl` keeps the full history during the import.

   For PostgreSQL (stock HA recorder supports PostgreSQL) use
   `scripts/import_ha_postgres.py` with the same options, replacing `--mysql-*`
   with `--pg-host/--pg-port/--pg-user/--pg-password-file/--pg-database`. Create
   a read-only source role and grant the ClickHouse user the temporary
   PostgreSQL table-function privileges, then remove them afterwards:
   ```sql
   -- PostgreSQL:
   CREATE ROLE ha_ro LOGIN PASSWORD '...';
   GRANT CONNECT ON DATABASE homeassistant TO ha_ro;
   GRANT USAGE ON SCHEMA public TO ha_ro;
   GRANT SELECT ON ALL TABLES IN SCHEMA public TO ha_ro;
   -- ClickHouse during the import:
   GRANT READ ON POSTGRES;
   GRANT CREATE TEMPORARY TABLE ON *.*;
   ```
   `--dry-run`, `--resume`, `--rollup-only`, cutoffs and security checks work
   the same as for MySQL (read `MySQL` in §7.1/§7.2 as `MySQL/PostgreSQL`).
5. Enable the overlay (§3), start HA, check the UI.

**Resumable and safe to re-run.** The importer keeps per-phase checkpoints in
`ha.import_checkpoint`; see §7.1 for `--dry-run`, `--resume`, `--rollup-only`
and overlap cutoffs. Take CH and MySQL snapshots before a production migration
anyway.

### 7.1 Resume, checkpoints and overlap

* Before writing, run the same command with `--dry-run`: it prints source counts
  and time bounds, target table state, checkpoint status and blocking errors as
  JSON, and writes nothing.
* `--resume` continues an interrupted import from the `import_checkpoint` table
  (last imported `metadata_id`/`event_id` per phase plus an options
  fingerprint). Rerun the exact same command with `--resume`; changing cutoffs
  or chunk sizes is rejected. The importer sets
  `non_replicated_deduplication_window=10000` on target tables and gives every
  chunk a deterministic `insert_deduplication_token`, so replaying a chunk that
  was inserted just before a crash is a no-op. `--resume` after a completed
  import does nothing.
* A non-empty target database is refused (exit code 2, preflight only) unless
  you pass `--resume` or explicit overlap cutoffs `--states-before`,
  `--events-before`, `--statistics-before` (ISO-8601 or epoch seconds, UTC).
  Rows at/after a cutoff are not imported:
  - states: `last_updated_ts < --states-before`;
  - events: `time_fired_ts < --events-before`;
  - statistics: hourly and 5-minute rows with `start_ts < --statistics-before`;
  - daily rollups only build days missing from `statistics_daily`.
  When importing into a ClickHouse instance that already has live HA data, use
  the earliest timestamp present in CH as the cutoff:
  ```sql
  SELECT min(last_updated_ts) FROM ha.states;
  SELECT min(time_fired_ts) FROM ha.events;
  SELECT min(hour) FROM ha.statistics;
  SELECT min(bucket) FROM ha.statistics_5m;
  ```
  MySQL rows strictly before those timestamps are imported, existing CH rows
  stay untouched, and rows at/after the cutoff are not imported. Stop HA during
  the import (`statistics_meta` is a `ReplacingMergeTree` updated from MySQL).
* `--rollup-only` recomputes missing `statistics_daily` days from the imported
  `statistics` table without touching states/events or connecting to MySQL:
  use it after a failure in the final daily rollup or after clearing bad daily
  rows. It prints per-day progress and a JSON summary, and is idempotent
  (`days_missing: 0` on the next run).
* Progress is printed per states/event chunk, per statistics table and per
  day; the final JSON summary includes per-phase `rows_before`/`rows_after`/
  `rows_added`, elapsed seconds and resulting table counts. Drop
  `ha.import_checkpoint` after a verified migration (staging tables are removed
  automatically unless `--keep-stage` is passed).

### 7.2 Migration security

- Use a dedicated MySQL user with `SELECT` only on `homeassistant`; do not use
  `root`. For PostgreSQL create a separate `ha_ro` role with
  `CONNECT`/`USAGE`/`SELECT` on `public` tables, plus
  `GRANT READ ON POSTGRES` and `GRANT CREATE TEMPORARY TABLE ON *.*` in
  ClickHouse only during the import; revoke them afterwards.
- Pass secrets through `--mysql-password-file` / `--pg-password-file` and
  `--ch-password-file`, not through shell history or process arguments.
- The script sets `log_queries=0` for its requests, so the
  `mysql(..., 'password')`/`postgresql(..., 'password')` text is not written to
  `system.query_log`. While a request is running it is still visible in
  `system.processes`/`SHOW PROCESSLIST`; restrict that access and run the
  import in a maintenance window.
- After the import, remove the source grants (`GRANT READ ON MYSQL`,
  `GRANT READ ON POSTGRES`, `GRANT CREATE TEMPORARY TABLE ON *.*`) and rotate
  the temporary source password. Verify the cleanup on the ClickHouse side:
  ```sql
  SHOW GRANTS FOR ha;
  ```
  The output must no longer contain `READ ON MYSQL`, `READ ON POSTGRES` or
  `CREATE TEMPORARY TABLE ON *.*`; if it does, revoke them:
  ```sql
  REVOKE READ ON MYSQL FROM ha;
  REVOKE READ ON POSTGRES FROM ha;
  REVOKE CREATE TEMPORARY TABLE ON *.* FROM ha;
  ```
- Never store passwords in `configuration.yaml`; use `!secret` and a
  `secrets.yaml` with restricted permissions.

For SQLite (the default HA database, `home-assistant_v2.db`) use
`scripts/import_ha_sqlite.py`: it reads the file read-only through stdlib
`sqlite3` and writes to ClickHouse over HTTP in batches. It supports the same
`--dry-run`, `--resume` + `import_checkpoint`, idempotent chunks
(`insert_deduplication_token`), `--states-before/--events-before/--statistics-before`,
`--import-ha-statistics`, `--rollup-only`, `--no-ttl` and `--ch-password-file`:

```bash
python3 scripts/import_ha_sqlite.py \
  --sqlite-path /config/home-assistant_v2.db \
  --ch-url http://127.0.0.1:8124 \
  --ch-user ha --ch-password-file /run/secrets/ch_ha \
  --chunk-size 50000 --import-ha-statistics --no-ttl
```

Run it with `--dry-run` first. The manual `sqlite3` → TSV/CSV path remains a
fallback; column mapping is the same.

## 8. Rollback

If ClickHouse is already populated, export it back to the stock HA
2026.11/2026.12 schema (`SCHEMA_VERSION=53`): a SQLite file or an SQL dump for
MySQL/PostgreSQL.

### SQLite

```bash
python3 scripts/export_clickhouse_sqlite.py \
  --ch-url http://127.0.0.1:8124 \
  --ch-user ha --ch-password-file /run/secrets/ch_ha \
  --sqlite-path /config/home-assistant_v2.db.new
```

### MySQL / PostgreSQL

```bash
python3 scripts/export_clickhouse_sql.py \
  --target postgresql \
  --ch-url http://127.0.0.1:8124 \
  --ch-user ha --ch-password-file /run/secrets/ch_ha \
  --sql-path /tmp/ha-export.sql

# load into a NEW empty database:
psql -v ON_ERROR_STOP=1 -U ha -d homeassistant -f /tmp/ha-export.sql
# or:
mysql -uroot -p --default-character-set=utf8mb4 homeassistant < /tmp/ha-export.sql
```

Use `--target mysql` for MySQL. The dump contains the stock HA DDL and INSERT
statements; for PostgreSQL it also advances identity sequences so HA can write
new rows immediately. Load into an empty database; overwriting an existing SQL
file requires `--overwrite`.

All exporters write to a temporary path and atomically rename; `--dry-run`
reports counts/target without writing. They export
`states`/`state_attributes`/`states_meta`, `events`/`event_types`/`event_data`,
`statistics_meta`, hourly `statistics`, `statistics_short_term`, and
`statistics_runs` (so stock HA does not recompile old statistics).
`last_reported_ts` and `old_state_id` are not preserved (not stored in
ClickHouse); `sum`/`last_reset_ts` for `has_sum` and circular means are
reconstructed from state deltas and `sin_state`/`cos_state`. Round-trip tests:
SQLite (`run_migration_sqlite_test.sh`) and MySQL/PostgreSQL
(`run_migration_test.sh` / `run_migration_postgres_test.sh`).

1. Stop HA.
2. Remove `custom_components/recorder` and `custom_components/recorder_clickhouse`.
3. Restore the previous `recorder:` configuration and database.
4. Shim: `python scripts/install.py --uninstall --apply`.
5. ClickHouse can be stopped; its data stays in the volume.

## 9. Backups and operations

* Back up CH: snapshot the `clickhouse/data` volume or
  `BACKUP TABLE ha.states TO Disk(...)`.
* HA snapshots do **not** include ClickHouse — add a separate step. The HA
  backup integration calls `recorder.lock_database()`/`unlock_database()`;
  with ClickHouse these are intentional no-ops (no exclusive lock is needed
  and they do not create a snapshot). Restore a ClickHouse volume/snapshot
  while HA is stopped, then start HA or run the reverse export (§8).
* Downsampling: raw 30 days → `states_5m` (`ReplacingMergeTree`); hard TTL 5
  years; job every 6 hours and incremental (watermark `states_5m` in
  `statistics_watermark`), so repeat runs do not duplicate rows. On the first
  start after migration, old raw partitions are downsampled and dropped: full
  raw history is not kept in `states`; history older than 30 days lives in
  `states_5m`.
* Statistics: 5-minute/hourly/daily — 5 years; job every 5 minutes.
* Disk sizing guide (measured on t320 on 2026-12-17, ~1235 entities,
  ~230k states/day; ZSTD compression included):

  | Table | Rows | Size | Measured window | 5-year estimate |
  |---|---:|---:|---|---:|
  | `states` (raw 30 days) | 10.97M | 271 MiB | ~47 days | ~0.17 GiB (steady state) |
  | `states_5m` | 1.58M | 43.7 MiB | ~71 days | ~1.1 GiB |
  | `statistics_5m` | 9.8M | 224 MiB | ~101 days | **~4.0 GiB** |
  | `statistics` | 5.2M | 70.6 MiB | ~3.1 years | ~0.12 GiB |
  | `statistics_daily` | 218k | 2.8 MiB | ~3.1 years | <5 MiB |
  | `events` | 299k | 8.8 MiB | ~101 days | ~0.16 GiB |

  Total HA data for 5 years ≈ **5.5–6 GiB**; `statistics_5m` dominates
  (≈2.2 MiB/day). Scale by entity count/update rate; keep ≥30% free headroom
  for merges/backups and cap system logs separately (`system.query_log` on
  t320, for example, used 7.25 GiB). To size a live instance:
  ```sql
  SELECT table, sum(rows) rows, formatReadableSize(sum(bytes_on_disk)) sz
  FROM system.parts WHERE database='ha' AND active GROUP BY table
  ORDER BY sum(bytes_on_disk) DESC;
  ```
* Monitoring:
  ```sql
  SELECT * FROM system.mutations WHERE database='ha' AND NOT is_done;
  SELECT table, count() parts, sum(rows) FROM system.parts
  WHERE database='ha' AND active GROUP BY table;
  ```
* HA upgrade: overlay survives, shim must be reapplied.

### 9.1 Schema versions and migrations

The current schema version is stored in `ha.schema_version`:

```sql
SELECT max(version) FROM ha.schema_version;
```

On startup `ensure_schema()`:

* applies the latest baseline schema, the historical column additions and
  forward migrations up to the current version to a fresh or legacy unversioned
  database; log: `ClickHouse schema initialized at vN`;
* applies pending forward migrations from `migrations.py` in order to a
  versioned database and records each version; log:
  `ClickHouse schema upgraded vN -> vM`. Migrations are idempotent, so an
  interrupted upgrade safely reruns on the next start;
* rejects a database whose schema is newer than the installed code
  (`SchemaVersionError`) to prevent downgrade corruption.

Take a ClickHouse snapshot/backup before upgrading HA/backend across schema
versions; no manual SQL upgrade steps are needed.

### 9.2 Diagnostics and metadata cache

The administrator websocket command (works in overlay, shim and parallel mode):

```json
{"id": 1, "type": "recorder_clickhouse/status"}
```

The response contains `schema_version`/`schema_target_version`, `ingestor`
(`backlog`, `flush_count`, `failed_flushes`, `last_flush_ts`,
`last_flush_seconds`, `last_flush_rows`, `total_flushed`, `dropped_rows`,
`last_error`), `cache` (`statistics_meta`: `entries/hits/misses/evictions`),
`clickhouse` (`ok`, `latency_ms`), `tables` (`rows/bytes/parts` from
`system.parts`), `settings` and `async_insert`. Passwords and secrets are never
returned; pass `"include_tables": false` or `"probe": false` to skip those
checks.

`statistics_meta` is cached in a thread-safe 8192-entry LRU attached to the
storage object: `get_from_cache_threadsafe` is memory-only (event-loop safe),
misses and `load_meta`/`get_metadata` fill the cache from executors, and the
ingest flush, `import_statistics`, unit changes, rename/delete and backfill
update or invalidate entries.

## 10. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `clickhouse-connect not installed` | HA could not install requirements (offline/HAOS) or the shim is used — install into the venv/image |
| Recorder still uses SQLite | loader ignored the overlay — check `/config/custom_components/recorder/manifest.json`, use the shim |
| `Too many parts` | enable `async_insert` (server/config), check `flush_max_rows` |
| Empty history | import did not run; check `ha.states`, `ha.states_all` |
| Logbook empty/errors | adapter is version-dependent; check column positions in `logbook/models.py` |
| Statistics not updating | job runs every 5 minutes; check `statistics_watermark` and logs |
| `Code: 81 UNKNOWN_DATABASE` | `database` in `db_url` does not match the DDL |
| `Code: 516 AUTHENTICATION_FAILED` | wrong password in `db_url`/`clickhouse.password`, or the user lacks access to the `ha` database |
| `Not enough privileges: SHOW COLUMNS` | add `GRANT SHOW COLUMNS ON ha.*` |
| `Caught blocking call ... get_from_cache_threadsafe` | stale overlay; update to the build that returns a cache miss on the event loop |
| `AttributeError: ... statistics_meta_manager` | HA 2026.12+; update the overlay with `_StatisticsMetaManager` |
| `ModuleNotFoundError: custom_components` during migration | update `scripts/import_ha_*.py` (they add the repo root to `sys.path`) |
