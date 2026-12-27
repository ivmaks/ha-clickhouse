# Установка в живой Home Assistant

Проверено на HA **2026.12.3 / 2026.12.2 / 2026.12.0 / 2026.11.2** и ClickHouse **25.8.33.6 /
26.4.5.143 / 26.5.7.64 / 26.8.78.4 LTS / 26.10.3.7 / 26.11.32.9 / 26.12.9.19**
(эксплуатируется на 26.5.7.64). Оба варианта
установки (overlay и shim) проверены на HA 2026.11.2 + ClickHouse 25.8.33.6;
HA 2026.12.x проверен отдельно. Понадобится `clickhouse-connect==1.14.0`
(ставится из `manifest.json`).

> Это неофициальный бэкенд recorder. Перед установкой сделайте снапшот HA и
> резервную копию текущей БД recorder (SQLite/MySQL). Откат описан в §8.

## 1. Требования

| Компонент | Требование |
|---|---|
| Home Assistant | 2026.12.x / 2026.11.x (проверено 2026.12.3, 2026.12.2 и 2026.11.2), Python 3.14.x (HA 2026.12 требует 3.14.2+) |
| ClickHouse | 25.8 LTS (тесты), 26.4 / 26.5 / 26.8 LTS / 26.11 / 26.12 (интеграционный тест; эксплуатация на 26.5.7.64) |
| Ресурсы | 2 vCPU / 4 ГБ RAM на CH для бытового инстанса; диск — под объём истории и 5-летний TTL |
| Сеть | HA → CH по HTTP 8123 (или HTTPS), CH не должен смотреть в интернет |
| Пользователь CH | отдельный (`ha`), пароль, права только на БД `ha` |

## 2. ClickHouse

### 2.1 compose (рекомендуется)

```bash
cd deploy
export CLICKHOUSE_PASSWORD="$(openssl rand -hex 24)"
podman-compose -f clickhouse-compose.yml up -d
# или: docker compose -f clickhouse-compose.yml up -d
podman exec clickhouse clickhouse-client --user ha --password "$CLICKHOUSE_PASSWORD" \
  -q "SELECT version()"
```

Compose создаёт пользователя `ha` и удаляет `default`, поэтому во всех командах
ниже нужны `--user ha --password "$CLICKHOUSE_PASSWORD"` (или Basic Auth в HTTP).
Пароль генерируется в hex: base64 может содержать `/`, который ломает `db_url`.

Профиль `users.d/async-insert.xml` включает `async_insert` (см. README §8.0).
Порты опубликованы только на `127.0.0.1`; если HA в другом контейнере/хосте,
поправьте bind и используйте firewall.

Пользователю `ha` нужны гранты на схему и служебные таблицы:

```sql
GRANT ALL ON ha.*;
GRANT SELECT ON system.*;
GRANT SHOW COLUMNS ON ha.*;
```

`GRANT ALL ON ha.*` не покрывает `SHOW COLUMNS`; без него `clickhouse-connect`
не может вставлять строки и падает с `Not enough privileges: SHOW COLUMNS`.
`SELECT ON system.*` нужен для `system.parts` (прореживание/purge),
`system.settings`, `system.tables` и `system.databases`.

`system.*` также открывает `system.query_log`/`system.query_thread_log`, где
видны SQL других пользователей и администраторов. Бэкенду эти таблицы не
нужны: после выдачи прав отзовите доступ к логам запросов (проверено на
ClickHouse 25.8; для диагностики запросов используйте admin-пользователя или
временно верните грант):

```sql
REVOKE SELECT ON system.query_log FROM ha;
-- если включён query_thread_log:
-- REVOKE SELECT ON system.query_thread_log FROM ha;
```

При описании пользователя в users.xml/`users.d` добавьте эти гранты в его блок;
вместо `system.*` можно явно перечислить только нужные таблицы (`system.parts`,
`system.settings`, `system.tables`, `system.databases`).

Для миграции дополнительно нужны source-гранты (удалить после импорта):

