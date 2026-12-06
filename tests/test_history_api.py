"""History read path against a fake storage that returns canned rows."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

from custom_components.recorder_clickhouse import history_api


class FakeStorage:
    def __init__(self, rows: list[tuple[Any, ...]], before: list[tuple[Any, ...]]) -> None:
        self.config = SimpleNamespace(
            states_table="ha.states",
            states_all_table="ha.states_all",
            events_table="ha.events",
        )
        self.rows = rows
        self.before = before
        self.sql: list[str] = []

    def query(self, sql: str, parameters: Any = None, settings: Any = None) -> list[tuple[Any, ...]]:
        self.sql.append(sql)
        if "LIMIT 1 BY entity_id" in sql:
            return self.before
        return self.rows


def state_row(
    entity_id: str,
    state: str,
    when: datetime,
    attributes: str = "{}",
) -> tuple[Any, ...]:
    return (
        entity_id,
        state,
        None,
        attributes,
        when,
        when,
        "ctx",
        None,
        None,
        0,
    )


def hass_for(storage: FakeStorage) -> SimpleNamespace:
    return SimpleNamespace(data={"recorder_clickhouse_storage": storage})


START = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
END = datetime(2026, 12, 1, 13, 0, tzinfo=UTC)


class TestSignificantStates(unittest.TestCase):
    def test_start_state_and_minimal_response(self) -> None:
        before = [state_row("sensor.a", "1", START.replace(hour=11))]
        rows = [
            (*state_row("sensor.a", "1", START), None, None),
            (*state_row("sensor.a", "1", START.replace(minute=10)), "1", "{}"),
            (*state_row("sensor.a", "2", START.replace(minute=20)), "1", "{}"),
        ]
        storage = FakeStorage(rows, before)
        result = history_api.get_significant_states(
            hass_for(storage),
            START,
            END,
            ["sensor.a"],
            include_start_time_state=True,
            minimal_response=True,
            no_attributes=True,
            compressed_state_format=True,
        )
        self.assertIn("sensor.a", result)
        payload = result["sensor.a"]
        # start state + the two real changes ("1" at 12:00 equals the start
        # state, so with minimal_response it is not emitted again)
        self.assertEqual(len(payload), 3)
        self.assertEqual(payload[0]["s"], "1")
        self.assertEqual(payload[0]["lu"], START.timestamp())
        self.assertEqual(payload[1]["s"], "1")
        self.assertEqual(payload[2]["s"], "2")
        self.assertNotIn("a", payload[0])  # no_attributes

    def test_attributes_change_is_significant_for_climate(self) -> None:
        before = [state_row("climate.living", "heat", START.replace(hour=11))]
        rows = [
            (
                *state_row(
                    "climate.living", "heat", START, '{"temperature": 20}'
                ),
                "heat",
                "{}",
            )
        ]
        storage = FakeStorage(rows, before)
        result = history_api.get_significant_states(
            hass_for(storage),
            START,
            END,
            ["climate.living"],
            minimal_response=True,
            compressed_state_format=True,
        )
        self.assertEqual(len(result["climate.living"]), 2)

    def test_no_start_state(self) -> None:
        rows = [(*state_row("sensor.a", "1", START), None, None)]
        storage = FakeStorage(rows, [])
        result = history_api.get_significant_states(
            hass_for(storage),
            START,
            END,
            ["sensor.a"],
            include_start_time_state=False,
            compressed_state_format=True,
        )
        self.assertEqual(len(result["sensor.a"]), 1)

    def test_entity_without_changes_still_gets_start_state(self) -> None:
        before = [state_row("sensor.a", "1", START.replace(hour=11))]
        storage = FakeStorage([], before)
        result = history_api.get_significant_states(
            hass_for(storage),
            START,
            END,
            ["sensor.a"],
            compressed_state_format=True,
        )
        self.assertEqual(len(result["sensor.a"]), 1)

    def test_empty_entity_list(self) -> None:
        storage = FakeStorage([], [])
        self.assertEqual(
            history_api.get_significant_states(hass_for(storage), START, END, []), {}
        )

    def test_serialized_keeps_requested_order(self) -> None:
        before = [
            state_row("sensor.a", "1", START.replace(hour=11)),
            state_row("sensor.b", "2", START.replace(hour=11)),
        ]
        storage = FakeStorage([], before)

        def serialize(entity_id: str, states: list[Any]) -> tuple[str, int]:
            return entity_id, len(states)

        result = history_api.get_significant_states_serialized(
            hass_for(storage),
            START,
            END,
            ["sensor.b", "sensor.a"],
            True,
            True,
            False,
            False,
            serialize,
        )
        self.assertEqual([item[0] for item in result], ["sensor.b", "sensor.a"])


if __name__ == "__main__":
    unittest.main()
