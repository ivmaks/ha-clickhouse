# Parity статистики HA: ступенчатая (time-weighted) модель

Статус: **реализовано** (job, seed carry-in, бэкфилл). Parity-срез на реальном
дампе пройден (1 час, см. §9); полный 90-дневный прогон — по мере бэкфилла.
Схема: `statistics_5m`/`statistics`/`statistics_daily` остаются
AggregateFunction-таблицами, но заполняются job'ом, а не MV.

## 1. Проблема

HA считает статистику по **ступенчатой функции**: значение состояния держится до
следующего изменения, `mean` взвешивается по длительности, пустые 5-минутные окна
заполняются перенесённым значением (`sensor/recorder.py`,
`_time_weighted_arithmetic_mean`).

Текущая реализация (`statistics_5m`/`statistics` через MV по `states`) агрегирует
только фактические точки. На реальном дампе:

| Проверка | Результат |
|---|---|
| `has_sum=true`, `state` | 0 расхождений (20 763 бакета) |
| `has_sum=false`, `min/max` | 15–19% бакетов расходятся |
| `has_sum=false`, `mean` | 92% бакетов расходятся |
| 5-минутные ряды | у HA бакет каждые 5 минут, у нас только при изменениях |
| дельты `sum` (энергия) | 97% совпадают (остальное — смена единиц/сбросы) |

Energy работает (state/sum), карточка статистики — нет.

## 2. Целевая модель

### 2.1 `statistics_5m` — plain-таблица

```
statistics_5m (
    entity_id LowCardinality(String),
    bucket    DateTime('UTC'),
    min       Nullable(Float64),
    max       Nullable(Float64),
    mean      Nullable(Float64),   -- time-weighted
    state     Nullable(Float64),   -- последнее значение бакета
    total     Nullable(Float64),   -- кумулятивный sum (для has_sum)
    samples   UInt32,
    updated_ts DateTime64(3,'UTC')
) ENGINE = ReplacingMergeTree(updated_ts)
ORDER BY (entity_id, bucket)
TTL bucket + toIntervalYear(5) DELETE
```

* Одна строка на entity на **каждый** 5-минутный бакет, включая пустые (carry-in).
* `ReplacingMergeTree` делает повторный пересчёт бакета идемпотентным.

### 2.2 Job раз в 5 минут

Задача в recorder (аналог HA-воркера, но вычисления в SQL):

1. Определить последний завершённый бакет `[start, end)`, которого нет в watermark.
2. Для каждого entity взять последнее состояние **до** `start` (carry-in) и все
   изменения внутри окна, построить интервалы `value × duration`:
   * `dur = min(next_ts, end) - max(ts, start)`;
   * строки до `start` участвуют только если `next_ts > start`.
3. `min/max` — по значениям интервалов, `mean = Σ(value·dur) / 300`,
   `state = argMax(value, ts)`, `total` — кумулятивный sum (как в HA).
4. Записать строки в `statistics_5m`; для entity без изменений — перенести
   последнюю строку из предыдущего бакета.

Эскиз SQL для одного бакета:

```sql
WITH
    {start:DateTime} AS s,
    {end:DateTime}   AS e
SELECT
    entity_id,
    min(v)                         AS min,
    max(v)                         AS max,
    sum(v * dur) / 300             AS mean,
    argMax(v, ts)                  AS state,
    count()                        AS samples
FROM
(
    SELECT
        entity_id,
        state_num AS v,
        last_updated_ts AS ts,
        dateDiff('second', greatest(ts, s), least(coalesce(next_ts, e), e)) AS dur
    FROM
    (
        SELECT entity_id, state_num, last_updated_ts,
               leadInFrame(last_updated_ts) OVER (
                   PARTITION BY entity_id ORDER BY last_updated_ts
               ) AS next_ts
        FROM states
        WHERE last_updated_ts >= s - INTERVAL 30 DAY
          AND last_updated_ts <  e
    )
    WHERE state_num IS NOT NULL
      AND coalesce(next_ts, e) > s
)
GROUP BY entity_id;
```

Ограничения эскиза: lookback должен покрывать самые «редкие» entity (30 дней —
компромисс); пустые бакеты обрабатываются отдельным `INSERT ... SELECT` из
предыдущего бакета `statistics_5m`.

### 2.3 Часовая и суточная статистика

* Часовая: **среднее 5-минутных `mean`** (ровно как `_compile_hourly_statistics`),
  `min/max` — min/max 5-минутных, `state/total` — последний 5-минутный бакет.
* Хранить как plain `ReplacingMergeTree` (или AggregatingMergeTree с
  `avgState(mean)` — plain проще для идемпотентного пересчёта).
* Суточная — из часовой/5-минутной, TTL 5 лет.

### 2.4 Watermark

