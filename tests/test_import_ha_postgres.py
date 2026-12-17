"""Unit tests for scripts/import_ha_postgres.py helpers (no databases needed)."""

from __future__ import annotations

import argparse
import unittest
from datetime import UTC, datetime

from scripts import import_ha_postgres as imp


def make_args(**overrides: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "pg_host": "postgres.local",
        "pg_port": 5432,
        "pg_database": "homeassistant",
        "pg_user": "ha_ro",
        "pg_password": "s'ecret",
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
    def test_iso_and_epoch(self) -> None:
        self.assertEqual(
            imp.parse_timestamp("2026-12-01T10:20:30Z"),
            datetime(2026, 12, 1, 10, 20, 30, tzinfo=UTC),
        )
        self.assertEqual(
            imp.parse_timestamp("1797500000"),
            datetime.fromtimestamp(1797500000, UTC),
        )

    def test_invalid(self) -> None:
        with self.assertRaises(argparse.ArgumentTypeError):
            imp.parse_timestamp("not-a-date")


class TestSourceHelpers(unittest.TestCase):
    def test_postgresql_table_escapes_and_address(self) -> None:
        table = imp.postgresql_table(make_args(), "states")
        self.assertEqual(
            table,
            "postgresql('postgres.local:5432', 'homeassistant', 'states', 'ha_ro', 's\\'ecret')",
        )

    def test_pg_hex_strips_bytea_prefix(self) -> None:
        self.assertEqual(
            imp.pg_hex("s.context_id_bin", nullable=False),
            "lower(ifNull(substring(s.context_id_bin, 3), ''))",
        )
        self.assertEqual(
            imp.pg_hex("s.context_user_id_bin", nullable=True),
            "nullIf(lower(ifNull(substring(s.context_user_id_bin, 3), '')), '')",
        )

    def test_source_name_and_fingerprint(self) -> None:
        args = make_args(states_before=datetime(2026, 12, 1, tzinfo=UTC))
        self.assertEqual(imp.source_name(args), "postgresql://postgres.local:5432/homeassistant")
        fp = imp.fingerprint(args)
        self.assertEqual(fp["source"], "postgresql://postgres.local:5432/homeassistant")
        self.assertEqual(fp["states_before"], "2026-12-01T00:00:00+00:00")
        self.assertNotEqual(
            fp,
            imp.fingerprint(make_args(states_before=datetime(2026, 12, 2, tzinfo=UTC))),
        )

    def test_dedup_token_deterministic(self) -> None:
        first = imp.dedup_token("postgresql://pg:5432/ha", "states", 0, 100, None)
        self.assertEqual(first, imp.dedup_token("postgresql://pg:5432/ha", "states", 0, 100, None))
        self.assertNotEqual(
            first, imp.dedup_token("postgresql://pg:5432/ha", "states", 100, 200, None)
        )
        self.assertTrue(first.startswith("ha-imp-"))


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
