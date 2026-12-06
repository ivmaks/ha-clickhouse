"""ClickHouse recorder backend.

Two supported deployment modes (see README.md):

1. overlay  - copy this directory to ``custom_components/recorder_clickhouse``
   and the thin ``custom_components/recorder`` overlay next to it;
2. shim     - run ``scripts/install.py`` to inject a 2 line hook into
   ``homeassistant/components/recorder/__init__.py``.

Loading ``recorder_clickhouse:`` in ``configuration.yaml`` directly starts a
parallel ingest (dual write) without touching the stock recorder.

The module itself is import-safe without Home Assistant: every HA import is
lazy, which keeps the storage code unit testable and lets the shim fail
gracefully when ``clickhouse-connect`` is missing.
"""

from __future__ import annotations

import logging
from typing import Any

from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: Any, config: dict[str, Any]) -> bool:
    """Start a parallel ClickHouse ingest (analytics alongside the UI DB)."""
    from .backend import async_setup_parallel  # noqa: PLC0415

    raw = config.get(DOMAIN) or {}
    if not raw:
        _LOGGER.error(
            "Add a `%s:` block to configuration.yaml or use the "
            "custom_components/recorder overlay",
            DOMAIN,
        )
        return False
    return await async_setup_parallel(hass, dict(raw))