```sql
GRANT READ ON MYSQL;
GRANT READ ON POSTGRES;
GRANT CREATE TEMPORARY TABLE ON *.*;
```

Если пользователь описан в `users.d`/`users.xml`, SQL-гранты не сохранятся
(`users_xml` read-only) — добавьте их в его блок:

```xml
<grants>
  <query>GRANT ALL ON ha.*</query>
  <query>GRANT SELECT ON system.*</query>
  <query>GRANT SHOW COLUMNS ON ha.*</query>
  <query>REVOKE SELECT ON system.query_log FROM ha</query>
  <!-- только на время миграции -->
  <query>GRANT READ ON MYSQL</query>
  <query>GRANT READ ON POSTGRES</query>
  <query>GRANT CREATE TEMPORARY TABLE ON *.*</query>
</grants>
```

### 2.2 Проверка

```bash
curl -s -u "ha:$CLICKHOUSE_PASSWORD" \
  'http://127.0.0.1:8123/?query=SELECT%201'
# ожидается: 1

# Схема создаётся автоматически при первом старте HA; вручную (из корня репозитория):
podman exec -i clickhouse clickhouse-client \
  --user ha --password "$CLICKHOUSE_PASSWORD" \
  --multiquery < custom_components/recorder_clickhouse/schema.sql
```

## 3. Установка интеграции

### Вариант A — HACS + overlay `recorder` (основной)

HA отдаёт приоритет custom-интеграциям с тем же доменом, чем и пользуется
overlay. HACS умеет установить только одну интеграцию из репозитория — backend
`custom_components/recorder_clickhouse`, а overlay `recorder` кладётся вручную
(он переопределяет встроенный домен).

1. HACS → Integrations → три точки → Custom repositories → добавьте
   `https://github.com/ivmaks/ha-clickhouse`, категория **Integration**;
   установите **ClickHouse Recorder Backend**.
2. Скопируйте overlay в `/config/custom_components/recorder`:
   ```bash
   cd /config
   git clone https://github.com/ivmaks/ha-clickhouse.git ha-clickhouse
   mkdir -p custom_components
   cp -r ha-clickhouse/overlay/recorder custom_components/
   ```
3. Перезапустите HA.

Без HACS (ручная установка обоих каталогов):

```bash
cd /config
git clone https://github.com/ivmaks/ha-clickhouse.git ha-clickhouse
cp -r ha-clickhouse/custom_components/recorder_clickhouse \
      ha-clickhouse/overlay/recorder custom_components/
```

Для HAOS: через Samba/SSH add-on скопируйте каталоги в `/config/custom_components`.
Для HA Container: смонтируйте `/config` (уже смонтирован) либо соберите образ
(§4). При установке через HACS обновляется только backend; overlay после
обновлений копируйте заново, если он менялся.

### Вариант B — shim (если loader не переопределил recorder)

```bash
python scripts/install.py                 # dry-run
python scripts/install.py --apply         # внутри venv/контейнера HA
python scripts/install.py --uninstall --apply
```

Shim добавляет 2 строки в `homeassistant/components/recorder/__init__.py`,
делает бэкап файла и переживает только до обновления HA (потом повторить).
В shim-режиме `clickhouse-connect` не ставится автоматически — установите его
в venv/контейнер HA заранее (CI shim smoke делает
`pip install clickhouse-connect==1.14.0` перед применением):

```bash
python -m pip install clickhouse-connect==1.14.0
```

## 4. HA Container: сохранение зависимости

HA ставит `requirements` из manifest в свой venv при старте, но в контейнере
venv эфемерен. Для постоянной установки соберите образ:

```dockerfile
FROM ghcr.io/home-assistant/home-assistant:2026.12.0
RUN pip install --no-cache-dir clickhouse-connect==1.14.0
```

и примонтируйте `/config` с `custom_components/`. HAOS/HA Core: зависимость
ставится автоматически из manifest.

## 5. configuration.yaml

