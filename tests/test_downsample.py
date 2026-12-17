"""Incremental downsampling watermark and cutoff alignment."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime
from typing import Any
from unittest import mock

from custom_components.recorder_clickhouse import downsample
from custom_components.recorder_clickhouse.const import RecorderConfig


class FakeStorage:
    def __init__(
        self,
        *,
        watermark: datetime | None = None,
        counts: list[int] | None = None,
    ) -> None:
        self.config = RecorderConfig()
        self.watermark = watermark
        self._counts = iter(counts or [])
        self.queries: list[tuple[str, dict[str, Any] | None]] = []
        self.executed: list[tuple[str, dict[str, Any] | None]] = []

    def query(self, sql: str, parameters: dict[str, Any] | None = None, **_: Any) -> list[tuple]:
        self.queries.append((sql, parameters))
        if "statistics_watermark" in sql:
            return [(self.watermark,)]
        if "count()" in sql:
            return [(next(self._counts),)]
        raise AssertionError(f"unexpected query: {sql}")

    def execute(self, sql: str, parameters: dict[str, Any] | None = None, **_: Any) -> None:
        self.executed.append((sql, parameters))
        if "INSERT INTO ha.statistics_watermark" in sql:
            assert parameters is not None
            self.watermark = parameters["bucket"]


class TestRunDownsample(unittest.TestCase):
    NOW = datetime(2026, 12, 17, 18, 7, 43, 123456, tzinfo=UTC)
    BUCKET_CUTOFF = datetime(2026, 11, 17, 18, 5, tzinfo=UTC)

    @mock.patch.object(downsample, "drop_old_partitions", return_value=["202611"])
    def test_aligns_cutoff_and_updates_watermark(self, drop: mock.Mock) -> None:
        storage = FakeStorage(counts=[3, 7])
        result = downsample.run_downsample(storage, after_days=30, now=self.NOW)

        self.assertEqual(result["inserted"], 4)
        self.assertEqual(result["dropped_partitions"], ["202611"])
        self.assertEqual(drop.call_args.kwargs["cutoff"], self.BUCKET_CUTOFF)
        insert_sql, insert_params = storage.executed[0]
        self.assertIn("toStartOfFiveMinute(last_updated_ts, 'UTC') >=", insert_sql)
        assert insert_params is not None
        self.assertEqual(insert_params["cutoff"], self.BUCKET_CUTOFF)
        self.assertEqual(insert_params["since"], downsample.EPOCH)
        _, watermark_params = storage.executed[1]
        assert watermark_params is not None
        self.assertEqual(watermark_params["name"], "states_5m")
        self.assertEqual(watermark_params["bucket"], self.BUCKET_CUTOFF)

    @mock.patch.object(downsample, "drop_old_partitions", return_value=[])
    def test_skips_insert_when_watermark_is_current(self, drop: mock.Mock) -> None:
        storage = FakeStorage(watermark=self.BUCKET_CUTOFF)
        result = downsample.run_downsample(storage, after_days=30, now=self.NOW)

        self.assertEqual(result["inserted"], 0)
        self.assertEqual(storage.executed, [])
        self.assertEqual(drop.call_args.kwargs["cutoff"], self.BUCKET_CUTOFF)
        self.assertEqual(storage.watermark, self.BUCKET_CUTOFF)

    @mock.patch.object(downsample, "drop_old_partitions", return_value=[])
    def test_uses_previous_watermark_as_since(self, _drop: mock.Mock) -> None:
        previous = datetime(2026, 11, 17, 12, 0, tzinfo=UTC)
        storage = FakeStorage(watermark=previous, counts=[10, 11])
        result = downsample.run_downsample(storage, after_days=30, now=self.NOW)

        self.assertEqual(result["inserted"], 1)
        _, params = storage.executed[0]
        assert params is not None
        self.assertEqual(params["since"], previous)
        self.assertEqual(storage.watermark, self.BUCKET_CUTOFF)


if __name__ == "__main__":
    unittest.main()
