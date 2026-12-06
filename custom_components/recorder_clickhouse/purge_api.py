"""Retention and purge for the ClickHouse recorder.

Row-by-row ``DELETE`` is the wrong tool for time series:

* TTL (``ALTER TABLE ... MODIFY TTL``) is the primary mechanism - ClickHouse
  drops expired data during merges without writing tombstones;
* ``DROP PARTITION`` is used for instant purges: a monthly partition that is
  entirely older than the cutoff disappears in O(1);
* the boundary partition (partially expired) is left to TTL, optionally with
  ``OPTIMIZE ... FINAL`` to force a merge right away.

``DELETE FROM`` is only used for targeted removals (``purge_entities``,
statistics cleanup), where a mutation is unavoidable.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any

from .access import get_storage

_LOGGER = logging.getLogger(__name__)


def _ms(value: datetime) -> int:
    return int(value.timestamp() * 1000)


def apply_retention(storage: Any, *, keep_days: int, statistics_years: int) -> None:
    """Rewrite TTLs so purge_keep_days is enforced by ClickHouse itself."""
    storage.execute(
        f"ALTER TABLE {storage.config.states_table} MODIFY TTL "
        f"toDateTime(last_updated_ts) + toIntervalDay({int(keep_days)}) DELETE"
    )
    storage.execute(
        f"ALTER TABLE {storage.config.events_table} MODIFY TTL "
        f"toDateTime(time_fired_ts) + toIntervalDay({int(keep_days)}) DELETE"
    )
    storage.execute(
        f"ALTER TABLE {storage.config.statistics_table} MODIFY TTL "
        f"hour + toIntervalYear({int(statistics_years)}) DELETE"
    )
    storage.execute(
        f"ALTER TABLE {storage.config.statistics_daily_table} MODIFY TTL "
        f"day + toIntervalYear({int(statistics_years)}) DELETE"
    )
    storage.execute(
        f"ALTER TABLE {storage.config.statistics_import_table} MODIFY TTL "
        f"start + toIntervalYear({int(statistics_years)}) DELETE"
    )
    _LOGGER.info(
        "ClickHouse retention applied: states/events %s days, hourly statistics %s years",
        keep_days,
        statistics_years,
    )


def remove_retention(storage: Any) -> None:
    """Disable automatic deletion (``auto_purge: false``)."""
    for table in (
        storage.config.states_table,
        storage.config.events_table,
        storage.config.statistics_table,
        storage.config.statistics_daily_table,
        storage.config.statistics_import_table,
    ):
        storage.execute(f"ALTER TABLE {table} REMOVE TTL")
    _LOGGER.info("ClickHouse retention disabled (auto_purge=false)")


def _partitions_before(storage: Any, table: str, cutoff: datetime) -> list[str]:
    return [
        partition_id
        for (partition_id,) in storage.query(
            """
            SELECT DISTINCT partition_id
            FROM system.parts
            WHERE database = {db:String}
              AND table = {table:String}
              AND active
              AND max_time < fromUnixTimestamp64Milli({cutoff_ms:Int64})
            """,
            parameters={
                "db": storage.config.database,
                "table": table,
                "cutoff_ms": _ms(cutoff),
            },
        )
    ]


def drop_old_partitions(
    storage: Any, *, table: str, cutoff: datetime, dry_run: bool = False
) -> list[str]:
    """Drop every partition of ``table`` whose newest row is before ``cutoff``."""
    partitions = _partitions_before(storage, table, cutoff)
    if dry_run:
        return partitions
    for partition_id in partitions:
        storage.execute(
            f"ALTER TABLE {storage.config.database}.{table} "
            "DROP PARTITION ID {partition_id:String}",
            parameters={"partition_id": partition_id},
        )
        _LOGGER.debug("Dropped partition %s.%s[%s]", storage.config.database, table, partition_id)
    return partitions


def purge_old_data(
    instance: Any,
    purge_before: datetime,
    repack: bool,
    apply_filter: bool = False,
    events_batch_size: int | None = None,
    states_batch_size: int | None = None,
) -> bool:
    """HA compatible entry point used by ``PurgeTask``.

    Returns ``False``: ClickHouse partitions are dropped in one shot, there is
    no batched "more to purge" state like the SQLAlchemy implementation.
    """
    del events_batch_size, states_batch_size
    if apply_filter:
        _LOGGER.debug(
            "purge apply_filter is a no-op: recorder.exclude filtering happens at ingest"
        )
    storage = instance.storage
    cutoff = purge_before if purge_before.tzinfo else purge_before.replace(tzinfo=UTC)
    dropped = 0
    for table in ("states", "states_5m", "events"):
        dropped += len(drop_old_partitions(storage, table=table, cutoff=cutoff))
    if dropped:
        _LOGGER.info("Purge dropped %s ClickHouse partitions before %s", dropped, cutoff)
    if repack:
        _LOGGER.debug("repack is handled by ClickHouse merges; nothing to do")
    return False


def purge_entity_data(
    instance: Any,
    entity_ids: Sequence[str],
    purge_before: datetime | None = None,
) -> None:
    """Delete all history of the given entities (and their statistics)."""
    storage = instance.storage
    if not entity_ids:
        return
    ids = list(entity_ids)
    params: dict[str, Any] = {"ids": ids}
    time_clause = ""
    if purge_before is not None:
        params["cutoff_ms"] = _ms(purge_before)
        time_clause = " AND last_updated_ts < fromUnixTimestamp64Milli({cutoff_ms:Int64})"

    for table in (storage.config.states_table, storage.config.states_5m_table):
        storage.execute(
            f"DELETE FROM {table} "
            "WHERE entity_id IN {ids:Array(String)}" + time_clause,
            parameters=params,
            settings={"mutations_sync": 1},
        )
    event_time_clause = time_clause.replace("last_updated_ts", "time_fired_ts")
    storage.execute(
        f"DELETE FROM {storage.config.events_table} "
        "WHERE JSONExtractString(event_data, 'entity_id') IN {ids:Array(String)}"
        + event_time_clause,
        parameters=params,
        settings={"mutations_sync": 1},
    )
    # Statistics of a removed entity are meaningless; delete them as well.
    if purge_before is None:
        from .statistics_api import delete_statistics_range  # noqa: PLC0415

        delete_statistics_range(storage, ids)


def rename_entity(storage: Any, old_entity_id: str, new_entity_id: str) -> None:
    """Rename an entity across raw tables (key columns cannot be UPDATEd)."""
    from .statistics_api import _rename_statistic  # noqa: PLC0415

    for table in (storage.config.states_table, storage.config.states_5m_table):
        storage.execute(
            f"INSERT INTO {table} "
            "SELECT {new_id:String}, * EXCEPT (entity_id) "
            f"FROM {table} WHERE entity_id = {{old_id:String}}",
            parameters={"new_id": new_entity_id, "old_id": old_entity_id},
        )
        storage.execute(
            f"DELETE FROM {table} WHERE entity_id = {{old_id:String}}",
            parameters={"old_id": old_entity_id},
            settings={"mutations_sync": 1},
        )
    # Statistics are only produced for numeric entities, but the copy below is
    # a cheap no-op when the old entity_id has no statistics rows.
    _rename_statistic(storage, old_entity_id, new_entity_id)


async def async_apply_retention(hass: Any, keep_days: int, statistics_years: int) -> None:
    """Executor wrapper used from the event loop."""
    storage = get_storage(hass)
    await hass.async_add_executor_job(
        apply_retention,
        storage,
        keep_days=keep_days,
        statistics_years=statistics_years,
    )
