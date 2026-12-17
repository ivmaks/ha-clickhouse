# Short demo

A one-command read-path demo without manual UI setup: it starts ClickHouse 25.8
and an official HA 2026.12.2 image, applies the overlay (or shim), creates test
entities and queries the same websocket APIs the frontend uses.

```bash
./scripts/run_ha_smoke.sh
# shim variant: SMOKE_MODE=shim ./scripts/run_ha_smoke.sh
```

Excerpt from a real run:

```text
ok   entities: input_boolean, input_number, template sensor
ok   history_during_period: 3 states
ok   history_stream: 3 states
ok   logbook_get_events: 3 entries
ok   logbook_state_changes: 3 entries: off, on, off
ok   logbook_action_calls: 4 calls
ok   recorder_info: {"backlog": 0, "recording": true, "thread_running": true}
ok   recorder_clickhouse_status: {"schema": 2, "flush_count": 1, "backlog": 0, "tables": 5}
ok   recorder_clickhouse_status_no_secrets
ok   list_statistic_ids: 1 statistics
ok   statistics_during_period[5minute]: 1 rows, last mean=24.11
ok   statistics_during_period[hour]: 1 rows, last mean=24.11
ok   database_usage: 7 tables, 17410 bytes
read-path smoke OK
```

Admin status is available over websocket:

```json
{"id": 1, "type": "recorder_clickhouse/status"}
```

It returns JSON without secrets: schema version, `ingestor` (`backlog`,
`flush_count`, `last_flush_ts`, `last_flush_rows`, errors), `statistics_meta`
cache hit-rate, ClickHouse latency and table sizes (`rows/bytes/parts`).

Migration/cleanup checks:

```bash
./scripts/run_migration_test.sh           # MySQL -> CH -> SQL dump -> MySQL
./scripts/run_migration_postgres_test.sh  # PostgreSQL -> CH -> SQL dump -> PostgreSQL
./scripts/run_migration_sqlite_test.sh    # SQLite -> CH -> SQLite round-trip
./scripts/run_integration_test.sh         # DDL, history, statistics, purge, TTL
```

Each script prints per-check `ok`/`FAIL` lines and a final marker (`MIGRATION
OK`, `POSTGRES MIGRATION OK`, `ROUNDTRIP OK`, `INTEGRATION OK`).
