# Home Assistant recorder на ClickHouse

Замена подсистемы хранения истории HA (`homeassistant.components.recorder`) на нативную
работу с ClickHouse: без SQLAlchemy, без 13-табличной нормализованной схемы, без фонового
воркера статистики.

> **Экспериментальный community-проект.** Не связан с Home Assistant / Nabu Casa и не
> поддерживается ими; переопределяет встроенный `recorder` и использует приватные API,
> которые могут меняться без предупреждения. Сначала пробуйте на копии данных.

Документы:

* установка в живой HA — [`docs/ru/install-live.md`](docs/ru/install-live.md);
* обоснование и сравнение с MySQL — [`docs/ru/clickhouse-vs-mysql.md`](docs/ru/clickhouse-vs-mysql.md);
* parity статистики — [`docs/ru/statistics-parity.md`](docs/ru/statistics-parity.md);
* совместимость с версиями HA, варианты установки и схема тегов — [`docs/ru/compatibility.md`](docs/ru/compatibility.md);
* известные проблемы и заметки по HA 2026.12 — [`docs/ru/known-issues.md`](docs/ru/known-issues.md);
* короткое демо — [`docs/ru/demo.md`](docs/ru/demo.md);
* публикация и шансы upstream — [`docs/ru/upstream-strategy.md`](docs/ru/upstream-strategy.md).
* план до публичного релиза — [`TODO.md`](TODO.md), [`CONTRIBUTING.md`](CONTRIBUTING.md), [`SECURITY.md`](SECURITY.md).

Проверено на:

* Home Assistant **2026.12.3** (полный старт в официальном образе), **2026.12.2**, **2026.12.0**, **2026.11.2** и **2026.11.3** (совместимость по приватным API);
* ClickHouse **25.8.33.6 / 26.4.5.143 / 26.5.7.64 / 26.8.78.4 LTS / 26.10.3.7 / 26.11.32.9 / 26.12.9.19**;
* Python **3.13 / 3.14 / 3.15**, `clickhouse-connect==1.14.0`.

Текущий релиз: `2026.12.0.4` — первые три части означают серию HA, четвёртая — номер
релиза бэкенда (см. [`docs/ru/compatibility.md`](docs/ru/compatibility.md)).

## 1. Что заменено

| Было (SQLAlchemy / MySQL / PG / SQLite)             | Стало (ClickHouse)                                                        |
| --------------------------------------------------- | ------------------------------------------------------------------------- |
| `states`, `states_meta`, `state_attributes`         | `ha.states` (`entity_id LowCardinality`, JSON атрибутов строкой, ZSTD)    |
| `events`, `event_types`, `event_data`               | `ha.events` (`event_type LowCardinality`, JSON строкой, ZSTD)             |
| `old_state_id`, `state_id` (AUTOINCREMENT)          | нет; предыдущее состояние считается `lagInFrame()` при чтении             |
| `statistics`, `statistics_short_term`, `statistics_runs` | `ha.statistics` (hour) + `ha.statistics_5m` (5m) + `ha.statistics_daily` (`AggregatingMergeTree`) |
| воркер `statistics.py` (5 мин / час)                | SQL job `statistics_job.py` (5m → hourly → daily), без MV и Python-воркера |
| `recorder_runs`, `schema_changes`                   | нет; версии схемы пишутся в `ha.schema_version`                            |
| построчный `DELETE` в purge                         | `TTL` + `ALTER TABLE ... DROP PARTITION`                                  |
| ORM-сессии, `session_scope()`                       | `clickhouse-connect` (HTTP/LZ4), thread-local клиент на воркер             |

## 2. Архитектура

```mermaid
flowchart LR
  subgraph HA[Home Assistant]
    BUS[Event bus<br/>MATCH_ALL] --> ING[BatchIngestor<br/>flush: 3 c / 1000 строк]
    WS[history / statistics / energy<br/>websocket API] --> READ[history_api<br/>statistics_api]
    SVC[recorder services<br/>purge / get_statistics] --> READ
  end

  ING -->|INSERT batch, LZ4| CH

  subgraph CH[ClickHouse]
    S[(states<br/>MergeTree)] -.->|downsample every 6 h, raw older 30 days| S5[(states_5m<br/>ReplacingMergeTree)]
    S --> ALL[(states_all<br/>Merge)]
    S5 --> ALL
    ALL --> JOB[[statistics_job<br/>5 min / hour / day]]
    JOB --> ST[(statistics_5m)]
    JOB --> SH[(statistics<br/>hourly)]
    JOB --> SD[(statistics_daily)]
    META[(statistics_meta<br/>ReplacingMergeTree)]
    IMP[(statistics_import<br/>ReplacingMergeTree)]
    ADJ[(statistics_adjustments)]
  end

  READ --> ALL
  READ --> ST
  READ --> SH
  READ --> SD
  READ --> META
  READ --> IMP
  READ --> ADJ
```

Ключевые решения:

