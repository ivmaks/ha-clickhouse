"""Row models shared by the ingest and the read paths.

The column order of :data:`STATE_COLUMNS` / :data:`EVENT_COLUMNS` is the
contract with ``clickhouse_connect`` inserts and with the DDL in ``schema.sql``.
Keep them in sync, they are validated by ``tests/test_rows.py``.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

from .compat import json_loads

STATE_COLUMNS: Final[tuple[str, ...]] = (
    "entity_id",
    "state",
    "state_num",
    "attributes",
    "last_updated_ts",
    "last_changed_ts",
    "context_id",
    "context_user_id",
    "context_parent_id",
    "origin_idx",
)

EVENT_COLUMNS: Final[tuple[str, ...]] = (
    "event_type",
    "event_data",
    "time_fired_ts",
    "origin_idx",
    "context_id",
    "context_user_id",
    "context_parent_id",
)

STATISTICS_META_COLUMNS: Final[tuple[str, ...]] = (
    "statistic_id",
    "source",
    "unit_of_measurement",
    "unit_class",
    "has_mean",
    "has_sum",
    "mean_type",
    "name",
    "updated_ts",
)

STATISTICS_IMPORT_COLUMNS: Final[tuple[str, ...]] = (
    "statistic_id",
    "start",
    "end",
    "min",
    "max",
    "mean",
    "sum",
    "state",
    "last_reset",
    "updated_ts",
)


def ensure_utc(value: datetime) -> datetime:
    """Return a timezone aware UTC datetime."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def epoch(value: datetime | None) -> float | None:
    """Seconds since epoch as float (the format the HA frontend expects)."""
    if value is None:
        return None
    return ensure_utc(value).timestamp()


@dataclass(slots=True)
class StateRow:
    """One row of ``ha.states``."""

    entity_id: str
    state: str
    state_num: float | None
    attributes: str
    last_updated_ts: datetime
    last_changed_ts: datetime | None
    context_id: str
    context_user_id: str | None = None
    context_parent_id: str | None = None
    origin_idx: int = 0

    def as_tuple(self) -> tuple[Any, ...]:
        return (
            self.entity_id,
            self.state,
            self.state_num,
            self.attributes,
            ensure_utc(self.last_updated_ts),
            ensure_utc(self.last_changed_ts) if self.last_changed_ts else None,
            self.context_id,
            self.context_user_id,
            self.context_parent_id,
            self.origin_idx,
        )

    def attributes_dict(self) -> dict[str, Any]:
        return json_loads(self.attributes)


@dataclass(slots=True)
class EventRow:
    """One row of ``ha.events``."""

    event_type: str
    event_data: str
    time_fired_ts: datetime
    context_id: str
    origin_idx: int = 0
    context_user_id: str | None = None
    context_parent_id: str | None = None

    def as_tuple(self) -> tuple[Any, ...]:
        return (
            self.event_type,
            self.event_data,
            ensure_utc(self.time_fired_ts),
            self.origin_idx,
            self.context_id,
            self.context_user_id,
            self.context_parent_id,
        )


@dataclass(slots=True)
class StatisticsMetaRow:
    """Row of ``ha.statistics_meta``."""

    statistic_id: str
    source: str = "recorder"
    unit_of_measurement: str | None = None
    unit_class: str | None = None
    has_mean: bool = True
    has_sum: bool = False
    mean_type: int = 1
    name: str | None = None
    updated_ts: datetime | None = None

    def as_tuple(self) -> tuple[Any, ...]:
        return (
            self.statistic_id,
            self.source,
            self.unit_of_measurement,
            self.unit_class,
            self.has_mean,
            self.has_sum,
            self.mean_type,
            self.name,
            ensure_utc(self.updated_ts or datetime.now(UTC)),
        )

    def as_ha_metadata(self) -> dict[str, Any]:
        """Shape expected by ``recorder.statistics.list_statistic_ids``."""
        return {
            "statistic_id": self.statistic_id,
            "source": self.source,
            "unit_of_measurement": self.unit_of_measurement,
            "unit_class": self.unit_class,
            "has_mean": self.has_mean,
            "has_sum": self.has_sum,
            "name": self.name,
            "mean_type": self.mean_type,
        }


def compressed_state(
    row: StateRow,
    *,
    include_attributes: bool = True,
    attributes: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the compressed state dict used by the history frontend.

    Keys are the short ones the HA websocket API emits: ``s`` state, ``a``
    attributes, ``lu`` last updated, ``lc`` last changed, ``c`` context id.
    """
    result: dict[str, Any] = {
        "s": row.state,
        "lu": epoch(row.last_updated_ts),
        "lc": epoch(row.last_changed_ts or row.last_updated_ts),
        "c": row.context_id,
    }
    if include_attributes:
        result["a"] = attributes if attributes is not None else row.attributes_dict()
    return result


def as_state_object(row: StateRow, *, attributes: dict[str, Any] | None = None) -> Any:
    """Build a real ``homeassistant.core.State`` (imported lazily)."""
    from homeassistant.core import Context, State  # noqa: PLC0415

    return State(
        row.entity_id,
        row.state,
        row.attributes_dict() if attributes is None else attributes,
        last_changed=ensure_utc(row.last_changed_ts or row.last_updated_ts),
        last_updated=ensure_utc(row.last_updated_ts),
        context=Context(
            id=row.context_id or None,
            user_id=row.context_user_id,
            parent_id=row.context_parent_id,
        ),
    )
