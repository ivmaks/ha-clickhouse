"""Recorder API shims used by other Home Assistant integrations."""

from __future__ import annotations

import asyncio
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from custom_components.recorder_clickhouse import statistics_api
from custom_components.recorder_clickhouse.const import DATA_STORAGE, RecorderConfig
from custom_components.recorder_clickhouse.instance import (
    ClickHouseRecorder,
    _StatesManager,
    _StatisticsMetaManager,
)
from custom_components.recorder_clickhouse.rows import StatisticsMetaRow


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
        with self.assertNoLogs("custom_components.recorder_clickhouse.instance", level="WARNING"):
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


class FakeMetaStorage:
    def __init__(self, rows: list[tuple[object, ...]]) -> None:
        self.rows = rows
        self.queries = 0
        self.inserted: list[tuple[str, tuple[str, ...], list[tuple[object, ...]]]] = []
        self.config = SimpleNamespace(
            statistics_meta_table="ha.statistics_meta",
            statistics_import_table="ha.statistics_import",
        )

    def query(self, sql: str, parameters=None, settings=None):
        self.queries += 1
        ids = parameters["ids"] if parameters and "ids" in parameters else None
        return [row for row in self.rows if ids is None or row[0] in ids]

    def insert(self, table, columns, rows) -> None:
        self.inserted.append((table, tuple(columns), list(rows)))


class TestStatisticsMetaManager(unittest.TestCase):
    def setUp(self) -> None:
        now = datetime(2026, 12, 17, 10, 0, tzinfo=UTC)
        self.rows = [
            (
                "sensor.a",
                "recorder",
                "kWh",
                "energy",
                False,
                True,
                0,
                "Energy",
                now,
            ),
            (
                "sensor.b",
                "recorder",
                "°C",
                "temperature",
                True,
                False,
                1,
                "Temp",
                now,
            ),
        ]
        self.storage = FakeMetaStorage(self.rows)
        self.hass = SimpleNamespace(data={DATA_STORAGE: self.storage})
        self.recorder = SimpleNamespace(hass=self.hass, storage=self.storage)
        self.manager = _StatisticsMetaManager(self.recorder)

    def test_cache_is_threadsafe_memory_only_and_populated_on_load(self) -> None:
        self.assertEqual(self.manager.get_from_cache_threadsafe({"sensor.a"}), {})
        self.assertEqual(self.storage.queries, 0)

        loaded = self.manager.get_many(None, statistic_ids={"sensor.a"})
        self.assertEqual(self.storage.queries, 1)
        self.assertEqual(set(loaded), {"sensor.a"})
        metadata_id, meta = loaded["sensor.a"]
        self.assertEqual(metadata_id, statistics_api.statistics_meta_id("sensor.a"))
        self.assertEqual(meta["unit_of_measurement"], "kWh")
        self.assertTrue(meta["has_sum"])

        cached = self.manager.get_from_cache_threadsafe({"sensor.a"})
        self.assertEqual(cached, loaded)
        self.assertEqual(self.storage.queries, 1)

        # get_metadata served from the cache without a ClickHouse query
        self.assertEqual(
            statistics_api.get_metadata(self.hass, statistic_ids={"sensor.a"}),
            loaded,
        )
        self.assertEqual(self.storage.queries, 1)

    def test_refresh_loads_all_and_filters(self) -> None:
        self.assertEqual(self.manager.refresh(), 2)
        self.assertEqual(
            set(self.manager.get_from_cache_threadsafe({"sensor.a", "sensor.b"})),
            {"sensor.a", "sensor.b"},
        )
        self.assertEqual(set(self.manager.get_many(None, None, "sum")), {"sensor.a"})
        self.assertEqual(set(self.manager.get_many(None, {"sensor.b"})), {"sensor.b"})
        self.assertEqual(
            set(self.manager.get_many(None, statistic_source="recorder")),
            {"sensor.a", "sensor.b"},
        )
        self.assertEqual(self.manager.get(None, "sensor.a")[1]["name"], "Energy")

    def test_reset_and_resize(self) -> None:
        self.manager.refresh()
        self.manager.reset()
        self.assertEqual(self.manager.get_from_cache_threadsafe({"sensor.a"}), {})
        self.manager.adjust_lru_size(1)
        self.assertEqual(
            stats_snapshot(self.storage)["max_size"],
            1,
        )
        self.manager.load(None)
        self.assertEqual(
            set(self.manager.get_from_cache_threadsafe({"sensor.a", "sensor.b"})),
            {"sensor.b"},
        )

    def test_meta_writes_update_and_invalidate_cache(self) -> None:
        statistics_api.import_statistics(
            self.hass,
            {
                "statistic_id": "sensor.new",
                "source": "recorder",
                "unit_of_measurement": "W",
                "has_mean": True,
                "has_sum": False,
                "name": "New",
            },
            [],
        )
        cached = self.manager.get_from_cache_threadsafe({"sensor.new"})
        self.assertIn("sensor.new", cached)
        self.assertEqual(cached["sensor.new"][1]["unit_of_measurement"], "W")

        statistics_api.cache_meta_rows(
            self.storage,
            [StatisticsMetaRow(statistic_id="sensor.a", unit_of_measurement="MWh")],
        )
        self.assertEqual(
            self.manager.get_from_cache_threadsafe({"sensor.a"})["sensor.a"][1][
                "unit_of_measurement"
            ],
            "MWh",
        )
        statistics_api.invalidate_metadata_cache(self.storage, ["sensor.a"])
        self.assertEqual(self.manager.get_from_cache_threadsafe({"sensor.a"}), {})


def stats_snapshot(storage):
    from custom_components.recorder_clickhouse.meta_cache import get_meta_cache

    return get_meta_cache(storage).snapshot()


if __name__ == "__main__":
    unittest.main()
