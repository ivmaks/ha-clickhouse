#!/usr/bin/env python3
"""Check that the ClickHouse backend loads on the installed Home Assistant.

Run it inside an official HA image, where the private recorder APIs exist:

    podman run --rm --network host -e PYTHONPATH=/src \
      -v "$PWD":/src:ro --entrypoint bash \
      ghcr.io/home-assistant/home-assistant:2026.12.2 \
      -c 'python /src/scripts/check_ha_compat.py'

Exit code 1 when a required patch did not apply.
"""

from __future__ import annotations

import sys
import types

try:
    import clickhouse_connect  # noqa: F401
except ImportError:
    # The probe only needs the import to succeed; no server is contacted.
    sys.modules["clickhouse_connect"] = types.ModuleType("clickhouse_connect")

from homeassistant.components import recorder
from homeassistant.components.logbook.processor import EventProcessor
from homeassistant.components.recorder import history, purge, statistics
from homeassistant.const import __version__ as ha_version

from custom_components.recorder_clickhouse.install import install

OURS = "custom_components.recorder_clickhouse"
failures: list[str] = []


def check(name: str, module: object, attr: str) -> None:
    """Fail when a patched attribute still belongs to HA."""
    patched = getattr(module, attr, None)
    if patched is None:
        failures.append(f"{name}: {attr} is missing")
        return
    origin = getattr(patched, "__module__", "")
    if origin.startswith(OURS):
        print(f"ok   {name}: {attr}")
    else:
        failures.append(f"{name}: {attr} is not patched (from {origin or 'builtin'})")


print(f"HA {ha_version}: {recorder.__file__}")

if install():
    print("ok   install()")
else:
    failures.append("install() returned False")

if recorder.Recorder.__module__.startswith(OURS):
    print("ok   recorder.Recorder")
else:
    failures.append(f"recorder.Recorder is {recorder.Recorder.__module__}")

check("history", history, "get_significant_states")
check("history", history, "get_significant_states_with_session")
if hasattr(history, "get_significant_states_serialized"):
    check("history", history, "get_significant_states_serialized")
else:
    print("skip history: get_significant_states_serialized (HA < 2026.12)")

check("statistics", statistics, "statistics_during_period")
check("purge", purge, "purge_old_data")
check("logbook", EventProcessor, "get_events")

try:
    from homeassistant.components.recorder import database_usage
except ImportError:
    print("skip database_usage (HA < 2026.12)")
else:
    check("database_usage", database_usage, "get_database_usage")

if failures:
    for failure in failures:
        print(f"FAIL {failure}", file=sys.stderr)
    raise SystemExit(1)

print("compatibility OK")