* **Один INSERT на батч** (2–5 секунд или 500–1000 строк) — защита от `Too many parts`.
* **`state_num Nullable(Float64)`** заполняется при записи (`on/off` → `1.0/0.0`,
  `unknown/unavailable` → `NULL`), поэтому SQL job не парсит строки на лету.
* **`statistics_meta` остаётся**: это не таблица дедупликации, а конфигурация статистики
  (unit, `has_mean`/`has_sum`, name) без которой не работают карточка статистики и Energy.
* **TTL вместо DELETE**: `ALTER TABLE ... MODIFY TTL` применяется из `purge_keep_days` при старте,
  а сервис `recorder.purge` мгновенно сносит целые месячные партиции.
* **Чтение — sync в отдельном пуле** (4 потока): аналитические запросы не голодают общий
  executor HA. `Recorder.async_add_executor_job` перенаправлен в этот пул.

## 3. DDL

Полный скрипт: [`custom_components/recorder_clickhouse/schema.sql`](custom_components/recorder_clickhouse/schema.sql);
его применяет `ClickHouseStorage.ensure_schema()` при старте.

Что важно в схеме:

| Объект                      | Движок               | Ключ сортировки / партиции                    |
| --------------------------- | -------------------- | --------------------------------------------- |
| `ha.states`                 | `MergeTree`          | `ORDER BY (entity_id, last_updated_ts)`       |
| `ha.states_5m`              | `ReplacingMergeTree` | 1 строка на entity/5 минут (дубли схлопываются) |
| `ha.states_all`             | `Merge` (states + states_5m) | через него читает History |
| `ha.events`                 | `MergeTree`          | `ORDER BY (event_type, time_fired_ts)`        |
| `ha.statistics`             | `AggregatingMergeTree` | `ORDER BY (entity_id, hour)`                |
| `ha.statistics_5m`          | `AggregatingMergeTree` | `ORDER BY (entity_id, bucket)` (5 минут)    |
| `ha.statistics_daily`       | `AggregatingMergeTree` | `ORDER BY (entity_id, day)` (суточный агрегат) |
| `ha.statistics_meta`        | `ReplacingMergeTree` | `ORDER BY statistic_id`                       |
| `ha.statistics_import`      | `ReplacingMergeTree` | `ORDER BY (statistic_id, start)`              |
| `ha.statistics_adjustments` | `ReplacingMergeTree` | `ORDER BY (statistic_id, start, id)`          |

Таблицы `statistics_5m`/`statistics`/`statistics_daily` хранят AggregateFunction-состояния
(`minState/maxState/avgState/sumState/countState/argMinState/argMaxState`), но заполняются
не MV, а SQL-джобом `statistics_job.py`: 5-минутные бакеты строятся из `states_all`,
часовые — из `statistics_5m`, суточные — из `statistics` (`rollup_day`). Чтение 5-минутного
и часового ряда идёт через `*Merge`; периоды day/week/month/year агрегируются на чтении
из часовой таблицы (чтобы включать неполный текущий день), а `statistics_daily`
поддерживается job'ом/импортерами как долгосрочный суточный агрегат.

## 4. Установка

Пошаговая инструкция: [`docs/ru/install-live.md`](docs/ru/install-live.md)
(English: [`docs/en/install-live.md`](docs/en/install-live.md)). HACS ставит backend
`recorder_clickhouse`; overlay `recorder` копируется из `overlay/recorder/` вручную (§3).

## 5. Изменения в manifest.json

| Файл                                          | Ключ               | Значение                                  | Зачем |
| --------------------------------------------- | ------------------ | ----------------------------------------- | ----- |
| `overlay/recorder/manifest.json`               | `domain`           | `recorder`                                | переопределение встроенной интеграции |
|                                               | `version`          | `2026.12.0.4`                             | обязательно для custom-интеграций, см. [`docs/ru/compatibility.md`](docs/ru/compatibility.md) |
|                                               | `requirements`     | `["clickhouse-connect==1.14.0"]`          | драйвер ставится до импорта overlay |
|                                               | `dependencies`     | `["http", "websocket_api"]`               | те же, что у встроенного recorder |
|                                               | `integration_type` | `system`                                  | системная интеграция |
|                                               | `iot_class`        | `local_push`                              | |
| `custom_components/recorder_clickhouse/manifest.json` | `domain`   | `recorder_clickhouse`                     | библиотека + режим dual-write |
|                                               | `requirements`     | `["clickhouse-connect==1.14.0"]`          | |
|                                               | `dependencies`     | `[]`                                      | регистрируется через recorder/overlay |
|                                               | `after_dependencies` | `["http", "websocket_api", "logbook", "recorder"]` | не блокировать старт |

## 6. Что работает