```yaml
recorder:
  db_url: clickhouse://ha@127.0.0.1:8123/ha
  purge_keep_days: 1825        # жёсткий TTL, 5 лет
  commit_interval: 3           # flush батча, секунды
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

В `secrets.yaml` вставьте сгенерированный пароль:

```yaml
clickhouse_password: "тот_же_пароль_что_в_CLICKHOUSE_PASSWORD"
```

Home Assistant не раскрывает `${VAR}` в `configuration.yaml`. Альтернатива —
хранить в secrets весь URL и указать `db_url: !secret clickhouse_db_url`.
`!env_var CLICKHOUSE_DB_URL` работает только в HA Core. `clickhouses://`
включает TLS (порт 8443).

## 6. Первый запуск и проверка

```bash
# HAOS / HA Core
grep -iE 'recorder_clickhouse|ClickHouse' /config/home-assistant.log | tail -20

# HA Container (имя контейнера может отличаться)
docker logs homeassistant 2>&1 | grep -iE 'recorder_clickhouse|ClickHouse' | tail -20
```

Ожидаемые сообщения:

* `ClickHouse recorder connected to ...`;
* предупреждение про `async_insert`, если он выключен и в конфиге, и на сервере,
  либо если на сервере `wait_for_async_insert=0`;
* отсутствие `Too many parts`.

Проверка данных:

```sql
SELECT count() FROM ha.states;
SELECT count() FROM ha.statistics_5m;
SELECT table, count(), formatReadableSize(sum(bytes_on_disk))
FROM system.parts WHERE database='ha' AND active GROUP BY table;
```

В UI: History за сутки, Energy, карточка Statistics, Logbook. Сервис
`recorder.purge` **не запускайте** на живых данных без необходимости — он удаляет
партиции (TTL и прореживание работают сами).

## 7. Миграция истории (MySQL/PostgreSQL/SQLite)

1. Остановите HA (recorder не должен писать).
2. Если исходная MySQL ещё доступна, используйте её напрямую и переходите к п. 4.
3. Если MySQL уже нет, восстановите заранее снятый дамп в MySQL 8.4:
   ```bash
   # дамп снимается до вывода старой БД из эксплуатации:
   # mysqldump --single-transaction --quick --no-tablespaces \
   #   -h ... -u ... -p homeassistant > /tmp/ha.sql
   mysql -h 127.0.0.1 -P 3307 -u root -p homeassistant < /tmp/ha.sql
   ```
   Для восстановления поднимите MySQL 8.4 в контейнере или используйте любой
   доступный инстанс.
4. Импортируйте в ClickHouse (скрипт сам тянет данные через `mysql()`):
   ```bash
   python3 scripts/import_ha_mysql.py \
     --mysql-host 127.0.0.1 --mysql-port 3306 \
     --mysql-user ha_ro --mysql-password-file /run/secrets/mysql_ha_ro \
     --mysql-database homeassistant \
     --ch-url http://127.0.0.1:8124 \
     --ch-user ha --ch-password-file /run/secrets/ch_ha \
     --state-chunk 2000 --chunk-size 2000000 \
     --import-ha-statistics --no-ttl
   ```
   `--import-ha-statistics` переносит готовые часовые/5-минутные статистики
   HA (точный parity). `--no-ttl` сохраняет всю историю на время импорта.

   Для PostgreSQL (встроенный recorder HA поддерживает PostgreSQL) используйте
   `scripts/import_ha_postgres.py` с теми же опциями, заменив `--mysql-*` на
   `--pg-host/--pg-port/--pg-user/--pg-password-file/--pg-database`.
   Источнику нужна отдельная read-only роль; в ClickHouse на время импорта
   дополнительно выдайте `GRANT READ ON POSTGRES; GRANT CREATE TEMPORARY TABLE
   ON *.*;` (после импорта отзовите, как и MySQL-гранты):
   ```sql
   -- PostgreSQL:
   CREATE ROLE ha_ro LOGIN PASSWORD '...';
   GRANT CONNECT ON DATABASE homeassistant TO ha_ro;
   GRANT USAGE ON SCHEMA public TO ha_ro;
   GRANT SELECT ON ALL TABLES IN SCHEMA public TO ha_ro;
   -- ClickHouse на время импорта:
   GRANT READ ON POSTGRES;
   GRANT CREATE TEMPORARY TABLE ON *.*;
   ```
   `--dry-run`, `--resume`, `--rollup-only`, cutoff'ы и проверки безопасности
   работают так же, как для MySQL (`MySQL` в §7.1/§7.2 читайте как
   `MySQL/PostgreSQL`).
