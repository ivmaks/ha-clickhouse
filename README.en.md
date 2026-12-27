# Home Assistant recorder on ClickHouse

A ClickHouse backend for the Home Assistant recorder. It replaces the
SQLAlchemy storage, the 13-table normalized schema and the Python statistics
worker with a columnar analytics design: `MergeTree`, `LowCardinality`, ZSTD,
`AggregatingMergeTree` and materialized reads.

Status: **experimental**. This is an independent community project, not
affiliated with, endorsed by, or supported by Home Assistant or Nabu Casa. It
overrides the core `recorder` integration and uses private APIs that can change
without notice. Read the limitations before using it.

Supported Home Assistant: **2026.11.x and 2026.12.x**. The current release is
`2026.12.0.4`: the first three components name the HA series, the fourth is the
backend release. See [`docs/en/compatibility.md`](docs/en/compatibility.md) and
[`docs/en/known-issues.md`](docs/en/known-issues.md).

| Install variant | HA 2026.11.2 | HA 2026.12.0 | HA 2026.12.2 | HA 2026.12.3 |
|---|---|---|---|---|
| Overlay (HACS/manual backend + `overlay/recorder`) | ✅ live smoke | ✅ live smoke | ✅ live smoke | ✅ live smoke |
| Shim (`scripts/install.py --apply`) | ✅ live smoke | ✅ live smoke | ✅ live smoke | ✅ live smoke |

Compatible with ClickHouse **25.8.33.6, 26.4.5.143, 26.5.7.64, 26.8.78.4 LTS,
26.10.3.7, 26.11.32.9 and 26.12.9.19** and Python **3.13, 3.14 and 3.15**
(`clickhouse-connect==1.14.0`).

## Documents

* Install in a live HA: [`docs/en/install-live.md`](docs/en/install-live.md)
* Why ClickHouse (benchmarks vs MySQL, real dump): [`docs/en/clickhouse-vs-mysql.md`](docs/en/clickhouse-vs-mysql.md)
* Statistics parity (step function): [`docs/en/statistics-parity.md`](docs/en/statistics-parity.md)
* HA compatibility and tag scheme: [`docs/en/compatibility.md`](docs/en/compatibility.md)
* Publishing and upstream chances: [`docs/en/upstream-strategy.md`](docs/en/upstream-strategy.md)
* Public release checklist: [`TODO.md`](TODO.md)
* Русская документация: [`README.md`](README.md), [`docs/ru/`](docs/ru/)

## What it does

| HA feature | Status |
|---|---|
| History (states, `lagInFrame`) | ✅ |
| Statistics / Energy (step-function job) | ✅ |
| Circular mean (`measurement_angle`) | ✅ |
| Recorder services (purge, import, adjust) | ✅ |
| Logbook | ✅ live-verified on HA 2026.11.2, 2026.12.2 and 2026.12.3 (`logbook/get_events`, `logbook/get_action_calls`) |
| Downsampling 30 days + 5y TTL | ✅ |
| `async_insert` support + startup warning | ✅ |

## Measured on a real 90-day dump (HA 2026.11.2, MySQL 8.4.6)

| Metric | MySQL | ClickHouse |
|---|---|---|
| `states` + attributes | ~4.0 GiB (with indexes) | **460 MiB** |
| History, 1 entity, 1 day | 16 ms | **4 ms** |
| History, 10 entities, 7 days | 949 ms | **14 ms** |
| Statistics, 50 ids, 30 days | 150 ms | **9 ms** |
| Statistics parity (raw month) | — | `state` 0 diffs, mean err 0.006 |

## Architecture

```mermaid
flowchart LR
  BUS[HA event bus] --> ING[BatchIngestor<br/>3 s / 1000 rows]
  ING --> S[(states)]
  S --> JOB[[statistics_job<br/>5 min step function]]
  JOB --> ST[(statistics_5m)]
  JOB --> SH[(statistics hourly)]
  S --> ALL[(states_all)]
  ALL --> READ[history_api]
  READ --> UI[History / Logbook]
```

## Installation

HACS installs the backend `custom_components/recorder_clickhouse`; copy
`overlay/recorder/` to `<config>/custom_components/recorder/` manually (two-step
install, see [`docs/en/install-live.md`](docs/en/install-live.md) §3;
Russian: [`docs/ru/install-live.md`](docs/ru/install-live.md)). The `recorder`
domain override cannot be installed by HACS because a repository can provide only
one integration.

## Health and diagnostics

The administrator websocket command `recorder_clickhouse/status` returns JSON
with schema version, ingestor backlog/flush counters (`flush_count`,
`failed_flushes`, `last_flush_ts`, `last_flush_seconds`, `last_flush_rows`,
`total_flushed`, `dropped_rows`, `last_error`), metadata LRU cache counters,
ClickHouse probe latency and table sizes (`rows/bytes/parts`), without secrets.
The `statistics_meta` cache is filled by executor paths and kept coherent by
writers, so `get_from_cache_threadsafe` never touches ClickHouse on the event
loop. See [`docs/en/install-live.md`](docs/en/install-live.md) §9.2.

## Contributing and security

See [`CONTRIBUTING.md`](CONTRIBUTING.md) and [`SECURITY.md`](SECURITY.md).

## Tests

```bash
SMOKE_MODE=shim ./scripts/run_ha_smoke.sh   # shim install smoke

python3 -m unittest discover -s tests -t .
./scripts/run_integration_test.sh   # ClickHouse 25.8 in Podman
./scripts/run_ha_smoke.sh          # live read-path smoke on official HA image
HA_IMAGE=ghcr.io/home-assistant/home-assistant:2026.11.2 ./scripts/run_ha_smoke.sh
./scripts/run_migration_test.sh         # MySQL -> ClickHouse -> MySQL round-trip
./scripts/run_migration_postgres_test.sh # PostgreSQL -> ClickHouse -> PostgreSQL round-trip
./scripts/run_migration_sqlite_test.sh   # SQLite -> ClickHouse -> SQLite round-trip
```

## Releases

Versions are `<HA_YEAR>.<HA_MONTH>.<HA_PATCH>.<RELEASE>`, for example
`2026.12.0.4` (see [`docs/en/compatibility.md`](docs/en/compatibility.md)):

```bash
python3 scripts/release.py 2026.12.0.4 --dry-run   # preview
python3 scripts/release.py 2026.12.0.4             # bump, commit, tag
git push origin main && git push origin 2026.12.0.4
```

The script requires a clean `main`, updates both `manifest.json` files and
`pyproject.toml`, adds the `CHANGELOG.md` section, then runs
`scripts/check_version.py` and the unit tests. Pushing is manual; the
`release-tag` CI job re-checks tag, version and changelog.

## License

MIT.
