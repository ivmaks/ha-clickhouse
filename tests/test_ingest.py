"""Batch ingestor behaviour with a fake bus and a fake storage."""

from __future__ import annotations

import asyncio
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

from custom_components.recorder_clickhouse.const import RecorderConfig
from custom_components.recorder_clickhouse.ingest import BatchIngestor


class FakeStorage:
    def __init__(self) -> None:
        self.config = RecorderConfig()
        self.batches: list[tuple[str, list[tuple[Any, ...]]]] = []

    def insert_with_retry(
        self, table: str, columns: Any, rows: list[tuple[Any, ...]], **_: Any
    ) -> None:
        self.batches.append((table, rows))


class FakeContext:
    def __init__(self, context_id: str = "ctx") -> None:
        self.id = context_id
        self.user_id = None
        self.parent_id = None


class FakeState:
    def __init__(
        self,
        entity_id: str,
        state: str,
        *,
        when: datetime,
        attributes: dict[str, Any] | None = None,
        last_changed: datetime | None = None,
    ) -> None:
        self.entity_id = entity_id
        self.state = state
        self.attributes = attributes or {}
        self.last_updated = when
        self.last_changed = last_changed or when


class FakeEvent:
    def __init__(
        self,
        event_type: str,
        *,
        data: dict[str, Any] | None = None,
        when: datetime | None = None,
        context: FakeContext | None = None,
    ) -> None:
        self.event_type = event_type
        self.data = data or {}
        self.time_fired = when or datetime.now(UTC)
        self.context = context or FakeContext()


def make_ingestor(storage: FakeStorage, **kwargs: Any) -> BatchIngestor:
    async def run_in_executor(target: Any) -> Any:
        return target()

    return BatchIngestor(
        hass=SimpleNamespace(),
        storage=storage,  # type: ignore[arg-type]
        config=storage.config,
        run_in_executor=run_in_executor,
        **kwargs,
    )


