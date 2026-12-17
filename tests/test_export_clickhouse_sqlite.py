"""Unit tests for scripts/export_clickhouse_sqlite.py helpers."""

from __future__ import annotations

import sqlite3
import unittest

from scripts import export_clickhouse_sqlite as exp


class TestTsvAndHash(unittest.TestCase):
    def test_parse_tsv_line(self) -> None:
        self.assertEqual(exp.parse_tsv_line("a\t\\N\tb\\tc"), ["a", None, "b\tc"])
        self.assertEqual(
            exp.parse_tsv_line("line\\nnext\tback\\\\slash"), ["line\nnext", "back\\slash"]
        )

    def test_fnv1a32_matches_ha(self) -> None:
        payload = (
            '{"latitude":0,"longitude":0,"radius":100,"passive":false,"persons":[],'
            '"device_trackers":[],"editable":true,"icon":"mdi:home",'
            '"friendly_name":"Stock DB"}'
        )
        self.assertEqual(exp.fnv1a32(payload.encode("utf-8")), 520791444)

    def test_hex_to_bytes(self) -> None:
        self.assertEqual(exp.hex_to_bytes("0a" * 16), b"\x0a" * 16)
        self.assertIsNone(exp.hex_to_bytes(""))
        self.assertIsNone(exp.hex_to_bytes("not-hex"))
        self.assertIsNone(exp.hex_to_bytes("0a"))

    def test_numeric_helpers(self) -> None:
        self.assertEqual(exp._float_or_none("21.5"), 21.5)
        self.assertIsNone(exp._float_or_none("nan"))
        self.assertIsNone(exp._float_or_none("\\N"))
        self.assertEqual(exp._bool_int("1"), 1)
        self.assertEqual(exp._bool_int("0"), 0)


class TestStockSchema(unittest.TestCase):
    def test_create_schema_reports_version_53(self) -> None:
        conn = sqlite3.connect(":memory:")
        try:
            exp._create_schema(conn)
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            }
            self.assertTrue(
                {
                    "states",
                    "states_meta",
                    "state_attributes",
                    "events",
                    "event_types",
                    "event_data",
                    "statistics",
                    "statistics_meta",
                    "statistics_short_term",
                    "schema_changes",
                    "recorder_runs",
                    "statistics_runs",
                    "migration_changes",
                }
                <= tables
            )
            version = conn.execute("SELECT max(schema_version) FROM schema_changes").fetchone()[0]
            self.assertEqual(version, 53)
            self.assertEqual(conn.execute("SELECT count() FROM recorder_runs").fetchone()[0], 1)
        finally:
            conn.close()


if __name__ == "__main__":
    unittest.main()
