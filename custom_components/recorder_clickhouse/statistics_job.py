"""Step-function statistics jobs (5m, hourly, daily).

Home Assistant computes statistics over a step function: a value is held until
the next state change, ``mean`` is time-weighted and empty 5-minute buckets
carry the previous value. A materialized view cannot see the "next" state, so
the buckets are produced by this small SQL job (scheduled every 5 minutes).

Circular means (``measurement_angle``) are aggregated as time weighted
``sin``/``cos`` sums; readers reconstruct ``atan2``.

Idempotency: one bucket/hour/day is computed once; the last processed bucket is
stored in ``statistics_watermark``.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

_LOGGER = logging.getLogger(__name__)

FIVE_MINUTES = timedelta(minutes=5)
ONE_HOUR = timedelta(hours=1)
ONE_DAY = timedelta(days=1)

STATS_5M_COLUMNS = (
    "entity_id, bucket, min_state, max_state, mean_state, sum_state, "
    "sin_state, cos_state, samples, first_state, last_state_num, "
    "last_state_text, max_updated_ts"
)

BUCKET_SQL = """
INSERT INTO {database}.statistics_5m
    ({columns})
SELECT
    entity_id,
    {{start:DateTime64(3)}} AS bucket,
    minState(mn),
    maxState(mx),
    avgState(mean_v),
    sumState(mean_v),
    sumState(sin_v),
    sumState(cos_v),
    countState(),
    argMinState(first_v, toDateTime64({{start:DateTime64(3)}}, 3, 'UTC')),
    argMaxState(last_v, toDateTime64({{start:DateTime64(3)}}, 3, 'UTC')),
    argMaxState(CAST('' AS String), toDateTime64({{start:DateTime64(3)}}, 3, 'UTC')),
    maxState(max_ts)
FROM
(
    SELECT
        entity_id,
        min(v) AS mn,
        max(v) AS mx,
        sum(v * dur) / 300.0 AS mean_v,
        sum(sin(radians(v)) * dur) / 300.0 AS sin_v,
        sum(cos(radians(v)) * dur) / 300.0 AS cos_v,
        argMin(v, ts) AS first_v,
        argMax(v, ts) AS last_v,
        count() AS n,
        max(ts) AS max_ts
    FROM
    (
        SELECT
            entity_id,
            v,
            ts,
            dateDiff('second', greatest(ts, {{start:DateTime64(3)}}),
                     least(coalesce(next_ts, {{end:DateTime64(3)}}),
                           {{end:DateTime64(3)}})) AS dur
        FROM
        (
            SELECT
                entity_id,
                v,
                ts,
                leadInFrame(ts, 1, toDateTime64('2106-01-01 00:00:00', 3, 'UTC')) OVER (
                    PARTITION BY entity_id ORDER BY ts, prio
                    ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING
                ) AS next_ts
            FROM
            (
                SELECT entity_id, state_num AS v, last_updated_ts AS ts, 1 AS prio
                FROM {database}.states_all
                WHERE last_updated_ts >= {{start:DateTime64(3)}}
                  AND last_updated_ts <  {{end:DateTime64(3)}}
                  AND state_num IS NOT NULL
                  AND entity_id IN (SELECT statistic_id FROM {database}.statistics_meta
                                    GROUP BY statistic_id)
                UNION ALL
                SELECT entity_id,
                       argMaxMerge(last_state_num) AS v,
                       {{start:DateTime64(3)}} AS ts,
                       0 AS prio
                FROM {database}.statistics_5m
                WHERE bucket = {{start:DateTime64(3)}} - INTERVAL 5 MINUTE
                GROUP BY entity_id
                HAVING v IS NOT NULL
            )
        )
        WHERE coalesce(next_ts, {{end:DateTime64(3)}}) > {{start:DateTime64(3)}}
    )
    WHERE dur > 0
    GROUP BY entity_id
)
GROUP BY entity_id, bucket
""".replace("{columns}", STATS_5M_COLUMNS)

SEED_SQL = """
INSERT INTO {database}.statistics_5m
    ({columns})