class TestIngest(unittest.TestCase):
    def setUp(self) -> None:
        self.storage = FakeStorage()
        self.now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

    def test_state_row(self) -> None:
        ingestor = make_ingestor(self.storage)
        ingestor._handle_event(
            FakeEvent(
                "state_changed",
                data={"new_state": FakeState("sensor.a", "on", when=self.now)},
                context=FakeContext("c1"),
            )
        )
        asyncio.run(ingestor.async_flush())
        table, rows = self.storage.batches[0]
        self.assertEqual(table, "ha.states")
        self.assertEqual(len(rows), 1)
        # entity_id, state, state_num, attributes, last_updated_ts, ...
        self.assertEqual(rows[0][0], "sensor.a")
        self.assertEqual(rows[0][1], "on")
        self.assertEqual(rows[0][2], 1.0)
        self.assertEqual(rows[0][6], "c1")

    def test_duplicate_callback_is_dropped(self) -> None:
        ingestor = make_ingestor(self.storage)
        event = FakeEvent(
            "state_changed",
            data={"new_state": FakeState("sensor.a", "1", when=self.now)},
        )
        ingestor._handle_event(event)
        ingestor._handle_event(event)
        self.assertEqual(ingestor.backlog, 1)

    def test_state_changed_not_stored_as_event(self) -> None:
        ingestor = make_ingestor(self.storage)
        ingestor._handle_event(
            FakeEvent(
                "state_changed",
                data={"new_state": FakeState("sensor.a", "1", when=self.now)},
            )
        )
        ingestor._handle_event(FakeEvent("call_service", data={"domain": "light"}))
        asyncio.run(ingestor.async_flush())
        tables = [table for table, _rows in self.storage.batches]
        self.assertEqual(tables.count("ha.events"), 1)
        events = next(rows for table, rows in self.storage.batches if table == "ha.events")
        self.assertEqual(events[0][0], "call_service")

    def test_entity_filter(self) -> None:
        ingestor = make_ingestor(
            self.storage, entity_filter=lambda entity_id: entity_id.startswith("sensor.")
        )
        ingestor._handle_event(
            FakeEvent(
                "state_changed",
                data={"new_state": FakeState("light.kitchen", "on", when=self.now)},
            )
        )
        self.assertEqual(ingestor.backlog, 0)

    def test_excluded_event_types(self) -> None:
        ingestor = make_ingestor(self.storage, exclude_event_types={"noisy"})
        ingestor._handle_event(FakeEvent("noisy"))
        ingestor._handle_event(FakeEvent("quiet"))
        self.assertEqual(ingestor.backlog, 1)

    def test_last_changed_is_delta_encoded(self) -> None:
        ingestor = make_ingestor(self.storage)
        changed = FakeState("sensor.a", "1", when=self.now)
        unchanged = FakeState(
            "sensor.a",
            "1",
            when=self.now + timedelta(minutes=5),
            last_changed=self.now,
        )
        ingestor._handle_event(FakeEvent("state_changed", data={"new_state": changed}))
        ingestor._handle_event(FakeEvent("state_changed", data={"new_state": unchanged}))
        asyncio.run(ingestor.async_flush())
        rows = next(rows for table, rows in self.storage.batches if table == "ha.states")
        # index 5 is last_changed_ts: NULL means "changed now"
        self.assertIsNone(rows[0][5])
        self.assertEqual(rows[1][5].timestamp(), self.now.timestamp())

    def test_statistics_meta_emitted_once_per_signature(self) -> None:
        ingestor = make_ingestor(self.storage)
        attributes = {"state_class": "measurement", "unit_of_measurement": "°C"}
        for index in range(3):
            ingestor._handle_event(
                FakeEvent(
                    "state_changed",
                    data={
                        "new_state": FakeState(
                            "sensor.temp",
                            "21.5",
                            when=self.now + timedelta(seconds=index),
                            attributes=attributes,
                        )
                    },
                )
            )
        asyncio.run(ingestor.async_flush())
        meta_batches = [
            rows for table, rows in self.storage.batches if table == "ha.statistics_meta"
        ]
        self.assertEqual(len(meta_batches), 1)
        self.assertEqual(len(meta_batches[0]), 1)
        self.assertEqual(meta_batches[0][0][0], "sensor.temp")
        self.assertTrue(meta_batches[0][0][4])  # has_mean
        self.assertFalse(meta_batches[0][0][5])  # has_sum

    def test_backpressure_drops_oldest(self) -> None:
        self.storage.config = RecorderConfig(max_pending_rows=1000, flush_max_rows=1000)
        ingestor = make_ingestor(self.storage)
        for index in range(1200):
            ingestor._handle_event(
                FakeEvent(
                    "state_changed",
                    data={"new_state": FakeState(f"sensor.{index}", "1", when=self.now)},
                )
            )
        self.assertLessEqual(ingestor.backlog, 1000)
        self.assertGreater(ingestor.dropped_rows, 0)

    def test_states_flushed_callback_receives_oldest_ts(self) -> None:
        seen: list[datetime] = []
        ingestor = make_ingestor(self.storage, on_states_flushed=seen.append)
        later = self.now + timedelta(seconds=5)
        ingestor._handle_event(
            FakeEvent(
                "state_changed",
                data={"new_state": FakeState("sensor.a", "1", when=later)},
            )
        )
        ingestor._handle_event(
            FakeEvent(
                "state_changed",
                data={"new_state": FakeState("sensor.b", "2", when=self.now)},
            )
        )
        asyncio.run(ingestor.async_flush())
        self.assertEqual(seen, [self.now])

    def test_status_metrics_on_flush(self) -> None:
        ingestor = make_ingestor(self.storage)
        initial = ingestor.status()
        self.assertEqual(initial["flush_count"], 0)
        self.assertEqual(initial["backlog"], 0)
        self.assertIsNone(initial["last_flush_ts"])

        ingestor._handle_event(
            FakeEvent(
                "state_changed",
                data={"new_state": FakeState("sensor.a", "1", when=self.now)},
            )
        )
        ingestor._handle_event(FakeEvent("call_service", data={"domain": "light"}))
        self.assertEqual(ingestor.status()["backlog"], 2)
        self.assertEqual(ingestor.status()["backlog_states"], 1)
        self.assertEqual(ingestor.status()["backlog_events"], 1)

        asyncio.run(ingestor.async_flush())
        status = ingestor.status()
        self.assertEqual(status["backlog"], 0)
        self.assertEqual(status["flush_count"], 1)
        self.assertEqual(status["failed_flushes"], 0)
        self.assertIsNotNone(status["last_flush_ts"])
        self.assertEqual(
            status["last_flush_rows"],
            {"states": 1, "events": 1, "statistics_meta": 0},
        )
        self.assertEqual(
            status["total_flushed"],
            {"states": 1, "events": 1, "statistics_meta": 0},
        )
        self.assertIsNone(status["last_error"])

    def test_failed_flush_metrics_and_requeue(self) -> None:
        class FailingStorage(FakeStorage):
            fail = True

            def insert_with_retry(self, table, columns, rows, **kwargs):
                if self.fail:
                    raise RuntimeError("clickhouse down")
                super().insert_with_retry(table, columns, rows, **kwargs)

        storage = FailingStorage()
        ingestor = make_ingestor(storage)
        ingestor._handle_event(
            FakeEvent(
                "state_changed",
                data={"new_state": FakeState("sensor.a", "1", when=self.now)},
            )
        )
        with (
            self.assertLogs("custom_components.recorder_clickhouse.ingest", level="ERROR"),
            self.assertRaises(RuntimeError),
        ):
            asyncio.run(ingestor.async_flush())
        failed = ingestor.status()
        self.assertEqual(failed["flush_count"], 0)
        self.assertEqual(failed["failed_flushes"], 1)
        self.assertEqual(failed["backlog"], 1)
        self.assertIn("clickhouse down", failed["last_error"])
        self.assertIsNotNone(failed["last_error_ts"])

        storage.fail = False
        asyncio.run(ingestor.async_flush())
        status = ingestor.status()
        self.assertEqual(status["flush_count"], 1)
        self.assertEqual(status["failed_flushes"], 1)
        self.assertEqual(status["backlog"], 0)
        self.assertEqual(status["total_flushed"]["states"], 1)

    def test_meta_flushed_callback(self) -> None:
        seen = []
        ingestor = make_ingestor(self.storage, on_meta_flushed=seen.extend)
        ingestor._handle_event(
            FakeEvent(
                "state_changed",
                data={
                    "new_state": FakeState(
                        "sensor.temp",
                        "21.5",
                        when=self.now,
                        attributes={
                            "state_class": "measurement",
                            "unit_of_measurement": "°C",
                        },
                    )
                },
            )
        )
        asyncio.run(ingestor.async_flush())
        self.assertEqual([row.statistic_id for row in seen], ["sensor.temp"])
        self.assertEqual(seen[0].unit_of_measurement, "°C")


if __name__ == "__main__":
    unittest.main()