| Функция HA                        | Статус | Как |
| --------------------------------- | ------ | --- |
| History (панель, `history/history_during_period`) | ✅ | `history_api.get_significant_states` + `lagInFrame`, формат `s/a/lu/lc/c` |
| Statistics card, `recorder/get_statistics_metadata` | ✅ | `statistics_api.*` поверх таблиц stats job (`*Merge`) |
| Energy dashboard (`statistics/statistics_during_period`, `5minute/hour/day/week/month/year`) | ✅ | `*Merge`, `sum/change/last_reset`, импорт внешних статистик |
| `recorder.purge`, `purge_entities`, `enable/disable`, `get_statistics` | ✅ | `DROP PARTITION` / TTL / `DELETE` |
| `recorder/import_statistics`, `adjust_sum_statistics`, `clear_statistics`, `change_statistics_unit` | ✅ | `statistics_import`, `statistics_adjustments`, `DELETE` |
| Backup: `recorder.lock_database()` | ✅ | no-op (блокировка не нужна) |
| unit conversion при чтении (`units` из WS) | ✅ | конвертер HA, если он есть для unit_class |
| Logbook | ✅ | `logbook_api.py` подменяет `EventProcessor.get_events`, отдаёт 12-колоночные строки из ClickHouse; проверено live на 2026.11.2, 2026.12.2 и 2026.12.3 (`logbook/get_events`, `logbook/get_action_calls`) |

## 7. Ограничения и допущения (важно)

1. **Logbook.** Реализован адаптер `logbook_api.py`: `install.py` подменяет
   `EventProcessor.get_events`, строки собираются из `states_all` и `events` в формате,
   который ожидает штатный `humanify`. Ограничения: SQLAlchemy-`filters` не применяются
   (include/exclude уже на записи), `device_id` резолвится через entity registry,
   события для entity-scoped запросов отбираются по контексту/`entity_id`. Проверено
   живым smoke-тестом на HA 2026.11.2, 2026.12.2 и 2026.12.3 (`scripts/run_ha_smoke.sh`), но
   адаптер версионно-зависим от `logbook/models.py` — после апгрейда HA прогоняйте smoke.
2. **`sum` статистики** считается от первого бакета запрошенного окна (абсолютное значение
   смещено на константу, потому что значение счётчика до окна неизвестно). Energy использует
   разности — они точны.
3. **`5minute`** статистика хранится в `statistics_5m` (AggregatingMergeTree, 5 лет): job
   пересчитывает 5-минутные бакеты ступенчатой функции; сырые `states` старше 30 дней
   сворачиваются в `states_5m` и удаляются.
4. **Круговая средняя** (`state_class: measurement_angle`) поддержана: time-weighted
   `sin_state`/`cos_state` в 5m/часовой/суточной статистике, `mean_type=2`, чтение через
   `atan2`; проверено интеграционным тестом.
5. **Смена единиц** обновляет метаданные, но не пересчитывает исторические
   `AggregateFunction`-состояния (для этого нужна полная реагрегация).
6. **At-least-once запись**: ретрай после таймаута может продублировать строки. История
   схлопывает одинаковые `(state, lu)` через `lagInFrame`, статистика от этого почти не
   страдает (сэмпл учитывается дважды).
7. **`last_reported_ts`** и `old_state_id` не хранятся; обратный экспорт в SQLite/MySQL/PostgreSQL
   их не восстанавливает (см. [`docs/ru/known-issues.md`](docs/ru/known-issues.md)).
8. **`purge` с `apply_filter`** — no-op: include/exclude применяется на записи.
9. Приватные API HA (`recorder.core`, `recorder.history`, `recorder.statistics`) не имеют
   гарантий стабильности — после апгрейда HA прогоняйте тесты (§9).
10. Валидация статистики (`recorder/validate_statistics`) остаётся штатной HA:
    платформы recorder регистрируются, `sensor.recorder.validate_statistics`
    использует наш `get_metadata`/`entity_filter`. Обновление issue registry
    (`update_statistics_issues`) — no-op, так как штатная реализация требует
    SQLAlchemy-сессию.

## 8. Эксплуатация

> **Retention и прореживание (реализовано):** жёсткий TTL 5 лет; raw `states` старше
> 30 дней (`downsample_after_days`) job раз в 6 часов сворачивает в `states_5m`
> (`ReplacingMergeTree`, 1 строка на entity/5 минут) и удаляет старые raw-партиции
> через `DROP PARTITION`; History читает `states_all` (raw + 5m). Статистика
> 5m/1h/1d хранится 5 лет (`statistics_job.py` раз в 5 минут). Детали и размеры —
> [`docs/ru/install-live.md`](docs/ru/install-live.md) §8–§9.

**Retention.** TTL переписывается при каждом старте из `purge_keep_days`:

```sql
ALTER TABLE ha.states     MODIFY TTL toDateTime(last_updated_ts) + toIntervalYear(5) DELETE;
ALTER TABLE ha.events     MODIFY TTL toDateTime(time_fired_ts)  + toIntervalYear(5) DELETE;
ALTER TABLE ha.statistics MODIFY TTL hour + toIntervalYear(5) DELETE;
```

TTL применяется при мержах; `ttl_only_drop_parts = 0` (в DDL) удаляет строки даже внутри
неполного месячного партициона. Для мгновенного удаления — `recorder.purge` (DROP PARTITION).

