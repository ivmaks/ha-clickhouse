"""Wiring of the ClickHouse backend into a running Home Assistant."""

from __future__ import annotations

import logging
from typing import Any

from .client import ClickHouseStorage
from .const import DATA_STORAGE, ConfigError, RecorderConfig, parse_config
from .instance import ClickHouseRecorder

_LOGGER = logging.getLogger(__name__)


def _build_filters(raw: dict[str, Any]) -> tuple[Any, set[str]]:
    """Reuse HA's include/exclude filter machinery for ``recorder.exclude``."""
    entity_filter: Any = None
    try:  # pragma: no cover - inside Home Assistant
        from homeassistant.helpers.entityfilter import (  # noqa: PLC0415
            convert_include_exclude_filter,
        )

        # The stock recorder schema fills these defaults; the overlay receives
        # the raw YAML and must provide them itself.
        filter_config: dict[str, dict[str, list[str]]] = {}
        for key in ("include", "exclude"):
            section = dict(raw.get(key) or {})
            for sub in ("domains", "entity_globs", "entities"):
                section.setdefault(sub, [])
            filter_config[key] = section

        flt = convert_include_exclude_filter(filter_config)
        if not flt.empty_filter:
            entity_filter = flt.get_filter()
    except Exception:  # noqa: BLE001 - filter API drift must not block startup
        _LOGGER.warning(
            "Could not build the recorder include/exclude filter; recording all entities",
            exc_info=True,
        )

    exclude = raw.get("exclude") or {}
    event_types = set(exclude.get("event_types") or [])
    event_types.discard("state_changed")  # states are covered by ha.states
    return entity_filter, event_types


async def _register_recorder_platforms(hass: Any) -> None:
    """Populate ``DATA_RECORDER.recorder_platforms`` (sensor validation, etc.)."""
    try:  # pragma: no cover - inside Home Assistant
        from homeassistant.components.recorder.const import (
            INTEGRATION_PLATFORM_METHODS,
        )
        from homeassistant.helpers.integration_platform import (
            async_process_integration_platforms,
        )
        from homeassistant.helpers.recorder import DATA_RECORDER

        recorder_data = hass.data.get(DATA_RECORDER)
        if recorder_data is None:
            return

        from homeassistant.core import callback

        @callback
        def _process(hass: Any, domain: str, platform: Any) -> None:
            if any(hasattr(platform, method) for method in INTEGRATION_PLATFORM_METHODS):
                recorder_data.recorder_platforms[domain] = platform

        await async_process_integration_platforms(hass, "recorder", _process)
    except Exception:  # noqa: BLE001
        _LOGGER.debug("Recorder platforms not registered", exc_info=True)


def _register_recorder_services(hass: Any) -> None:
    """Register the stock recorder services/websocket API against our instance."""
    try:  # pragma: no cover - inside Home Assistant
        from homeassistant.components.recorder import entity_options, entity_registry
        from homeassistant.components.recorder import websocket_api as recorder_ws
        from homeassistant.components.recorder.services import async_setup_services

        async_setup_services(hass)
        recorder_ws.async_setup(hass)
        try:
            from homeassistant.components.recorder import database_usage

            database_usage.async_setup(hass)
        except ImportError:
            pass
        entity_registry.async_setup(hass)
        entity_options.async_setup(hass)
    except Exception:  # noqa: BLE001
        _LOGGER.exception("Failed to register recorder services/websocket API")


async def async_setup_backend(hass: Any, raw_config: dict[str, Any]) -> bool:
    """Full replacement mode (``custom_components/recorder`` overlay)."""
    if hass.data.get(DATA_STORAGE) is not None:
        _LOGGER.debug("ClickHouse backend already initialized")
        return True

    try:
        config = parse_config(raw_config)
    except ConfigError as err:
        _LOGGER.error("Invalid recorder configuration: %s", err)
        return False

    from .install import install  # noqa: PLC0415

    if not install():
        return False

    entity_filter, excluded_events = _build_filters(raw_config)
    recorder = ClickHouseRecorder(
        hass,
        config=config,
        entity_filter=entity_filter,
        exclude_event_types=excluded_events,
    )
    hass.data[DATA_STORAGE] = recorder.storage

    try:  # pragma: no cover - inside Home Assistant
        from homeassistant.helpers.recorder import DATA_INSTANCE, get_instance

        hass.data[DATA_INSTANCE] = recorder
        get_instance.cache_clear()
    except Exception:  # noqa: BLE001
        pass

    _register_recorder_services(hass)
    await _register_recorder_platforms(hass)

    recorder.async_initialize()
    recorder.async_register()
    recorder.start()

    ready = await recorder.async_db_ready
    if not ready:
        _LOGGER.error("ClickHouse recorder did not become ready")
    return bool(ready)


async def async_setup_parallel(hass: Any, raw_config: dict[str, Any]) -> bool:
    """Dual-write mode: keep the stock recorder for the UI, stream to ClickHouse.

    Useful to evaluate the schema and the analytics queries on a production
    installation without touching the built-in recorder.
    """
    if hass.data.get(DATA_STORAGE) is not None:
        return True
    try:
        config = parse_config(raw_config)
    except ConfigError as err:
        _LOGGER.error("Invalid clickhouse configuration: %s", err)
        return False

    storage = ClickHouseStorage(config)
    entity_filter, excluded_events = _build_filters(raw_config)
    recorder = ClickHouseRecorder(
        hass,
        config=config,
        storage=storage,
        entity_filter=entity_filter,
        exclude_event_types=excluded_events,
    )
    # Deliberately NOT written to hass.data["recorder_instance"]: the stock
    # recorder keeps serving the UI.
    recorder.async_initialize()
    recorder.async_register()
    recorder.start()
    return bool(await recorder.async_db_ready)


def resolve_config(raw: dict[str, Any]) -> RecorderConfig:
    """Exposed for tests/tooling."""
    return parse_config(raw)
