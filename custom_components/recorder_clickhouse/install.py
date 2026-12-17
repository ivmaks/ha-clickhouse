"""Swap the SQLAlchemy implementation of ``recorder`` for ClickHouse.

This module is imported at the very top of the stock
``homeassistant/components/recorder/__init__.py`` by ``scripts/install.py``
(shim mode), or from ``custom_components/recorder`` (overlay mode):

* the ``Recorder`` symbol of the core package is rebound to
  :class:`~.instance.ClickHouseRecorder`, so HA's own ``async_setup`` builds a
  ClickHouse recorder;
* the query functions of ``recorder.history``, ``recorder.statistics`` and
  ``recorder.purge`` are replaced in place - consumers hold a reference to the
  *module*, so every existing caller (history/logbook/energy websocket APIs)
  picks the new implementation up;
* names that were imported by value (``from .statistics import X``) are
  rebound by scanning already imported modules.

Everything is idempotent and reversible by restarting Home Assistant (in shim
mode remove the injected block with ``scripts/install.py --uninstall``).
"""

from __future__ import annotations

import logging
import sys
from typing import Any

_LOGGER = logging.getLogger(__name__)

_INSTALLED = False

# Modules whose by-value imports of recorder functions must be rebound.
_REBIND_PREFIXES = ("homeassistant.components.recorder",)
_REBIND_EXTRA = (
    "homeassistant.components.history",
    "homeassistant.components.logbook",
    "homeassistant.components.statistics",
    "homeassistant.components.energy",
    "homeassistant.components.energy.websocket_api",
    "homeassistant.components.history.websocket_api",
    "homeassistant.components.logbook.websocket_api",
    "homeassistant.components.logbook.processor",
)

_HISTORY_FUNCTIONS = (
    "get_significant_states",
    "get_significant_states_with_session",
    "get_significant_states_serialized",
    "get_significant_states_serialized",
    "get_full_significant_states_with_session",
    "state_changes_during_period",
    "get_last_state_changes",
)

_STATISTICS_FUNCTIONS = (
    "statistics_during_period",
    "statistic_during_period",
    "list_statistic_ids",
    "get_metadata",
    "get_metadata_with_session",
    "get_last_statistics",
    "get_last_short_term_statistics",
    # validate_statistics stays HA's own implementation: it delegates to the
    # recorder integration platforms (sensor) and only needs our get_metadata
    # and entity_filter. Patching it with a stub would disable the statistics
    # issues UI.
    "update_statistics_issues",
    "compile_statistics",
    "compile_missing_statistics",
    "clear_statistics",
    "adjust_statistics",
    "import_statistics",
    "async_import_statistics",
    "async_add_external_statistics",
    "change_statistics_unit",
    "update_statistics_metadata",
)

_PURGE_FUNCTIONS = ("purge_old_data",)