### 8.0 `async_insert` (рекомендуется)

Наш ингестор уже батчит записи (≈1000 строк / 3 с), но при всплесках (перезапуск
интеграций, массовый апдейт) один батч может создавать слишком много мелких parts.
`async_insert` — вторая страховка: ClickHouse сам буферизует вставки.

Рекомендуется включить **на сервере** (профиль `default`), чтобы настройка
действовала и для других клиентов:

```xml
<clickhouse>
  <profiles>
    <default>
      <async_insert>1</async_insert>
      <wait_for_async_insert>1</wait_for_async_insert>
      <async_insert_busy_timeout_min_ms>1000</async_insert_busy_timeout_min_ms>
      <async_insert_busy_timeout_max_ms>2000</async_insert_busy_timeout_max_ms>
      <async_insert_max_data_size>10485760</async_insert_max_data_size>
    </default>
  </profiles>
</clickhouse>
```

Готовый файл: `deploy/clickhouse/users.d/async-insert.xml` (в compose монтируется
**файлом**, а не каталогом: entrypoint ClickHouse пишет в `users.d` свой
`default-user.xml`). Альтернатива — `recorder.clickhouse.async_insert: true`
в конфиге HA; тогда клиент принудительно ставит `async_insert=1, wait_for_async_insert=1`.

Плюсы: меньше parts при всплесках, меньше merge-нагрузки.
Минусы: дополнительная задержка до flush (1–2 с), `insert_deduplicate` для
асинхронных вставок не гарантируется, ошибки видны только при
`wait_for_async_insert=1`. При выключенном async_insert и без серверного профиля
recorder пишет предупреждение в лог при старте (один раз).

**Мониторинг:**

```sql
SELECT table, count() AS parts, sum(bytes_on_disk) / 1e9 AS gb
FROM system.parts WHERE database = 'ha' AND active GROUP BY table;

-- выполнять под admin-пользователем: у ha доступ к query_log отозван (§2.1 install-live)
SELECT event_time, query_duration_ms, read_rows, memory_usage
FROM system.query_log WHERE type = 'QueryFinish' ORDER BY event_time DESC LIMIT 20;

SELECT * FROM system.mutations WHERE database = 'ha' AND NOT is_done;
```

**Настройки сервера (рекомендуется):** лимит памяти под job-агрегацию и запросы, `max_insert_block_size`,
`async_insert` при всплесках. Все они описаны в `deploy/clickhouse-compose.yml`
(поднимает ClickHouse 25.8 с loopback-портами и healthcheck).

**Бэкап:** `BACKUP TABLE ha.states TO Disk(...)` или снапшот тома `clickhouse/data`.
Штатный backup HA данных ClickHouse не включает — бэкапьте CH отдельно
(см. [`docs/ru/install-live.md`](docs/ru/install-live.md) §9).

### 8.1 Индексы пропуска (измерено)

Стенд: ClickHouse 25.8.33, 10 млн строк `states`, 5 млн `events`, 60 дней,
`ORDER BY (entity_id, last_updated_ts)` / `(event_type, time_fired_ts)`,
метрики из `system.query_log` (`read_rows`, `SelectedMarks`), сравнение
`SETTINGS use_skip_indexes=0/1`.

Важно: **`minmax` по колонкам из ключа сортировки бесполезен** — анализатор
первичного ключа 25.8 сам отсекает гранулы по любому столбцу ключа, даже
не по префиксу (проверено: запрос только по `time_fired_ts` к `events` читает
8/109 гранул, `EXPLAIN` показывает `PrimaryKey Keys: time_fired_ts`).
Явный `minmax(time_fired_ts)` дал 0 прироста (`Skip: Granules 8/8`), как и
`minmax(last_updated_ts)`, `minmax(hour)`, `minmax(day)`, `minmax(start)`.

| Колонка | Тип индекса | Запрос | Без индекса | С индексом | Вывод |
|---|---|---|---|---|---|
| `statistics_import.end` | `minmax G1` | 10 лет hourly, окно 1 сутки | 531 296 | 8 192 (−98%) | ✅ включён в DDL |
| `states.context_id` | `minmax G1` | `context_id = x` | 10 000 000 | 10 000 000 (0%) | ❌ min/max покрывают весь диапазон |
| `states.context_id` | `bloom_filter(0.01) G1` | `context_id = x` | 10 000 000 | 172 032 (−98%), +12 МБ (5%) | ⚠️ опционально |
| `states.context_id` | `bloom_filter(0.01) G4` | `context_id = x` | 10 000 000 | 310 481 (−97%), +5.3 МБ | ⚠️ дешевле |
| `states.state_num` | `minmax G1` | `IS NOT NULL`, все entities, 1 час | 5 167 535 | 4 104 192 (−21%) | ⚠️ только ad-hoc, 5min-путь и так сужен по PK |
| `states.state_num` | `minmax G1` | `state_num > 26`, все entities, 1 сутки | 5 167 535 | 3 088 384 (−40%) | ⚠️ то же |
| `events.entity_id` (MATERIALIZED) | `bloom_filter` | purge по entity | — | зависит от «болтливости» entity | ❌ не рекомендуется |