5. Включите overlay (§3), запустите HA, проверьте UI.

**Импорт возобновляемый и безопасный при повторе.** Скрипт хранит чекпоинты
фаз в `ha.import_checkpoint`; см. §7.1 про `--dry-run`, `--resume`,
`--rollup-only` и cutoff'ы перекрытия. Для production-миграции всё равно
делайте снапшот CH и MySQL до старта.

### 7.1 Возобновление, чекпоинты и перекрытие

* Перед записью запустите ту же команду с `--dry-run`: скрипт печатает JSON с
  counts и границами времени источника, состоянием целевых таблиц, статусом
  чекпоинтов и блокирующими ошибками, ничего не записывая.
* `--resume` продолжает прерванный импорт по таблице `import_checkpoint`
  (последний `metadata_id`/`event_id` каждой фазы плюс fingerprint опций).
  Повторите ту же команду с `--resume`; изменение cutoff'ов или размеров
  чанков отклоняется. Скрипт включает
  `non_replicated_deduplication_window=10000` на целевых таблицах и выдаёт
  каждому чанку детерминированный `insert_deduplication_token`, поэтому повтор
  чанка, вставленного прямо перед падением, — no-op. `--resume` после
  завершённого импорта ничего не делает.
* Непустая целевая БД отклоняется (код выхода 2, до любых записей), пока не
  передан `--resume` или явные cutoff'ы перекрытия `--states-before`,
  `--events-before`, `--statistics-before` (ISO-8601 или epoch-секунды, UTC).
  Строки с временем `>= cutoff` не импортируются:
  - states: `last_updated_ts < --states-before`;
  - events: `time_fired_ts < --events-before`;
  - statistics: часовые и 5-минутные строки с `start_ts < --statistics-before`;
  - daily rollup строит только дни, отсутствующие в `statistics_daily`.
  При импорте в ClickHouse, где уже есть живые данные HA, берите самый ранний
  timestamp в CH как cutoff:
  ```sql
  SELECT min(last_updated_ts) FROM ha.states;
  SELECT min(time_fired_ts) FROM ha.events;
  SELECT min(hour) FROM ha.statistics;
  SELECT min(bucket) FROM ha.statistics_5m;
  ```
  Строки MySQL строго раньше этих timestamp импортируются, существующие строки
  CH не меняются, строки на/после cutoff не импортируются. На время импорта
  остановите HA (`statistics_meta` — `ReplacingMergeTree`, обновляется из MySQL).
* `--rollup-only` пересчитывает отсутствующие дни `statistics_daily` из уже
  импортированной таблицы `statistics`, не трогая states/events и не подключаясь
  к MySQL: используйте после сбоя финального daily-rollup или после очистки
  битых дневных строк. Печатает прогресс по дням и JSON-сводку, идемпотентен
  (`days_missing: 0` при следующем запуске).
* Прогресс печатается по чанкам states/events, по таблицам статистики и по
  дням; финальная JSON-сводка содержит `rows_before`/`rows_after`/`rows_added`
  по фазам, время и итоговые counts таблиц. После проверенной миграции можно
  удалить `ha.import_checkpoint` (staging-таблицы удаляются автоматически, если
  не передан `--keep-stage`).

### 7.2 Безопасность миграции

- Используйте отдельного MySQL-пользователя только с `SELECT` на
  `homeassistant`; не используйте `root`. Для PostgreSQL — отдельную роль
  `ha_ro` с `CONNECT`/`USAGE`/`SELECT` на таблицы `public` (и
  `GRANT READ ON POSTGRES`, `GRANT CREATE TEMPORARY TABLE ON *.*` в ClickHouse
  только на время импорта); после импорта отзовите эти гранты.
