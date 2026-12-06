"""History / logbook read path for the ClickHouse recorder.

Drop-in replacements for ``homeassistant.components.recorder.history``. The
public signatures match HA 2026.x so that ``history``, ``logbook`` (through
``history.get_significant_states``) and the websocket API keep working after
``install.py`` swaps the module attributes.

``old_state_id`` does not exist: the "previous" row is produced by
``lagInFrame()`` inside ClickHouse, and the state before the requested window is
fetched with a separate ``LIMIT 1 BY entity_id`` query.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, Literal

from .access import get_storage
from .compat import json_loads
from .const import DEFAULT_MAX_EVENTS_ROWS, DEFAULT_MAX_HISTORY_ROWS
from .rows import EventRow, StateRow, as_state_object, compressed_state, ensure_utc, epoch

_LOGGER = logging.getLogger(__name__)

# Domains where an attributes-only change is a meaningful history entry
# (same idea as HA's NEED_ATTRIBUTE_DOMAINS).
ATTRIBUTE_SIGNIFICANT_DOMAINS = frozenset(
    {"climate", "water_heater", "device_tracker"}
)

_STATE_SELECT = """
    entity_id,
    state,
    state_num,
    attributes,
    last_updated_ts,
    last_changed_ts,
    context_id,
    context_user_id,
    context_parent_id,
    origin_idx
