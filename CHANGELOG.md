# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/). Versions follow
HA-style CalVer with a backend counter — `<HA_YEAR>.<HA_MONTH>.<HA_PATCH>.<RELEASE>`,
for example `2026.12.0.1` targets the HA 2026.12 series. See
[`docs/en/compatibility.md`](docs/en/compatibility.md) and
[`docs/ru/compatibility.md`](docs/ru/compatibility.md).

## [Unreleased]

## [2026.12.0.4] - 2026-12-28

### Changed

* Compatibility matrix now covers ClickHouse **26.12.9.19**, **26.8.78.4 LTS**
  and **26.11.32.9**; install guides updated accordingly.
* `hacs.json` requires Home Assistant **2026.11.2**, matching the verified
  minimum.

### Fixed

* README release and manifest-version references no longer lag behind the
  actual manifests.

## [2026.12.0.3] - 2026-12-20

### Added

* Live shim smoke coverage: `SMOKE_MODE=shim ./scripts/run_ha_smoke.sh` runs
  the full read-path smoke without the overlay on 2026.11.2, 2026.12.0,
  2026.12.2 and 2026.12.3; the CI `ha-smoke` matrix now covers overlay + shim
  × 4 HA versions.
* HACS validation workflow (`hacs/action`, `category: integration`), verified
  locally against the published repository; GitHub topics `hacs` and
  `integration`.
* Release-tail docs: `docs/{en,ru}/known-issues.md`, `CONTRIBUTING.md`,
  `SECURITY.md`, issue/feature templates, PR template and
  `docs/release-notes-template.md`; install-variant compatibility matrix.
* Backup platform unit tests (`tests/test_backup.py`) for pre/post backup lock
  hooks and explicit no-op backup-lock documentation.
* HACS packaging: `custom_components/` now contains only the backend
  `recorder_clickhouse`; the `recorder` domain override moved to
  `overlay/recorder/` and is installed manually (documented two-step HACS
  install). Added `hacs.json`, `info.md`, brand icons (`brand/icon.png`,
  `icon@2x.png` and inside the integration), and the HACS validation workflow.
* ClickHouse → stock HA SQLite reverse exporter
  `scripts/export_clickhouse_sqlite.py` (HA schema version 53): streams
  states/attributes/meta, events/types/data, statistics metadata and
  hour/5-minute materialized statistics; reconstructs cumulative `sum`/reset
  timestamps, circular means and `statistics_runs`, writes atomically with
  `--overwrite` protection and `--dry-run`, and was verified to boot the stock
  HA recorder.
* SQLite round-trip integration test (`tests/integration_roundtrip.py`,
  `ROUNDTRIP OK`) and exporter helper unit tests; `run_migration_sqlite_test.sh`
  runs both SQLite import and round-trip tests.
* SQLite → ClickHouse importer `scripts/import_ha_sqlite.py`: reads HA
  `home-assistant_v2.db` read-only through stdlib `sqlite3`, writes TSV batches
  over ClickHouse HTTP, and supports `--dry-run`, `--resume` with idempotent
  dedup-token chunks, overlap cutoffs, `--import-ha-statistics`, `--rollup-only`,
  `--schema-only`, `--skip-states/--skip-events` and JSON progress summaries.
* SQLite migration integration test (`scripts/run_migration_sqlite_test.sh`,
  `tests/integration_migration_sqlite.py`) and helper unit tests; required CI
  job `migration-sqlite`.
* Observability: `recorder_clickhouse/status` admin websocket command
  (sanitized config, schema version, ingestor backlog/flush/error counters,
  metadata cache stats, ClickHouse latency and table rows/bytes/parts) plus
  `BatchIngestor.status()` metrics.
* Thread-safe LRU cache for `statistics_meta` (8192 entries) shared by
  `get_from_cache_threadsafe` (memory only, event-loop safe), `get_metadata` and
  the write paths (ingest flush, import, unit change, rename/delete, backfill);
  `_StatisticsMetaManager` now matches the HA 2026.12 positional signatures.
