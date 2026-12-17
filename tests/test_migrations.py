"""Schema versioning and migration planning helpers."""

from __future__ import annotations

import unittest
from unittest import mock

from custom_components.recorder_clickhouse import migrations
from custom_components.recorder_clickhouse.migrations import (
    Migration,
    SchemaVersionError,
    pending_migrations,
    render_schema,
)


class TestMigrationPlan(unittest.TestCase):
    def test_current_schema_has_no_pending_migrations(self) -> None:
        previous = mock.patch.object(migrations, "SCHEMA_VERSION", migrations.SCHEMA_VERSION)
        with previous:
            self.assertEqual(pending_migrations(migrations.SCHEMA_VERSION), [])

    def test_forward_migrations_are_ordered(self) -> None:
        v2 = Migration(2, "add-column", ("ALTER TABLE ha.states ADD COLUMN x UInt8",))
        v3 = Migration(3, "add-table", ("CREATE TABLE ha.extra (id UInt8)",))
        with mock.patch.object(migrations, "SCHEMA_VERSION", 3):
            selected = pending_migrations(1, migrations=(v3, v2))
            self.assertEqual([item.version for item in selected], [2, 3])
            self.assertEqual(
                [item.version for item in pending_migrations(2, migrations=(v3, v2))], [3]
            )
            self.assertEqual(pending_migrations(3, migrations=(v3, v2)), [])

    def test_missing_migration_is_rejected(self) -> None:
        v3 = Migration(3, "add-table", ("CREATE TABLE ha.extra (id UInt8)",))
        with mock.patch.object(migrations, "SCHEMA_VERSION", 3):
            with self.assertRaisesRegex(SchemaVersionError, "expected v2, found v3"):
                pending_migrations(1, migrations=(v3,))

    def test_incomplete_migration_is_rejected(self) -> None:
        v2 = Migration(2, "", ("CREATE TABLE ha.extra (id UInt8)",))
        with mock.patch.object(migrations, "SCHEMA_VERSION", 2):
            with self.assertRaisesRegex(SchemaVersionError, "incomplete"):
                pending_migrations(1, migrations=(v2,))

    def test_downgrade_is_rejected(self) -> None:
        with mock.patch.object(migrations, "SCHEMA_VERSION", 2):
            with self.assertRaisesRegex(SchemaVersionError, "newer than this version"):
                pending_migrations(3)

    def test_invalid_current_version_is_rejected(self) -> None:
        with self.assertRaisesRegex(SchemaVersionError, "invalid schema version"):
            pending_migrations(0)

    def test_production_registry_is_valid(self) -> None:
        pending_migrations(migrations.SCHEMA_VERSION)
        versions = [m.version for m in migrations.MIGRATIONS]
        self.assertEqual(versions, sorted(set(versions)))
        for migration in migrations.MIGRATIONS:
            self.assertGreater(migration.version, 1)
            self.assertTrue(migration.name)
            self.assertTrue(migration.statements)


class TestLegacyStatements(unittest.TestCase):
    def test_legacy_statements_are_idempotent(self) -> None:
        self.assertTrue(migrations.LEGACY_UNVERSIONED_STATEMENTS)
        for statement in migrations.LEGACY_UNVERSIONED_STATEMENTS:
            self.assertIn("IF NOT EXISTS", statement)


class TestRenderSchema(unittest.TestCase):
    def test_custom_database_is_substituted(self) -> None:
        ddl = (
            "CREATE DATABASE IF NOT EXISTS ha;\n"
            "CREATE TABLE IF NOT EXISTS ha.states (id UInt8) ENGINE = MergeTree() ORDER BY id;\n"
            "CREATE TABLE IF NOT EXISTS ha.states_all (id UInt8) ENGINE = Merge(ha, '^states$');"
        )
        rendered = render_schema(ddl, "metrics")
        self.assertIn("CREATE DATABASE IF NOT EXISTS metrics;", rendered)
        self.assertIn("metrics.states", rendered)
        self.assertIn("Merge(metrics, '^states$')", rendered)
        self.assertNotIn(" ha.", rendered)

    def test_default_database_is_untouched(self) -> None:
        self.assertEqual(render_schema("SELECT 1 FROM ha.states", "ha"), "SELECT 1 FROM ha.states")


if __name__ == "__main__":
    unittest.main()
