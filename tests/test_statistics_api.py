"""Statistics reduction: cumulative sums, resets, period bucketing."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime

from custom_components.recorder_clickhouse.rows import StatisticsMetaRow
from custom_components.recorder_clickhouse.statistics_api import (
    _Bucket,
    _chunk_by_month,
    _period_end,
    _period_start,
    _render,
)


class TestPeriods(unittest.TestCase):
    def test_period_start(self) -> None:
        moment = datetime(2026, 12, 2, 13, 47, tzinfo=UTC)
        self.assertEqual(_period_start("hour", moment), datetime(2026, 12, 2, 13, tzinfo=UTC))
        self.assertEqual(_period_start("day", moment), datetime(2026, 12, 2, tzinfo=UTC))
        self.assertEqual(_period_start("week", moment), datetime(2026, 11, 30, tzinfo=UTC))
        self.assertEqual(_period_start("month", moment), datetime(2026, 12, 1, tzinfo=UTC))
        self.assertEqual(_period_start("year", moment), datetime(2026, 1, 1, tzinfo=UTC))

    def test_period_end(self) -> None:
        self.assertEqual(
            _period_end("month", datetime(2026, 12, 1, tzinfo=UTC)),
            datetime(2027, 1, 1, tzinfo=UTC),
        )
        self.assertEqual(
            _period_end("year", datetime(2026, 1, 1, tzinfo=UTC)),
            datetime(2027, 1, 1, tzinfo=UTC),
        )


def bucket(hour: int, first: float, last: float, *, mean: float | None = None) -> _Bucket:
    start = datetime(2026, 12, 1, hour, tzinfo=UTC)
    return _Bucket(
        start=start,
        end=_period_end("hour", start),
        min=min(first, last),
        max=max(first, last),
        mean=mean if mean is not None else (first + last) / 2,
        sample_sum=(first + last),
        samples=2,
        first=first,
        last=last,
    )


class TestRender(unittest.TestCase):
    def setUp(self) -> None:
        self.energy = StatisticsMetaRow(
            statistic_id="sensor.energy",
            unit_of_measurement="kWh",
            has_mean=False,
            has_sum=True,
        )
        self.temp = StatisticsMetaRow(
            statistic_id="sensor.temp",
            unit_of_measurement="°C",
            has_mean=True,
            has_sum=False,
        )

    def test_cumulative_sum(self) -> None:
        rows = _render(
            self.energy,
            [bucket(10, 100.0, 101.5), bucket(11, 101.5, 103.0)],
            {"sum", "change", "state"},
            None,
            [],
        )
        self.assertEqual([row["change"] for row in rows], [1.5, 1.5])
        self.assertEqual([row["sum"] for row in rows], [1.5, 3.0])
        self.assertEqual([row["state"] for row in rows], [101.5, 103.0])

    def test_counter_reset_is_not_negative(self) -> None:
        rows = _render(
            self.energy,
            [bucket(10, 50.0, 52.0), bucket(11, 1.0, 3.0)],
            {"sum", "change", "last_reset"},
            None,
            [],
        )
        # After the reset the meter climbed 1 -> 3, so the bucket change is 2.
        self.assertEqual(rows[1]["change"], 2.0)
        self.assertEqual(rows[1]["sum"], 4.0)
        self.assertIn("last_reset", rows[1])

    def test_adjustment_offset(self) -> None:
        rows = _render(
            self.energy,
            [bucket(10, 10.0, 11.0), bucket(11, 11.0, 12.0)],
            {"sum"},
            None,
            [(datetime(2026, 12, 1, 11, tzinfo=UTC), 100.0)],
        )
        self.assertEqual(rows[0]["sum"], 1.0)
        self.assertEqual(rows[1]["sum"], 102.0)

    def test_missing_first_uses_previous_last(self) -> None:
        def b(hour: int, last: float) -> _Bucket:
            start = datetime(2026, 12, 1, hour, tzinfo=UTC)
            return _Bucket(
                start=start,
                end=_period_end("hour", start),
                min=None,
                max=None,
                mean=None,
                sample_sum=None,
                samples=2,
                first=None,
                last=last,
            )

        rows = _render(
            self.energy,
            [b(10, 100.0), b(11, 103.0), b(12, 104.0)],
            {"change", "sum", "state"},
            None,
            [],
        )
        # The first imported bucket has no baseline; later buckets must still
        # produce changes from the previous last state.
        self.assertEqual([row["change"] for row in rows], [0.0, 3.0, 1.0])
        self.assertEqual([row["sum"] for row in rows], [0.0, 3.0, 4.0])

    def test_types_are_respected(self) -> None:
        rows = _render(
            self.temp, [bucket(10, 20.0, 21.0, mean=20.5)], {"mean", "min"}, None, []
        )
        self.assertEqual(set(rows[0]) - {"start", "end"}, {"mean", "min"})

    def test_unit_conversion_applies_to_sum(self) -> None:
        rows = _render(
            self.energy,
            [bucket(10, 1000.0, 1500.0)],
            {"sum", "change"},
            lambda value: value / 1000,
            [],
        )
        self.assertAlmostEqual(rows[0]["change"], 0.5)
        self.assertAlmostEqual(rows[0]["sum"], 0.5)

    def test_zero_samples_skipped(self) -> None:
        empty = _Bucket(
            start=datetime(2026, 12, 1, 10, tzinfo=UTC),
            end=datetime(2026, 12, 1, 11, tzinfo=UTC),
            samples=0,
        )
        self.assertEqual(_render(self.temp, [empty], {"mean"}, None, []), [])


class TestImportChunking(unittest.TestCase):
    def test_bulk_import_is_split_by_month(self) -> None:
        rows = [
            ("external:water", datetime(2026, month, 1, tzinfo=UTC), 1.0)
            for month in range(1, 13)
        ] + [
            ("external:water", datetime(2025, month, 1, tzinfo=UTC), 2.0)
            for month in range(1, 13)
        ]
        chunks = _chunk_by_month(rows, 12)
        self.assertEqual(len(chunks), 2)
        for chunk in chunks:
            months = {(row[1].year, row[1].month) for row in chunk}
            self.assertLessEqual(len(months), 12)
        flattened = [row for chunk in chunks for row in chunk]
        self.assertEqual(len(flattened), 24)
        self.assertEqual(flattened, sorted(flattened, key=lambda row: row[1]))

    def test_short_import_is_one_batch(self) -> None:
        rows = [
            ("external:water", datetime(2026, 12, day, tzinfo=UTC), 1.0)
            for day in range(1, 6)
        ]
        self.assertEqual(len(_chunk_by_month(rows, 12)), 1)


if __name__ == "__main__":
    unittest.main()