* Tests for the cache, status payload, ingest metrics and metadata manager;
  live smoke checks `recorder_clickhouse/status` on supported HA images.
* Schema versioning: `schema_version` table, `migrations.py` with ordered
  forward migrations, automatic upgrade of legacy unversioned databases
  (including the historical `mean_type`/`sin_state`/`cos_state` columns),
  `initialized at vN` / `upgraded vN -> vM` logs and downgrade protection via
  `SchemaVersionError`.
* Safe MySQL migration in `scripts/import_ha_mysql.py`:
  `--dry-run` (source counts/bounds, target state, checkpoints, blocking
  errors), `--resume` with the `import_checkpoint` table and deterministic
  `insert_deduplication_token` chunks (ClickHouse
  `non_replicated_deduplication_window=10000` makes chunk replay idempotent),
  `--rollup-only` for missing `statistics_daily` days, overlap cutoffs
  `--states-before`/`--events-before`/`--statistics-before`, per-chunk /
  per-table / per-day progress and a final JSON summary. A non-empty target is
  refused unless `--resume` or cutoffs are passed.
* End-to-end MySQL 8.4 -> ClickHouse migration test
  (`scripts/run_migration_test.sh` + `tests/integration_migration.py`) covering
  dry-run, full import, chunk replay after a simulated crash, rollup-only and
  overlap cutoffs; CI job `migration`.
* Unit tests for importer helpers (`tests/test_import_ha_mysql.py`).
* PostgreSQL → ClickHouse importer `scripts/import_ha_postgres.py` using
  ClickHouse's `postgresql()` table function: same safety features as the MySQL
  importer (`--dry-run`, `--resume`/`import_checkpoint`, deterministic dedup
  tokens, overlap cutoffs, `--rollup-only`, password files, `log_queries=0`),
  converts PostgreSQL `BYTEA` context ids to HA hex, preserves
  `statistics_meta.mean_type`, and passes a real PostgreSQL 16 +
  ClickHouse 25.8 end-to-end migration test
  (`scripts/run_migration_postgres_test.sh`, `POSTGRES MIGRATION OK`) plus unit
  tests.
* Short demo docs (`docs/{ru,en}/demo.md`) with the one-command smoke run,
  admin websocket status example and migration/round-trip test commands.
* ClickHouse → MySQL/PostgreSQL reverse exports
  (`scripts/export_clickhouse_sql.py --target mysql|postgresql`) producing
  atomic stock-HA schema-53 SQL dumps with generated DDL files
  (`scripts/ha_mysql_schema.sql`, `scripts/ha_postgresql_schema.sql`),
  `--dry-run`/`--overwrite` protection and PostgreSQL identity-sequence
  synchronization. MySQL/PostgreSQL importers also preserve
  `statistics_meta.mean_type` and circular `sin_state`/`cos_state` aggregates
  for HA statistics imports.
* Round-trip integration checks for MySQL and PostgreSQL
  (`tests/integration_roundtrip_sql.py`, `ROUNDTRIP SQL OK`) wired into the
  migration test scripts: source → ClickHouse → stock SQL dump → fresh target
  DB, comparing counts, timestamp bounds, normalized states/events,
  statistics metadata and hourly/5m rows.

### Fixed

* Downsampling is now incremental: `run_downsample` processes only complete
  5-minute buckets after the `states_5m` watermark stored in
  `statistics_watermark`, aligns the cutoff to a 5-minute boundary and drops
  raw partitions only below that boundary. Repeat runs are no-ops on
  `states_5m`; this fixes the every-6-hours re-insert loop that accumulated
  11.3M duplicate rows (32x on November) on t320.
* `ha.states_5m` now uses `ReplacingMergeTree`; schema migration v2 rebuilds
  existing tables through an atomic `EXCHANGE TABLES`, keeping the latest row
  per `(entity_id, 5-minute bucket)` and collapsing exact duplicate rows.
  Schema version is now `2`; fresh and upgraded databases converge through
  the same idempotent migration.
