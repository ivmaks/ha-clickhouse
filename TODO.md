# TODO — public release

Roadmap to a public release. Items are ordered by priority; P0 blocks release.

## P0 — release blockers

### Packaging and distribution

- [x] Add GitHub remote `ivmaks/ha-clickhouse` and create release tag `v0.2.0`.
- [x] Bump `version` in both `custom_components/*/manifest.json` and `pyproject.toml`.
- [x] Add a GitHub release with the source archive.
- [x] Decide how to present the `recorder` domain override: **manual install
      only** for 0.2.0. HACS requires a single `custom_components/<domain>`
      directory, while overlay mode needs both `recorder` (override) and
      `recorder_clickhouse` (backend). Listing the repo in HACS would manage
      only the first directory and install a broken override.

### CI and compatibility

- [x] Add `hassfest` validation workflow.
- [x] Add HACS validation workflow.
- [x] Make the integration smoke test a required CI job; remove
      `continue-on-error` from the ClickHouse test.
- [x] Add real HA smoke tests for supported versions (at least 2026.11.2 and
      2026.12.0) with overlay and shim.
- [x] Test Python 3.13 and 3.14 in CI.
- [x] Enforce the full Ruff rule set from `pyproject.toml`, not only `F,E9`.
- [x] Add `ruff format --check` or an equivalent formatting gate.

### Migration safety

- [x] Make `scripts/import_ha_mysql.py` idempotent or resumable
      (checkpoints / `--resume` / safe re-run).
- [x] Add `--rollup-only` so a failure after statistics import does not require
      rerunning states/events.
- [x] Add `--dry-run` (counts, date bounds, target table checks).
- [x] Add a migration test from MySQL to ClickHouse.
- [x] Document overlap handling between MySQL and already-written CH data
      (timestamp/id cutoff, state/event/stats boundaries).
- [x] Add progress reporting and an explicit final summary for statistics and
      daily rollups.
- [x] Verify temporary grants are removed after migration:
      `READ ON MYSQL`, `CREATE TEMPORARY TABLE ON *.*`.

### Security

- [x] Add `--mysql-password-file` and `--ch-password-file`.
- [x] Set `log_queries=0` for importer requests so MySQL credentials do not
      reach `system.query_log`.
- [x] Document the remaining `system.processes` / `SHOW PROCESSLIST` exposure.
- [x] Add a migration checklist for a dedicated read-only MySQL user, password
      rotation and grant cleanup.
- [x] Document `SHOW COLUMNS ON ha.*`, `SELECT ON system.*`, `ALL ON ha.*`.
- [x] Review whether `system.query_log` access should be restricted for the
      `ha` user: backend only needs `system.parts/settings/tables/databases`;
      docs now recommend `REVOKE SELECT ON system.query_log FROM ha` (verified
      on ClickHouse 25.8).

### Documentation

- [x] Update HA/ClickHouse/Python versions and test counts.
- [x] Add `SHOW COLUMNS`, `system.*`, `MYSQL` and `CREATE TEMPORARY TABLE`
      grants.
- [x] Add migration security section.
- [x] Document 30-day raw retention and `states_5m` downsampling.
- [x] Update GitHub owner/login to `ivmaks`.
- [x] Add a compatibility matrix (HA versions × install variants × CH versions).
- [x] Add a “known issues” section for HA 2026.12 private API changes.
- [x] Clarify that backup locking is a no-op with ClickHouse.
- [x] Add an explicit non-affiliation / unsupported disclaimer.

## P1 — quality and operations

### HACS packaging

- [x] Move the `recorder` overlay outside `custom_components/` (or ship it as a
      release asset), so HACS sees exactly one integration.
- [x] Add `hacs.json` (`name`, `render_readme`, `homeassistant` minimum version)
      and `info.md`.
- [x] Add brand assets (`brand/icon.png`) and pass HACS validation.
- [x] Document the two-step HACS install: HACS installs the backend, the
      `recorder` override is copied manually.
