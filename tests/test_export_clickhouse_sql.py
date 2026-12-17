"""Unit tests for scripts/export_clickhouse_sql.py helpers."""

from __future__ import annotations

import io
import unittest
from datetime import UTC, datetime

from scripts import export_clickhouse_sql as exp


class TestSqlFormatting(unittest.TestCase):
    def test_postgresql_values(self) -> None:
        self.assertEqual(exp.format_sql_value(None, dialect="postgresql"), "NULL")
        self.assertEqual(exp.format_sql_value(True, dialect="postgresql"), "TRUE")
        self.assertEqual(exp.format_sql_value(1, dialect="postgresql", column="has_sum"), "TRUE")
        self.assertEqual(exp.format_sql_value(0, dialect="postgresql", column="has_sum"), "FALSE")
        self.assertEqual(exp.format_sql_value(21.5, dialect="postgresql"), "21.5")
        self.assertEqual(exp.format_sql_value("a'b\\c", dialect="postgresql"), "'a''b\\c'")
        self.assertEqual(
            exp.format_sql_value(b"\x0a\x0b", dialect="postgresql"), "decode('0a0b', 'hex')"
        )

    def test_mysql_values(self) -> None:
        self.assertEqual(exp.format_sql_value(True, dialect="mysql"), "1")
        self.assertEqual(exp.format_sql_value(False, dialect="mysql"), "0")
        self.assertEqual(exp.format_sql_value(b"\x0a\x0b", dialect="mysql"), "X'0a0b'")
        self.assertEqual(
            exp.format_sql_value("a'b", dialect="mysql"),
            "CONVERT(X'612762' USING utf8mb4)",
        )

    def test_timestamps(self) -> None:
        value = datetime(2026, 12, 17, 19, 30, 0, 123456, tzinfo=UTC)
        self.assertEqual(exp.sql_timestamp(value, "mysql"), "'2026-12-17 19:30:00.123456'")
        self.assertEqual(exp.sql_timestamp(value, "postgresql"), "'2026-12-17 19:30:00.123456+00'")


class TestDumpWriter(unittest.TestCase):
    def test_parse_insert_with_literal_columns(self) -> None:
        table, columns, tokens = exp._parse_insert(
            "INSERT INTO statistics_meta (id, statistic_id, source, has_mean, has_sum, mean_type) "
            "VALUES (?, ?, 'recorder', 0, 0, 0)"
        )
        self.assertEqual(table, "statistics_meta")
        self.assertEqual(columns[-4:], ["source", "has_mean", "has_sum", "mean_type"])
        self.assertEqual(tokens[:2], ["?", "?"])
        self.assertEqual(tokens[2], "'recorder'")

    def test_writer_executemany_and_cursor_ids(self) -> None:
        sink = io.StringIO()
        conn = exp._SqlDumpConnection(sink, "postgresql")
        conn.execute(
            "INSERT INTO states_meta (metadata_id, entity_id) VALUES (?, ?)", (1, "sensor.a")
        )
        conn.executemany(
            "INSERT INTO state_attributes (attributes_id, hash, shared_attrs) VALUES (?, ?, ?)",
            [(1, 42, "{}"), (2, 43, '{"a":1}')],
        )
        cursor = conn.cursor()
        cursor.execute("INSERT INTO event_types (event_type) VALUES (?)", ("call_service",))
        self.assertEqual(cursor.lastrowid, 1)
        cursor.execute("INSERT INTO event_types (event_type) VALUES (?)", ("custom_event",))
        self.assertEqual(cursor.lastrowid, 2)
        cursor.execute(
            "INSERT INTO statistics_meta (id, statistic_id, source, has_mean, has_sum, mean_type) "
            "VALUES (?, ?, 'recorder', 0, 0, 0)",
            (1, "sensor.temp"),
        )
        sql = sink.getvalue()
        self.assertIn(
            'INSERT INTO public.states_meta ("metadata_id", "entity_id") VALUES (1, \'sensor.a\');',
            sql,
        )
        self.assertIn("INSERT INTO public.state_attributes", sql)
        self.assertIn("(2, 43, '{\"a\":1}')", sql)
        self.assertIn("INSERT INTO public.event_types", sql)
        self.assertIn("FALSE", sql)

    def test_mysql_table_and_hex_string(self) -> None:
        sink = io.StringIO()
        conn = exp._SqlDumpConnection(sink, "mysql")
        conn.execute(
            "INSERT INTO state_attributes (attributes_id, hash, shared_attrs) VALUES (?, ?, ?)",
            (1, 42, "{}"),
        )
        sql = sink.getvalue()
        self.assertIn(
            "INSERT INTO `state_attributes` (`attributes_id`, `hash`, `shared_attrs`)", sql
        )
        self.assertIn("CONVERT(X'7b7d' USING utf8mb4)", sql)


class TestSchemas(unittest.TestCase):
    def test_schema_files_contain_stock_tables(self) -> None:
        expected = {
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
        }
        for dialect in exp.DIALECTS:
            text = exp._schema_text(dialect).lower()
            for table in expected:
                self.assertIn(table, text, f"{dialect} missing {table}")


if __name__ == "__main__":
    unittest.main()
