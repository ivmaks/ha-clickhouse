"""Statistics read/write path backed by AggregatingMergeTree.

Long term statistics are produced by ClickHouse itself (``states_to_statistics_mv``,
``states_to_daily_mv``). This module only:

* reads aggregation states back with ``*Merge`` combinators;
* reduces hourly/daily rows to the period the frontend asked for;
* derives the cumulative ``sum`` from ``last - first`` per bucket, because
  ClickHouse cannot know the meter reading from before the requested window
  (the offset is constant, differences - what the Energy dashboard uses - are exact);
* writes imported statistics and UI adjustments.

The module mirrors the public API of ``homeassistant.components.recorder.statistics``
(HA 2026.x) so ``install.py`` can swap the functions in place.
"""

from __future__ import annotations

import logging
import math
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import uuid4
from zlib import crc32

from .access import get_storage
from .const import MIN_STATISTICS_SAMPLES
from .meta_cache import get_meta_cache
from .rows import (
    STATISTICS_IMPORT_COLUMNS,
    STATISTICS_META_COLUMNS,
    StatisticsMetaRow,
    ensure_utc,
    epoch,
)

_LOGGER = logging.getLogger(__name__)

Period = Literal["5minute", "hour", "day", "week", "month", "year"]
StatisticType = Literal["change", "last_reset", "max", "mean", "min", "state", "sum"]

PERIODS: frozenset[str] = frozenset({"5minute", "hour", "day", "week", "month", "year"})
ALL_TYPES: frozenset[str] = frozenset(
    {"change", "last_reset", "max", "mean", "min", "state", "sum"}
)
FIVE_MINUTES = timedelta(minutes=5)
# statistics_import is PARTITION BY toYYYYMM(start); one INSERT touching more
# than ~100 partitions fails with TOO_MANY_PARTS. Bulk imports are split into
# chunks that span at most this many months.
MAX_IMPORT_MONTHS_PER_INSERT = 12


@dataclass(slots=True)
class _Bucket:
    """One output bucket, already merged from ClickHouse aggregation states."""

    start: datetime
    end: datetime
    min: float | None = None
    max: float | None = None
    mean: float | None = None
    sample_sum: float | None = None
    samples: int = 0
    first: float | None = None
    last: float | None = None
    sin_sum: float | None = None
    cos_sum: float | None = None

    def absorb(
        self,
        *,
        mn: float | None,
        mx: float | None,
        sample_sum: float | None,
        samples: int,
        first: float | None,
        last: float | None,
        sin_sum: float | None = None,
        cos_sum: float | None = None,
    ) -> None:
        if mn is not None:
            self.min = mn if self.min is None else min(self.min, mn)
        if mx is not None:
            self.max = mx if self.max is None else max(self.max, mx)
        if sample_sum is not None:
            self.sample_sum = (
                sample_sum if self.sample_sum is None else self.sample_sum + sample_sum
            )
        self.samples += samples
        if first is not None:
            self.first = first if self.first is None else self.first
        if last is not None:
            self.last = last
        if sin_sum is not None:
            self.sin_sum = sin_sum if self.sin_sum is None else self.sin_sum + sin_sum
        if cos_sum is not None:
            self.cos_sum = cos_sum if self.cos_sum is None else self.cos_sum + cos_sum

    @property
    def average(self) -> float | None:
        if self.mean is not None:
            return self.mean
        if self.sample_sum is None or not self.samples:
            return None
        return self.sample_sum / self.samples


# ---------------------------------------------------------------------------
# Metadata
# ---------------------------------------------------------------------------
def statistics_meta_id(statistic_id: str) -> int:
    """Stable synthetic metadata id (HA exposes an integer per statistic)."""
    return (crc32(statistic_id.encode("utf-8")) & 0x7FFFFFFF) or 1


def _meta_columns() -> str:
    return (
        "statistic_id, source, unit_of_measurement, unit_class, "
        "has_mean, has_sum, mean_type, name, updated_ts"
    )


def _parse_meta_rows(rows: Iterable[tuple[Any, ...]]) -> dict[str, StatisticsMetaRow]:
    meta: dict[str, StatisticsMetaRow] = {}
    for (
        statistic_id,
        source,
        unit,
        unit_class,
        has_mean,
        has_sum,
        mean_type,
        name,
        updated_ts,
    ) in rows:
        meta[statistic_id] = StatisticsMetaRow(
            statistic_id=statistic_id,
            source=source,
            unit_of_measurement=unit,
            unit_class=unit_class,
            has_mean=bool(has_mean),
            has_sum=bool(has_sum),
            mean_type=int(mean_type),
            name=name,
            updated_ts=ensure_utc(updated_ts),
        )
    return meta


def load_meta(
    storage: Any, statistic_ids: Iterable[str] | None = None
) -> dict[str, StatisticsMetaRow]:
    """Load statistics metadata through the thread-safe cache.

    Every miss is fetched from ClickHouse and stored; a full load replaces the
    cache so deleted rows cannot linger. Callers on the event loop use
    :func:`cached_metadata` instead (memory only, never touches ClickHouse).
    """
    cache = get_meta_cache(storage)
    if statistic_ids is not None:
        ids = list(dict.fromkeys(statistic_ids))
        if not ids:
            return {}
        cached = cache.get_many(ids)
        missing = [statistic_id for statistic_id in ids if statistic_id not in cached]
        if not missing:
            return cached
        rows = storage.query(
            f"SELECT {_meta_columns()} FROM {storage.config.statistics_meta_table} FINAL "
            "WHERE statistic_id IN {ids:Array(String)}",
            parameters={"ids": missing},
        )
        fetched = _parse_meta_rows(rows)
        if fetched:
            cache.put_many(fetched)
        return {**cached, **fetched}
    rows = storage.query(
        f"SELECT {_meta_columns()} FROM {storage.config.statistics_meta_table} FINAL"
    )
    meta = _parse_meta_rows(rows)
    cache.replace_all(meta)
    return meta


