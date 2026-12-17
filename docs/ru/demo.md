# Короткое демо

Быстрая проверка read-path собранного backend'а без ручной настройки UI — один
скрипт поднимает ClickHouse 25.8 и официальный образ HA 2026.12.2, включает
overlay (или shim), создаёт тестовые сущности и опрашивает те же websocket API,
что использует фронтенд HA.

```bash
./scripts/run_ha_smoke.sh
# shim-вариант: SMOKE_MODE=shim ./scripts/run_ha_smoke.sh
```

Фрагмент реального вывода:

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

Административный статус доступен в websocket:

```json
{"id": 1, "type": "recorder_clickhouse/status"}
```

Скрипт возвращает JSON без секретов: версию схемы, `ingestor` (`backlog`,
`flush_count`, `last_flush_ts`, `last_flush_rows`, ошибки), hit-rate кэша
`statistics_meta`, latency ClickHouse и размеры таблиц (`rows/bytes/parts`).

Проверка миграций и очистки:

```bash
./scripts/run_migration_test.sh           # MySQL -> CH -> SQL dump -> MySQL
./scripts/run_migration_postgres_test.sh  # PostgreSQL -> CH -> SQL dump -> PostgreSQL
./scripts/run_migration_sqlite_test.sh    # SQLite -> CH -> SQLite round-trip
./scripts/run_integration_test.sh         # DDL, history, statistics, purge, TTL
```

Каждый скрипт печатает `ok`/`FAIL` по проверкам и итоговый маркер (`MIGRATION
OK`, `POSTGRES MIGRATION OK`, `ROUNDTRIP OK`, `INTEGRATION OK`).
