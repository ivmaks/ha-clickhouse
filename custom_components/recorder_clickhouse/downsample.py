"""Downsampling of raw states.

Policy (see ``docs/ru/clickhouse-vs-mysql.md``): full-resolution states are kept for
``downsample_after_days`` (default 30). Older rows are aggregated into
``ha.states_5m`` (last state per entity per 5 minutes, attributes preserved) and
the raw partitions are dropped. History reads ``ha.states_all`` (a Merge table
over raw + downsampled), so old periods keep working at 5 minute resolution.

The job is incremental: only complete 5-minute buckets are processed and the
last processed bucket boundary is stored in ``statistics_watermark`` under
``states_5m``. Re-running after a crash re-inserts at most the same buckets,
which ``states_5m`` (ReplacingMergeTree) deduplicates.

Hard TTL (5 years) remains as the final safety net; downsampling is the normal
way to bound storage.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from .purge_api import drop_old_partitions

_LOGGER = logging.getLogger(__name__)

WATERMARK_NAME = "states_5m"
EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

DOWNSAMPLE_SQL = """
INSERT INTO {database}.states_5m
    (entity_id, state, state_num, attributes, last_updated_ts,
     last_changed_ts, context_id, context_user_id, context_parent_id, origin_idx)
SELECT
    entity_id,
    argMax(state, last_updated_ts),
    argMax(state_num, last_updated_ts),
    argMax(attributes, last_updated_ts),
    argMax(last_updated_ts, last_updated_ts),
    if(argMax(isNull(last_changed_ts), last_updated_ts) = 1, NULL,
       toDateTime64(argMax(ifNull(last_changed_ts, last_updated_ts), last_updated_ts), 3, 'UTC')),
    argMax(context_id, last_updated_ts),
    argMax(context_user_id, last_updated_ts),
    argMax(context_parent_id, last_updated_ts),
    argMax(origin_idx, last_updated_ts)
FROM {database}.states
WHERE last_updated_ts < {{cutoff:DateTime64(3, 'UTC')}}
  AND toStartOfFiveMinute(last_updated_ts, 'UTC') >= {{since:DateTime64(3, 'UTC')}}
GROUP BY entity_id, toStartOfFiveMinute(last_updated_ts, 'UTC')
"""


def _count(storage: Any, table: str) -> int:
    return int(storage.query(f"SELECT count() FROM {table}")[0][0])


def _bucket_floor(value: datetime) -> datetime:
    """Floor a timestamp to the start of its 5-minute bucket (UTC)."""
    return value.replace(minute=(value.minute // 5) * 5, second=0, microsecond=0)


def _last_watermark(storage: Any) -> datetime | None:
    rows = storage.query(
        f"SELECT max(bucket) FROM {storage.config.database}.statistics_watermark "
        "WHERE name = {name:String}",
        {"name": WATERMARK_NAME},
    )
    value = rows[0][0] if rows else None
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=UTC)


def _set_watermark(storage: Any, bucket: datetime) -> None:
    storage.execute(
        f"INSERT INTO {storage.config.database}.statistics_watermark "
        "(name, bucket, updated_ts) VALUES ({name:String}, {bucket:DateTime64(3)}, now64(3))",
        {"name": WATERMARK_NAME, "bucket": bucket},
    )


def run_downsample(storage: Any, *, after_days: int, now: datetime | None = None) -> dict[str, Any]:
    """Aggregate raw states older than ``after_days`` and drop those partitions."""
    now = (now or datetime.now(UTC)).astimezone(UTC)
    cutoff = now - timedelta(days=max(after_days, 0))
    # Only complete 5-minute buckets are processed; using the same aligned
    # boundary for DROP PARTITION guarantees no raw row is dropped before it
    # has been copied into states_5m.
    bucket_cutoff = _bucket_floor(cutoff)
    previous = _last_watermark(storage)
    inserted = 0

    if previous is None or bucket_cutoff > previous:
        since = previous or EPOCH
        before = _count(storage, storage.config.states_5m_table)
        storage.execute(
            DOWNSAMPLE_SQL.format(database=storage.config.database),
            {"cutoff": bucket_cutoff, "since": since},
        )
        after = _count(storage, storage.config.states_5m_table)
        inserted = after - before
        _set_watermark(storage, bucket_cutoff)

    dropped = drop_old_partitions(storage, table="states", cutoff=bucket_cutoff)
    result = {
        "cutoff": cutoff.isoformat(),
        "inserted": inserted,
        "dropped_partitions": dropped,
    }
    if inserted or dropped:
        _LOGGER.info(
            "Downsampled states older than %s: +%s rows, dropped %s partitions",
            bucket_cutoff.isoformat(),
            inserted,
            len(dropped),
        )
    return result
