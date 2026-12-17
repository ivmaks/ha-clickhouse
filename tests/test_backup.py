"""Overlay backup platform: recorder lock/unlock hooks."""

from __future__ import annotations

import importlib.util
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BACKUP_PATH = ROOT / "overlay" / "recorder" / "backup.py"


def load_backup_module():
    """Load overlay backup.py with minimal Home Assistant stubs."""
    saved = {
        name: sys.modules.get(name)
        for name in (
            "homeassistant",
            "homeassistant.core",
            "homeassistant.exceptions",
            "homeassistant.helpers",
            "homeassistant.helpers.recorder",
        )
    }

    class CoreState:
        running = object()
        starting = object()

    class HomeAssistantError(Exception):
        pass

    current: dict[str, object] = {}

    ha = types.ModuleType("homeassistant")
    core = types.ModuleType("homeassistant.core")
    core.CoreState = CoreState  # type: ignore[attr-defined]
    core.HomeAssistant = object  # type: ignore[attr-defined]
    exceptions = types.ModuleType("homeassistant.exceptions")
    exceptions.HomeAssistantError = HomeAssistantError  # type: ignore[attr-defined]
    helpers = types.ModuleType("homeassistant.helpers")
    recorder_helpers = types.ModuleType("homeassistant.helpers.recorder")

    def get_instance(_hass):
        return current["instance"]

    recorder_helpers.get_instance = get_instance  # type: ignore[attr-defined]
    ha.core = core  # type: ignore[attr-defined]
    ha.exceptions = exceptions  # type: ignore[attr-defined]
    ha.helpers = helpers  # type: ignore[attr-defined]
    helpers.recorder = recorder_helpers  # type: ignore[attr-defined]

    sys.modules["homeassistant"] = ha
    sys.modules["homeassistant.core"] = core
    sys.modules["homeassistant.exceptions"] = exceptions
    sys.modules["homeassistant.helpers"] = helpers
    sys.modules["homeassistant.helpers.recorder"] = recorder_helpers
    try:
        spec = importlib.util.spec_from_file_location("overlay_backup", BACKUP_PATH)
        module = importlib.util.module_from_spec(spec)
        assert spec.loader is not None
        spec.loader.exec_module(module)
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
    return module, CoreState, HomeAssistantError, current


class TestBackupHooks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.module, self.CoreState, self.Error, self.current = load_backup_module()

    def hass(self, state):
        return types.SimpleNamespace(state=state)

    async def test_pre_and_post_backup(self) -> None:
        calls: list[str] = []

        class Instance:
            async def lock_database(self):
                calls.append("lock")
                return True

            def unlock_database(self):
                calls.append("unlock")
                return True

        self.current["instance"] = Instance()
        hass = self.hass(self.CoreState.running)
        await self.module.async_pre_backup(hass)
        await self.module.async_post_backup(hass)
        self.assertEqual(calls, ["lock", "unlock"])

    async def test_pre_backup_rejects_not_running(self) -> None:
        self.current["instance"] = None
        with self.assertRaises(self.Error):
            await self.module.async_pre_backup(self.hass(self.CoreState.starting))

    async def test_pre_backup_raises_when_lock_fails(self) -> None:
        class Instance:
            async def lock_database(self):
                return False

        self.current["instance"] = Instance()
        with self.assertRaises(self.Error):
            await self.module.async_pre_backup(self.hass(self.CoreState.running))

    async def test_post_backup_raises_when_unlock_fails(self) -> None:
        class Instance:
            def unlock_database(self):
                return False

        self.current["instance"] = Instance()
        with self.assertRaises(self.Error):
            await self.module.async_post_backup(self.hass(self.CoreState.running))


if __name__ == "__main__":
    unittest.main()
