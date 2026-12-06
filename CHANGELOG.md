# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/).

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
* Tests: 62 unit tests and a Podman integration test against ClickHouse 25.8/26.4.

### Known limitations

* Logbook runtime validation on a live HA is pending.
* `update_statistics_issues` is a no-op (requires a SQLAlchemy session).
* Experiments with private HA APIs; re-run tests after HA upgrades.