- Передавайте пароли через `--mysql-password-file` / `--pg-password-file` и
  `--ch-password-file`, а не в командной строке/истории shell.
- Скрипт выставляет `log_queries=0` для своих запросов, поэтому текст
  `mysql(..., 'password')`/`postgresql(..., 'password')` не попадает в
  `system.query_log`. Пока запрос выполняется, он виден в
  `system.processes`/`SHOW PROCESSLIST`; не давайте этот доступ посторонним и
  выполняйте импорт в обслуживаемое окно.
- После импорта удалите source-гранты (`GRANT READ ON MYSQL`,
  `GRANT READ ON POSTGRES`, `GRANT CREATE TEMPORARY TABLE ON *.*`), смените
  пароль временного пользователя источника. Проверьте очистку на стороне ClickHouse:
  ```sql
  SHOW GRANTS FOR ha;
  ```
  В выводе не должно остаться `READ ON MYSQL`, `READ ON POSTGRES` и
  `CREATE TEMPORARY TABLE ON *.*`; если остались — отзовите:
  ```sql
  REVOKE READ ON MYSQL FROM ha;
  REVOKE READ ON POSTGRES FROM ha;
  REVOKE CREATE TEMPORARY TABLE ON *.* FROM ha;
  ```
- Не храните пароли в `configuration.yaml`; используйте `!secret` и
  `secrets.yaml` с ограниченными правами.

Для SQLite (дефолтная БД HA, `home-assistant_v2.db`) используйте
`scripts/import_ha_sqlite.py`: он читает файл read-only через stdlib `sqlite3`
и пишет в ClickHouse по HTTP батчами. Поддерживаются те же
`--dry-run`, `--resume` + `import_checkpoint`, идемпотентные чанки
(`insert_deduplication_token`), `--states-before/--events-before/--statistics-before`,
`--import-ha-statistics`, `--rollup-only`, `--no-ttl` и `--ch-password-file`:

```bash
python3 scripts/import_ha_sqlite.py \
  --sqlite-path /config/home-assistant_v2.db \
  --ch-url http://127.0.0.1:8124 \
  --ch-user ha --ch-password-file /run/secrets/ch_ha \
  --chunk-size 50000 --import-ha-statistics --no-ttl
```

Перед запуском можно прогнать `--dry-run` с теми же флагами. Ручной
`sqlite3` → TSV/CSV остаётся запасным вариантом; схема колонок та же.

## 8. Откат

Если ClickHouse уже наполнен, экспортируйте его обратно в стоковую схему HA
2026.11/2026.12 (`SCHEMA_VERSION=53`): SQLite-файл или SQL-дамп для
MySQL/PostgreSQL.

### SQLite

```bash
python3 scripts/export_clickhouse_sqlite.py \
  --ch-url http://127.0.0.1:8124 \
  --ch-user ha --ch-password-file /run/secrets/ch_ha \
  --sqlite-path /config/home-assistant_v2.db.new
```

### MySQL / PostgreSQL

```bash
python3 scripts/export_clickhouse_sql.py \
  --target postgresql \
  --ch-url http://127.0.0.1:8124 \
  --ch-user ha --ch-password-file /run/secrets/ch_ha \
  --sql-path /tmp/ha-export.sql

# загрузите в НОВУЮ пустую БД:
psql -v ON_ERROR_STOP=1 -U ha -d homeassistant -f /tmp/ha-export.sql
# или:
mysql -uroot -p --default-character-set=utf8mb4 homeassistant < /tmp/ha-export.sql
```

Для MySQL укажите `--target mysql`. Дамп содержит DDL стоковой схемы HA и
INSERT'ы; для PostgreSQL дополнительно синхронизируются identity-последовательности,
поэтому после загрузки HA может сразу писать новые строки. Целевую БД создавайте
пустой; повторный экспорт в существующий SQL-файл требует `--overwrite`.

