"""Recorder API shims used by other Home Assistant integrations."""

from __future__ import annotations

import asyncio
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from custom_components.recorder_clickhouse.const import RecorderConfig
from custom_components.recorder_clickhouse.instance import (
    ClickHouseRecorder,
    _StatesManager,
)


def recorder(**kwargs) -> ClickHouseRecorder:
    instance = object.__new__(ClickHouseRecorder)
    instance.config = RecorderConfig(**kwargs)
    instance._entity_filter = lambda entity_id: entity_id.startswith("sensor.")
    return instance


class FakeSettingsStorage:
    def __init__(self, async_insert: str, wait: str = "1") -> None:
        self.async_insert = async_insert
        self.wait = wait
        self.config = SimpleNamespace(database="ha")

    def get_setting(self, name: str) -> str:
        return self.async_insert if name == "async_insert" else self.wait


class TestAsyncInsertCheck(unittest.TestCase):
    def make(self, async_insert: str, wait: str = "1") -> ClickHouseRecorder:
        instance = object.__new__(ClickHouseRecorder)
        instance.config = RecorderConfig()
        instance._async_insert_checked = False
        instance.storage = FakeSettingsStorage(async_insert, wait)
        return instance

    def test_warns_when_disabled(self) -> None:
        with self.assertLogs(
            "custom_components.recorder_clickhouse.instance", level="WARNING"
        ) as logs:
            self.make("0")._check_async_insert()
        self.assertIn("async_insert is disabled", logs.output[0])

    def test_no_warning_when_server_enables_it(self) -> None:
        with self.assertNoLogs(
            "custom_components.recorder_clickhouse.instance", level="WARNING"
        ):
            self.make("1")._check_async_insert()

    def test_warns_when_wait_is_zero(self) -> None:
        with self.assertLogs(
            "custom_components.recorder_clickhouse.instance", level="WARNING"
        ) as logs:
            self.make("1", wait="0")._check_async_insert()
        self.assertIn("wait_for_async_insert=0", logs.output[0])


class TestRecorderCompat(unittest.TestCase):
    def test_entity_filter(self) -> None:
        instance = recorder()
        self.assertTrue(instance.entity_filter("sensor.a"))
        self.assertFalse(instance.entity_filter("light.a"))

    def test_db_url(self) -> None:
        instance = recorder(host="ch.local", port=9000, database="metrics")
        self.assertEqual(instance.db_url, "clickhouse://ch.local:9000/metrics")

    def test_unlock_database_is_truthy_for_backup(self) -> None:
        self.assertTrue(recorder().unlock_database())

    def test_database_engine_is_none(self) -> None:
        self.assertIsNone(recorder().database_engine)


class TestStatesManager(unittest.TestCase):
    def test_oldest_ts_is_cached_and_loaded_in_executor(self) -> None:
        oldest = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
        queries: list[str] = []

        class Storage:
            config = SimpleNamespace(states_all_table="ha.states_all")

            def query(self, sql: str):
                queries.append(sql)
                return [(oldest,)]

        manager = _StatesManager(Storage())
        # The property is read on the event loop and must not query ClickHouse.
        self.assertIsNone(manager.oldest_ts)
        self.assertEqual(queries, [])

        manager.refresh_oldest_ts()
        self.assertEqual(manager.oldest_ts, oldest.timestamp())
        manager.note_state_ts(oldest - timedelta(seconds=5))
        self.assertEqual(manager.oldest_ts, (oldest - timedelta(seconds=5)).timestamp())
        manager.note_state_ts(oldest + timedelta(seconds=5))
        self.assertEqual(manager.oldest_ts, (oldest - timedelta(seconds=5)).timestamp())


class TestExecutorJob(unittest.IsolatedAsyncioTestCase):
    async def test_returns_future_with_done_callback(self) -> None:
        instance = object.__new__(ClickHouseRecorder)
        instance._pool = ThreadPoolExecutor(max_workers=1)
        instance.hass = SimpleNamespace(loop=asyncio.get_running_loop())
        try:
            future = instance.async_add_executor_job(lambda value: value + 1, 41)
            self.assertTrue(hasattr(future, "add_done_callback"))
            seen: list[int] = []
            future.add_done_callback(lambda done: seen.append(done.result()))
            self.assertEqual(await future, 42)
            await asyncio.sleep(0)
            self.assertEqual(seen, [42])
        finally:
            instance._pool.shutdown()


if __name__ == "__main__":
    unittest.main()