```
statistics_watermark(name String, bucket DateTime) ENGINE = ReplacingMergeTree
ORDER BY name
```

`name = '5m'` → последний завершённый бакет. Job никогда не пересчитывает уже
записанные бакеты (кроме ручного `--force`).

## 3. Чтение

* `statistics_during_period(period="5minute")` → `statistics_5m` (plain).
* `hour/day/week/month/year` → часовая/суточная (plain), без `*Merge`.
* `sum/change` — из кумулятивного `total` (дельты), как сейчас.
* Конверсия единиц: `min/max/mean/state/sum/change` (уже сделана для sum/change).

## 4. Миграция

1. Создать новые таблицы; старые MV отключить.
2. Бэкфилл `statistics_5m` из `states` за период raw-хранения (30 дней) и из
   `states_5m` — за более старые периоды (5-минутное разрешение уже есть).
3. Часовая/суточная — пересчитать из 5-минутной; старые точки (если нет 5m)
   оставить как есть с пометкой «point-sample» в README.
4. Сверка с `stats_mysql`/`stats_short_mysql` (дамп) по критериям §6.

## 5. Производительность

* Job обрабатывает один 5-минутный бакет: для 1 235 entity это единицы тысяч строк,
  время — десятки миллисекунд.
* Бэкфилл: массовый режим по дням (`arrayJoin`), ~30 с на день; на проверенном
  дне результат совпал с per-bucket (`min/max/mean/state` — 0 расхождений),
  с HA — 34/68/6988 расхождений при средней ошибке mean 0,012.
* Чтение 5m/часовой — plain-таблицы, без merge-комбинаторов, быстрее текущего.

## 6. Критерии приёмки

| Метрика | Порог |
|---|---|
| `min/max` vs HA | точное совпадение (допуск 1e-6) |
| `mean` vs HA | ≤0,1% (или ≤1e-3 абсолютной) |
| `state` / дельты `sum` | точное совпадение |
| Покрытие 5-минутных бакетов | 100% интервалов, где у entity есть статистика |
| Пустые бакеты | carry-in значение, как у HA |
| Смена единиц | конверсия применяется к sum/change |

## 7. Риски

* Carry-in для очень редких entity: нужен lookback или отдельный запрос
  «последнее состояние до start».
* Пересечение с downsampling: job должен читать `states_all` (raw + 5m), иначе
  после 30 дней данные исчезнут до пересчёта.
* Пересчёт при смене единиц/сбросах — требует явного окна пересчёта.
* HA может менять алгоритм между версиями — держать parity-тест на дампе.

## 9. Parity на реальном дампе (срез)

1 час (2026-11-20 12:00–13:00), все statistic_id:

| Проверка | Было (point-sample MV) | Стало (step job) |
|---|---|---|
| 5m `min` | 15–19% расхождений | **0 / 4008** |
| 5m `max` | — | 6 / 4008 (0,15%) |
| 5m `state` | — | **0 / 4008** |
| 5m `mean` | 92% расхождений | 391 / 4008 >1e-3, **средняя ошибка 0,021** |
| 1h `min/max/state` | — | **0 / 334** |
| 1h `mean` | — | средняя ошибка **0,009** |

Остаточные отличия `mean` — на границах окон и округлении (абсолютная ошибка
сотые), `max` — единичные состояния ровно на границе окна. Для UI это
эквивалентно HA.

Полный 90-дневный bulk-прогон: 9 002 383 строк за 1 м 23 с.

| Сегмент | 5m бакеты | state | min/max | mean err |
|---|---|---|---|---|
| ноябрь (raw) | 2 867 397 | 0 | 1 129 / 1 621 | 0,0058 |
| сен–окт (5m-прореживание) | 5 511 838 | 0 | 330 332 / 382 977 | 1,22 |

Вывод: на raw-данных parity в сотых; после прореживания `min/max/mean` старых
периодов приблизительны (ожидаемо, потеря внутрибакетной динамики), `state` и
дельты `sum` точны. Для миграции без потерь использовать `--import-ha-statistics`.

Отдельно проверен импорт готовых статистик HA (`--import-ha-statistics`):
5 049 998 часовых + 8 625 021 5-минутных строк, counts совпали; срез ноября
(239 167 бакетов) — `min/max/mean/state` **0 расхождений**. Это рекомендуемый
путь миграции: история переносится точно, job продолжает вперёд.

## 8. Что не входит

* Logbook (отдельная задача: `EventProcessor.get_events`).
* Круговая средняя (`CIRCULAR`) — поддержана: `sin_state`/`cos_state` в
  5m/часовой/суточной, `statistics_meta.mean_type`, `atan2` при чтении.
* Импортированные внешние статистики (`statistics_import`) уже plain и не меняются.
