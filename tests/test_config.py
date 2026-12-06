"""Configuration parsing and validation."""

from __future__ import annotations

import unittest

from custom_components.recorder_clickhouse.client import ClickHouseStorage
from custom_components.recorder_clickhouse.const import (
    ConfigError,
    RecorderConfig,
    parse_clickhouse_url,
    parse_config,
)


class TestParseUrl(unittest.TestCase):
    def test_full_url(self) -> None:
        parsed = parse_clickhouse_url("clickhouse://ha:s3cret@ch.local:9000/metrics")
        self.assertEqual(parsed["host"], "ch.local")
        self.assertEqual(parsed["port"], 9000)
        self.assertEqual(parsed["database"], "metrics")
        self.assertEqual(parsed["username"], "ha")
        self.assertEqual(parsed["password"], "s3cret")
        self.assertFalse(parsed["secure"])

    def test_secure_scheme(self) -> None:
        parsed = parse_clickhouse_url("clickhouses://user:pass@ch.example.com/db")
        self.assertTrue(parsed["secure"])
        self.assertEqual(parsed["port"], 8443)

    def test_percent_encoded_password(self) -> None:
        parsed = parse_clickhouse_url("clickhouse://user:p%40ss%3Aword@host/ha")
        self.assertEqual(parsed["password"], "p@ss:word")

    def test_bad_scheme(self) -> None:
        with self.assertRaises(ConfigError):
            parse_clickhouse_url("postgresql://user@host/db")


class TestParseConfig(unittest.TestCase):
    def test_defaults(self) -> None:
        config = parse_config({})
        self.assertEqual(config.host, "127.0.0.1")
        self.assertEqual(config.database, "ha")
        self.assertEqual(config.retention_days, 1825)
        self.assertEqual(config.states_table, "ha.states")

    def test_yaml_block(self) -> None:
        config = parse_config(
            {
                "db_url": "clickhouse://ha:secret@clickhouse:8123/homeassistant",
                "purge_keep_days": 30,
                "commit_interval": 2,
                "clickhouse": {
                    "secure": "false",
                    "flush_max_rows": 2000,
                    "max_pending_rows": 20000,
                    "statistics_retention_years": 5,
                },
            }
        )
        self.assertEqual(config.host, "clickhouse")
        self.assertEqual(config.database, "homeassistant")
        self.assertEqual(config.password, "secret")
        self.assertEqual(config.retention_days, 30)
        self.assertEqual(config.flush_interval, 2)
        self.assertEqual(config.flush_max_rows, 2000)
        self.assertEqual(config.statistics_retention_years, 5)

    def test_invalid_database(self) -> None:
        with self.assertRaises(ConfigError):
            parse_config({"database": "bad-name"})

    def test_invalid_retention(self) -> None:
        with self.assertRaises(ConfigError):
            parse_config({"purge_keep_days": 0})

    def test_auto_purge(self) -> None:
        self.assertFalse(parse_config({"auto_purge": False}).auto_purge)
        self.assertTrue(parse_config({}).auto_purge)

    def test_downsample_default(self) -> None:
        self.assertEqual(parse_config({}).downsample_after_days, 30)

    def test_insert_settings(self) -> None:
        config = RecorderConfig(async_insert=True)
        settings = config.insert_settings
        self.assertEqual(settings["async_insert"], 1)
        self.assertEqual(settings["wait_for_async_insert"], 1)

    def test_async_insert_not_forced_off(self) -> None:
        # When disabled we must not override a server profile with 0.
        self.assertNotIn("async_insert", RecorderConfig().insert_settings)


class TestSchemaTemplating(unittest.TestCase):
    def test_database_is_substituted(self) -> None:
        storage = ClickHouseStorage(RecorderConfig(database="metrics"))
        ddl = storage.load_schema()
        self.assertIn("metrics.states", ddl)
        self.assertIn("CREATE DATABASE IF NOT EXISTS metrics;", ddl)
        self.assertNotIn("ha.states", ddl)

    def test_default_database_is_untouched(self) -> None:
        ddl = ClickHouseStorage(RecorderConfig()).load_schema()
        self.assertIn("ha.states", ddl)


if __name__ == "__main__":
    unittest.main()
