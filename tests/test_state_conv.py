"""Pure conversion helpers (no Home Assistant required)."""

from __future__ import annotations

import unittest

from custom_components.recorder_clickhouse.state_conv import (
    attributes_to_json,
    statistics_meta_from_attributes,
    to_state_num,
)


class TestToStateNum(unittest.TestCase):
    def test_numeric(self) -> None:
        self.assertEqual(to_state_num("23.5"), 23.5)
        self.assertEqual(to_state_num("-3"), -3.0)
        self.assertEqual(to_state_num("1e3"), 1000.0)

    def test_boolean_states(self) -> None:
        self.assertEqual(to_state_num("on"), 1.0)
        self.assertEqual(to_state_num("OFF"), 0.0)
        self.assertEqual(to_state_num("open"), 1.0)
        self.assertEqual(to_state_num("locked"), 1.0)

    def test_non_numeric(self) -> None:
        for value in ("unknown", "unavailable", "", "  ", "None", "idle"):
            self.assertIsNone(to_state_num(value))

    def test_non_finite(self) -> None:
        self.assertIsNone(to_state_num("nan"))
        self.assertIsNone(to_state_num("inf"))
        self.assertIsNone(to_state_num(None))


class TestAttributes(unittest.TestCase):
    def test_empty(self) -> None:
        self.assertEqual(attributes_to_json(None), "{}")
        self.assertEqual(attributes_to_json({}), "{}")

    def test_roundtrip(self) -> None:
        # HA's json_dumps keeps UTF-8; stdlib json (standalone tests) escapes it.
        import json

        self.assertEqual(
            json.loads(
                attributes_to_json(
                    {"unit_of_measurement": "°C", "state_class": "measurement"}
                )
            ),
            {"unit_of_measurement": "°C", "state_class": "measurement"},
        )


class TestStatisticsMeta(unittest.TestCase):
    def test_measurement(self) -> None:
        meta = statistics_meta_from_attributes(
            "sensor.temp",
            {"state_class": "measurement", "unit_of_measurement": "°C", "friendly_name": "T"},
        )
        self.assertEqual(meta, ("sensor.temp", "°C", True, False, 1, "T"))

    def test_total_increasing(self) -> None:
        meta = statistics_meta_from_attributes(
            "sensor.energy", {"state_class": "total_increasing", "unit_of_measurement": "kWh"}
        )
        self.assertEqual(meta, ("sensor.energy", "kWh", False, True, 0, None))

    def test_measurement_angle_is_circular(self) -> None:
        meta = statistics_meta_from_attributes(
            "sensor.wind", {"state_class": "measurement_angle", "unit_of_measurement": "°"}
        )
        self.assertEqual(meta, ("sensor.wind", "°", True, False, 2, None))

    def test_no_state_class(self) -> None:
        self.assertIsNone(statistics_meta_from_attributes("sensor.x", {"unit_of_measurement": "W"}))


if __name__ == "__main__":
    unittest.main()