def cache_meta_rows(storage: Any, rows: Iterable[StatisticsMetaRow]) -> None:
    """Update the cache after a successful metadata write."""
    mapping = {row.statistic_id: row for row in rows}
    if mapping:
        get_meta_cache(storage).put_many(mapping)


def invalidate_metadata_cache(storage: Any, statistic_ids: Iterable[str] | None = None) -> None:
    """Drop cached metadata entries after a rename/delete."""
    try:
        get_meta_cache(storage).clear(None if statistic_ids is None else list(statistic_ids))
    except Exception:  # noqa: BLE001 - cache invalidation must not break writes
        _LOGGER.debug("Failed to invalidate statistics metadata cache", exc_info=True)


def cached_metadata(
    storage: Any, statistic_ids: Iterable[str]
) -> dict[str, tuple[int, dict[str, Any]]]:
    """Return HA-shaped metadata from the in-memory cache only (no I/O)."""
    rows = get_meta_cache(storage).get_many(statistic_ids)
    return {
        statistic_id: (statistics_meta_id(statistic_id), row.as_ha_metadata())
        for statistic_id, row in rows.items()
    }


def _default_meta(statistic_id: str) -> StatisticsMetaRow:
    return StatisticsMetaRow(statistic_id=statistic_id, source="recorder")


def _mean_type(has_mean: bool) -> int:
    """``StatisticMeanType`` value, without a hard dependency on HA imports."""
    try:  # pragma: no cover - inside Home Assistant
        from homeassistant.components.recorder.models import (  # noqa: PLC0415
            StatisticMeanType,
        )

        return int(StatisticMeanType.ARITHMETIC if has_mean else StatisticMeanType.NONE)
    except (ImportError, AttributeError):
        return 1 if has_mean else 0


def _display_unit(hass: Any, meta: StatisticsMetaRow) -> str | None:
    try:  # pragma: no cover - inside Home Assistant
        from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
            get_display_unit,
        )

        return get_display_unit(hass, meta.statistic_id, meta.unit_class, meta.unit_of_measurement)
    except (ImportError, AttributeError):
        return meta.unit_of_measurement


def _unit_converter(meta: StatisticsMetaRow, units: Mapping[str, str] | None) -> Any:
    """Converter from the stored unit to the unit requested by the frontend."""
    if not units or meta.unit_of_measurement is None:
        return None
    try:  # pragma: no cover - inside Home Assistant
        from homeassistant.components.recorder.statistics import (  # noqa: PLC0415
            _get_statistic_to_display_unit_converter,
        )

        return _get_statistic_to_display_unit_converter(
            meta.unit_class, meta.unit_of_measurement, None, dict(units)
        )
    except Exception:  # noqa: BLE001 - unit conversion must never break reads
        _LOGGER.debug("No unit converter for %s", meta.statistic_id)
        return None


def list_statistic_ids(
    hass: Any,
    statistic_ids: set[str] | None = None,
    statistic_type: Literal["mean", "sum"] | None = None,
) -> list[dict[str, Any]]:
    """Return metadata for statistics, in the shape the frontend expects."""
    meta = load_meta(get_storage(hass), statistic_ids)
    result: list[dict[str, Any]] = []
    for statistic_id in sorted(meta):
        item = meta[statistic_id]
        if statistic_type == "mean" and not item.has_mean:
            continue
        if statistic_type == "sum" and not item.has_sum:
            continue
        result.append(
            {
                "statistic_id": statistic_id,
                "display_unit_of_measurement": _display_unit(hass, item),
                "has_mean": item.has_mean,
                "mean_type": item.mean_type,
                "has_sum": item.has_sum,
                "name": item.name,
                "source": item.source,
                "statistics_unit_of_measurement": item.unit_of_measurement,
                "unit_class": item.unit_class,
            }
        )
    return result


def get_metadata(
    hass: Any,
    *,
    statistic_ids: set[str] | None = None,
    statistic_type: Literal["mean", "sum"] | None = None,
    statistic_source: str | None = None,
) -> dict[str, tuple[int, dict[str, Any]]]:
    """Return ``{statistic_id: (metadata_id, StatisticMetaData)}``."""
    meta = load_meta(get_storage(hass), statistic_ids)
    result: dict[str, tuple[int, dict[str, Any]]] = {}
    for statistic_id, item in meta.items():
        if statistic_type == "mean" and not item.has_mean:
            continue
        if statistic_type == "sum" and not item.has_sum:
            continue
        if statistic_source is not None and item.source != statistic_source:
            continue
        result[statistic_id] = (
            statistics_meta_id(statistic_id),
            {
                "statistic_id": statistic_id,
                "source": item.source,
                "unit_of_measurement": item.unit_of_measurement,
                "unit_class": item.unit_class,
                "has_mean": item.has_mean,
                "has_sum": item.has_sum,
                "mean_type": item.mean_type,
                "name": item.name,
            },
        )
    return result


