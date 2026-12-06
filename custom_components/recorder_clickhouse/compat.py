"""Thin compatibility layer.

The storage code is deliberately importable outside Home Assistant: unit tests
and the DDL smoke test run without the HA test harness. Only the symbols that
must exist at import time are shimmed here; everything else is imported lazily
inside the functions that actually need a running Home Assistant.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, TypeVar

_F = TypeVar("_F", bound=Callable[..., Any])

try:  # pragma: no cover - exercised only inside Home Assistant
    from homeassistant.core import callback as callback
except ModuleNotFoundError:  # standalone mode (tests, tooling)

    def callback(func: _F) -> _F:
        """No-op replacement for ``homeassistant.core.callback``."""
        return func


def json_dumps(value: Any) -> str:
    """Serialize to JSON with Home Assistant semantics when available."""
    try:  # pragma: no cover - exercised only inside Home Assistant
        from homeassistant.helpers.json import json_dumps as ha_json_dumps

        return ha_json_dumps(value)
    except ModuleNotFoundError:
        import json

        return json.dumps(value, separators=(",", ":"), default=str)


def json_loads(value: str | None) -> dict[str, Any]:
    """Deserialize an attributes/event_data blob, tolerating bad payloads."""
    import json

    if not value:
        return {}
    try:
        loaded = json.loads(value)
    except (TypeError, ValueError):
        return {}
    return loaded if isinstance(loaded, dict) else {}
