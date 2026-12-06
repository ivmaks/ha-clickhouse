# Установка в живой Home Assistant

Проверено на HA **2026.11.x** и ClickHouse **25.8 LTS**; DDL совместим с
**26.4 / 26.5** (эксплуатируется на 26.5.7.64). Оба варианта установки
(overlay и shim) проверены на HA 2026.11.2 + ClickHouse 25.8.33.6. Понадобится
`clickhouse-connect==1.14.0` (ставится из `manifest.json`).

> Это неофициальный бэкенд recorder. Перед установкой сделайте снапшот HA и
> резервную копию текущей БД recorder (SQLite/MySQL). Откат описан в §8.

## 1. Требования

| Компонент | Требование |
|---|---|
| Home Assistant | 2026.11.x (проверено), Python 3.13 |
| ClickHouse | 25.8 LTS (тесты), 26.4 / 26.5 (DDL-совместимы; эксплуатация на 26.5.7.64) |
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

Пользователю `ha` нужен доступ к `system.parts` — иначе прореживание и
удаление старых партиций падают с `Not enough privileges`:

```sql
GRANT SELECT ON system.parts TO ha;
```

Если пользователь описан в `users.d`/`users.xml`, SQL-грант не применится
(`users_xml` read-only) — добавьте в его блок:

```xml
<grants>
  <query>GRANT SELECT ON system.parts</query>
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

### Вариант A — overlay `custom_components/recorder` (основной)

HA отдаёт приоритет custom-интеграциям с тем же доменом, чем и пользуется
overlay: `recorder:` начинает обслуживаться ClickHouse-бэкендом.

```bash
cd /config
git clone https://github.com/ivmaks/ha-clickhouse.git ha-clickhouse
cp -r ha-clickhouse/custom_components/recorder \
      ha-clickhouse/custom_components/recorder_clickhouse custom_components/
```

Для HAOS: через Samba/SSH add-on скопируйте оба каталога в `/config/custom_components`.
Для HA Container: смонтируйте `/config` (уже смонтирован) либо соберите образ
(§4).

### Вариант B — shim (если loader не переопределил recorder)

```bash
python scripts/install.py                 # dry-run
python scripts/install.py --apply         # внутри venv/контейнера HA
python scripts/install.py --uninstall --apply
```

Shim добавляет 2 строки в `homeassistant/components/recorder/__init__.py`,
делает бэкап файла и переживает только до обновления HA (потом повторить).
В shim-режиме `clickhouse-connect` не ставится автоматически — установите его
в venv/контейнер HA заранее:

```bash
python -m pip install clickhouse-connect==1.14.0
```

## 4. HA Container: сохранение зависимости

HA ставит `requirements` из manifest в свой venv при старте, но в контейнере
venv эфемерен. Для постоянной установки соберите образ:

```dockerfile
FROM ghcr.io/home-assistant/home-assistant:2026.11.3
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

## 7. Миграция истории (MySQL/SQLite)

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
   python scripts/import_ha_mysql.py \
     --mysql-host 127.0.0.1 --mysql-port 3307 \
     --mysql-user root --mysql-password "$MYSQL_PASSWORD" \
     --mysql-database homeassistant \
     --ch-url http://127.0.0.1:8123 \
     --ch-user ha --ch-password "$CLICKHOUSE_PASSWORD" \
     --state-chunk 2000 --chunk-size 2000000 \
     --import-ha-statistics --no-ttl
   ```
   `--import-ha-statistics` переносит готовые часовые/5-минутные статистики
   HA (точный parity). `--no-ttl` сохраняет всю историю на время импорта.
5. Включите overlay (§3), запустите HA, проверьте UI.

Для SQLite: `sqlite3` → TSV/CSV → `clickhouse-client --query "INSERT ... FORMAT TSV"`
или `sqlite` table function; схема колонок та же.

## 8. Откат

1. Остановите HA.
2. Уберите `custom_components/recorder` и `custom_components/recorder_clickhouse`.
3. Верните прежний `recorder:` (SQLite/MySQL) и БД.
4. Shim: `python scripts/install.py --uninstall --apply`.
5. ClickHouse можно остановить; данные останутся в томе.

## 9. Бэкапы и обслуживание

* Бэкап CH: снапшот тома `clickhouse/data` или `BACKUP TABLE ha.states TO Disk(...)`.
* Штатный бэкап HA **не включает** ClickHouse — добавьте отдельный шаг.
* Прореживание: raw 30 дней → `states_5m`, дальше TTL 5 лет; job раз в 6 часов.
* Статистика: 5 минут — 5 лет, час/сутки — 5 лет; job раз в 5 минут.
* Мониторинг:
  ```sql
  SELECT * FROM system.mutations WHERE database='ha' AND NOT is_done;
  SELECT table, count() parts, sum(rows) FROM system.parts
  WHERE database='ha' AND active GROUP BY table;
  ```
* Обновление HA: overlay переживает, shim — повторить `install.py --apply`.

## 10. Troubleshooting

| Симптом | Причина / решение |
|---|---|
| `clickhouse-connect not installed` | HA не поставил requirements (нет интернета/HAOS офлайн) или используется shim — поставьте в venv/образ |
| Recorder всё ещё SQLite | loader не подхватил overlay — проверьте `custom_components/recorder/manifest.json` и лог, используйте shim |
| `Too many parts` | включите `async_insert` (сервер/конфиг) и проверьте `flush_max_rows` |
| Пустая история после старта | не прошёл импорт; проверьте `ha.states`, `ha.states_all` |
| Logbook пустой/ошибки | адаптер версионно-зависим; проверьте `logbook/models.py` позиции колонок в вашей версии HA |
| Статистика не обновляется | job раз в 5 минут; проверьте `statistics_watermark` и лог `Statistics job failed` |
| `Code: 81 UNKNOWN_DATABASE` | не совпадает `database` в `db_url` и DDL; схема создаётся с `ha` либо именем из конфига |
| `Code: 516 AUTHENTICATION_FAILED` | неверный пароль в `db_url`/`clickhouse.password` или у пользователя нет прав на БД `ha` |
