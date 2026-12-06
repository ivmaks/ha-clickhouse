"""Logbook read adapter for the ClickHouse recorder.

Home Assistant's stock ``logbook.processor.EventProcessor.get_events`` builds a
SQLAlchemy union of states and events and returns 12-column rows that
``EventProcessor.humanify`` consumes. This module produces the same row shape
from ClickHouse, so the stock Logbook panel works without SQLAlchemy.

The row layout (see ``logbook/models.py`` ROW_*_POS):

    0 row_id, 1 event_type, 2 event_data, 3 time_fired_ts,
    4 context_id_bin, 5 context_user_id_bin, 6 context_parent_id_bin,
    7 state, 8 entity_id, 9 icon, 10 attributes, 11 context_only

Notes:
* ``filters`` (SQLAlchemy include/exclude) is not applied here: the recorder
  already filters at ingest time.
* device filters are resolved through the entity registry.
* entity-scoped event rows are approximated by context matching (automation /
  service call contexts) plus direct ``entity_id``/``domain`` references.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from .access import get_storage
from .compat import json_loads
from .const import DEFAULT_MAX_EVENTS_ROWS, DEFAULT_MAX_HISTORY_ROWS
from .rows import ensure_utc, epoch

_LOGGER = logging.getLogger(__name__)

COLUMNS = 12


def _to_bytes(value: str | None, *, ulid: bool = False) -> bytes | None:
    """Convert the stored hex context id to the bytes HA expects."""
    if not value:
        return None
    try:
        return bytes.fromhex(value)
    except ValueError:
        if ulid:
            try:  # pragma: no cover - depends on HA internals
                from homeassistant.util.ulid import ulid_to_bytes

                return ulid_to_bytes(value)
            except Exception:  # noqa: BLE001
                return None
        return None


def _device_entity_ids(hass: Any, device_ids: list[str] | None) -> set[str]:
    if not device_ids:
        return set()
    try:  # pragma: no cover - inside HA
        from homeassistant.helpers import entity_registry as er

        registry = er.async_get(hass)
        result: set[str] = set()
        for device_id in device_ids:
            for entry in er.async_entries_for_device(registry, device_id):
                result.add(entry.entity_id)
        return result
    except Exception:  # noqa: BLE001
        return set()


def _event_matches(
    data: dict[str, Any],
    entity_ids: set[str],
    domains: set[str],
    contexts: set[str],
    context_id: str | None,
    event_context: str | None,
) -> bool:
    if not entity_ids:
        return True
    if context_id is not None:
        return True
    if event_context and event_context in contexts:
        return True
    if data.get("entity_id") in entity_ids:
        return True
    if data.get("domain") in domains:
        return True
    service_data = data.get("service_data")
    if isinstance(service_data, dict) and service_data.get("entity_id") in entity_ids:
        return True
    return False


def get_events(  # noqa: PLR0913
    hass: Any,
    start_time: datetime,
    end_time: datetime,
    entity_ids: list[str] | None = None,
    device_ids: list[str] | None = None,
    context_id: str | None = None,
    event_types: tuple[str, ...] | None = None,
    action_calls: bool = False,
) -> list[tuple[Any, ...]]:
    """Build logbook rows (12 columns) for the requested period."""
    storage = get_storage(hass)
    start = ensure_utc(start_time)
    end = ensure_utc(end_time)

    ids: set[str] = set(entity_ids or ())
    ids |= _device_entity_ids(hass, device_ids)
    domains = {entity_id.split(".", 1)[0] for entity_id in ids}

    state_params: dict[str, Any] = {
        "start": start,
        "end": end,
        "limit": DEFAULT_MAX_HISTORY_ROWS,
    }
    state_where = [
        "last_updated_ts > {start:DateTime64(3)}",
        "last_updated_ts < {end:DateTime64(3)}",
    ]
    if ids:
        state_where.append("entity_id IN {ids:Array(String)}")
        state_params["ids"] = list(ids)
    if context_id:
        state_where.append("context_id = {context_id:String}")
        state_params["context_id"] = context_id

    states = (
        []
        if action_calls
        else storage.query(
            f"""
            SELECT entity_id, state, attributes, last_updated_ts,
                   context_id, context_user_id, context_parent_id
            FROM {storage.config.states_all_table}
            WHERE {' AND '.join(state_where)}
            ORDER BY last_updated_ts
            LIMIT {{limit:UInt32}}
            """,
            parameters=state_params,
        )
    )

    contexts = {row[4] for row in states if row[4]}

    event_params: dict[str, Any] = {
        "start": start,
        "end": end,
        "limit": DEFAULT_MAX_EVENTS_ROWS,
    }
    event_where = [
        "time_fired_ts > {start:DateTime64(3)}",
        "time_fired_ts < {end:DateTime64(3)}",
    ]
    if action_calls:
        event_where.append("event_type = 'call_service'")
    elif event_types:
        event_where.append("event_type IN {event_types:Array(String)}")
        event_params["event_types"] = list(event_types)
    if context_id:
        event_where.append("context_id = {context_id:String}")
        event_params["context_id"] = context_id

    events = storage.query(
        f"""
        SELECT event_type, event_data, time_fired_ts,
               context_id, context_user_id, context_parent_id
        FROM {storage.config.events_table}
        WHERE {' AND '.join(event_where)}
        ORDER BY time_fired_ts
        LIMIT {{limit:UInt32}}
        """,
        parameters=event_params,
    )

    rows: list[tuple[Any, ...]] = []
    row_id = 0
    for (
        entity_id,
        state,
        attributes,
        updated,
        ctx_id,
        ctx_user,
        ctx_parent,
    ) in states:
        attrs = attributes or "{}"
        icon = json_loads(attrs).get("icon")
        rows.append(
            (
                row_id,
                None,  # state_changed pseudo event type
                None,
                epoch(ensure_utc(updated)),
                _to_bytes(ctx_id, ulid=True),
                _to_bytes(ctx_user),
                _to_bytes(ctx_parent, ulid=True),
                state,
                entity_id,
                icon if isinstance(icon, str) else None,
                attrs,
                None,
            )
        )
        row_id += 1

    for (
        event_type,
        event_data,
        fired,
        ctx_id,
        ctx_user,
        ctx_parent,
    ) in events:
        data = json_loads(event_data)
        if not _event_matches(data, ids, domains, contexts, context_id, ctx_id):
            continue
        rows.append(
            (
                row_id,
                event_type,
                event_data or "{}",
                epoch(ensure_utc(fired)),
                _to_bytes(ctx_id, ulid=True),
                _to_bytes(ctx_user),
                _to_bytes(ctx_parent, ulid=True),
                None,
                None,
                None,
                None,
                None,
            )
        )
        row_id += 1

    rows.sort(key=lambda row: row[3])
    return rows


def event_processor_get_events(self: Any, start_day: datetime, end_day: datetime) -> list:
    """Replacement for ``EventProcessor.get_events``."""
    rows = get_events(
        self.hass,
        start_day,
        end_day,
        entity_ids=list(self.entity_ids) if self.entity_ids else None,
        device_ids=list(self.device_ids) if self.device_ids else None,
        context_id=self.context_id,
        event_types=tuple(self.event_types) if self.event_types else None,
        action_calls=self.action_calls,
    )
    return list(self.humanify(rows, None))


__all__ = ["event_processor_get_events", "get_events"]