def get_metadata_with_session(instance: Any, session: Any, **kwargs: Any) -> dict:
    """HA compatibility shim: the session argument is ignored."""
    del session
    return get_metadata(instance.hass, **kwargs)


# ---------------------------------------------------------------------------
# Bucket queries
# ---------------------------------------------------------------------------
def _period_start(period: str, moment: datetime) -> datetime:
    moment = ensure_utc(moment)
    if period == "5minute":
        return moment.replace(minute=moment.minute - moment.minute % 5, second=0, microsecond=0)
    if period == "hour":
        return moment.replace(minute=0, second=0, microsecond=0)
    if period == "day":
        return moment.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "week":
        midnight = moment.replace(hour=0, minute=0, second=0, microsecond=0)
        return midnight - timedelta(days=midnight.weekday())
    if period == "month":
        return moment.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    if period == "year":
        return moment.replace(month=1, day=1, hour=0, minute=0, second=0, microsecond=0)
    raise ValueError(f"Unsupported period: {period}")


def _period_end(period: str, start: datetime) -> datetime:
    if period == "5minute":
        return start + FIVE_MINUTES
    if period == "hour":
        return start + timedelta(hours=1)
    if period == "day":
        return start + timedelta(days=1)
    if period == "week":
        return start + timedelta(weeks=1)
    if period == "month":
        return (
            start.replace(year=start.year + 1, month=1)
            if start.month == 12
            else start.replace(month=start.month + 1)
        )
    if period == "year":
        return start.replace(year=start.year + 1)
    raise ValueError(f"Unsupported period: {period}")


def _ms(value: datetime) -> int:
    return int(ensure_utc(value).timestamp() * 1000)


def _query_hourly(
    storage: Any, ids: Sequence[str], start: datetime, end: datetime
) -> list[tuple[Any, ...]]:
    return storage.query(
        f"""
        SELECT entity_id,
               hour,
               minMerge(min_state)      AS mn,
               maxMerge(max_state)      AS mx,
               avgMerge(mean_state)     AS mean,
               sumMerge(sum_state)      AS sample_sum,
               countMerge(samples)      AS n,
               argMinMerge(first_state) AS first,
               argMaxMerge(last_state_num) AS last,
               sumMerge(sin_state) AS sin_sum,
               sumMerge(cos_state) AS cos_sum
        FROM {storage.config.statistics_table}
        WHERE hour >= toStartOfHour(fromUnixTimestamp64Milli({{start_ms:Int64}}))
          AND hour <  fromUnixTimestamp64Milli({{end_ms:Int64}})
          AND entity_id IN {{ids:Array(String)}}
        GROUP BY entity_id, hour
        ORDER BY entity_id, hour
        """,
        parameters={"start_ms": _ms(start), "end_ms": _ms(end), "ids": list(ids)},
    )


def _query_daily(
    storage: Any, ids: Sequence[str], start: datetime, end: datetime
) -> list[tuple[Any, ...]]:
    """Aggregate the hourly table into UTC days.

    Home Assistant keeps only hourly rows and derives day/week/month/year
    periods from them, so the current (incomplete) day is included. Reading
    the pre-computed ``statistics_daily`` table instead would drop today and
    leave ``period: day`` charts one point short until midnight.
    """
    return storage.query(
        f"""
        SELECT entity_id,
               day,
               min(mn)                          AS mn,
               max(mx)                          AS mx,
               sum(mean_v)                      AS sample_sum,
               count()                          AS n,
               argMin(first_v, hour)            AS first,
               argMax(last_v, hour)             AS last,
               sum(sin(radians(mean_v)))        AS sin_sum,
               sum(cos(radians(mean_v)))        AS cos_sum
        FROM
        (
            SELECT entity_id,
                   toDate(hour, 'UTC')      AS day,
                   hour,
                   minMerge(min_state)      AS mn,
                   maxMerge(max_state)      AS mx,
                   avgMerge(mean_state)     AS mean_v,
                   argMinMerge(first_state) AS first_v,
                   argMaxMerge(last_state_num) AS last_v
            FROM {storage.config.statistics_table}
            WHERE hour >= fromUnixTimestamp64Milli({{start_ms:Int64}})
              AND hour <  fromUnixTimestamp64Milli({{end_ms:Int64}})
              AND entity_id IN {{ids:Array(String)}}
            GROUP BY entity_id, hour
        )
        GROUP BY entity_id, day
        ORDER BY entity_id, day
        """,
        parameters={"start_ms": _ms(start), "end_ms": _ms(end), "ids": list(ids)},
    )


def _query_5min(
    storage: Any, ids: Sequence[str], start: datetime, end: datetime
) -> list[tuple[Any, ...]]:
    return storage.query(
        f"""
        SELECT entity_id,
               bucket,
               minMerge(min_state)          AS mn,
               maxMerge(max_state)          AS mx,
               avgMerge(mean_state)         AS mean,
               sumMerge(sum_state)          AS sample_sum,
               countMerge(samples)          AS n,
               argMinMerge(first_state)     AS first,
               argMaxMerge(last_state_num)  AS last,
               sumMerge(sin_state)          AS sin_sum,
               sumMerge(cos_state)          AS cos_sum
        FROM {storage.config.statistics_5m_table}
        WHERE bucket >= toStartOfFiveMinute(fromUnixTimestamp64Milli({{start_ms:Int64}}))
          AND bucket <  fromUnixTimestamp64Milli({{end_ms:Int64}})
          AND entity_id IN {{ids:Array(String)}}
        GROUP BY entity_id, bucket
        ORDER BY entity_id, bucket
        """,
        parameters={"start_ms": _ms(start), "end_ms": _ms(end), "ids": list(ids)},
    )


