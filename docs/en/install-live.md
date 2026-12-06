# Installing in a live Home Assistant

Tested with HA **2026.11.x** and ClickHouse **25.8 LTS**; the DDL is compatible
with **26.4 / 26.5** (deployed on 26.5.7.64). Both installation variants
(overlay and shim) were verified on HA 2026.11.2 + ClickHouse 25.8.33.6. The
backend needs `clickhouse-connect==1.14.0` (installed from `manifest.json`).

> This is an unofficial recorder backend. Take an HA snapshot and a backup of
> the current recorder database first. Rollback is described in §8.

## 1. Requirements

| Component | Requirement |
|---|---|
| Home Assistant | 2026.11.x (tested), Python 3.13 |
| ClickHouse | 25.8 LTS (tests), 26.4 / 26.5 (DDL-compatible; deployed on 26.5.7.64) |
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

The `ha` user needs access to `system.parts`, otherwise downsampling and old
partition drops fail with `Not enough privileges`:

```sql
GRANT SELECT ON system.parts TO ha;
```

If the user is defined in `users.d`/`users.xml`, the SQL grant will not persist
(`users_xml` is read-only) — add this to the user block instead:

```xml
<grants>
  <query>GRANT SELECT ON system.parts</query>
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

### Option A — `custom_components/recorder` overlay (primary)

HA gives priority to custom integrations with the same domain, so the overlay
takes over `recorder:`.

```bash
cd /config
git clone https://github.com/ivmaks/ha-clickhouse.git ha-clickhouse
cp -r ha-clickhouse/custom_components/recorder \
      ha-clickhouse/custom_components/recorder_clickhouse custom_components/
```

HAOS: use the Samba/SSH add-on to copy both directories into
`/config/custom_components`. HA Container: mount `/config` (already mounted) or
build an image (§4).

### Option B — shim (if the loader does not override)

```bash
python scripts/install.py                 # dry-run
python scripts/install.py --apply         # inside the HA venv/container
python scripts/install.py --uninstall --apply
```

The shim appends two lines to
`homeassistant/components/recorder/__init__.py`, creates a backup and must be
reapplied after every HA upgrade. `clickhouse-connect` is not installed
automatically in shim mode — install it into the HA venv/container first:

```bash
python -m pip install clickhouse-connect==1.14.0
```

## 4. HA Container: persist the dependency

HA installs manifest `requirements` into its venv at startup, but the container
venv is ephemeral. Build an image:

```dockerfile
FROM ghcr.io/home-assistant/home-assistant:2026.11.3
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

## 7. Migrating history (MySQL/SQLite)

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
   python scripts/import_ha_mysql.py \
     --mysql-host 127.0.0.1 --mysql-port 3307 \
     --mysql-user root --mysql-password "$MYSQL_PASSWORD" \
     --mysql-database homeassistant \
     --ch-url http://127.0.0.1:8123 \
     --ch-user ha --ch-password "$CLICKHOUSE_PASSWORD" \
     --state-chunk 2000 --chunk-size 2000000 \
     --import-ha-statistics --no-ttl
   ```
   `--import-ha-statistics` copies HA's hourly/5-minute statistics exactly.
   `--no-ttl` keeps the full history during the import.
5. Enable the overlay (§3), start HA, check the UI.

SQLite: `sqlite3` → TSV/CSV → `clickhouse-client --query "INSERT ... FORMAT TSV"`
or the `sqlite` table function; column mapping is the same.

## 8. Rollback

1. Stop HA.
2. Remove `custom_components/recorder` and `custom_components/recorder_clickhouse`.
3. Restore the previous `recorder:` configuration and database.
4. Shim: `python scripts/install.py --uninstall --apply`.
5. ClickHouse can be stopped; its data stays in the volume.

## 9. Backups and operations

* Back up CH: snapshot the `clickhouse/data` volume or
  `BACKUP TABLE ha.states TO Disk(...)`.
* HA snapshots do **not** include ClickHouse — add a separate step.
* Downsampling: raw 30 days → `states_5m`; hard TTL 5 years; job every 6 hours.
* Statistics: 5-minute/hourly/daily — 5 years; job every 5 minutes.
* Monitoring:
  ```sql
  SELECT * FROM system.mutations WHERE database='ha' AND NOT is_done;
  SELECT table, count() parts, sum(rows) FROM system.parts
  WHERE database='ha' AND active GROUP BY table;
  ```
* HA upgrade: overlay survives, shim must be reapplied.

## 10. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `clickhouse-connect not installed` | HA could not install requirements (offline/HAOS) or the shim is used — install into the venv/image |
| Recorder still uses SQLite | loader ignored the overlay — check `custom_components/recorder/manifest.json`, use the shim |
| `Too many parts` | enable `async_insert` (server/config), check `flush_max_rows` |
| Empty history | import did not run; check `ha.states`, `ha.states_all` |
| Logbook empty/errors | adapter is version-dependent; check column positions in `logbook/models.py` |
| Statistics not updating | job runs every 5 minutes; check `statistics_watermark` and logs |
| `Code: 81 UNKNOWN_DATABASE` | `database` in `db_url` does not match the DDL |
| `Code: 516 AUTHENTICATION_FAILED` | wrong password in `db_url`/`clickhouse.password`, or the user lacks access to the `ha` database |
