# Home Assistant recorder on ClickHouse

A ClickHouse backend for the Home Assistant recorder. It replaces the
SQLAlchemy storage, the 13-table normalized schema and the Python statistics
worker with a columnar analytics design: `MergeTree`, `LowCardinality`, ZSTD,
`AggregatingMergeTree` and materialized reads.

Status: **experimental**. It overrides the core `recorder` integration and is
not supported by Home Assistant. Read the limitations before using it.

## Documents

* Install in a live HA: [`docs/en/install-live.md`](docs/en/install-live.md)
* Why ClickHouse (benchmarks vs MySQL, real dump): [`docs/en/clickhouse-vs-mysql.md`](docs/en/clickhouse-vs-mysql.md)
* Statistics parity (step function): [`docs/en/statistics-parity.md`](docs/en/statistics-parity.md)
* Publishing and upstream chances: [`docs/en/upstream-strategy.md`](docs/en/upstream-strategy.md)
* Public release checklist: [`TODO.md`](TODO.md)
* Русская документация: [`README.md`](README.md), [`docs/ru/`](docs/ru/)

## What it does

| HA feature | Status |
|---|---|
| History (states, `lagInFrame`) | ✅ |
| Statistics / Energy (step-function job) | ✅ |
| Circular mean (`measurement_angle`) | ✅ |
| Recorder services (purge, import, adjust) | ✅ |
| Logbook | ⚠️ adapter, runtime validation pending |
| Downsampling 30 days + 5y TTL | ✅ |
| `async_insert` support + startup warning | ✅ |

## Measured on a real 90-day dump (HA 2026.11.2, MySQL 8.4.6)

| Metric | MySQL | ClickHouse |
|---|---|---|
| `states` + attributes | ~4.0 GiB (with indexes) | **460 MiB** |
| History, 1 entity, 1 day | 16 ms | **4 ms** |
| History, 10 entities, 7 days | 949 ms | **14 ms** |
| Statistics, 50 ids, 30 days | 150 ms | **9 ms** |
| Statistics parity (raw month) | — | `state` 0 diffs, mean err 0.006 |

## Architecture

```mermaid
flowchart LR
  BUS[HA event bus] --> ING[BatchIngestor<br/>3 s / 1000 rows]
  ING --> S[(states)]
  S --> JOB[[statistics_job<br/>5 min step function]]
  JOB --> ST[(statistics_5m)]
  JOB --> SH[(statistics hourly)]
  S --> ALL[(states_all)]
  ALL --> READ[history_api]
  READ --> UI[History / Logbook]
```

## Installation

See [`docs/en/install-live.md`](docs/en/install-live.md)
(Russian: [`docs/ru/install-live.md`](docs/ru/install-live.md)).

## Tests

```bash
python3 -m unittest discover -s tests -t .
./scripts/run_integration_test.sh   # ClickHouse 25.8 in Podman
```

## License

MIT.