SELECT
    entity_id,
    {{seed_bucket:DateTime64(3)}} AS bucket,
    minState(v),
    maxState(v),
    avgState(v),
    sumState(v),
    sumState(sin(radians(v))),
    sumState(cos(radians(v))),
    countState(),
    argMinState(v, toDateTime64({{seed_bucket:DateTime64(3)}}, 3, 'UTC')),
    argMaxState(v, toDateTime64({{seed_bucket:DateTime64(3)}}, 3, 'UTC')),
    argMaxState(CAST('' AS String), toDateTime64({{seed_bucket:DateTime64(3)}}, 3, 'UTC')),
    maxState({{seed_ts:DateTime64(3)}})
FROM
(
    SELECT entity_id, argMax(state_num, last_updated_ts) AS v
    FROM {database}.states_all
    WHERE last_updated_ts < {{start:DateTime64(3)}}
      AND state_num IS NOT NULL
      AND entity_id IN (SELECT statistic_id FROM {database}.statistics_meta
                        GROUP BY statistic_id)
    GROUP BY entity_id
)
WHERE v IS NOT NULL
GROUP BY entity_id
""".replace("{columns}", STATS_5M_COLUMNS)


BULK_DAY_SQL = """
INSERT INTO {database}.statistics_5m
    ({columns})
SELECT
    entity_id,
    bucket,
    minState(mn),
    maxState(mx),
    avgState(mean_v),
    sumState(mean_v),
    sumState(sin_v),
    sumState(cos_v),
    countState(),
    argMinState(first_v, toDateTime64(bucket, 3, 'UTC')),
    argMaxState(last_v, toDateTime64(bucket, 3, 'UTC')),
    argMaxState(CAST('' AS String), toDateTime64(bucket, 3, 'UTC')),
    maxState(toDateTime64(max_ts, 3, 'UTC'))
FROM
(
    SELECT
        entity_id,
        bucket,
        min(v) AS mn,
        max(v) AS mx,
        sum(v * dur) / 300.0 AS mean_v,
        sum(sin(radians(v)) * dur) / 300.0 AS sin_v,
        sum(cos(radians(v)) * dur) / 300.0 AS cos_v,
        argMin(v, ts) AS first_v,
        argMax(v, ts) AS last_v,
        count() AS n,
        max(ts) AS max_ts
    FROM
    (
        SELECT
            entity_id,
            v,
            ts,
            next_ts,
            bucket,
            dateDiff('second', greatest(ts, bucket),
                     least(next_ts, bucket + INTERVAL 5 MINUTE)) AS dur
        FROM
        (
            SELECT
                entity_id,
                v,
                ts,
                next_ts,
                arrayJoin(
                    arrayMap(
                        i -> toStartOfFiveMinute(ts) + toIntervalSecond(i * 300),
                        range(intDiv(dateDiff('second', toStartOfFiveMinute(ts),
                                    least(next_ts, {{day_end:DateTime64(3)}})), 300) + 1)
                    )
                ) AS bucket
            FROM
            (
                SELECT
                    entity_id,
                    v,
                    ts,
                    prio,
                    leadInFrame(ts, 1, toDateTime64('2106-01-01 00:00:00', 3, 'UTC')) OVER (
                        PARTITION BY entity_id ORDER BY ts, prio
                        ROWS BETWEEN CURRENT ROW AND UNBOUNDED FOLLOWING
                    ) AS next_ts
                FROM
                (
                    SELECT entity_id, state_num AS v, last_updated_ts AS ts, 1 AS prio
                    FROM {database}.states_all
                    WHERE last_updated_ts >= {{day_start:DateTime64(3)}}
                      AND last_updated_ts <  {{day_end:DateTime64(3)}}
                      AND state_num IS NOT NULL
                      AND entity_id IN (SELECT statistic_id FROM {database}.statistics_meta
                                        GROUP BY statistic_id)
                    UNION ALL
                    SELECT entity_id, v, {{day_start:DateTime64(3)}} AS ts, 0 AS prio
                    FROM
                    (
                        SELECT entity_id, argMaxMerge(last_state_num) AS v
                        FROM {database}.statistics_5m
                        WHERE bucket = {{day_start:DateTime64(3)}} - INTERVAL 5 MINUTE
                        GROUP BY entity_id
                    )
                    WHERE v IS NOT NULL
                )
            )
            WHERE bucket >= {{day_start:DateTime64(3)}}
              AND bucket <  {{day_end:DateTime64(3)}}
        )
        WHERE next_ts > {{day_start:DateTime64(3)}}
    )
    WHERE dur > 0
    GROUP BY entity_id, bucket
)
GROUP BY entity_id, bucket
""".replace("{columns}", STATS_5M_COLUMNS)

CARRY_SQL = """
INSERT INTO {database}.statistics_5m
    ({columns})
