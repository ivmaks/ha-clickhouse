"""ClickHouse implementation of HA's ``recorder/database_usage`` report.

HA 2026.12 added ``database_usage.py`` which queries SQLAlchemy/DBSTAT/InnoDB
metadata. This adapter reports ClickHouse table sizes and per-entity/statistic
row counts with the same payload shape.
"""

from __future__ import annotations

import time
from datetime import UTC, datetime
from typing import Any

from .statistics_api import load_meta


def get_database_usage(instance: Any) -> dict[str, Any]:
    """Return a ``DatabaseUsage`` dict for the ClickHouse backend."""
    started = time.monotonic()
    storage = instance.storage
    database = storage.config.database

    tables = [
        {"table": table, "bytes": int(size or 0)}
        for table, size in storage.query(
            "SELECT table, sum(bytes_on_disk) FROM system.parts "
            "WHERE database = {db:String} AND active GROUP BY table ORDER BY table",
            {"db": database},
        )
    ]
    total_bytes = sum(table["bytes"] for table in tables)

    entities = [
        {
            "entity_id": entity_id,
            "states": int(states),
            "states_bytes": None,
            "attributes_bytes": None,
        }
        for entity_id, states in storage.query(
            f"SELECT entity_id, count() FROM {storage.config.states_all_table} "
            "GROUP BY entity_id"
        )
    ]

    hourly = {
        entity_id: int(count)
        for entity_id, count in storage.query(
            f"SELECT entity_id, count() FROM {storage.config.statistics_table} "
            "GROUP BY entity_id"
        )
    }
    five_minute = {
        entity_id: int(count)
        for entity_id, count in storage.query(
            f"SELECT entity_id, count() FROM {storage.config.statistics_5m_table} "
            "GROUP BY entity_id"
        )
    }
    meta = load_meta(storage)
    statistic_ids = sorted(set(hourly) | set(five_minute) | set(meta))
    statistics = [
        {
            "statistic_id": statistic_id,
            "source": meta[statistic_id].source if statistic_id in meta else "recorder",
            "statistics": hourly.get(statistic_id, 0),
            "statistics_short_term": five_minute.get(statistic_id, 0),
            "statistics_bytes": None,
            "statistics_short_term_bytes": None,
        }
        for statistic_id in statistic_ids
    ]

    return {
        "generated_at": datetime.now(UTC),
        "duration": time.monotonic() - started,
        "total_bytes": total_bytes,
        "free_bytes": None,
        "wal_bytes": None,
        "tables": tables,
        "entities": entities,
        "statistics": statistics,
    }
