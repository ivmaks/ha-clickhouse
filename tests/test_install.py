"""The patching layer: module attributes and by-value imports are rebound."""

from __future__ import annotations

import sys
import types
import unittest

from custom_components.recorder_clickhouse import history_api, install, statistics_api
from custom_components.recorder_clickhouse.instance import ClickHouseRecorder


class FakeHA:
    """Build a minimal fake ``homeassistant.components.recorder`` package."""

    def __init__(self) -> None:
        self.saved: dict[str, types.ModuleType] = {}

    def __enter__(self) -> FakeHA:
        def module(name: str, **attrs: object) -> types.ModuleType:
            mod = types.ModuleType(name)
            for key, value in attrs.items():
                setattr(mod, key, value)
            self._register(mod)
            return mod

        self.module = module  # type: ignore[attr-defined]
        ha = module("homeassistant")
        ha.components = module("homeassistant.components")  # type: ignore[attr-defined]
        recorder = module("homeassistant.components.recorder")
        recorder.__path__ = []  # type: ignore[attr-defined]
        ha.components.recorder = recorder  # type: ignore[attr-defined]

        def old_get_significant_states() -> str:
            return "old"

        def old_statistics_during_period() -> str:
            return "old"

        def old_purge() -> str:
            return "old"

        def old_migration(_hass: object) -> bool:
            return True

        class OldRecorder: ...

        self.old_recorder = OldRecorder
        recorder.Recorder = OldRecorder  # type: ignore[attr-defined]
        recorder.__all__ = ["Recorder"]  # type: ignore[attr-defined]

        history = module(
            "homeassistant.components.recorder.history",
            get_significant_states=old_get_significant_states,
        )
        statistics = module(
            "homeassistant.components.recorder.statistics",
            statistics_during_period=old_statistics_during_period,
        )
        purge = module("homeassistant.components.recorder.purge", purge_old_data=old_purge)
        core = module("homeassistant.components.recorder.core", Recorder=OldRecorder)
        util = module(
            "homeassistant.components.recorder.util",
            async_migration_in_progress=old_migration,
            async_migration_is_live=old_migration,
        )
        services = module(
            "homeassistant.components.recorder.services",
            statistics_during_period=old_statistics_during_period,
        )
        module("homeassistant.components.recorder.websocket_api", **{})
        module("clickhouse_connect")

        recorder.core = core  # type: ignore[attr-defined]
        recorder.history = history  # type: ignore[attr-defined]
        recorder.statistics = statistics  # type: ignore[attr-defined]
        recorder.purge = purge  # type: ignore[attr-defined]
        recorder.util = util  # type: ignore[attr-defined]
        recorder.services = services  # type: ignore[attr-defined]

        self.history = history
        self.statistics = statistics
        self.purge = purge
        self.services = services
        self.recorder = recorder
        return self

    def _register(self, mod: types.ModuleType) -> None:
        self.saved[mod.__name__] = mod
        sys.modules[mod.__name__] = mod

    def __exit__(self, *exc: object) -> None:
        for name in list(self.saved):
            sys.modules.pop(name, None)
        install._INSTALLED = False  # noqa: SLF001 - test isolation


class TestInstall(unittest.TestCase):
    def test_patches_modules_and_rebinds_imports(self) -> None:
        with FakeHA() as fake:
            self.assertTrue(install.install())
            self.assertIs(
                fake.recorder.Recorder,  # type: ignore[attr-defined]
                ClickHouseRecorder,
            )
            self.assertIs(
                fake.history.get_significant_states,  # type: ignore[attr-defined]
                history_api.get_significant_states,
            )
            self.assertIs(
                fake.statistics.statistics_during_period,  # type: ignore[attr-defined]
                statistics_api.statistics_during_period,
            )
            # by-value import in services.py is rebound as well
            self.assertIs(
                fake.services.statistics_during_period,  # type: ignore[attr-defined]
                statistics_api.statistics_during_period,
            )
            # idempotent
            self.assertTrue(install.install())

    def test_missing_driver_keeps_stock_recorder(self) -> None:
        with FakeHA():
            sys.modules.pop("clickhouse_connect", None)
            # Pretend the driver is absent for this call only.
            import builtins

            real_import = builtins.__import__

            def guarded(name: str, *args: object, **kwargs: object) -> object:
                if name == "clickhouse_connect":
                    raise ImportError("simulated missing driver")
                return real_import(name, *args, **kwargs)  # type: ignore[arg-type]

            builtins.__import__ = guarded  # type: ignore[assignment]
            try:
                self.assertFalse(install.install())
            finally:
                builtins.__import__ = real_import  # type: ignore[assignment]


class TestRebindIdentity(unittest.TestCase):
    def test_rebind_requires_object_identity_not_recycled_id(self) -> None:
        """A recycled id must not rebind an unrelated function (shim bug)."""
        module = types.ModuleType("homeassistant.components.recorder._test_rebind")
        old_func = lambda value: value  # noqa: E731
        new_func = lambda value: value + 1  # noqa: E731
        other_func = lambda value: value - 1  # noqa: E731
        module.old_func = old_func
        module.other_func = other_func
        sys.modules[module.__name__] = module
        try:
            # Key equals id(other_func) but the stored old function is different,
            # which is what happens if id() is reused after garbage collection.
            mapping = {id(other_func): (old_func, new_func)}
            install._rebind(mapping)
            self.assertIs(module.other_func, other_func)
            mapping = {id(old_func): (old_func, new_func)}
            install._rebind(mapping)
            self.assertIs(module.old_func, new_func)
            self.assertIs(module.other_func, other_func)
        finally:
            sys.modules.pop(module.__name__, None)


if __name__ == "__main__":
    unittest.main()
