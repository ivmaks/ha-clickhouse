# Known issues and version notes

This backend overrides Home Assistant's built-in `recorder` and patches private
recorder/history/statistics/logbook APIs. Read this before upgrading Home
Assistant.

## Home Assistant 2026.12 private API changes

| Area | 2026.12 change | What the backend does | Status |
|---|---|---|---|
| History streaming | `history/stream` uses `history.get_significant_states_serialized`; `history/history_during_period` still uses compressed `get_significant_states` | Both paths are implemented and checked live | ✅ verified on 2026.11.2, 2026.12.0, 2026.12.2, 2026.12.3 |
| Database usage | New admin command `recorder/database_usage` and module `recorder.database_usage` | `database_usage_api.py` adapter reports ClickHouse table sizes/counts; command is skipped on HA < 2026.12 | ✅ verified live on 2026.12.x |
| `recorder/info` | Waits on `RecorderData.db_connected` before answering | `ClickHouseRecorder` resolves the future when ClickHouse is ready | ✅ verified live |
| Statistics metadata | `_StatisticsMetaManager.get_from_cache_threadsafe` is called on the event loop; `get_many` accepts positional `statistic_ids` | Thread-safe LRU cache (memory-only on the event loop), positionally compatible manager signatures, cache filled/updated by executors and writers | ✅ unit + live smoke |
| Logbook | `EventProcessor.get_events` expects 12-column rows in `logbook/models.py` order | `logbook_api.py` emits the same row layout; `logbook/get_events` and `logbook/get_action_calls` are verified live | ✅ 2026.11.2/2026.12.x |
| Recorder setup | Custom integration `recorder` overlay is resolved instead of core `recorder` | `overlay/recorder` + backend; HACS installs the backend and the overlay is copied manually | ✅ HACS packaging validated |

If a future HA release changes one of these private APIs, expect an error in
the log and run `./scripts/run_ha_smoke.sh` (overlay) and `SMOKE_MODE=shim
./scripts/run_ha_smoke.sh` before reporting an issue.

## Known limitations

* **Logbook row layout is version-sensitive.** The adapter depends on the
  column positions in HA's `logbook/models.py`. Run the live smoke test after
  every HA upgrade; SQLAlchemy `filters` are not applied (include/exclude is
  applied at ingest time).
* **`update_statistics_issues` is a no-op** and `validate_statistics` reports no
  issues: the stock implementation needs a SQLAlchemy session. Statistics
  editing/import commands are implemented, but issue validation is not.
* **`last_reported_ts` and `old_state_id` are not stored.** Reverse export to
  SQLite/MySQL/PostgreSQL cannot restore them; `last_reported_ts` is `NULL` and
  `old_state_id` is `NULL` in exported databases.
* **Reverse export** supports SQLite (`export_clickhouse_sqlite.py`) and SQL
  dumps for MySQL/PostgreSQL (`export_clickhouse_sql.py --target
  mysql|postgresql`), stock HA schema version 53 (HA 2026.11/2026.12). Load
  the dump into a fresh empty database; `sum`/`last_reset_ts` for `has_sum`
  statistics and circular means are reconstructed approximately from state
  deltas and `sin_state`/`cos_state`. For a real rollback, take a ClickHouse
  backup/snapshot before upgrading.
* **Native HA backups do not include ClickHouse data.** The backup integration
  calls `lock_database()`/`unlock_database()`, which are intentionally no-ops
  for ClickHouse (no exclusive lock is needed). Back up ClickHouse separately
  (volume snapshot or `BACKUP`); see `docs/en/install-live.md` §8–§9.
* **At-least-once ingestion.** A retry after an ambiguous network timeout can
  duplicate rows; history collapses equal `(state, lu)` entries, and duplicated
  statistics samples only slightly affect weighting.
* **`statistics_meta` cache** is in-process per recorder instance; a second HA
  process or external SQL migration will not see updates until restart/refresh.
  Stop HA while importing from MySQL/SQLite.
* **5-minute statistics and downsampling.** Raw `states` older than 30 days are
  aggregated into `states_5m` and dropped; TTL is 5 years. `states_5m` uses
  `ReplacingMergeTree`: re-inserting the same `(entity_id, last_updated_ts)`
  key collapses during merge, and schema migration v2 rebuilds the table to
  remove duplicates already accumulated. Downsampling is incremental: it only
  processes complete 5-minute buckets after the `states_5m` watermark in
  `statistics_watermark`, so repeat runs do not duplicate rows or re-read old
  buckets. The statistics job watermark lives there too; after a long downtime
  run `scripts/backfill_statistics.py` (or `--rollup-only` for the importer) if
  needed.
* **Unsupported API drift.** This is an experimental community project, not
  affiliated with, endorsed by, or supported by Home Assistant or Nabu Casa.
  Use at your own risk on a copy of your data first.