Важная поправка по итогам реального дампа (§10): `minmax(last_changed_ts)`
**не нужен**. HA хранит `last_changed_ts` дельта-кодированием (NULL = состояние
изменилось сейчас). «Изменения за период» фильтруются как `last_changed_ts IS NULL`
по диапазону `last_updated_ts`; чтение восстанавливает `lc = coalesce(lc, lu)`. Индекс по `last_changed_ts`
такому запросу не помогает, поэтому из DDL он удалён. Синтетический замер
(−48…−60%) фильтровал `last_changed_ts` как самостоятельный временной ряд —
это не тот запрос, который делает HA. Для logbook по времени HA фильтрует по `last_updated_ts`: для одного entity
работает PK, для «всех entity» — автоматический minmax по ключу сортировки;
projection не нужен.

Опциональный bloom для `context_id` (логичная цена — 5% места, дороже вставка):

```sql
ALTER TABLE ha.states
  ADD INDEX idx_context_bloom context_id TYPE bloom_filter(0.01) GRANULARITY 4;
ALTER TABLE ha.states MATERIALIZE INDEX idx_context_bloom;
```

Для уже существующих таблиц индексы из DDL не появятся задним числом:

```sql
ALTER TABLE ha.statistics_import
  ADD INDEX idx_import_end end TYPE minmax GRANULARITY 1;
ALTER TABLE ha.statistics_import MATERIALIZE INDEX idx_import_end;
```

### 8.2 Партиционирование: месяц / неделя / год

Партиции нужны для управления данными (`DROP PARTITION`, TTL), а не для ускорения
SELECT — отсечение по времени делает `ORDER BY` + minmax/primary index.

| Таблица | Партиция | Почему |
|---|---|---|
| `states`, `events` | **месяц** | TTL 5 лет; raw `states` прореживается после 30 дней в `states_5m`. Месяц даёт минимум parts; неделя имеет смысл только при `ttl_only_drop_parts = 1` и TTL ≤ 7–14 дней. |
| `statistics` (hourly) | **месяц** | 10 лет = 120 партиций, это ничто; TTL по годам; запросы идут по `(entity_id, hour)`. |
| `statistics_daily` | **месяц** | то же, объём ещё меньше. |
| `statistics_import` | **месяц** | таблица маленькая, партиции нужны только для ручного `DROP PARTITION`. Bulk-импорт за много лет чанкуется в `import_statistics()` (не больше 12 месяцев на INSERT), иначе ClickHouse падает с `TOO_MANY_PARTS (>100)`. |
| `statistics_meta`, `statistics_adjustments` | без партиций | единицы тысяч строк, `FINAL` по ключу. |

Год для `statistics_import` был бы удобен только под тестовый сценарий «10 лет одним
INSERT», но он ломает смысл месячного `DROP PARTITION` и не даёт ничего для реального
импорта (интеграции присылают текущий период). Поэтому — месяц, а ограничение
`max_partitions_per_insert_block` снимается чанкингом на стороне Python:

```python
# statistics_api._chunk_by_month(rows, MAX_IMPORT_MONTHS_PER_INSERT=12)
for chunk in _chunk_by_month(rows, 12):
    storage.insert(table, STATISTICS_IMPORT_COLUMNS, chunk)
```

Измеренный выигрыш `minmax(end)` (531k → 8k строк, 123 → 1 гранула) получен
именно на месячных партициях, так что цифры из §8.1 применимы как есть.

### 8.3 JSON / Nested / Map вместо `String` для attributes

Замер на 1 млн строк, 10 ключей на строку из открытого набора 2000 ключей
(имитация атрибутов интеграций), ClickHouse 25.8:

| Представление | INSERT | Размер | Файлов на part | Поиск по «редкому» ключу | Поиск по typed-ключу |
|---|---|---|---|---|---|
| `String ZSTD(3)` | 0.68 с | 5.76 MiB | ~3 | 175 MiB / 30 мс | 175 MiB / 32 мс |
| `Map(String,String)` | 0.95 с | 6.24 MiB | 2 | 252 MiB / 22 мс | — |
| `Nested(k String, v String)` | 0.81 с | 6.09 MiB | 2 | 229 MiB / 22–31 мс | — |
| `JSON` + dynamic paths (1024) | **74 с** | 19.0 MiB | **77 982** | 8.6 MiB / 30 мс | 18 MiB / 4 мс |
| `JSON` + `max_dynamic_paths=0` + hints | **51 с** | 11.4 MiB | ~4 | 8.6 MiB / 30 мс | 18 MiB / 4 мс |

Выводы:

