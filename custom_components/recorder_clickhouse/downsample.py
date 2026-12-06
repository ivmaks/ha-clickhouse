"""Downsampling of raw states.

Policy (see ``docs/ru/clickhouse-vs-mysql.md``): full-resolution states are kept for
``downsample_after_days`` (default 30). Older rows are aggregated into
``ha.states_5m`` (last state per entity per 5 minutes, attributes preserved) and
the raw partitions are dropped. History reads ``ha.states_all`` (a Merge table
over raw + downsampled), so old periods keep working at 5 minute resolution.

Hard TTL (5 years) remains as the final safety net; downsampling is the normal
way to bound storage.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from .purge_api import drop_old_partitions

_LOGGER = logging.getLogger(__name__)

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
GROUP BY entity_id, toStartOfFiveMinute(last_updated_ts, 'UTC')
"""


def _count(storage: Any, table: str) -> int:
    return int(storage.query(f"SELECT count() FROM {table}")[0][0])


def run_downsample(
    storage: Any, *, after_days: int, now: datetime | None = None
) -> dict[str, Any]:
    """Aggregate raw states older than ``after_days`` and drop those partitions."""
    cutoff = (now or datetime.now(UTC)) - timedelta(days=max(after_days, 0))
    before = _count(storage, storage.config.states_5m_table)

    storage.execute(
        DOWNSAMPLE_SQL.format(database=storage.config.database),
        {"cutoff": cutoff},
    )

    after = _count(storage, storage.config.states_5m_table)
    dropped = drop_old_partitions(storage, table="states", cutoff=cutoff)
    result = {
        "cutoff": cutoff.isoformat(),
        "inserted": after - before,
        "dropped_partitions": dropped,
    }
    if after != before or dropped:
        _LOGGER.info(
            "Downsampled states older than %s: +%s rows, dropped %s partitions",
            cutoff.date(),
            after - before,
            len(dropped),
        )
    return result
