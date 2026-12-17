"""Unit tests for scripts/import_ha_mysql.py helpers (no databases needed)."""

from __future__ import annotations

import argparse
import unittest
from datetime import UTC, datetime

from scripts import import_ha_mysql as imp


def make_args(**overrides: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "mysql_host": "mysql.local",
        "mysql_port": 3306,
        "mysql_database": "homeassistant",
        "database": "ha",
        "states_before": None,
        "events_before": None,
        "statistics_before": None,
        "state_chunk": 100,
        "chunk_size": 2_000_000,
        "state_id_end": 0,
        "event_id_end": 0,
        "stats_days": 0,
    }
    values.update(overrides)
    return argparse.Namespace(**values)


class TestParseTimestamp(unittest.TestCase):
    def test_iso_z(self) -> None:
        self.assertEqual(
            imp.parse_timestamp("2026-12-01T10:20:30Z"),
            datetime(2026, 12, 1, 10, 20, 30, tzinfo=UTC),
        )

    def test_offset(self) -> None:
        self.assertEqual(
            imp.parse_timestamp("2026-12-01T13:20:30+03:00"),
            datetime(2026, 12, 1, 10, 20, 30, tzinfo=UTC),
        )

    def test_naive_is_utc(self) -> None:
        self.assertEqual(
            imp.parse_timestamp("2026-12-01T10:20:30"),
            datetime(2026, 12, 1, 10, 20, 30, tzinfo=UTC),
        )

    def test_epoch(self) -> None:
        self.assertEqual(
            imp.parse_timestamp("1797500000"),
            datetime.fromtimestamp(1797500000, UTC),
        )

    def test_invalid(self) -> None:
        with self.assertRaises(argparse.ArgumentTypeError):
            imp.parse_timestamp("not-a-date")


class TestCheckpointHelpers(unittest.TestCase):
    def test_token_deterministic_and_scoped(self) -> None:
        first = imp.dedup_token("mysql:3306/ha", "states", 0, 100, None)
        self.assertEqual(first, imp.dedup_token("mysql:3306/ha", "states", 0, 100, None))
        self.assertNotEqual(
            first, imp.dedup_token("mysql:3306/ha", "states", 100, 200, None)
        )
        self.assertNotEqual(
            first,
            imp.dedup_token("mysql:3306/ha", "states", 0, 100, "2026-12-01"),
        )
        self.assertTrue(first.startswith("ha-imp-"))

    def test_fingerprint_tracks_cutoffs(self) -> None:
        first = imp.fingerprint(
            make_args(states_before=datetime(2026, 12, 1, tzinfo=UTC))
        )
        self.assertEqual(first["states_before"], "2026-12-01T00:00:00+00:00")
        self.assertEqual(first["source"], "mysql.local:3306/homeassistant")
        second = imp.fingerprint(
            make_args(states_before=datetime(2026, 12, 2, tzinfo=UTC))
        )
        self.assertNotEqual(first, second)

    def test_source_name(self) -> None:
        self.assertEqual(
            imp.source_name(make_args()),
            "mysql.local:3306/homeassistant",
        )


class TestSchemaRendering(unittest.TestCase):
    def test_custom_database_rewrite(self) -> None:
        ddl = (
            "CREATE DATABASE IF NOT EXISTS ha;\n"
            "CREATE TABLE IF NOT EXISTS ha.states (id UInt8) ENGINE = MergeTree() ORDER BY id;\n"
            "CREATE TABLE IF NOT EXISTS ha.states_all (id UInt8) ENGINE = Merge(ha, '^states$');"
        )
        rendered = imp._render_schema(ddl, "metrics")
        self.assertIn("CREATE DATABASE IF NOT EXISTS metrics;", rendered)
        self.assertIn("metrics.states", rendered)
        self.assertIn("Merge(metrics, '^states$')", rendered)
        self.assertNotIn(" ha.", rendered)

    def test_statements_strip_comments(self) -> None:
        statements = imp._statements(
            "-- comment\nCREATE TABLE a (id UInt8);\n\n-- another\nSELECT 1;"
        )
        self.assertEqual(len(statements), 2)
        self.assertTrue(statements[0].startswith("CREATE TABLE"))


if __name__ == "__main__":
    unittest.main()
