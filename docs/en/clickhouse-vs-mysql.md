# Why ClickHouse for the HA recorder

Status: decision record. Measurements come from a real Home Assistant
2026.11.2 dump (MySQL 8.4.6, 90 days).

## 1. Goals

| # | Goal |
|---|---|
| G1 | **Never delete history** — no TTL-by-default purge |
| G2 | **Downsampling instead of deletion** — raw → 5m → 1h → 1d; keep the timeline |
| G3 | Full stock UI: History, Statistics, Energy; Logbook with caveats |
| G4 | Migration from MySQL without losing history |
| G5 | Predictable operations, no Python statistics worker |

## 2. Methodology

* 90-day real dump, both servers on the same host.
* MySQL: stock HA schema plus the indexes needed for a fair comparison.
* ClickHouse 25.8: `MergeTree`, `ORDER BY (entity_id, last_updated_ts)`, no TTL
  during the test.
* Server-side timings (MySQL `NOW(6)`, ClickHouse `system.query_log`); queries
  read real columns (`SUM(LENGTH(...))`), not only indexes.

Dataset:

| Table | Rows |
|---|---|
| `states` | 19,640,688 (≈240k/day, 1,235 entities) |
| `events` | 255,226 |
| `state_attributes` | 189,932 (173 distinct keys) |
| `statistics` | 5,049,998 |
| `statistics_short_term` | 8,625,021 |

## 3. Storage

| | MySQL | ClickHouse |
|---|---|---|
| `states` data | 1,967 MiB | **460 MiB** |
| `states` indexes | 1,955 MiB | 0 |
| `state_attributes` | 75 MiB | — |
| **Total** | **~4.0 GiB** | **460 MiB** |

~8.7× smaller with indexes, ~4.4× smaller on raw data. Columnar compression and
no normalized join tables.

Insert: 19.6M rows into ClickHouse via `mysql()` — **33 s** (~600k/s); MySQL
dump import — 4 m 45 s.

## 4. Read performance

| Query | MySQL | ClickHouse | Gain |
|---|---|---|---|
| history, 1 entity, 1 day | 16 ms | 4 ms | 4× |
| history, 10 entities, 1 day | 129 ms | 14 ms | 9× |
| history, 10 entities, 7 days | 949 ms | 14 ms | **68×** |
| state changes, all, 1 hour | 19 ms | 14 ms | 1.4× |
| state changes, all, 1 day | 275 ms | 12 ms | **23×** |
| statistics, 50 ids, 30 days | 150 ms | 9 ms | **17×** |
| 5-minute stats, 10 ids, 1 day | 41 ms | 7 ms | 6× |
| events, 1 day | 5.2 ms | 8 ms | 0.65× |

ClickHouse wins on multi-entity/long-range UI queries and aggregates; point
queries gain ~4×; tiny tables can be slower.

## 5. Findings from the real dump

### 5.1 `last_changed_ts` is delta-encoded

HA stores NULL when the state changed at that update, and the previous change
timestamp when only attributes changed. Change queries filter
`last_changed_ts IS NULL` over `last_updated_ts`; storing the same encoding
saves ~95 MiB on 19.6M rows (460 vs 555 MiB). `minmax(last_changed_ts)` is
useless and was removed.

### 5.2 HA statistics are step-function and time-weighted

`sensor/recorder.py` includes the last state before the window, all changes
inside, and weights `mean` by duration; empty 5-minute buckets carry the value.
Point-sample MVs differ: `min/max` in 15–19% of buckets, `mean` in 92%, 5-minute
rows missing. This led to the job-based model (see `statistics-parity.md`).

### 5.3 Attributes

173 distinct keys, p50 415 B. JSON/Nested provides no query benefit and makes
inserts 50–75× slower; `String ZSTD(3)` plus write-time extraction
(`state_num`, `statistics_meta`) stays.

### 5.4 Events and contexts

255k events, 98% `call_service`; `state_changed` is not stored in `events`.
Context reuse ~1.5%, context bloom index is optional.

## 6. Consequences

* Step-function statistics: `statistics_5m` + 5-minute job, hourly/daily rollups,
  circular mean support, unit conversion for `sum/change`.
* History reads `states_all` (raw + downsampled); old periods survive raw
  deletion at 5-minute resolution.
* Downsampling: raw 30 days (default), aggregates 5 years; TTL 5 years as a hard
  limit. `auto_purge: false` disables both.
* Logbook: adapter replaces `EventProcessor.get_events`; verified live on HA
  2026.11.2/2026.12.2/2026.12.3 (`logbook/get_events`, `logbook/get_action_calls`).

## 7. Retention model

| Tier | Default | 90 days | Per year |
|---|---|---|---|
| raw `states` | 5y TTL, downsampled after 30 days | 460 MiB | ~1.8 GiB |
| `statistics_5m` | 5 years | ~46 MiB | ~0.19 GiB |
| hourly `statistics` | 5 years | 14 MiB | ~0.06 GiB |
| `statistics_daily` | 5 years | 1.1 MiB | ~0.005 GiB |

Estimate: `raw_year_GB ≈ states_per_day × 365 × 25 B / 1e9`.

## 8. Risks and alternatives

| Option | Pros | Cons |
|---|---|---|
| ClickHouse, raw forever | no history loss | ~1.8 GiB/year per 1.2k entities |
| ClickHouse + downsampling (chosen) | timeline forever, bounded size | old History is 5-minute resolution |
| MySQL/PostgreSQL | mature, SQLAlchemy | 4–8× more space, 9–68× slower UI queries |
| Hybrid PG + CH | keeps stock recorder | two systems, dual writes |

## 9. Acceptance criteria

1. No background process deletes history while TTL is 5 years.
2. Downsampling preserves the timeline (at least hourly aggregates).
3. Statistics parity on the dump: min/max exact, mean ≤0.1%, state/sum exact.
4. History/Energy/Statistics work after migration.
5. MySQL import is idempotent and row counts match.
6. Storage growth follows the estimates.

## 10. Reproduction

```bash
podman run -d --name ha-mysql -e MYSQL_ROOT_PASSWORD=... -p 3307:3306 \
  -v "$PWD/tmp:/dump:ro" mysql:8.4.6
podman exec ha-mysql bash -c 'mysql -uroot -p... homeassistant < /dump/ha-recorder.sql'

podman run -d --name ch-real --network host clickhouse/clickhouse-server:25.8
clickhouse-client --multiquery < custom_components/recorder_clickhouse/schema.sql

python scripts/import_ha_mysql.py --mysql-host 127.0.0.1 --mysql-port 3307 \
  --mysql-password ... --ch-url http://127.0.0.1:8123 \
  --state-chunk 2000 --stats-days 400 --no-ttl
```