* Re-running or resuming the MySQL importer no longer duplicates
  states/events/statistics, and the daily rollup skips days that already exist
  in `statistics_daily`.

### Changed

* Verified live compatibility with Home Assistant **2026.12.3** (overlay and shim smoke: History, Logbook, statistics, `recorder/database_usage`, `recorder_clickhouse/status`; `check_ha_compat.py` passes). The CI `ha-smoke` matrix and default `run_ha_smoke.sh` image now include/use 2026.12.3.
* Security hardening: docs now recommend revoking `SELECT ON system.query_log`
  (and `query_thread_log`) from the `ha` user; the backend only needs
  `system.parts`, `system.settings`, `system.tables` and `system.databases`.
  Retention/disk-usage guidance updated with measured t320 table sizes and
  5-year estimates (~5.5–6 GiB, dominated by `statistics_5m`).
* Migration docs (RU/EN) now describe checkpoints/resume, overlap cutoff
  boundaries, `--rollup-only` and `SHOW GRANTS`/`REVOKE` cleanup verification.
* README/docs updated for the new overlay location (`overlay/recorder/`),
  two-step HACS install, compatibility/install-variant matrix, explicit
  non-affiliation disclaimer and known issues.
* CI enforces the full Ruff rule set from `pyproject.toml` and
  `ruff format --check`, runs the hassfest validation workflow and covers
  HA 2026.12.0 in the smoke matrix. The ClickHouse integration, live HA smoke
  and MySQL migration jobs are required checks after passing on GitHub-hosted
  runners.
* Schema versioning and migration behavior are documented in the live install
  guide (RU/EN).

## [2026.12.0.2] - 2026-12-17

### Added

* Live read-path smoke harness: `scripts/run_ha_smoke.sh` + `scripts/smoke_ha_read.py`.
  Runs an official HA image with the overlay and ClickHouse, then checks
  `history/history_during_period`, `history/stream` (serialized path),
  `logbook/get_events`, `logbook/get_action_calls`, `recorder/list_statistic_ids`,
  `recorder/statistics_during_period` (5minute/hour), `recorder/info` and
  `recorder/database_usage` (HA >= 2026.12). CI runs it on 2026.11.2 and 2026.12.2.

### Fixed

* `install._rebind()` now keeps strong references to replaced functions and
  compares by identity: storing only `id(old)` allowed Python to recycle an id
  for a newly defined function and rebind an unrelated attribute, which broke
  shim mode when `logbook.helpers.async_determine_event_types` was loaded after
  install.
* `Recorder.async_add_executor_job` is a regular method returning a Future, as in
  stock HA; fixes `AttributeError: 'coroutine' object has no attribute
  'add_done_callback'` in `recorder/database_usage`.
* `states_manager.oldest_ts` no longer queries ClickHouse on the event loop and no
  longer caches `None`: HA's `has_states_before` reads it synchronously, so History
  now returns states immediately after the first ingest flush.
* The ClickHouse integration test uses a rolling `T0` instead of a fixed date,
  so its fixtures stay inside the 2-day `backfill_statistics_meta()` window and
  the test no longer fails when run later.

### Changed

* CI runs unit tests on Python 3.13, 3.14 and 3.15.
* Compatibility docs and requirements cover verified ClickHouse 26.8 LTS /
  26.11 and Python 3.14 / 3.15.

## [2026.12.0.1] - 2026-12-11

First release under the HA-aligned CalVer scheme: the first three components
name the HA series, the fourth is the backend release.

### Added

* `history.get_significant_states_serialized` for the streaming History
  websocket introduced in HA 2026.12.
* `recorder/database_usage` adapter (`database_usage_api.py`) and websocket
  registration: reports ClickHouse table sizes and per-entity/statistic row
  counts with HA's payload shape.
* `scripts/check_ha_compat.py` API probe for official HA images,
  `scripts/check_version.py` consistency check and `scripts/release.py`.
