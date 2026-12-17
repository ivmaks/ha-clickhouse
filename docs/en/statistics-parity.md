# Statistics parity: step-function model

Status: implemented (job, seed carry-in, backfill). A parity slice on a real
dump passed (1 hour and 7 days); a full 90-day run is documented below.

## Problem

HA computes statistics over a **step function**: a value is held until the next
change, `mean` is time-weighted, empty 5-minute buckets carry the previous
value (`sensor/recorder.py`, `_time_weighted_arithmetic_mean`). A
materialized view only sees inserted points, so point-sample statistics differ.

Measured on a real dump:

| Check | Point-sample MV |
|---|---|
| `has_sum=true`, `state` | 0 diffs |
| `has_sum=false`, `min/max` | 15–19% buckets differ |
| `has_sum=false`, `mean` | 92% buckets differ |
| 5-minute rows | gaps, HA writes every bucket |
| `sum` deltas (energy) | 97% match |

## Target model

* `statistics_5m` — AggregateFunction table (one row per entity per completed
  5-minute bucket, including carry-only buckets).
* 5-minute job (every 5 minutes): carry-in state + changes inside the window,
  `mean = Σ(v·dur)/300`, `min/max`, `first/last`, `samples`, weighted `sin/cos`.
* Hourly — average of 5-minute means, min/max of 5-minute values, last
  state/sum (same as `_compile_hourly_statistics`).
* Daily — average of hourly means, min/max, last state/sum (`statistics_daily`
  is populated by the job/importers; the read path derives day/week/month/year
  from hourly rows so the current partial day is included).
* Circular means (`measurement_angle`): `sin_state`/`cos_state`, `atan2` at read.
* `statistics_watermark` makes the job idempotent.

## Validation

One hour, all statistic ids:

| Check | Before (MV) | After (job) |
|---|---|---|
| 5m `min` | 15–19% | **0 / 4008** |
| 5m `max` | — | 6 / 4008 |
| 5m `state` | — | **0 / 4008** |
| 5m `mean` | 92% | mean abs error **0.021** |
| 1h `min/max/state` | — | **0 / 334** |
| 1h `mean` | — | mean abs error **0.009** |

Full 90-day backfill: 9,002,383 rows in 1 m 23 s.

| Segment | 5m buckets | state | min/max | mean err |
|---|---|---|---|---|
| November (raw) | 2,867,397 | 0 | 1,129 / 1,621 | 0.0058 |
| Sep–Oct (downsampled) | 5,511,838 | 0 | 330,332 / 382,977 | 1.22 |

Raw data matches HA within hundredths; after 5-minute downsampling old
`min/max/mean` are approximate (expected), `state` and `sum` deltas stay exact.

Importing HA's own statistics (`--import-ha-statistics`) is exact: 5,049,998
hourly + 8,625,021 five-minute rows, counts equal, 239,167 November buckets with
**0 diffs**.

## Backfill

```bash
python scripts/backfill_statistics.py --days 90
```

Bulk mode processes one day per query (`arrayJoin` over 5-minute buckets),
roughly 1 s/day; `--per-bucket` is the slow debug path.

## Not covered

* Imported external statistics keep their own plain table (`statistics_import`).
* Logbook is implemented separately by `logbook_api.py` and verified live.