def _hourly_buckets(rows: Iterable[tuple[Any, ...]], period: str) -> dict[str, list[_Bucket]]:
    grouped: dict[str, list[_Bucket]] = defaultdict(list)
    for entity_id, hour, mn, mx, mean, sample_sum, n, first, last, sin_sum, cos_sum in rows:
        bucket_start = _period_start(period, ensure_utc(hour))
        bucket = _Bucket(
            start=bucket_start,
            end=_period_end(period, bucket_start),
            min=mn,
            max=mx,
            mean=mean,
            sample_sum=sample_sum,
            samples=int(n or 0),
            first=first,
            last=last,
            sin_sum=sin_sum,
            cos_sum=cos_sum,
        )
        grouped[entity_id].append(bucket)
    return grouped


def _daily_buckets(rows: Iterable[tuple[Any, ...]], period: str) -> dict[str, list[_Bucket]]:
    grouped: dict[str, list[_Bucket]] = defaultdict(list)
    index: dict[tuple[str, datetime], _Bucket] = {}
    for entity_id, day, mn, mx, sample_sum, n, first, last, sin_sum, cos_sum in rows:
        midnight = ensure_utc(datetime.combine(day, datetime.min.time(), tzinfo=UTC))
        bucket_start = _period_start(period, midnight)
        key = (entity_id, bucket_start)
        bucket = index.get(key)
        if bucket is None:
            bucket = _Bucket(start=bucket_start, end=_period_end(period, bucket_start))
            index[key] = bucket
            grouped[entity_id].append(bucket)
        # `absorb` keeps the first non-null `first` and the latest `last`;
        # rows arrive ordered by day, so chronology is preserved.
        bucket.absorb(
            mn=mn,
            mx=mx,
            sample_sum=sample_sum,
            samples=int(n or 0),
            first=first,
            last=last,
            sin_sum=sin_sum,
            cos_sum=cos_sum,
        )
    return grouped