* Compatibility matrix and version scheme: `docs/{en,ru}/compatibility.md`.

### Fixed

* `Recorder` attributes required by HA 2026.12: `async_db_connected`,
  `migration_in_progress`, `migration_is_live`.
* Attribute JSON test no longer depends on `ensure_ascii` (HA vs stdlib).

## [0.2.0] - 2026-12-07

### Added

* HA 2026.12 compatibility: `get_significant_states_serialized` history path
  and `_StatisticsMetaManager` for `async_list_statistic_ids`.
* Overlay backup platform (`custom_components/recorder/backup.py`) and the
  stock `services.yaml`, so backups and recorder services work on HA 2026.12.
* Migration security: `--mysql-password-file`, `--ch-password-file`, and
  `log_queries=0` for importer requests so MySQL credentials do not reach
  `system.query_log`.
* `scripts/import_ha_mysql.py` now adds the repository root to `sys.path`, so
  the daily statistics rollup works when launched as a script.

### Fixed

* `clickhouse-connect` without the optional `lz4` package now falls back to
  gzip instead of failing on the official HA image.
* Dedicated executor accepts `**kwargs` (`keep_days` on startup retention).
* Overlay include/exclude defaults (`entity_globs`, `entities`) no longer raise
  `KeyError`.
* Shim mode sets the config directory on `sys.path`, extends the stock recorder
  config schema for `clickhouse:`, forwards the raw config, and initializes
  `DATA_STORAGE`.
* HA 2026.12 no longer emits blocking-call errors from
  `get_from_cache_threadsafe`.
* `recorder/info` now resolves `RecorderData.db_connected` once ClickHouse is
  connected, so the frontend launch screen disappears; compatibility
  attributes (`migration_*`, `is_running`, `max_backlog`) were added.
* Statistics `change`/`sum` now carry `previous_last` even when imported
  statistics rows have `first/min = NULL`; this restores historical
  statistics-graph `change` bars after a MySQL migration.
* Statistics `day`/`week`/`month`/`year` periods are now reduced from the
  hourly table instead of the pre-computed `statistics_daily` rollup, matching
  Home Assistant. The current (incomplete) day is included, so `period: day`
  charts no longer stop at yesterday.

### Changed

* GitHub owner/login references are `ivmaks`; repository URLs and codeowners
  were updated, and the initial commit was rewritten.

### Tests

* 64 unit tests; manual end-to-end overlay/shim tests on HA 2026.11.2 and
  HA 2026.12.0 with ClickHouse 25.8.

## [0.1.0] - 2026-12-02

### Added

* ClickHouse recorder backend: `states`, `events`, `states_5m`, `states_all`
  (`Merge`), `statistics_5m`, `statistics`, `statistics_daily`,
  `statistics_meta`, `statistics_import`, `statistics_adjustments`.
* Batch ingestor with backpressure and delta-encoded `last_changed_ts`.
* Step-function statistics job (5 minutes) with carry-in, hourly/daily rollups,
  circular means and watermarks.
* History reads over `states_all` with `lagInFrame` and start-time state.
* Downsampling of raw states after 30 days, hard TTL 5 years.
* MySQL/SQLite migration scripts, HA statistics import, bulk daily backfill.
* Overlay (`custom_components/recorder`) and shim installer (`scripts/install.py`).
* `async_insert` support with a one-time startup warning.
* HA compatibility shims (`entity_filter`, `db_url`, `states_manager.oldest_ts`,
  backup lock, recorder platforms, statistics validation).
* Logbook adapter replacing `EventProcessor.get_events`.
* Documentation (RU/EN): install, benchmarks vs MySQL, statistics parity,
  upstream strategy.
* Tests: 62 unit tests (v0.1.0) and a Podman integration test against ClickHouse 25.8/26.4.

### Known limitations

* Logbook runtime validation on a live HA is pending.
* `update_statistics_issues` is a no-op (requires a SQLAlchemy session).
* Experiments with private HA APIs; re-run tests after HA upgrades.
