# Известные проблемы и заметки по версиям

Бэкенд переопределяет встроенный `recorder` Home Assistant и патчит приватные
API `recorder`/`history`/`statistics`/`logbook`. Прочитайте это перед
обновлением Home Assistant.

## Изменения приватных API в HA 2026.12

| Область | Изменение 2026.12 | Что делает бэкенд | Статус |
|---|---|---|---|
| History streaming | `history/stream` использует `history.get_significant_states_serialized`; `history/history_during_period` остаётся на compressed `get_significant_states` | Реализованы и проверены оба пути | ✅ 2026.11.2, 2026.12.0, 2026.12.2, 2026.12.3 |
| Database usage | Новая админ-команда `recorder/database_usage` и модуль `recorder.database_usage` | Адаптер `database_usage_api.py` отдаёт размеры/счётчики таблиц ClickHouse; на HA < 2026.12 команда пропускается | ✅ live smoke 2026.12.x |
| `recorder/info` | Ждёт `RecorderData.db_connected` перед ответом | `ClickHouseRecorder` резолвит future, когда ClickHouse готов | ✅ live |
| Метаданные статистики | `_StatisticsMetaManager.get_from_cache_threadsafe` вызывается в event loop; `get_many` принимает позиционный `statistic_ids` | Thread-safe LRU-кэш (в event loop только память), позиционно совместимые сигнатуры, кэш обновляется executor'ами и писателями | ✅ unit + live smoke |
| Logbook | `EventProcessor.get_events` ожидает 12 колонок в порядке `logbook/models.py` | `logbook_api.py` отдаёт тот же layout; `logbook/get_events` и `logbook/get_action_calls` проверены live | ✅ 2026.11.2/2026.12.x |
| Настройка recorder | Загружается custom-интеграция `recorder` вместо встроенной | `overlay/recorder` + backend; HACS ставит backend, overlay копируется вручную | ✅ HACS validation пройдена |

Если будущий релиз HA изменит один из этих приватных API, ожидайте ошибку в
логе и прогоните `./scripts/run_ha_smoke.sh` (overlay) и
`SMOKE_MODE=shim ./scripts/run_ha_smoke.sh` перед созданием issue.

## Известные ограничения

* **Layout строк Logbook зависит от версии HA.** Адаптер опирается на позиции
  колонок в `logbook/models.py`. После каждого апгрейда HA прогоняйте smoke;
  SQLAlchemy-`filters` не применяются (include/exclude применяется при записи).
* **`update_statistics_issues` — no-op**, `validate_statistics` не находит
  проблем: штатной реализации нужна SQLAlchemy-сессия. Команды
  редактирования/импорта статистики реализованы, валидация issues — нет.
* **`last_reported_ts` и `old_state_id` не хранятся.** Обратный экспорт в
  SQLite/MySQL/PostgreSQL их не восстанавливает (`NULL`).
* **Обратный экспорт** поддерживает SQLite (`export_clickhouse_sqlite.py`) и
  SQL-дампы для MySQL/PostgreSQL (`export_clickhouse_sql.py --target
  mysql|postgresql`), схема HA версии 53 (HA 2026.11/2026.12). Дамп грузится в
  новую пустую БД; `sum`/`last_reset_ts` для `has_sum` и круговая средняя
  восстанавливаются приближённо (по дельтам состояний и
  `sin_state`/`cos_state`). Для реального отката всё равно делайте
  бэкап/снапшот ClickHouse до апгрейда.
* **Штатный backup HA не включает данные ClickHouse.** Backup-интеграция
  вызывает `lock_database()`/`unlock_database()` — для ClickHouse это
  намеренные no-op (монопольная блокировка не нужна). Бэкапьте ClickHouse
  отдельно (снапшот тома или `BACKUP`); см. `docs/ru/install-live.md` §8–§9.
* **At-least-once запись.** Ретрай после неоднозначного таймаута может
  продублировать строки; история схлопывает одинаковые `(state, lu)`, а
  дублированные сэмплы статистики слабо влияют на веса.
* **Кэш `statistics_meta`** живёт в процессе recorder: второй процесс HA или
  внешняя SQL-миграция не увидят изменений до рестарта/refresh. Останавливайте
  HA на время импорта из MySQL/SQLite.
* **5-минутная статистика и прореживание.** Сырые `states` старше 30 дней
  сворачиваются в `states_5m` и удаляются; TTL 5 лет. `states_5m` использует
  `ReplacingMergeTree`: повторная вставка тех же `(entity_id, last_updated_ts)`
  схлопывается при merge, а миграция схемы v2 пересобирает таблицу и удаляет
  уже накопленные дубли. Job прореживания инкрементальный: обрабатывает только
  завершённые 5-минутные бакеты после watermark `states_5m` в
  `statistics_watermark`, поэтому повторные запуски не плодят дубли и не
  перечитывают старые бакеты. Watermark statistics job — там же; после долгого
  простоя при необходимости запустите `scripts/backfill_statistics.py` (или
  `--rollup-only` у импортёра).
* **Дрейф приватных API.** Это экспериментальный community-проект, не связанный
  с Home Assistant / Nabu Casa и не поддерживаемый ими. Сначала пробуйте на
  копии данных.