SELECT
    entity_id,
    {{start:DateTime64(3)}} AS bucket,
    minState(v),
    maxState(v),
    avgState(v),
    sumState(v),
    sumState(sin(radians(v))),
    sumState(cos(radians(v))),
    countState(),
    argMinState(v, toDateTime64({{start:DateTime64(3)}}, 3, 'UTC')),
    argMaxState(v, toDateTime64({{start:DateTime64(3)}}, 3, 'UTC')),
    argMaxState(CAST('' AS String), toDateTime64({{start:DateTime64(3)}}, 3, 'UTC')),
    maxState(toDateTime64({{start:DateTime64(3)}}, 3, 'UTC'))
FROM
(
    SELECT entity_id, argMaxMerge(last_state_num) AS v
    FROM {database}.statistics_5m
    WHERE bucket = {{start:DateTime64(3)}} - INTERVAL 5 MINUTE
    GROUP BY entity_id
)
WHERE v IS NOT NULL
  AND entity_id NOT IN
      (SELECT entity_id FROM {database}.statistics_5m
       WHERE bucket = {{start:DateTime64(3)}})
GROUP BY entity_id
""".replace("{columns}", STATS_5M_COLUMNS)

STATS_1H_COLUMNS = (
    "entity_id, hour, min_state, max_state, mean_state, sum_state, "
    "sin_state, cos_state, samples, first_state, last_state_num, "
    "last_state_text, max_updated_ts"
)

HOURLY_SQL = """
INSERT INTO {database}.statistics
    ({columns})
SELECT
    entity_id,
    {{hour:DateTime}} AS hour,
    minState(mn),
    maxState(mx),
    avgState(mean_v),
    sumState(mean_v),
    sumState(sin_v),
    sumState(cos_v),
    countState(),
    argMinState(first_v, toDateTime64(bucket, 3, 'UTC')),
    argMaxState(last_v, toDateTime64(bucket, 3, 'UTC')),
    argMaxState(text_v, toDateTime64(bucket, 3, 'UTC')),
    maxState(toDateTime64(bucket, 3, 'UTC'))
FROM
(
    SELECT
        entity_id,
        bucket,
        minMerge(min_state) AS mn,
        maxMerge(max_state) AS mx,
        avgMerge(mean_state) AS mean_v,
        sumMerge(sin_state) AS sin_v,
        sumMerge(cos_state) AS cos_v,
        argMinMerge(first_state) AS first_v,
        argMaxMerge(last_state_num) AS last_v,
        argMaxMerge(last_state_text) AS text_v
    FROM {database}.statistics_5m
    WHERE bucket >= {{hour:DateTime}} AND bucket < {{hour:DateTime}} + INTERVAL 1 HOUR
    GROUP BY entity_id, bucket
)
GROUP BY entity_id, hour
""".replace("{columns}", STATS_1H_COLUMNS)

DAILY_SQL = """
INSERT INTO {database}.statistics_daily
    (entity_id, day, min_state, max_state, sum_state, sin_state, cos_state,
     samples, first_state, last_state_num, last_state_text)
SELECT
    entity_id,
    {{day:Date}} AS day,
    minState(mn),
    maxState(mx),
    sumState(mean_v),
    sumState(sin_v),
    sumState(cos_v),
    countState(),
    argMinState(first_v, toDateTime64(hour, 3, 'UTC')),
    argMaxState(last_v, toDateTime64(hour, 3, 'UTC')),
    argMaxState(text_v, toDateTime64(hour, 3, 'UTC'))