Все экспортёры пишут во временный файл и атомарно переименовывают его;
`--dry-run` показывает counts/цель без записи. Переносятся
`states`/`state_attributes`/`states_meta`, `events`/`event_types`/`event_data`,
`statistics_meta`, часовые `statistics` и `statistics_short_term`, а также
`statistics_runs` (чтобы стоковый HA не пересчитывал старую статистику).
Не переносятся `last_reported_ts` и `old_state_id` (в ClickHouse их нет);
`sum`/`last_reset_ts` для `has_sum` и круговая средняя восстанавливаются из
`sin_state`/`cos_state`/дельт состояний. Round-trip тесты: SQLite
(`run_migration_sqlite_test.sh`) и MySQL/PostgreSQL (`run_migration_test.sh` /
`run_migration_postgres_test.sh`).

1. Остановите HA.
2. Уберите `custom_components/recorder` и `custom_components/recorder_clickhouse`.
3. Верните прежний `recorder:` (SQLite/MySQL) и БД.
4. Shim: `python scripts/install.py --uninstall --apply`.
5. ClickHouse можно остановить; данные останутся в томе.

## 9. Бэкапы и обслуживание

* Бэкап CH: снапшот тома `clickhouse/data` или `BACKUP TABLE ha.states TO Disk(...)`.
* Штатный бэкап HA **не включает** ClickHouse — добавьте отдельный шаг.
  Backup-интеграция HA вызывает `recorder.lock_database()`/`unlock_database()`;
  в ClickHouse это намеренные no-op (монопольная блокировка не нужна, снапшот
  они не создают). Восстанавливайте том/снапшот ClickHouse при остановленном
  HA, затем запускайте HA или используйте обратный экспорт (§8).
* Прореживание: raw 30 дней → `states_5m` (`ReplacingMergeTree`), дальше TTL
  5 лет; job раз в 6 часов и инкрементальный (watermark `states_5m` в
  `statistics_watermark`), поэтому повторные запуски не дублируют строки.
  При первом старте после миграции старые raw-партиции будут прорежены и
  удалены: полная сырая история в `states` не сохраняется, история старше
  30 дней остаётся в `states_5m`.
* Статистика: 5 минут — 5 лет, час/сутки — 5 лет; job раз в 5 минут.
* Ориентиры по диску (замер на t320 2026-12-17, ~1235 сущностей, ~230 тыс.
  состояний/сутки; сжатие ZSTD уже учтено):

  | Таблица | Строк | Размер | Период замера | Прогноз на 5 лет |
  |---|---:|---:|---|---:|
  | `states` (raw 30 дней) | 10,97 млн | 271 MiB | ~47 дней | ~0,17 ГиБ (steady state) |
  | `states_5m` | 1,58 млн | 43,7 MiB | ~71 день | ~1,1 ГиБ |
  | `statistics_5m` | 9,8 млн | 224 MiB | ~101 день | **~4,0 ГиБ** |
  | `statistics` | 5,2 млн | 70,6 MiB | ~3,1 года | ~0,12 ГиБ |
  | `statistics_daily` | 218 тыс. | 2,8 MiB | ~3,1 года | <5 МиБ |
  | `events` | 299 тыс. | 8,8 MiB | ~101 день | ~0,16 ГиБ |

  Итого данные HA на 5 лет ≈ **5,5–6 ГиБ**; основной вклад даёт
  `statistics_5m` (≈2,2 MiB/сутки). Реальный объём масштабируется по числу
  сущностей и частоте обновлений; держите запас ≥30% на merge/бэкапы и
  отдельно ограничивайте системные логи (`system.query_log` на t320,
  например, занимал 7,25 ГиБ). Для оценки:
  ```sql
  SELECT table, sum(rows) rows, formatReadableSize(sum(bytes_on_disk)) sz
  FROM system.parts WHERE database='ha' AND active GROUP BY table
  ORDER BY sum(bytes_on_disk) DESC;
  ```
* Мониторинг:
  ```sql
  SELECT * FROM system.mutations WHERE database='ha' AND NOT is_done;
  SELECT table, count() parts, sum(rows) FROM system.parts
  WHERE database='ha' AND active GROUP BY table;
  ```
