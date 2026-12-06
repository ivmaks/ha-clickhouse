"""ClickHouse backed recorder - drop-in override of the built-in integration.

Home Assistant resolves ``recorder`` through the integration loader, and a
custom integration with the same domain takes precedence. This module therefore
becomes the implementation behind ``recorder:`` in ``configuration.yaml`` and
builds :class:`custom_components.recorder_clickhouse.instance.ClickHouseRecorder`.

Fallback: if a future Home Assistant release starts importing the built-in
recorder package directly (bypassing the loader), use ``scripts/install.py``
instead - it injects the same backend through a two line hook.
"""

from __future__ import annotations

import logging

from homeassistant.core import HomeAssistant
from homeassistant.helpers.typing import ConfigType

from custom_components.recorder_clickhouse.backend import async_setup_backend

_LOGGER = logging.getLogger(__name__)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Set up the ClickHouse recorder for the ``recorder:`` domain."""
    raw = dict(config.get("recorder") or {})
    _LOGGER.warning(
        "recorder is served by the ClickHouse backend (%s)", __name__
    )
    return await async_setup_backend(hass, raw)