- [x] Cache `statistics_meta` asynchronously instead of always returning a
      cache miss.
- [x] Audit every `statistics_meta_manager` call for event-loop safety.
- [x] Add schema versioning and forward migrations for `schema.sql`.
- [x] Add tests for `get_significant_states_serialized` output shape against HA.
- [x] Add tests for `_StatisticsMetaManager` and the 2026.12 adapters.
- [x] Add tests for overlay and shim installation on a real HA container.
- [x] Add backup/restore and TTL/downsampling integration tests.
- [x] Add `logbook` runtime validation on supported HA versions.
- [x] Add a health/status sensor or diagnostic endpoint for ingestion backlog,
      last flush and ClickHouse latency.
- [x] Add retention and disk-usage guidance based on real data (measured t320
      table sizes + 5-year estimate in `docs/{ru,en}/install-live.md` §9).

### Migration coverage (forward and reverse)

| Source | Forward to ClickHouse | Reverse from ClickHouse |
|---|---|---|
| MySQL | script (`scripts/import_ha_mysql.py`) | script (`scripts/export_clickhouse_sql.py --target mysql`) |
| SQLite | script (`scripts/import_ha_sqlite.py`) | script (`scripts/export_clickhouse_sqlite.py`) |
| PostgreSQL | script (`scripts/import_ha_postgres.py`) | script (`scripts/export_clickhouse_sql.py --target postgresql`) |

- [x] Add a PostgreSQL → ClickHouse importer (`scripts/import_ha_postgres.py`)
      using ClickHouse's `postgresql()` table function, with the same
      dry-run/resume/checkpoint/dedup/cutoff/rollup-only safety and unit +
      integration tests (`scripts/run_migration_postgres_test.sh`).
- [x] Turn the documented SQLite → ClickHouse path into a script and cover it
      with a test.
- [x] Add a ClickHouse → SQLite reverse export that recreates HA's stock
      recorder schema, so the stock recorder can start on the target.
- [x] Add a ClickHouse → MySQL reverse export with the same schema guarantees
      (`scripts/export_clickhouse_sql.py --target mysql`: stock HA schema 53,
      atomic SQL dump, `--dry-run`/`--overwrite`, `statistics_runs` marker).
- [x] Add a ClickHouse → PostgreSQL reverse export
      (`scripts/export_clickhouse_sql.py --target postgresql`, including
      identity-sequence synchronization after load).
- [x] Add round-trip integration tests (source → ClickHouse → source): SQLite
      (`integration_roundtrip.py`), MySQL and PostgreSQL
      (`integration_roundtrip_sql.py` via the migration test scripts) covering
      row counts, min/max timestamps, statistics boundaries, samples and
      auto-increment/identity continuation.
- [x] Keep the forward/reverse matrix above and in the docs in sync: every
      source with a forward path has a reverse path.

## P2 — community and polish

- [x] Add issue and pull-request templates.
- [x] Add `CONTRIBUTING.md`.
- [x] Add release notes template.
- [x] Add architecture diagram and compatibility table to README.
- [x] Add screenshots or a short demo (`docs/{ru,en}/demo.md` with smoke output and admin status example).
- [x] Add a security policy / private vulnerability reporting note.
- [x] Decide on a public support policy for HA upgrades.

## Definition of done

A release is public-ready when:

- [x] `hassfest`, HACS validation, unit tests and real-HA smoke tests are green.
- [x] A fresh HA 2026.12 install works through the documented path.
- [x] Migration can be safely interrupted and resumed without duplicates.
- [x] All required ClickHouse/MySQL grants are documented and least-privilege.
- [x] Public history and repository metadata use `ivmaks` only.
- [x] `CHANGELOG.md` has an `Unreleased` or release section matching the tag.
- [x] Reverse migration exists for every source with a supported forward migration.