"""


@dataclass(slots=True)
class _HistoryRow:
    row: StateRow
    prev_state: str | None
    prev_attributes: str | None


def _to_ms(value: datetime) -> int:
    return int(ensure_utc(value).timestamp() * 1000)


def _row_from_columns(values: tuple[Any, ...]) -> StateRow:
    (
        entity_id,
        state,
        state_num,
        attributes,
        last_updated_ts,
        last_changed_ts,
        context_id,
        context_user_id,
        context_parent_id,
        origin_idx,
    ) = values[:10]
    return StateRow(
        entity_id=entity_id,
        state=state,
        state_num=state_num,
        attributes=attributes or "{}",
        last_updated_ts=ensure_utc(last_updated_ts),
        last_changed_ts=ensure_utc(last_changed_ts) if last_changed_ts else None,
        context_id=context_id or "",
        context_user_id=context_user_id,
        context_parent_id=context_parent_id,
        origin_idx=int(origin_idx or 0),
    )


def _fetch_states(
    storage: Any,
    start: datetime,
    end: datetime,
    *,
    entity_ids: list[str] | None,
    time_column: Literal["last_updated_ts", "last_changed_ts"] = "last_updated_ts",
    limit: int = DEFAULT_MAX_HISTORY_ROWS,
    descending: bool = False,
    changed_only: bool = False,
) -> list[_HistoryRow]:
    """Fetch states in ``[start, end)`` with the previous row attached.

    ``lagInFrame`` only sees rows returned by the WHERE clause, which is exactly
    what we need for the "did the state change" check; the state before the
    window is fetched separately by :func:`_fetch_state_before`.
    """
    start_op = ">" if changed_only else ">="
    where = [
        f"{time_column} {start_op} fromUnixTimestamp64Milli({{start_ms:Int64}})",
        f"{time_column} < fromUnixTimestamp64Milli({{end_ms:Int64}})",
    ]
    parameters: dict[str, Any] = {"start_ms": _to_ms(start), "end_ms": _to_ms(end)}
    if entity_ids is not None:
        where.append("entity_id IN {ids:Array(String)}")
        parameters["ids"] = list(entity_ids)
    if changed_only:
        # Same encoding as Home Assistant: last_changed_ts IS NULL means the
        # state changed at this update.
        where.append("last_changed_ts IS NULL")

    direction = "DESC" if descending else "ASC"
    sql = f"""
        SELECT {_STATE_SELECT},
               lagInFrame(state) OVER w AS prev_state,
               lagInFrame(attributes) OVER w AS prev_attributes
        FROM {storage.config.states_all_table}
        WHERE {' AND '.join(where)}
        WINDOW w AS (
            PARTITION BY entity_id
            ORDER BY last_updated_ts
            ROWS BETWEEN 1 PRECEDING AND CURRENT ROW
        )
        ORDER BY entity_id, last_updated_ts {direction}
        LIMIT {{limit:UInt32}}
    """
    parameters["limit"] = limit
    rows = storage.query(sql, parameters=parameters)
    return [
        _HistoryRow(
            row=_row_from_columns(values),
            prev_state=values[10],
            prev_attributes=values[11],
        )
        for values in rows
    ]


def _fetch_state_before(
    storage: Any, when: datetime, entity_ids: list[str] | None
) -> dict[str, StateRow]:
    """Last state per entity strictly before ``when``."""
    parameters: dict[str, Any] = {"ms": _to_ms(when)}
    where = ["last_updated_ts < fromUnixTimestamp64Milli({ms:Int64})"]
    if entity_ids is not None:
        where.append("entity_id IN {ids:Array(String)}")
        parameters["ids"] = list(entity_ids)
    sql = f"""
        SELECT {_STATE_SELECT}
        FROM {storage.config.states_all_table}
        WHERE {' AND '.join(where)}
        ORDER BY last_updated_ts DESC
        LIMIT 1 BY entity_id
    """
    result: dict[str, StateRow] = {}
    for values in storage.query(sql, parameters=parameters):
        row = _row_from_columns(values)
        result[row.entity_id] = row
    return result


def _is_change(
    current: _HistoryRow, *, significant_changes_only: bool
) -> bool:
    if current.prev_state is None:
        return True
    if current.row.state != current.prev_state:
        return True
    if current.row.attributes == current.prev_attributes:
        return False
    if not significant_changes_only:
        return True
    domain = current.row.entity_id.split(".", 1)[0]
    return domain in ATTRIBUTE_SIGNIFICANT_DOMAINS


def _serialize(
    row: StateRow,
    *,
    include_attributes: bool,
    compressed: bool,
) -> Any:
    attributes = row.attributes_dict() if include_attributes else {}
    if compressed:
        return compressed_state(
            row,
            include_attributes=include_attributes,
            attributes=attributes,
        )
    return as_state_object(row, attributes=attributes)


def get_significant_states(
    hass: Any,
    start_time: datetime,
    end_time: datetime | None = None,
    entity_ids: list[str] | None = None,
    filters: Any = None,
    include_start_time_state: bool = True,
    significant_changes_only: bool = True,
    minimal_response: bool = False,
    no_attributes: bool = False,
    compressed_state_format: bool = False,
) -> dict[str, list[Any]]:
    """Return states for ``entity_ids`` in ``[start_time, end_time)``.

    ``filters`` is accepted for signature compatibility with HA; filtering is
    already applied at ingest time (``recorder.exclude``) and by the
    ``entity_ids`` argument that every built-in caller passes.
    """
    if entity_ids is not None and not entity_ids:
        return {}
    del filters  # applied at ingest time

    start = ensure_utc(start_time)
    end = ensure_utc(end_time) if end_time is not None else datetime.now(UTC)
    if end <= start:
        return {}

    storage = get_storage(hass)
    rows = _fetch_states(storage, start, end, entity_ids=entity_ids)
    before = (
        _fetch_state_before(storage, start, entity_ids)
        if include_start_time_state
        else {}
    )

    grouped: dict[str, list[_HistoryRow]] = {}
    for item in rows:
        grouped.setdefault(item.row.entity_id, []).append(item)

    result: dict[str, list[Any]] = {}
    for entity_id in sorted(set(grouped) | set(before)):
        entity_rows = grouped.get(entity_id, [])
        start_row = before.get(entity_id) if include_start_time_state else None
        if not entity_rows and start_row is None:
            continue

        output: list[Any] = []
        # Synthetic state at start_time: the value the entity had when the
        # window opened, so a flat line still renders in the frontend graph.
        if start_row is not None:
            output.append(
                _serialize(
                    replace(start_row, last_updated_ts=start),
                    include_attributes=not no_attributes,
                    compressed=compressed_state_format,
                )
            )

        if minimal_response:
            for item in entity_rows:
                if not _is_change(
                    item, significant_changes_only=significant_changes_only
                ):
                    continue
                if compressed_state_format:
                    payload = compressed_state(
                        item.row,
                        include_attributes=not no_attributes,
                        attributes=(
                            item.row.attributes_dict() if not no_attributes else None
                        ),
                    )
                else:
                    payload = _serialize(
                        item.row,
                        include_attributes=not no_attributes,
                        compressed=False,
                    )
                output.append(payload)
        else:
            output.extend(
                _serialize(
                    item.row,
                    include_attributes=not no_attributes,
                    compressed=compressed_state_format,
                )
                for item in entity_rows
            )

        if output:
            result[entity_id] = output

    return result


def get_significant_states_with_session(
    hass: Any,
    session: Any,
    start_time: datetime,
    end_time: datetime | None = None,
    entity_ids: list[str] | None = None,
    filters: Any = None,
    include_start_time_state: bool = True,
    significant_changes_only: bool = True,
    minimal_response: bool = False,
    no_attributes: bool = False,
    compressed_state_format: bool = False,
) -> dict[str, list[Any]]:
    """Session-less variant kept for import compatibility with HA."""
    del session
    return get_significant_states(
        hass,
        start_time,
        end_time,
        entity_ids,
        filters,
        include_start_time_state,
        significant_changes_only,
        minimal_response,
        no_attributes,
        compressed_state_format,
    )


get_full_significant_states_with_session = get_significant_states_with_session


def get_significant_states_serialized(
    hass: Any,
    start_time: datetime,
    end_time: datetime | None,
    entity_ids: list[str],
    include_start_time_state: bool,
    significant_changes_only: bool,
    minimal_response: bool,
    no_attributes: bool,
    serialize: Any,
) -> list[Any]:
    """Session-less serialized variant used by the HA history websocket.

    HA 2026.12 builds each entity's payload as soon as its states are ready;
    the ClickHouse backend already returns per-entity lists, so serialize them
    in the requested order without opening a SQLAlchemy session.
    """
    states = get_significant_states(
        hass,
        start_time,
        end_time,
        entity_ids,
        None,
        include_start_time_state,
        significant_changes_only,
        minimal_response,
        no_attributes,
        True,
    )
    return [
        serialize(entity_id, states[entity_id])
        for entity_id in dict.fromkeys(entity_ids)
        if entity_id in states
    ]


def state_changes_during_period(
    hass: Any,
    start_time: datetime,
    end_time: datetime | None = None,
    entity_id: str | None = None,
    no_attributes: bool = False,
    descending: bool = False,
    limit: int | None = None,
    include_start_time_state: bool = True,
) -> dict[str, list[Any]]:
    """Return only state changes (not attribute-only updates) in the period."""
    if not entity_id:
        raise ValueError("entity_id must be provided")
    entity_id = entity_id.lower()
    start = ensure_utc(start_time)
    end = ensure_utc(end_time) if end_time is not None else datetime.now(UTC)

    storage = get_storage(hass)
    rows = _fetch_states(
        storage,
        start,
        end,
        entity_ids=[entity_id],
        time_column="last_updated_ts",
        limit=limit or DEFAULT_MAX_HISTORY_ROWS,
        descending=descending,
        changed_only=True,
    )
    states = [
        _serialize(
            item.row,
            include_attributes=not no_attributes,
            compressed=False,
        )
        for item in rows
    ]
    if include_start_time_state and not descending:
        if start_row := _fetch_state_before(storage, start, [entity_id]).get(
            entity_id
        ):
            states.insert(
                0,
                _serialize(
                    replace(start_row, last_updated_ts=start),
                    include_attributes=not no_attributes,
                    compressed=False,
                ),
            )
    return {entity_id: states} if states else {}


def get_last_state_changes(
    hass: Any, number_of_states: int, entity_id: str
) -> dict[str, list[Any]]:
    """Return the last ``number_of_states`` states of an entity, oldest first."""
    entity_id = entity_id.lower()
    storage = get_storage(hass)
    rows = storage.query(
        f"""
        SELECT {_STATE_SELECT}
        FROM {storage.config.states_all_table}
        WHERE entity_id = {{entity_id:String}}
        ORDER BY last_updated_ts DESC
        LIMIT {{limit:UInt32}}
        """,
        parameters={"entity_id": entity_id, "limit": number_of_states},
    )
    states = [as_state_object(_row_from_columns(values)) for values in rows]
    if not states:
        return {}
    states.reverse()
    return {entity_id: states}


def get_events(
    hass: Any,
    start_time: datetime,
    end_time: datetime | None = None,
    event_types: list[str] | None = None,
    limit: int = DEFAULT_MAX_EVENTS_ROWS,
) -> list[dict[str, Any]]:
    """Return raw events in ``[start_time, end_time)``, oldest first."""
    start = ensure_utc(start_time)
    end = ensure_utc(end_time) if end_time is not None else datetime.now(UTC)
    storage = get_storage(hass)
    where = [
        "time_fired_ts >= fromUnixTimestamp64Milli({start_ms:Int64})",
        "time_fired_ts < fromUnixTimestamp64Milli({end_ms:Int64})",
    ]
    parameters: dict[str, Any] = {"start_ms": _to_ms(start), "end_ms": _to_ms(end)}
    if event_types:
        where.append("event_type IN {event_types:Array(String)}")
        parameters["event_types"] = list(event_types)
    parameters["limit"] = limit
    rows = storage.query(
        f"""
        SELECT event_type, event_data, time_fired_ts, context_id,
               context_user_id, context_parent_id, origin_idx
        FROM {storage.config.events_table}
        WHERE {' AND '.join(where)}
        ORDER BY time_fired_ts
        LIMIT {{limit:UInt32}}
        """,
        parameters=parameters,
    )
    result: list[dict[str, Any]] = []
    for (
        event_type,
        event_data,
        time_fired_ts,
        context_id,
        context_user_id,
        context_parent_id,
        origin_idx,
    ) in rows:
        row = EventRow(
            event_type=event_type,
            event_data=event_data or "{}",
            time_fired_ts=ensure_utc(time_fired_ts),
            context_id=context_id or "",
            context_user_id=context_user_id,
            context_parent_id=context_parent_id,
            origin_idx=int(origin_idx or 0),
        )
        result.append(_event_as_dict(row))
    return result


def _event_as_dict(row: EventRow) -> dict[str, Any]:
    return {
        "event_type": row.event_type,
        "data": json_loads(row.event_data),
        "time_fired": epoch(row.time_fired_ts),
        "context": {
            "id": row.context_id or None,
            "user_id": row.context_user_id,
            "parent_id": row.context_parent_id,
        },
        "origin_idx": row.origin_idx,
    }


def get_logbook_entries(
    hass: Any,
    start_time: datetime,
    end_time: datetime | None = None,
    entity_ids: list[str] | None = None,
    context_id: str | None = None,
    limit: int = DEFAULT_MAX_EVENTS_ROWS,
) -> list[dict[str, Any]]:
    """Union of state changes and events, sorted by time.

    This is the ClickHouse equivalent of the logbook query that HA builds with
    SQLAlchemy (``logbook/processor.py``). It is used by the optional
    ``recorder_clickhouse/logbook`` websocket command; wiring it into the stock
    logbook panel requires replacing ``EventProcessor.get_events`` (see README).
    """
    start = ensure_utc(start_time)
    end = ensure_utc(end_time) if end_time is not None else datetime.now(UTC)

    parts: list[str] = []
    parameters: dict[str, Any] = {
        "start_ms": _to_ms(start),
        "end_ms": _to_ms(end),
        "limit": limit,
    }

    entity_filter = ""
    if entity_ids:
        entity_filter = " AND entity_id IN {ids:Array(String)}"
        parameters["ids"] = list(entity_ids)
    context_filter = ""
    if context_id:
        context_filter = " AND context_id = {context_id:String}"
        parameters["context_id"] = context_id

    parts.append(
        f"""
        SELECT last_changed_ts AS ts, entity_id, 'state_changed' AS event_type,
               state AS state, attributes AS event_data, context_id,
               context_user_id, context_parent_id
        FROM {get_storage(hass).config.states_table}
        WHERE last_changed_ts >= fromUnixTimestamp64Milli({{start_ms:Int64}})
          AND last_changed_ts < fromUnixTimestamp64Milli({{end_ms:Int64}})
          AND last_changed_ts IS NOT NULL{entity_filter}{context_filter}
        """
    )
    parts.append(
        f"""
        SELECT time_fired_ts AS ts, '' AS entity_id, event_type,
               '' AS state, event_data, context_id,
               context_user_id, context_parent_id
        FROM {get_storage(hass).config.events_table}
        WHERE time_fired_ts >= fromUnixTimestamp64Milli({{start_ms:Int64}})
          AND time_fired_ts < fromUnixTimestamp64Milli({{end_ms:Int64}})
          {context_filter}
        """
    )
    rows = get_storage(hass).query(
        f"SELECT * FROM ({' UNION ALL '.join(parts)}) ORDER BY ts LIMIT {{limit:UInt32}}",
        parameters=parameters,
    )
    entries: list[dict[str, Any]] = []
    for (
        ts,
        entity_id,
        event_type,
        state,
        event_data,
        ctx_id,
        ctx_user_id,
        ctx_parent_id,
    ) in rows:
        entries.append(
            {
                "when": epoch(ensure_utc(ts)),
                "entity_id": entity_id or None,
                "event_type": event_type,
                "state": state or None,
                "data": json_loads(event_data),
                "context_id": ctx_id or None,
                "context_user_id": ctx_user_id,
                "context_parent_id": ctx_parent_id,
            }
        )
    return entries
