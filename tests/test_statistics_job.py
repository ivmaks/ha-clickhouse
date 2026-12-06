"""Statistics job: bucket alignment and watermark driven execution."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime
from types import SimpleNamespace

from custom_components.recorder_clickhouse.statistics_job import (
    _floor,
    run_statistics,
)


class FakeStorage:
    def __init__(self, watermark: datetime | None = None) -> None:
        self.config = SimpleNamespace(
            database="ha",
            statistics_5m_table="ha.statistics_5m",
            statistics_table="ha.statistics",
            statistics_daily_table="ha.statistics_daily",
        )
        self.watermark = watermark
        self.executed: list[tuple[str, dict | None]] = []

    def execute(self, sql: str, params: dict | None = None, settings: dict | None = None) -> None:
        self.executed.append((sql, params))

    def query(self, sql: str, params: dict | None = None, settings: dict | None = None):
        if "max(bucket)" in sql:
            return [(self.watermark,)]
        return [(0,)]


class TestFloor(unittest.TestCase):
    def test_aligns_to_five_minutes(self) -> None:
        value = datetime(2026, 12, 2, 12, 7, 42, 123, tzinfo=UTC)
        self.assertEqual(_floor(value, 5), datetime(2026, 12, 2, 12, 5, tzinfo=UTC))


class TestRunStatistics(unittest.TestCase):
    def test_forward_run_computes_one_bucket(self) -> None:
        storage = FakeStorage()
        now = datetime(2026, 12, 2, 12, 7, tzinfo=UTC)
        result = run_statistics(storage, now=now)
        self.assertEqual(result["buckets"], 1)
        inserts = [sql for sql, _ in storage.executed if "INSERT" in sql]
        self.assertEqual(len(inserts), 4)  # seed, bucket, carry, watermark
        self.assertTrue(any("leadInFrame" in sql for sql in inserts))
        self.assertTrue(any("states_all" in sql for sql in inserts))

    def test_watermark_prevents_recompute(self) -> None:
        last = datetime(2026, 12, 2, 12, 0, tzinfo=UTC)
        storage = FakeStorage(watermark=last)
        result = run_statistics(
            storage, now=datetime(2026, 12, 2, 12, 7, tzinfo=UTC)
        )
        self.assertEqual(result["buckets"], 0)
        self.assertFalse(
            any("leadInFrame" in sql for sql, _ in storage.executed)
        )


if __name__ == "__main__":
    unittest.main()