def _load_adjustments(
    storage: Any, ids: Sequence[str], end: datetime
) -> dict[str, list[tuple[datetime, float]]]:
    rows = storage.query(
        f"""
        SELECT statistic_id, start, delta
        FROM {storage.config.statistics_adjustments_table}
        FINAL
        WHERE statistic_id IN {{ids:Array(String)}}
          AND start < fromUnixTimestamp64Milli({{end_ms:Int64}})
        ORDER BY statistic_id, start
        """,
        parameters={"ids": list(ids), "end_ms": _ms(end)},
    )
    adjustments: dict[str, list[tuple[datetime, float]]] = defaultdict(list)
    for statistic_id, start_ts, delta in rows:
        adjustments[statistic_id].append((ensure_utc(start_ts), float(delta)))
    return adjustments


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------
def _render(
    meta: StatisticsMetaRow,
    buckets: list[_Bucket],
    types: set[str],
    converter: Any,
    adjustments: list[tuple[datetime, float]],
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    cumulative = 0.0
    previous_last: float | None = None
    convert = converter if converter is not None else (lambda value: value)

    for bucket in buckets:
        if bucket.samples < MIN_STATISTICS_SAMPLES:
            continue
        row: dict[str, Any] = {
            "start": epoch(bucket.start),
            "end": epoch(bucket.end),
        }
        average = bucket.average
        if (
            meta.mean_type == 2
            and average is not None
            and bucket.samples
            and bucket.sin_sum is not None
            and bucket.cos_sum is not None
        ):
            sin_avg = bucket.sin_sum / bucket.samples
            cos_avg = bucket.cos_sum / bucket.samples
            if abs(sin_avg) > 1e-12 or abs(cos_avg) > 1e-12:
                average = (math.degrees(math.atan2(sin_avg, cos_avg)) + 360.0) % 360.0
        if "min" in types and bucket.min is not None:
            row["min"] = convert(bucket.min)
        if "max" in types and bucket.max is not None:
            row["max"] = convert(bucket.max)
        if "mean" in types and average is not None:
            row["mean"] = convert(average)
        if "state" in types and bucket.last is not None:
            row["state"] = convert(bucket.last)

        if meta.has_sum and bucket.last is not None:
            delta = 0.0
            reset = False
            if previous_last is None:
                # First bucket of the window: only the in-bucket increment is
                # known. Imported MySQL statistics often have min = NULL, so
                # first is missing; in that case the first change is unknown.
                if bucket.first is not None:
                    delta = max(0.0, bucket.last - bucket.first)
            elif bucket.first is not None and bucket.first < previous_last:
                # The meter restarted between buckets: HA marks the bucket
                # with last_reset and starts counting from the new value.
                reset = True
                delta = max(0.0, bucket.last - bucket.first)
            elif bucket.last < previous_last:
                # Imported historical rows may not have first/min. Treat a
                # backward jump as a counter reset instead of a negative delta.
                reset = True
                delta = max(0.0, bucket.last)
            else:
                # Cross-bucket increment: the last sample of the previous
                # bucket is the baseline. This keeps change/sum working for
                # imported rows even when first/min is NULL.
                delta = max(0.0, bucket.last - previous_last)
            previous_last = bucket.last
            cumulative += delta
            if "last_reset" in types and reset:
                row["last_reset"] = epoch(bucket.start)
            if "sum" in types:
                offset = sum(
                    delta_value for start_ts, delta_value in adjustments if start_ts <= bucket.start
                )
                # Unit converters are linear scalings, so sum/change convert
                # with the same function as the sample values.
                row["sum"] = convert(cumulative + offset)
            if "change" in types:
                row["change"] = convert(delta)

        # Never emit a stat row without any requested value.
        if len(row) > 2:
            rows.append(row)

    return rows


def _recorder_statistics(
    storage: Any,
    meta: StatisticsMetaRow,
    start: datetime,
    end: datetime,
    period: str,
    types: set[str],
    units: Mapping[str, str] | None,
    adjustments: Mapping[str, list[tuple[datetime, float]]],
) -> list[dict[str, Any]]:
    ids = [meta.statistic_id]
    if period == "5minute":
        buckets = _hourly_buckets(_query_5min(storage, ids, start, end), period)[meta.statistic_id]
    elif period == "hour":
        buckets = _hourly_buckets(_query_hourly(storage, ids, start, end), period)[
            meta.statistic_id
        ]
    else:
        buckets = _daily_buckets(_query_daily(storage, ids, start, end), period).get(
            meta.statistic_id, []
        )
    return _render(
        meta,
        buckets,
        types,
        _unit_converter(meta, units),
        adjustments.get(meta.statistic_id, []),
    )


def _query_imported(
    storage: Any, ids: Sequence[str], start: datetime, end: datetime
) -> list[tuple[Any, ...]]:
    return storage.query(
        f"""
        SELECT statistic_id, start, end, min, max, mean, sum, state, last_reset
        FROM {storage.config.statistics_import_table}
        FINAL
        WHERE statistic_id IN {{ids:Array(String)}}
          AND start <  fromUnixTimestamp64Milli({{end_ms:Int64}})
          AND end   >  fromUnixTimestamp64Milli({{start_ms:Int64}})
        ORDER BY statistic_id, start
        """,
        parameters={"ids": list(ids), "start_ms": _ms(start), "end_ms": _ms(end)},
    )


def _imported_statistics(
    storage: Any,
    ids: Sequence[str],
    start: datetime,
    end: datetime,
    types: set[str],
) -> dict[str, list[dict[str, Any]]]:
    result: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (
        statistic_id,
        row_start,
        row_end,
        mn,
        mx,
        mean,
        total,
        state,
        last_reset,
    ) in _query_imported(storage, ids, start, end):
        row: dict[str, Any] = {
            "start": epoch(ensure_utc(row_start)),
            "end": epoch(ensure_utc(row_end)),
        }
        if "min" in types and mn is not None:
            row["min"] = float(mn)
        if "max" in types and mx is not None:
            row["max"] = float(mx)
        if "mean" in types and mean is not None:
            row["mean"] = float(mean)
        if "state" in types and state is not None:
            row["state"] = float(state)
        if "sum" in types and total is not None:
            row["sum"] = float(total)
        if "last_reset" in types and last_reset is not None:
            row["last_reset"] = epoch(ensure_utc(last_reset))
        result[statistic_id].append(row)
    return result


# ---------------------------------------------------------------------------
# Public read API (HA compatible)
# ---------------------------------------------------------------------------
def statistics_during_period(
    hass: Any,
    start_time: datetime,
    end_time: datetime | None,
    statistic_ids: set[str] | None,
    period: Period,
    units: dict[str, str] | None,
    types: set[StatisticType],
) -> dict[str, list[dict[str, Any]]]:
    """Return statistics in ``[start_time, end_time)`` reduced to ``period``."""
    if period not in PERIODS:
        raise ValueError(f"Unsupported period: {period}")
    start = ensure_utc(start_time)
    end = ensure_utc(end_time) if end_time is not None else datetime.now(UTC)
    if end <= start:
        return {}

    requested_types: set[str] = set(types) if types else set(ALL_TYPES)
    storage = get_storage(hass)
    meta = load_meta(storage, statistic_ids)

    if statistic_ids:
        ids = list(statistic_ids)
        for statistic_id in ids:
            meta.setdefault(statistic_id, _default_meta(statistic_id))
    else:
        ids = list(meta)
    if not ids:
        return {}

    recorder_meta = [meta[sid] for sid in ids if meta[sid].source == "recorder"]
    imported_ids = [sid for sid in ids if meta[sid].source != "recorder"]

    result: dict[str, list[dict[str, Any]]] = {}
    if recorder_meta:
        adjustments = _load_adjustments(storage, [item.statistic_id for item in recorder_meta], end)
        for item in recorder_meta:
            rows = _recorder_statistics(
                storage,
                item,
                start,
                end,
                period,
                requested_types,
                units,
                adjustments,
            )
            if rows:
                result[item.statistic_id] = rows
    if imported_ids:
        result.update(_imported_statistics(storage, imported_ids, start, end, requested_types))
    return result


def statistic_during_period(
    hass: Any,
    start_time: datetime | None,
    end_time: datetime | None,
    statistic_id: str,
    types: set[StatisticType] | None,
    units: dict[str, str] | None,
) -> dict[str, Any]:
    """Collapse the requested window into a single statistics point."""
    start = ensure_utc(start_time) if start_time else datetime.now(UTC) - timedelta(days=1)
    end = ensure_utc(end_time) if end_time else datetime.now(UTC)
    period: Period = "hour" if end - start <= timedelta(days=1) else "day"
    requested = set(types or {"max", "mean", "min", "change"})
    rows = statistics_during_period(
        hass,
        start,
        end,
        {statistic_id},
        period,
        units,
        requested | {"min", "max", "mean", "change"},
    ).get(statistic_id, [])
    if not rows:
        return {}

    values = [row for row in rows if row.get("mean") is not None]
    result: dict[str, Any] = {
        "statistic_id": statistic_id,
        "start": epoch(start),
        "end": epoch(end),
    }
    if "min" in requested:
        minimum = [row["min"] for row in rows if row.get("min") is not None]
        result["min"] = min(minimum) if minimum else None
    if "max" in requested:
        maximum = [row["max"] for row in rows if row.get("max") is not None]
        result["max"] = max(maximum) if maximum else None
    if "mean" in requested:
        result["mean"] = sum(row["mean"] for row in values) / len(values) if values else None
    if "change" in requested:
        result["change"] = sum(row.get("change", 0.0) for row in rows)
    return result


def get_last_statistics(
    hass: Any,
    number_of_stats: int,
    statistic_id: str,
    convert_units: bool,
    types: set[StatisticType],
) -> dict[str, list[dict[str, Any]]]:
    """Return the last ``number_of_stats`` hourly buckets of a statistic."""
    del convert_units
    storage = get_storage(hass)
    # Grab one extra bucket as a warm-up so the cumulative sum is initialised
    # even when buckets are sparse (a sensor that reports once a day).
    buckets = storage.query(
        f"""
        SELECT hour
        FROM {storage.config.statistics_table}
        WHERE entity_id = {{statistic_id:String}}
        GROUP BY hour
        ORDER BY hour DESC
        LIMIT {{limit:UInt32}}
        """,
        parameters={
            "statistic_id": statistic_id,
            "limit": max(number_of_stats, 1) + 1,
        },
    )
    if not buckets:
        return {}
    hours = sorted(ensure_utc(row[0]) for row in buckets)
    end = hours[-1] + timedelta(hours=1)
    rows = statistics_during_period(hass, hours[0], end, {statistic_id}, "hour", None, types).get(
        statistic_id, []
    )
    return _wrap_single(statistic_id, rows[-number_of_stats:])


def get_last_short_term_statistics(
    hass: Any,
    number_of_stats: int,
    statistic_id: str,
    convert_units: bool,
    types: set[StatisticType],
) -> dict[str, list[dict[str, Any]]]:
    """Short term statistics are recomputed from raw states on demand."""
    del convert_units
    end = datetime.now(UTC)
    start = end - timedelta(minutes=5 * max(number_of_stats, 1))
    return _wrap_single(
        statistic_id,
        statistics_during_period(hass, start, end, {statistic_id}, "5minute", None, types).get(
            statistic_id, []
        ),
    )


def _wrap_single(statistic_id: str, rows: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    return {statistic_id: rows} if rows else {}


# ---------------------------------------------------------------------------
# Writes: import, adjustment, metadata, purge
# ---------------------------------------------------------------------------
def _chunk_by_month(
    rows: Sequence[tuple[Any, ...]], max_months: int
) -> list[list[tuple[Any, ...]]]:
    """Split rows into INSERT batches spanning at most ``max_months`` months.

    ``statistics_import`` is partitioned by month, so a single INSERT over a
    decade long series would exceed ``max_partitions_per_insert_block``.
    """
    chunks: list[list[tuple[Any, ...]]] = []
    current: list[tuple[Any, ...]] = []
    months: set[tuple[int, int]] = set()
    for row in sorted(rows, key=lambda item: item[1]):
        month = (row[1].year, row[1].month)
        if months and month not in months and len(months) >= max_months:
            chunks.append(current)
            current = []
            months = set()
        current.append(row)
        months.add(month)
    if current:
        chunks.append(current)
    return chunks


def _upsert_meta(storage: Any, meta: StatisticsMetaRow) -> None:
    storage.insert(
        storage.config.statistics_meta_table,
        STATISTICS_META_COLUMNS,
        [meta.as_tuple()],
    )
    cache_meta_rows(storage, (meta,))


def import_statistics(
    hass: Any,
    metadata: Mapping[str, Any],
    statistics: Iterable[Mapping[str, Any]],
    unit_to_convert: str | None = None,
) -> None:
    """Import (or overwrite) statistics produced outside ``recorder``.

    ``unit_to_convert`` is accepted for HA API compatibility; conversion is the
    caller's responsibility (the values are stored as given).
    """
    del unit_to_convert
    storage = get_storage(hass)
    statistic_id = str(metadata["statistic_id"])
    _upsert_meta(
        storage,
        StatisticsMetaRow(
            statistic_id=statistic_id,
            source=str(metadata.get("source") or "external"),
            unit_of_measurement=metadata.get("unit_of_measurement"),
            unit_class=metadata.get("unit_class"),
            has_mean=bool(metadata.get("has_mean", True)),
            has_sum=bool(metadata.get("has_sum", False)),
            name=metadata.get("name"),
            updated_ts=datetime.now(UTC),
        ),
    )
    now = datetime.now(UTC)
    rows = []
    for point in statistics:
        start = ensure_utc(point["start"])
        # HA stores the inclusive/exclusive pair; a point may omit `end`.
        # HA points carry an optional `end`; fall back to a one hour bucket so
        # range queries (`end > window start`) always match.
        end = ensure_utc(point.get("end") or start + timedelta(hours=1))
        rows.append(
            (
                statistic_id,
                start,
                end,
                point.get("min"),
                point.get("max"),
                point.get("mean"),
                point.get("sum"),
                point.get("state"),
                ensure_utc(point["last_reset"]) if point.get("last_reset") else None,
                now,
            )
        )
    for chunk in _chunk_by_month(rows, MAX_IMPORT_MONTHS_PER_INSERT):
        storage.insert(
            storage.config.statistics_import_table,
            STATISTICS_IMPORT_COLUMNS,
            chunk,
        )


async def async_import_statistics(
    hass: Any,
    metadata: Mapping[str, Any],
    statistics: Iterable[Mapping[str, Any]],
    unit_to_convert: str | None = None,
) -> None:
    """Async wrapper; conversion is delegated to the caller's units."""
    del unit_to_convert
    import_statistics(hass, metadata, statistics)


async def async_add_external_statistics(
    hass: Any,
    metadata: Mapping[str, Any],
    statistics: Iterable[Mapping[str, Any]],
) -> None:
    metadata = {**metadata, "source": metadata.get("source") or "external"}
    await async_import_statistics(hass, metadata, statistics)


def adjust_statistics(
    instance: Any,
    statistic_id: str,
    start_time: datetime,
    sum_adjustment: float,
    adjustment_unit: str,
) -> bool:
    """Apply a UI sum adjustment from ``start_time`` onwards."""
    del adjustment_unit
    storage = instance.storage
    storage.insert(
        storage.config.statistics_adjustments_table,
        ("statistic_id", "start", "delta", "id", "updated_ts"),
        [
            (
                statistic_id,
                _period_start("hour", start_time),
                float(sum_adjustment),
                str(uuid4()),
                datetime.now(UTC),
            )
        ],
    )
    return True


def change_statistics_unit(
    instance: Any,
    statistic_id: str,
    new_unit_of_measurement: str,
    old_unit_of_measurement: str,
) -> None:
    """Update the stored unit of a statistic.

    Existing aggregate states are not rescaled (they are clickhouse
    ``AggregateFunction`` values; rescaling them would require a full
    re-aggregation). The new unit applies to new data.
    """
    storage = instance.storage
    meta = load_meta(storage, {statistic_id}).get(statistic_id)
    if meta is None:
        return
    _LOGGER.warning(
        "Changing unit of %s from %s to %s; historical aggregates keep the old unit",
        statistic_id,
        old_unit_of_measurement,
        new_unit_of_measurement,
    )
    _upsert_meta(
        storage,
        StatisticsMetaRow(
            statistic_id=meta.statistic_id,
            source=meta.source,
            unit_of_measurement=new_unit_of_measurement,
            unit_class=meta.unit_class,
            has_mean=meta.has_mean,
            has_sum=meta.has_sum,
            name=meta.name,
            updated_ts=datetime.now(UTC),
        ),
    )


def _optional_str(value: Any) -> str | None:
    """Accept ``None`` and HA's ``UNDEFINED`` sentinel alike."""
    return value if isinstance(value, str) and value else None


def update_statistics_metadata(
    instance: Any,
    statistic_id: str,
    *,
    new_statistic_id: Any = None,
    new_unit_of_measurement: Any = None,
    new_unit_class: Any = None,
    on_done: Any = None,
) -> None:
    storage = instance.storage
    new_statistic_id = _optional_str(new_statistic_id)
    new_unit_of_measurement = _optional_str(new_unit_of_measurement)
    new_unit_class = _optional_str(new_unit_class)
    meta = load_meta(storage, {statistic_id}).get(statistic_id)
    if meta is None:
        if on_done is not None:
            on_done()
        return
    target_id = new_statistic_id or statistic_id
    _upsert_meta(
        storage,
        StatisticsMetaRow(
            statistic_id=target_id,
            source=meta.source,
            unit_of_measurement=(
                new_unit_of_measurement
                if new_unit_of_measurement is not None
                else meta.unit_of_measurement
            ),
            unit_class=(new_unit_class if new_unit_class is not None else meta.unit_class),
            has_mean=meta.has_mean,
            has_sum=meta.has_sum,
            name=meta.name,
            updated_ts=datetime.now(UTC),
        ),
    )
    if target_id != statistic_id:
        _rename_statistic(storage, statistic_id, target_id)
    if on_done is not None:
        on_done()


def _rename_statistic(storage: Any, old_id: str, new_id: str) -> None:
    """Copy rows to the new id and delete the old ones.

    Key columns cannot be rewritten with ALTER UPDATE on MergeTree, so a
    copy + delete is the portable way. AggregateFunction columns are copied
    as opaque states, which is exactly what we want.
    """
    for table, column in (
        (storage.config.statistics_table, "entity_id"),
        (storage.config.statistics_daily_table, "entity_id"),
        (storage.config.statistics_import_table, "statistic_id"),
        (storage.config.statistics_adjustments_table, "statistic_id"),
    ):
        storage.execute(
            f"INSERT INTO {table} SELECT {{new_id:String}}, * EXCEPT ({column}) "
            f"FROM {table} WHERE {column} = {{old_id:String}}",
            parameters={"new_id": new_id, "old_id": old_id},
        )
        storage.execute(
            f"DELETE FROM {table} WHERE {column} = {{old_id:String}}",
            parameters={"old_id": old_id},
            settings={"mutations_sync": 1},
        )
    storage.execute(
        f"DELETE FROM {storage.config.statistics_meta_table} "
        "WHERE statistic_id = {old_id:String}",
        parameters={"old_id": old_id},
        settings={"mutations_sync": 1},
    )
    invalidate_metadata_cache(storage, [old_id])


def clear_statistics(instance: Any, statistic_ids: list[str]) -> None:
    """Delete all statistics for the given ids (and their metadata)."""
    delete_statistics_range(instance.storage, statistic_ids)


def delete_statistics_range(
    storage: Any,
    statistic_ids: Sequence[str],
    start: datetime | None = None,
    end: datetime | None = None,
) -> None:
    """Delete statistics rows for ids, optionally only inside a time range."""
    if not statistic_ids:
        return
    ids = list(statistic_ids)
    parameters: dict[str, Any] = {"ids": ids}

    for table, id_column, ts_column, is_date in (
        (storage.config.statistics_table, "entity_id", "hour", False),
        (storage.config.statistics_daily_table, "entity_id", "day", True),
        (storage.config.statistics_import_table, "statistic_id", "start", False),
    ):
        clauses = [f"{id_column} IN {{ids:Array(String)}}"]
        if start is not None:
            parameters["start_ms"] = _ms(start)
            clauses.append(
                f"{ts_column} >= "
                + (
                    "toDate(fromUnixTimestamp64Milli({start_ms:Int64}), 'UTC')"
                    if is_date
                    else "fromUnixTimestamp64Milli({start_ms:Int64})"
                )
            )
        if end is not None:
            parameters["end_ms"] = _ms(end)
            clauses.append(
                f"{ts_column} < "
                + (
                    "toDate(fromUnixTimestamp64Milli({end_ms:Int64}), 'UTC')"
                    if is_date
                    else "fromUnixTimestamp64Milli({end_ms:Int64})"
                )
            )
        storage.execute(
            f"DELETE FROM {table} WHERE " + " AND ".join(clauses),
            parameters=parameters,
            settings={"mutations_sync": 1},
        )
    if start is None and end is None:
        storage.execute(
            f"DELETE FROM {storage.config.statistics_meta_table} "
            "WHERE statistic_id IN {ids:Array(String)}",
            parameters={"ids": ids},
            settings={"mutations_sync": 1},
        )
        invalidate_metadata_cache(storage, ids)


# ---------------------------------------------------------------------------
# Statistics worker replacements (no-ops: ClickHouse does the work)
# ---------------------------------------------------------------------------
def compile_statistics(instance: Any, start: datetime, fire_events: bool) -> bool:
    """Nothing to compile, the materialized view already aggregated the data."""
    del instance, start, fire_events
    return True


def compile_missing_statistics(instance: Any) -> bool:
    del instance
    return True


def validate_statistics(hass: Any) -> dict[str, list[Any]]:
    del hass
    return {}


def update_statistics_issues(hass: Any) -> None:
    del hass


def backfill_statistics_meta(hass: Any) -> None:
    """Populate metadata for entities that already existed before the switch.

    Scans the retained raw states, which is cheap thanks to the monthly
    partition and the ``entity_id, last_updated_ts`` sort key.
    """
    storage = get_storage(hass)
    storage.execute(
        f"""
        INSERT INTO {storage.config.statistics_meta_table}
            (statistic_id, source, unit_of_measurement, unit_class,
             has_mean, has_sum, mean_type, name, updated_ts)
        SELECT
            entity_id,
            'recorder',
            anyLast(JSONExtractString(attributes, 'unit_of_measurement')),
            NULL,
            anyLast(JSONExtractString(attributes, 'state_class')) NOT IN
                ('total', 'total_increasing'),
            anyLast(JSONExtractString(attributes, 'state_class')) IN
                ('total', 'total_increasing'),
            multiIf(
                anyLast(JSONExtractString(attributes, 'state_class')) = 'measurement_angle', 2,
                anyLast(JSONExtractString(attributes, 'state_class')) IN
                    ('total', 'total_increasing'), 0,
                1
            ),
            anyLast(JSONExtractString(attributes, 'friendly_name')),
            now64(3)
        FROM {storage.config.states_table}
        WHERE last_updated_ts >= now() - INTERVAL 2 DAY
          AND state_num IS NOT NULL
          AND JSONHas(attributes, 'state_class')
        GROUP BY entity_id
        """
    )
    invalidate_metadata_cache(storage)
    _LOGGER.debug("statistics_meta backfill finished")


__all__ = [
    "adjust_statistics",
    "async_add_external_statistics",
    "async_import_statistics",
    "backfill_statistics_meta",
    "cache_meta_rows",
    "change_statistics_unit",
    "clear_statistics",
    "compile_missing_statistics",
    "compile_statistics",
    "cached_metadata",
    "delete_statistics_range",
    "get_last_short_term_statistics",
    "get_last_statistics",
    "get_metadata",
    "get_metadata_with_session",
    "import_statistics",
    "invalidate_metadata_cache",
    "list_statistic_ids",
    "load_meta",
    "statistic_during_period",
    "statistics_during_period",
    "statistics_meta_id",
    "update_statistics_issues",
    "update_statistics_metadata",
    "validate_statistics",
]