FROM
(
    SELECT
        entity_id,
        hour,
        minMerge(min_state) AS mn,
        maxMerge(max_state) AS mx,
        avgMerge(mean_state) AS mean_v,
        sumMerge(sin_state) AS sin_v,
        sumMerge(cos_state) AS cos_v,
        argMinMerge(first_state) AS first_v,
        argMaxMerge(last_state_num) AS last_v,
        argMaxMerge(last_state_text) AS text_v
    FROM {database}.statistics
    WHERE hour >= {{day_ts:DateTime}} AND hour < {{day_ts:DateTime}} + INTERVAL 1 DAY
    GROUP BY entity_id, hour
)
GROUP BY entity_id, day
"""


def _floor(value: datetime, minutes: int) -> datetime:
    return value.replace(minute=value.minute - value.minute % minutes, second=0, microsecond=0)


def seed_carry(storage: Any, start: datetime) -> None:
    """Seed the carry value for ``start`` from the last state before it."""
    start = _floor(start.astimezone(UTC), 5)
    storage.execute(
        SEED_SQL.format(database=storage.config.database),
        {"start": start, "seed_bucket": start - FIVE_MINUTES, "seed_ts": start},
    )


def compute_bucket(storage: Any, start: datetime) -> None:
    """Compute one completed 5 minute bucket (step function, carry-in)."""
    start = _floor(start.astimezone(UTC), 5)
    storage.execute(
        BUCKET_SQL.format(database=storage.config.database),
        {"start": start, "end": start + FIVE_MINUTES},
    )
    storage.execute(
        CARRY_SQL.format(database=storage.config.database), {"start": start}
    )


def backfill_day(storage: Any, day: datetime) -> None:
    """Compute all 5m buckets of a day in a single pass (bulk backfill)."""
    day = day.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    has_carry = storage.query(
        f"SELECT count() FROM {storage.config.database}.statistics_5m "
        "WHERE bucket = {bucket:DateTime64(3)}",
        {"bucket": day - FIVE_MINUTES},
    )[0][0]
    if not has_carry:
        seed_carry(storage, day)
    storage.execute(
        BULK_DAY_SQL.format(database=storage.config.database),
        {"day_start": day, "day_end": day + ONE_DAY},
    )


def rollup_hour(storage: Any, hour: datetime) -> None:
    hour = hour.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    storage.execute(
        HOURLY_SQL.format(database=storage.config.database), {"hour": hour}
    )


def rollup_day(storage: Any, day: datetime) -> None:
    day = day.astimezone(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    storage.execute(
        DAILY_SQL.format(database=storage.config.database),
        {"day": day.date(), "day_ts": day},
    )


def _last_watermark(storage: Any, name: str) -> datetime | None:
    try:
        rows = storage.query(
            f"SELECT max(bucket) FROM {storage.config.database}.statistics_watermark "
            "WHERE name = {name:String}",
            {"name": name},
        )
        value = rows[0][0] if rows else None
        if value is None:
            return None
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    except Exception:  # noqa: BLE001
        return None


def _set_watermark(storage: Any, name: str, bucket: datetime) -> None:
    storage.execute(
        f"INSERT INTO {storage.config.database}.statistics_watermark "
        "(name, bucket, updated_ts) VALUES ({name:String}, {bucket:DateTime64(3)}, now64(3))",
        {"name": name, "bucket": bucket},
    )


def run_statistics(
    storage: Any, *, now: datetime | None = None, max_buckets: int = 12
) -> dict[str, Any]:
    """Advance 5m/hourly/daily statistics up to the last completed period."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    last_bucket = _floor(now, 5) - FIVE_MINUTES

    watermark = _last_watermark(storage, "5m")
    if watermark is None:
        start = last_bucket
        seed_carry(storage, start)
    else:
        start = watermark + FIVE_MINUTES
    start = max(start, last_bucket - FIVE_MINUTES * (max_buckets - 1))

    computed = 0
    bucket = start
    while bucket <= last_bucket:
        compute_bucket(storage, bucket)
        _set_watermark(storage, "5m", bucket)
        computed += 1
        bucket += FIVE_MINUTES

    hour = max(_floor(start, 60), _floor(now, 60) - ONE_HOUR * 24)
    while hour < _floor(now, 60):
        if not storage.query(
            f"SELECT count() FROM {storage.config.database}.statistics "
            "WHERE hour = {hour:DateTime}",
            {"hour": hour},
        )[0][0]:
            rollup_hour(storage, hour)
        hour += ONE_HOUR

    day = max(_floor(start, 60).replace(hour=0), _floor(now, 60).replace(hour=0) - ONE_DAY * 7)
    while day < _floor(now, 60).replace(hour=0):
        if not storage.query(
            f"SELECT count() FROM {storage.config.database}.statistics_daily "
            "WHERE day = {day:Date}",
            {"day": day.date()},
        )[0][0]:
            rollup_day(storage, day)
        day += ONE_DAY

    if computed:
        _LOGGER.debug("Statistics job advanced %s 5m buckets", computed)
    return {"buckets": computed, "last": last_bucket.isoformat()}
