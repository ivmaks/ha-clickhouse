"""Conversion of Home Assistant state values to analytics friendly columns."""

from __future__ import annotations

import math
from collections.abc import Mapping
from typing import Any, Final

from .compat import json_dumps

# Values that must never be parsed as numbers even though float() would accept
# some of them ("nan", "inf").
NON_NUMERIC_STATES: Final[frozenset[str]] = frozenset(
    {"", "unknown", "unavailable", "none", "null", "nan", "inf", "-inf", "+inf"}
)

# Binary states -> 1.0 / 0.0 so that on/off entities can be aggregated and
# plotted by ClickHouse without a join against a lookup table.
BOOLEAN_STATES: Final[dict[str, float]] = {
    "on": 1.0,
    "off": 0.0,
    "true": 1.0,
    "false": 0.0,
    "yes": 1.0,
    "no": 0.0,
    "open": 1.0,
    "closed": 0.0,
    "locked": 1.0,
    "unlocked": 0.0,
    "home": 1.0,
    "not_home": 0.0,
}

# state_class values which produce a cumulative sum in the statistics table.
SUM_STATE_CLASSES: Final[frozenset[str]] = frozenset({"total", "total_increasing"})


def to_state_num(state: str | None) -> float | None:
    """Return the numeric representation of a state, or ``None``.

    ``unknown``/``unavailable``/``None`` and any non numeric payload yield
    ``None`` (``Nullable(Float64)``), so aggregations simply skip them.
    """
    if state is None:
        return None
    normalized = state.strip()
    if not normalized:
        return None
    lowered = normalized.lower()
    if lowered in NON_NUMERIC_STATES:
        return None
    if (boolean := BOOLEAN_STATES.get(lowered)) is not None:
        return boolean
    try:
        value = float(normalized)
    except ValueError:
        return None
    if math.isnan(value) or math.isinf(value):
        return None
    return value


def attributes_to_json(attributes: Mapping[str, Any] | None) -> str:
    """Serialize attributes to a compact JSON string (compressed by ZSTD)."""
    if not attributes:
        return "{}"
    return json_dumps(dict(attributes))


def statistics_meta_from_attributes(
    entity_id: str, attributes: Mapping[str, Any]
) -> tuple[str, str | None, bool, bool, int, str | None] | None:
    """Derive statistics metadata from a state's attributes.

    Returns ``(statistic_id, unit_of_measurement, has_mean, has_sum, name)``
    or ``None`` when the entity must not produce statistics.

    Mirrors the rules of ``recorder.statistics``: only entities with a
    ``state_class`` produce long term statistics; ``total`` and
    ``total_increasing`` additionally produce a cumulative sum.
    """
    state_class = attributes.get("state_class")
    if state_class is None:
        return None
    if not isinstance(state_class, str):  # garbage from a broken integration
        return None
    has_sum = state_class in SUM_STATE_CLASSES
    has_mean = not has_sum
    if state_class == "measurement_angle":
        mean_type = 2  # CIRCULAR
    elif has_sum:
        mean_type = 0  # NONE
    else:
        mean_type = 1  # ARITHMETIC
    unit = attributes.get("unit_of_measurement")
    name = attributes.get("friendly_name")
    return (
        entity_id,
        unit if isinstance(unit, str) else None,
        has_mean,
        has_sum,
        mean_type,
        name if isinstance(name, str) else None,
    )
