"""Health/status diagnostics payload."""

from __future__ import annotations

import json
import unittest
from types import SimpleNamespace

from custom_components.recorder_clickhouse.const import DATA_INGESTOR, DATA_STORAGE
from custom_components.recorder_clickhouse.migrations import SCHEMA_VERSION
from custom_components.recorder_clickhouse.status_api import build_status


class FakeStorage:
    def __init__(self, *, fail_parts: bool = False) -> None:
        self.config = SimpleNamespace(
            host="ch.local",
            port=8123,
            database="ha",
            secure=False,
            auto_purge=True,
            retention_days=1825,
            downsample_after_days=30,
            statistics_retention_years=5,
            flush_interval=3.0,
            flush_max_rows=1000,
            max_pending_rows=50000,
            async_insert=True,
        )
        self.fail_parts = fail_parts
        self.queries: list[str] = []

    def schema_version(self) -> int:
        return SCHEMA_VERSION

    def get_setting(self, name: str) -> str:
        return "1" if name != "wait_for_async_insert" else "0"

    def query(self, sql: str, parameters=None, settings=None):
        self.queries.append(sql)
        if "system.parts" in sql:
            if self.fail_parts:
                raise RuntimeError("parts failed")
            return [("states", 10, 2048, 2), ("events", 5, 1024, 1)]
        if sql.strip() == "SELECT 1":
            return [(1,)]
        raise AssertionError(sql)


class FakeIngestor:
    def status(self):
        return {
            "backlog": 3,
            "flush_count": 2,
            "failed_flushes": 1,
            "last_flush_rows": {"states": 2, "events": 1, "statistics_meta": 0},
            "last_flush_ts": "2026-12-17T10:00:00+00:00",
            "last_error": "ClickHouseError: boom",
        }


class TestBuildStatus(unittest.TestCase):
    def hass(self, storage: FakeStorage | None) -> SimpleNamespace:
        data = {}
        if storage is not None:
            data[DATA_STORAGE] = storage
            data[DATA_INGESTOR] = FakeIngestor()
        return SimpleNamespace(data=data)

    def test_full_status_is_json_safe_and_sanitized(self) -> None:
        storage = FakeStorage()
        status = build_status(self.hass(storage))
        self.assertTrue(status["available"])
        self.assertEqual(status["backend"], "clickhouse")
        self.assertEqual(status["schema_version"], SCHEMA_VERSION)
        self.assertEqual(status["schema_target_version"], SCHEMA_VERSION)
        self.assertEqual(status["host"], "ch.local")
        self.assertEqual(status["port"], 8123)
        self.assertEqual(status["database"], "ha")
        self.assertEqual(status["ingestor"]["flush_count"], 2)
        self.assertEqual(status["ingestor"]["last_flush_rows"]["states"], 2)
        self.assertEqual(status["cache"]["statistics_meta"]["entries"], 0)
        self.assertEqual(
            status["tables"],
            {
                "states": {"rows": 10, "bytes": 2048, "parts": 2},
                "events": {"rows": 5, "bytes": 1024, "parts": 1},
            },
        )
        self.assertEqual(status["total_bytes"], 3072)
        self.assertTrue(status["clickhouse"]["ok"])
        self.assertGreaterEqual(status["clickhouse"]["latency_ms"], 0)
        self.assertEqual(status["async_insert"]["config"], True)
        self.assertEqual(status["async_insert"]["wait_for_async_insert"], "0")
        self.assertEqual(status["errors"], [])
        serialized = json.dumps(status).lower()
        self.assertNotIn("password", serialized)
        self.assertNotIn("secret", serialized)

    def test_missing_storage(self) -> None:
        status = build_status(self.hass(None))
        self.assertFalse(status["available"])
        self.assertIn("not initialized", status["error"])

    def test_include_tables_and_probe_can_be_disabled(self) -> None:
        storage = FakeStorage()
        status = build_status(self.hass(storage), include_tables=False, probe=False)
        self.assertNotIn("tables", status)
        self.assertNotIn("clickhouse", status)
        self.assertEqual(storage.queries, [])

    def test_failures_are_collected_not_raised(self) -> None:
        storage = FakeStorage(fail_parts=True)
        status = build_status(self.hass(storage))
        self.assertTrue(status["available"])
        self.assertEqual(len(status["errors"]), 1)
        self.assertIn("tables:", status["errors"][0])


if __name__ == "__main__":
    unittest.main()
