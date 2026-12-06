"""Logbook row adapter (shape consumed by HA's EventProcessor.humanify)."""

from __future__ import annotations

import unittest
from datetime import UTC, datetime
from types import SimpleNamespace

from custom_components.recorder_clickhouse.logbook_api import get_events

START = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
END = datetime(2026, 12, 1, 13, 0, tzinfo=UTC)
CTX = "0123456789abcdef0123456789abcdef"


class FakeStorage:
    def __init__(self) -> None:
        self.config = SimpleNamespace(
            states_all_table="ha.states_all", events_table="ha.events"
        )

    def query(self, sql: str, parameters=None, settings=None):
        if "states_all" in sql:
            return [
                (
                    "sensor.energy",
                    "101.5",
                    '{"icon": "mdi:flash"}',
                    START,
                    CTX,
                    CTX,
                    None,
                )
            ]
        return [
            (
                "call_service",
                '{"domain": "light", "service": "turn_on"}',
                START,
                CTX,
                CTX,
                None,
            )
        ]


def hass() -> SimpleNamespace:
    return SimpleNamespace(
        data={"recorder_clickhouse_storage": FakeStorage()},
    )


class TestLogbookRows(unittest.TestCase):
    def test_row_shape(self) -> None:
        rows = get_events(hass(), START, END)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(len(row) == 12 for row in rows))
        self.assertEqual(rows[0][7], "101.5")  # state
        self.assertEqual(rows[0][8], "sensor.energy")
        self.assertEqual(rows[0][9], "mdi:flash")
        self.assertIsInstance(rows[0][4], bytes)  # context id bytes
        self.assertEqual(rows[1][1], "call_service")
        self.assertEqual(rows[0][3] <= rows[1][3], True)  # sorted by time

    def test_action_calls_skips_states(self) -> None:
        rows = get_events(hass(), START, END, action_calls=True)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "call_service")

    def test_entity_filter_keeps_related_events(self) -> None:
        rows = get_events(hass(), START, END, entity_ids=["sensor.energy"])
        # state row + service event in the same context
        self.assertEqual(len(rows), 2)


if __name__ == "__main__":
    unittest.main()