* **JSON** даёт 10–20× меньше I/O на выборках по путям, но на открытом наборе ключей
  (реальные атрибуты HA) вставка в 50–75× медленнее, а dynamic paths плодят до
  ~78 тыс. column-файлов на part; `OPTIMIZE FINAL` на 1 млн строк занял 2 м 20 с.
  Приемлем только с `max_dynamic_paths=0` и закрытым набором typed hints — но тогда
  это просто обычные колонки, только дороже.
* **Nested** требует фиксированной схемы; произвольные вложенные объекты/массивы HA
  в него не ложатся, а запросы идут через `ARRAY JOIN`/lambda и индекс по значению
  не используют.
* **Map** — компромисс без выигрыша: +40% INSERT, +8% места, полный скан дороже
  `String`, а фильтров по атрибутам в коде нет.
* Skip-индексы по JSON-путям/`JSONExtractString` работают (set(16) G1 → −40% гранул),
  но это лечит следствие: у `String` скан 900 MiB, у JSON — 81 MiB ещё без индекса,
  а платить за это приходится вставкой.

Поэтому `attributes`/`event_data` остаются `String CODEC(ZSTD(3))`, а «typed paths»
делаются на записи: `state_num`, `statistics_meta` (unit/state_class/has_sum/name),
при необходимости — materialized-колонки вроде `events.entity_id`. Для настоящей
attribute-аналитики нужна отдельная long-таблица `(entity_id, ts, key, value)`,
заполняемая MV/ингестором, а не расширение горячей `states`.

Проверять на своём профиле данных нужно так:

```sql
EXPLAIN indexes = 1 SELECT ...;   -- Granules до/после
SYSTEM FLUSH LOGS;
SELECT read_rows, ProfileEvents['SelectedMarks']
FROM system.query_log
WHERE query_id = '<id>' AND type = 'QueryFinish';
```


### 8.4 Диагностика и статус

Административная WS-команда `recorder_clickhouse/status` возвращает JSON:
версию схемы, backlog/flush-счётчики ингестора (`flush_count`, `failed_flushes`,
`last_flush_ts`, `last_flush_seconds`, `last_flush_rows`, `total_flushed`,
`dropped_rows`, `last_error`), статистику LRU-кэша `statistics_meta`, latency
ClickHouse (`probe`), размеры таблиц (`rows/bytes/parts`) и настройки без
паролей. Кэш метаданных заполняется в executor и обновляется/сбрасывается
писателями (`ingest` flush, `import_statistics`, смена единиц, rename/delete,
backfill), поэтому `get_from_cache_threadsafe` в event loop не ходит в БД.
Подробнее: [`docs/ru/install-live.md`](docs/ru/install-live.md) §9.2.

## 9. Тесты

```bash
# 141 unit-тест, без Home Assistant и без ClickHouse
python3 -m unittest discover -s tests -t .

# интеграционный тест: поднимает ClickHouse 25.8 + python:3.13-slim,
# прогоняет DDL, downsampling, job статистики, history, import, adjust, rename, purge
./scripts/run_integration_test.sh

# живой read-path smoke: ClickHouse + официальный образ HA,
# History, history/stream, Logbook, action calls, statistics, recorder/info, database_usage
./scripts/run_ha_smoke.sh
HA_IMAGE=ghcr.io/home-assistant/home-assistant:2026.11.2 ./scripts/run_ha_smoke.sh

# миграционный тест: MySQL 8.4 -> ClickHouse -> MySQL reverse round-trip
# (dry-run, resume/дедупликация чанка, rollup-only, cutoff'ы перекрытия + экспорт)
./scripts/run_migration_test.sh

# миграционный тест: SQLite -> ClickHouse -> SQLite round-trip
# (import: dry-run/resume/cutoffs; export: stock HA schema 53, сверка данных)
./scripts/run_migration_sqlite_test.sh

# миграционный тест: PostgreSQL 16 -> ClickHouse -> PostgreSQL reverse round-trip
./scripts/run_migration_postgres_test.sh
```

Ожидаемый результат: `Ran 141 tests ... OK`, `INTEGRATION OK`, `read-path smoke OK`, `MIGRATION OK`, `POSTGRES MIGRATION OK`, `SQLITE MIGRATION OK`, `ROUNDTRIP OK` и `ROUNDTRIP SQL OK`.
Для shim-варианта: `SMOKE_MODE=shim ./scripts/run_ha_smoke.sh` (тоже `read-path smoke OK`).

## 10. Проверка на реальном дампе (HA 2026.11.2, MySQL 8.4.6)

Дамп: 90 дней истории.

| Таблица | Строк | Комментарий |
|---|---|---|
| `states` | 19 640 688 | ≈240 тыс/сутки, 1 235 entity |
| `events` | 255 226 | `state_changed` в `events` нет (совпадает с нашей схемой) |
| `state_attributes` | 189 932 | **173 уникальных ключа**, p50 415 Б, max 1.1 КБ |
| `statistics` | 5 049 998 | часовые, 533 statistic id, ~3 года |
| `statistics_short_term` | 8 625 021 | 5-минутные, 90 дней |