* Обновление HA: overlay переживает, shim — повторить `install.py --apply`.

### 9.1 Версии схемы и миграции

Текущая версия схемы хранится в `ha.schema_version`:

```sql
SELECT max(version) FROM ha.schema_version;
```

При старте `ensure_schema()`:

* на чистой или старой (без версии) БД применяет актуальную базовую схему,
  исторические добавления колонок и forward-миграции до актуальной версии;
  лог: `ClickHouse schema initialized at vN`;
* на версионированной БД по порядку применяет недостающие forward-миграции из
  `migrations.py` и фиксирует каждую версию; лог:
  `ClickHouse schema upgraded vN -> vM`. Миграции идемпотентны, поэтому
  прерванный апгрейд безопасно повторится при следующем старте;
* отклоняет БД со схемой новее установленного кода (`SchemaVersionError`), чтобы
  откат на старую версию не повредил данные.

Перед обновлением HA/бэкенда между версиями схемы сделайте снапшот/бэкап
ClickHouse; отдельные SQL-команды для апгрейда запускать не нужно.

### 9.2 Диагностика и кэш метаданных

Административная websocket-команда статуса (работает в overlay, shim и parallel):

```json
{"id": 1, "type": "recorder_clickhouse/status"}
```

Ответ содержит: `schema_version`/`schema_target_version`, `ingestor` (`backlog`,
`flush_count`, `failed_flushes`, `last_flush_ts`, `last_flush_seconds`,
`last_flush_rows`, `total_flushed`, `dropped_rows`, `last_error`), `cache`
(`statistics_meta`: `entries/hits/misses/evictions`), `clickhouse` (`ok`,
`latency_ms`), `tables` (`rows/bytes/parts` по `system.parts`), `settings` и
`async_insert`. Пароли и секреты не выводятся; можно передать
`"include_tables": false` или `"probe": false`.

`statistics_meta` кэшируется thread-safe LRU (8192 записей) на объекте storage:
`get_from_cache_threadsafe` читает только память (безопасно для event loop),
промахи и `load_meta`/`get_metadata` заполняют кэш из executor, а ingest-flow,
`import_statistics`, смена единиц, rename/delete и backfill обновляют или
сбрасывают записи.

## 10. Troubleshooting

| Симптом | Причина / решение |
|---|---|
| `clickhouse-connect not installed` | HA не поставил requirements (нет интернета/HAOS офлайн) или используется shim — поставьте в venv/образ |
| Recorder всё ещё SQLite | loader не подхватил overlay — проверьте `/config/custom_components/recorder/manifest.json` и лог, используйте shim |
| `Too many parts` | включите `async_insert` (сервер/конфиг) и проверьте `flush_max_rows` |
| Пустая история после старта | не прошёл импорт; проверьте `ha.states`, `ha.states_all` |
| Logbook пустой/ошибки | адаптер версионно-зависим; проверьте `logbook/models.py` позиции колонок в вашей версии HA |
| Статистика не обновляется | job раз в 5 минут; проверьте `statistics_watermark` и лог `Statistics job failed` |
| `Code: 81 UNKNOWN_DATABASE` | не совпадает `database` в `db_url` и DDL; схема создаётся с `ha` либо именем из конфига |
| `Code: 516 AUTHENTICATION_FAILED` | неверный пароль в `db_url`/`clickhouse.password` или у пользователя нет прав на БД `ha` |
| `Not enough privileges: SHOW COLUMNS` | добавьте `GRANT SHOW COLUMNS ON ha.*` |
| `Caught blocking call ... get_from_cache_threadsafe` | старый overlay; обновите код до версии с кэш-промахом, выполняемым в executor |
| `AttributeError: ... statistics_meta_manager` | HA 2026.12+; обновите overlay до версии с `_StatisticsMetaManager` |
| `ModuleNotFoundError: custom_components` при миграции | обновите `scripts/import_ha_*.py` (добавляют корень репозитория в `sys.path`) |
