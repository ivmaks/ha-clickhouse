"""Health/status diagnostics for the ClickHouse recorder backend.

Exposes the administrator websocket command ``recorder_clickhouse/status``:

    {"id": 1, "type": "recorder_clickhouse/status"}

The payload contains sanitized configuration, schema version, ingestor
backlog/flush counters, metadata cache counters, ClickHouse latency and table
sizes (rows/bytes/parts). Passwords and secrets are never included.
"""

from __future__ import annotations

import logging
import time
from typing import Any

from .const import DATA_INGESTOR, DATA_INSTANCE, DATA_STORAGE
from .meta_cache import get_meta_cache
from .migrations import SCHEMA_VERSION

_LOGGER = logging.getLogger(__name__)

_WS_REGISTERED = "recorder_clickhouse_status_registered"


def build_status(
    hass: Any,
    *,
    include_tables: bool = True,
    probe: bool = True,
) -> dict[str, Any]:
    """Build a JSON-serializable status payload (blocking; run in executor)."""
    started = time.monotonic()
    storage = hass.data.get(DATA_STORAGE)
    if storage is None:
        return {
            "backend": "clickhouse",
            "available": False,
            "error": "ClickHouse storage is not initialized",
        }
    config = storage.config
    ingestor = hass.data.get(DATA_INGESTOR)
    errors: list[str] = []
    status: dict[str, Any] = {
        "backend": "clickhouse",
        "available": True,
        "host": config.host,
        "port": config.port,
        "database": config.database,
        "secure": config.secure,
        "schema_version": None,
        "schema_target_version": SCHEMA_VERSION,
        "ingestor": ingestor.status() if ingestor is not None else None,
        "cache": {"statistics_meta": get_meta_cache(storage).snapshot()},
        "settings": {
            "auto_purge": config.auto_purge,
            "retention_days": config.retention_days,
            "downsample_after_days": config.downsample_after_days,
            "statistics_retention_years": config.statistics_retention_years,
            "flush_interval": config.flush_interval,
            "flush_max_rows": config.flush_max_rows,
            "max_pending_rows": config.max_pending_rows,
            "async_insert": config.async_insert,
        },
    }

    try:
        status["schema_version"] = storage.schema_version()
    except Exception as err:  # noqa: BLE001 - diagnostics must not fail
        errors.append(f"schema_version: {err}")

    try:
        status["async_insert"] = {
            "config": config.async_insert,
            "server": storage.get_setting("async_insert"),
            "wait_for_async_insert": storage.get_setting("wait_for_async_insert"),
        }
    except Exception as err:  # noqa: BLE001
        errors.append(f"async_insert: {err}")

    if probe:
        probe_started = time.monotonic()
        try:
            storage.query("SELECT 1")
            status["clickhouse"] = {
                "ok": True,
                "latency_ms": round((time.monotonic() - probe_started) * 1000, 2),
            }
        except Exception as err:  # noqa: BLE001
            status["clickhouse"] = {
                "ok": False,
                "latency_ms": round((time.monotonic() - probe_started) * 1000, 2),
                "error": str(err)[:300],
            }
            errors.append(f"probe: {err}")

    if include_tables:
        try:
            rows = storage.query(
                "SELECT table, sum(rows), sum(bytes_on_disk), count() "
                "FROM system.parts WHERE database = {db:String} AND active "
                "GROUP BY table ORDER BY table",
                {"db": config.database},
            )
            tables = {
                str(table): {
                    "rows": int(row_count or 0),
                    "bytes": int(size or 0),
                    "parts": int(parts or 0),
                }
                for table, row_count, size, parts in rows
            }
            status["tables"] = tables
            status["total_bytes"] = sum(item["bytes"] for item in tables.values())
        except Exception as err:  # noqa: BLE001
            errors.append(f"tables: {err}")

    status["errors"] = errors
    status["duration_ms"] = round((time.monotonic() - started) * 1000, 2)
    return status


def register_status(hass: Any) -> None:
    """Register ``recorder_clickhouse/status`` once (overlay, shim, parallel)."""
    if hass.data.get(_WS_REGISTERED):
        return
    try:  # pragma: no cover - requires Home Assistant
        from homeassistant.components import websocket_api
    except ImportError:
        return
    try:
        import probatio as schema
    except ImportError:  # pragma: no cover - HA < 2026.11
        import voluptuous as schema

    from functools import partial  # noqa: PLC0415

    @websocket_api.require_admin
    @websocket_api.websocket_command(
        {
            schema.Required("type"): "recorder_clickhouse/status",
            schema.Optional("include_tables", default=True): bool,
            schema.Optional("probe", default=True): bool,
        }
    )
    @websocket_api.async_response
    async def ws_status(hass: Any, connection: Any, msg: dict[str, Any]) -> None:
        """Return ClickHouse recorder diagnostics."""
        target = partial(
            build_status,
            hass,
            include_tables=msg["include_tables"],
            probe=msg["probe"],
        )
        recorder = hass.data.get(DATA_INSTANCE)
        try:
            if recorder is not None and hasattr(recorder, "async_add_executor_job"):
                status = await recorder.async_add_executor_job(target)
            else:
                status = await hass.async_add_executor_job(target)
        except Exception as err:  # noqa: BLE001 - report as websocket error
            _LOGGER.debug("recorder_clickhouse/status failed", exc_info=True)
            connection.send_error(msg["id"], "status_failed", str(err))
            return
        connection.send_result(msg["id"], status)

    websocket_api.async_register_command(hass, ws_status)
    hass.data[_WS_REGISTERED] = True