Импорт `scripts/import_ha_mysql.py`: **1 м 20 с** на 19,6 млн строк (≈250 тыс/с) вместе с
работой MV на момент замера (сейчас MV нет, см. §11), количество строк совпало с MySQL до единицы.

### 10.1 Что выяснилось

1. **`last_changed_ts` хранится дельта-кодированием**: NULL = «состояние изменилось
   именно сейчас» (то есть `lc = lu`), а непустое значение = «менялось раньше, атрибуты
   обновились». Поэтому «изменения за период» в HA фильтруются как
   `(last_changed_ts = last_updated_ts OR last_changed_ts IS NULL) AND last_updated_ts IN (...)`,
   а не по диапазону `last_changed_ts`. Наш ингестор и импортёр хранят то же
   дельта-кодирование (NULL = изменение), а чтение восстанавливает
   `lc = coalesce(lc, lu)`. Первые версии (forward-fill в импортёре и фильтр по
   `lc = lu`) были неверны — это выяснилось именно на дампе.
2. **Статистика HA — ступенчатая и time-weighted.** `sensor/recorder.py` берёт
   последнее состояние перед окном, все изменения внутри и считает `mean` как среднее,
   взвешенное по длительности интервалов; пустые 5-минутные окна заполняются
   перенесённым значением. На момент замера наш MV агрегировал только фактические
   точки (сейчас заменён job'ом §11).
   Следствия на реальных данных:
   * `has_sum=true`: `state` совпадает в 20 763/20 763 бакетах (0 расхождений);
   * `has_sum=false`: `min/max` расходятся в 15–19% бакетов, `mean` — в 92%
     (средняя абсолютная ошибка 9 ед., максимум — на разреженных датчиках);
   * 5-минутные ряды: HA пишет бакет каждые 5 минут, у нас — только при приходе
     состояния, поэтому 5-минутный график будет с пропусками;
   * дельты `sum` (энергия): 97% бакетов совпадают; остальное — смена единиц
     (Wh→kWh) и редкие сбросы счётчиков.
3. **Индексы на реальных данных**: `minmax(last_changed_ts)` оказался бесполезен —
   запросы «изменения за период» идут по `last_updated_ts` с условием `lc IS NULL`,
   и индекс по `lc` не отсекает гранулы (он удалён из DDL). Для времени отдельный индекс не нужен: автоматический minmax
   по ключу сортировки уже режет гранулы (56 270 → 16 384 строк на history-запросе).
   `minmax(end)` на `statistics_import` остаётся полезным: там фильтр действительно
   идёт по `end`, вне ключа сортировки.
4. **JSON/Nested**: 173 ключа подтверждают, что открытость схемы — не главная проблема,
   но запросов по атрибутам нет, а вставка JSON в 50–75× дороже; решение не меняется.
5. **Размер**: `states` 460 MiB в ClickHouse против 1967 MiB данных + 1955 MiB индексов
   в MySQL (плюс 75 MiB `state_attributes`). Итого ~8× меньше с индексами и ~4,4× меньше
   по «сырым» данным. Часовые агрегаты (MV на момент замера) — 14 MiB / 333 тыс. строк (у HA 395 MiB / 5 млн строк
   из-за другого покрытия и семантики).

### 10.3 Прореживание проверено на дампе

* 12,4 млн raw-строк старше 30 дней → 1,33 млн 5-минутных сэмплов за **2,2 с**;
* после `DROP PARTITION` (сентябрь–октябрь) raw: 19,6 → 7,2 млн строк (460 → 168 MiB),
  `states_5m` — 33 MiB, `statistics_5m` — 82 MiB / 2 млн бакетов;
* History за октябрь по сущности: 232 строки из `states_all`, raw для этого периода 0;
* 5-минутная статистика за октябрь читается из `statistics_5m` (232 бакета).

### 10.4 Скорость чтения (тот же дамп, серверные тайминги)

| Запрос | MySQL | ClickHouse | Выигрыш |
|---|---|---|---|
| history, 1 entity, 1 сутки | 16 мс | 4 мс | 4× |
| history, 10 entity, 1 сутки | 129 мс | 14 мс | 9× |
| history, 10 entity, 7 суток | 949 мс | 14 мс | 68× |
| state changes, все entity, 1 час | 19 мс | 14 мс | 1,4× |
| state changes, все entity, 1 сутки | 275 мс | 12 мс | 23× |
| statistics, 50 id, 30 суток | 150 мс | 9 мс | 17× |
| 5-минутная статистика, 10 id, сутки | 41 мс | 7 мс | 6× |
| events, 1 сутки | 5,2 мс | 8 мс | 0,65× |

Выводы:

* ClickHouse выигрывает там, где UI читает много entity/длинные диапазоны и где
  нужны агрегаты (`history`-панель, Energy, карточка статистики) — 9–68×.
* На точечных запросах по одному entity разница небольшая (4×), её даёт колончатое
  сжатие и отсутствие join'ов.
* На крошечных таблицах (`events` за сутки) ClickHouse может быть даже медленнее —
  накладные расходы запроса больше самих данных.
* Цифры MySQL получены с индексом по `last_changed_ts`, которого в стоковой схеме HA
  нет; без него `state changes` по всем entity на MySQL — полный скан (секунды).

### 10.2 Что нужно было для полного parity статистики (реализовано в §11)

Точное совпадение с UI потребовало шаговой модели:

* `statistics_5m` (`AggregatingMergeTree`) заполняется раз в 5 минут SQL-джобой с
  оконной логикой (`leadInFrame(last_updated_ts)` → длительности, перенос последнего
  значения в пустые бакеты);
* часовая таблица строится из 5-минутной job'ом: `avg(mean)`, `min/max`, последние
  `state/sum`;
* конверсия единиц при смене `unit_of_measurement` (иначе дельты `sum` ломаются);
* point-sample MV заменён job'ом; детали — [`docs/ru/statistics-parity.md`](docs/ru/statistics-parity.md).

## 11. Ступенчатая статистика (реализовано)

MV по `states` заменены на job `statistics_job.py` (раз в 5 минут):
ступенчатая time-weighted модель, carry-in пустых бакетов, часовая — среднее
5-минутных, суточная — среднее часовых (как `_compile_hourly_statistics`).
Бэкфилл старых периодов (пока `states` не прорежен):
`python scripts/backfill_statistics.py --days 90` — один проход на день
(`arrayJoin` по 5-минутным бакетам), ~30 с/день; `--per-bucket` — медленный
отладочный путь. Результат bulk-бэкфилла побайтово совпал с per-bucket на
проверенном дне. Детали и критерии parity:
[`docs/ru/statistics-parity.md`](docs/ru/statistics-parity.md).

Parity-срез на дампе (1 час, все id): 5m `min/state` — **0 расхождений**,
`max` — 6/4008, `mean` — средняя ошибка 0,021; часовые `min/max/state` — 0,
`mean` — 0,009. Было: `min/max` 15–19%, `mean` 92%.

Полный 90-дневный bulk-бэкфилл: **9 002 383** 5-минутных строк за **1 м 23 с**
(≈0,9 с/день). Parity по сегментам:

| Сегмент | 5m бакеты | state | min/max | mean (ср. ошибка) |
|---|---|---|---|---|
| ноябрь (raw) | 2 867 397 | 0 | 1 129 / 1 621 | 0,0058 |
| сентябрь–октябрь (после прореживания) | 5 511 838 | 0 | 330 332 / 382 977 | 1,22 |

То есть на raw-данных расхождение сотые, после 5-минутного прореживания
`min/max/mean` старых периодов приблизительны (потеря внутрибакетной динамики),
но `state` и дельты `sum` (Energy) остаются точными.

Импорт готовых статистик HA (`--import-ha-statistics`) проверен на полном дампе:
5 049 998 часовых + 8 625 021 5-минутных строк, counts совпали; на срезе ноября
(239 167 бакетов) `min/max/mean/state` — **0 расхождений**. Для миграции это
рекомендуемый путь, job затем продолжает считать вперёд.

Круговая средняя (`measurement_angle`) поддержана: в 5m/часовой/суточной
таблицах хранятся time-weighted `sin_state`/`cos_state`, `statistics_meta.mean_type`
(0=NONE, 1=ARITHMETIC, 2=CIRCULAR), чтение собирает `atan2`. Проверено
интеграционным тестом (350° и 10° в одном бакете → ~0°, а не 180°).

Живая проверка Logbook пройдена: `scripts/run_ha_smoke.sh` на HA 2026.11.2, 2026.12.2 и 2026.12.3.

## 12. Обновление Home Assistant

* overlay: `pip`/HACS-обновление HA не трогает `custom_components`, ничего делать не нужно;
  после мажорного апгрейда — прогнать тесты и проверить лог на `recorder_clickhouse`.
* shim: `pip` перезаписывает `homeassistant/components/recorder/__init__.py`, поэтому после
  каждого апгрейда: `python scripts/install.py --apply` и рестарт.
* схема ClickHouse обновляется автоматически при старте: `ensure_schema()` применяет
  forward-миграции из `migrations.py` и фиксирует версию в `ha.schema_version`
  (см. `docs/ru/install-live.md` §9.1).

## 13. Релизы

Схема версий: `<HA_YEAR>.<HA_MONTH>.<HA_PATCH>.<RELEASE>` (см.
[`docs/ru/compatibility.md`](docs/ru/compatibility.md)).

```bash
python3 scripts/release.py 2026.12.0.4 --dry-run   # что изменится
python3 scripts/release.py 2026.12.0.4             # версии + коммит + тег
git push origin main && git push origin 2026.12.0.4
```

`scripts/release.py` требует чистого дерева на `main`, поднимает `version` в обоих
`manifest.json` и `pyproject.toml`, добавляет секцию в `CHANGELOG.md`, запускает
`check_version.py` и unit-тесты. Push тега — вручную; CI-джоба `release-tag`
сверяет тег с версией и CHANGELOG.
