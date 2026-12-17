"""Backup platform for the ClickHouse recorder overlay.

The stock recorder exposes ``async_pre_backup``/``async_post_backup`` so the
backup manager can quiesce the database. The overlay must provide the same
platform, otherwise it is absent from the backup manager's pre/post hooks.
"""

from __future__ import annotations

from homeassistant.core import CoreState, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.recorder import get_instance


async def async_pre_backup(hass: HomeAssistant) -> None:
    """Lock the recorder before a backup starts."""
    if hass.state is not CoreState.running:
        raise HomeAssistantError("Home Assistant is not running")
    instance = get_instance(hass)
    if not await instance.lock_database():
        raise HomeAssistantError("Could not lock the ClickHouse recorder")


async def async_post_backup(hass: HomeAssistant) -> None:
    """Release the recorder after a backup finishes."""
    instance = get_instance(hass)
    if not instance.unlock_database():
        raise HomeAssistantError("Could not unlock the ClickHouse recorder")