def install() -> bool:
    """Apply the patches. Returns ``False`` when prerequisites are missing."""
    global _INSTALLED
    if _INSTALLED:
        return True

    try:
        import clickhouse_connect  # noqa: F401,PLC0415
    except ImportError:
        _LOGGER.critical(
            "clickhouse-connect is not installed in the Home Assistant "
            "environment; keeping the stock SQLAlchemy recorder. "
            "Install it with: python -m pip install clickhouse-connect==1.14.0"
        )
        return False

    try:
        from homeassistant.components import recorder as recorder_module
        from homeassistant.components.recorder import core, history, purge, statistics, util
    except ImportError:  # pragma: no cover - not running inside HA
        _LOGGER.debug("Home Assistant recorder package not available")
        return False

    from . import history_api, purge_api, statistics_api
    from .instance import ClickHouseRecorder

    mapping: dict[int, tuple[Any, Any]] = {}

    def _patch(module: Any, name: str, new: Any) -> None:
        old = getattr(module, name, None)
        if old is None or old is new:
            return
        # Keep a strong reference to the old function (and compare by
        # identity in _rebind): storing only id(old) lets Python reuse the
        # id after the function is collected, rebinding unrelated attributes.
        mapping[id(old)] = (old, new)
        setattr(module, name, new)

    for name in _HISTORY_FUNCTIONS:
        _patch(history, name, getattr(history_api, name))
    for name in _STATISTICS_FUNCTIONS:
        _patch(statistics, name, getattr(statistics_api, name))
    for name in _PURGE_FUNCTIONS:
        _patch(purge, name, getattr(purge_api, name))

    # Frontend polls these two while a DB migration is in progress.
    _patch(util, "async_migration_in_progress", lambda _hass: False)
    _patch(util, "async_migration_is_live", lambda _hass: False)

    # HA's async_setup does `Recorder(...)` from this module namespace.
    _patch(recorder_module, "Recorder", ClickHouseRecorder)
    _patch(core, "Recorder", ClickHouseRecorder)
    _allow_clickhouse_config(recorder_module)
    _capture_recorder_config(recorder_module)

    # Database usage (HA 2026.12+): report ClickHouse sizes instead of SQL.
    try:
        from homeassistant.components.recorder import database_usage

        from .database_usage_api import get_database_usage

        database_usage.get_database_usage = get_database_usage
    except Exception:  # noqa: BLE001 - module only exists in newer HA
        _LOGGER.debug("database_usage adapter not installed", exc_info=True)

    # Logbook: replace the SQLAlchemy row builder with a ClickHouse adapter.
    try:
        from homeassistant.components.logbook.processor import EventProcessor

        from .logbook_api import event_processor_get_events

        EventProcessor.get_events = event_processor_get_events
    except Exception:  # noqa: BLE001 - logbook may not be installed
        _LOGGER.debug("Logbook adapter not installed", exc_info=True)

    _rebind(mapping)

    _INSTALLED = True
    _LOGGER.info("ClickHouse recorder backend installed over the stock recorder")
    return True


def _allow_clickhouse_config(recorder_module: Any) -> None:
    """Let the stock recorder schema accept the ``clickhouse:`` options.

    In overlay mode the custom component has no CONFIG_SCHEMA, so HA accepts
    the extra block. In shim mode the built-in schema would reject it before
    ``async_setup`` runs. The stock schema is still applied to the rest of the
    recorder block, so its defaults (include/exclude/auto_purge/...) survive.
    """
    try:  # HA 2026.11+ ships probatio; older releases use voluptuous.
        import probatio as _schema  # noqa: PLC0415
    except ImportError:  # pragma: no cover
        try:
            import voluptuous as _schema  # noqa: PLC0415
        except ImportError:
            return

    stock = getattr(recorder_module, "CONFIG_SCHEMA", None)
    if stock is None:
        return

    def _recorder_with_clickhouse(value: Any) -> Any:
        value = dict(value or {})
        clickhouse = value.pop("clickhouse", None)
        validated = stock({"recorder": value})["recorder"]
        if clickhouse is not None:
            validated["clickhouse"] = clickhouse
        return validated

    recorder_module.CONFIG_SCHEMA = _schema.Schema(
        {
            _schema.Optional("recorder", default=dict): _recorder_with_clickhouse,
        },
        extra=_schema.ALLOW_EXTRA,
    )


def _capture_recorder_config(recorder_module: Any) -> None:
    """Expose the raw recorder config to ``ClickHouseRecorder`` in shim mode.

    The stock ``async_setup`` builds ``Recorder`` with a fixed set of legacy
    keyword arguments and would drop the ``clickhouse:`` block.
    """
    original = getattr(recorder_module, "async_setup", None)
    if original is None or getattr(original, "_recorder_clickhouse", False):
        return

    async def _async_setup(hass: Any, config: Any) -> Any:
        hass.data["recorder_clickhouse_raw_config"] = dict(config.get("recorder") or {})
        return await original(hass, config)

    _async_setup._recorder_clickhouse = True  # type: ignore[attr-defined]
    recorder_module.async_setup = _async_setup


def _rebind(mapping: dict[int, Any]) -> None:
    """Replace by-value imports of the patched functions."""
    for module_name, module in list(sys.modules.items()):
        if module is None:
            continue
        if not (module_name.startswith(_REBIND_PREFIXES) or module_name in _REBIND_EXTRA):
            continue
        if module_name.startswith("custom_components."):
            continue
        for attr, value in list(vars(module).items()):
            entry = mapping.get(id(value))
            if entry is not None and entry[0] is value:
                setattr(module, attr, entry[1])


def is_installed() -> bool:
    return _INSTALLED
