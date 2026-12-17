"""Schema versioning and forward migrations for the ClickHouse backend.

``schema.sql`` is the canonical latest schema (baseline v1). Every database
keeps its current version in ``schema_version``. On startup ``ensure_schema()``:

* fresh or legacy pre-versioning databases receive the baseline schema, the
  historical column additions in ``LEGACY_UNVERSIONED_STATEMENTS`` and are
  stamped as v1;
* versioned databases apply pending migrations with a higher version in order;
* a database newer than ``SCHEMA_VERSION`` is rejected (downgrade protection).

Keep migration statements idempotent (``IF NOT EXISTS`` and friends): ClickHouse
DDL is not transactional and a crash between DDL statements and the version
bump replays the migration on the next start.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

SCHEMA_VERSION = 1


@dataclass(frozen=True, slots=True)
class Migration:
    """One forward schema migration."""

    version: int
    name: str
    statements: tuple[str, ...]


class SchemaVersionError(RuntimeError):
    """Raised when the ClickHouse schema version is unsupported."""


# Databases created before schema versioning existed may lack the columns that
# were added to schema.sql historically (the old "before v2" ALTER section).
LEGACY_UNVERSIONED_STATEMENTS: tuple[str, ...] = (
    "ALTER TABLE ha.statistics_meta ADD COLUMN IF NOT EXISTS mean_type UInt8 DEFAULT 1 AFTER has_sum",
    "ALTER TABLE ha.statistics_5m ADD COLUMN IF NOT EXISTS sin_state AggregateFunction(sum, Nullable(Float64)) AFTER sum_state",
    "ALTER TABLE ha.statistics_5m ADD COLUMN IF NOT EXISTS cos_state AggregateFunction(sum, Nullable(Float64)) AFTER sin_state",
    "ALTER TABLE ha.statistics ADD COLUMN IF NOT EXISTS sin_state AggregateFunction(sum, Nullable(Float64)) AFTER sum_state",
    "ALTER TABLE ha.statistics ADD COLUMN IF NOT EXISTS cos_state AggregateFunction(sum, Nullable(Float64)) AFTER sin_state",
    "ALTER TABLE ha.statistics_daily ADD COLUMN IF NOT EXISTS sin_state AggregateFunction(sum, Nullable(Float64)) AFTER sum_state",
    "ALTER TABLE ha.statistics_daily ADD COLUMN IF NOT EXISTS cos_state AggregateFunction(sum, Nullable(Float64)) AFTER sin_state",
)

# Forward migrations with version > 1, ordered by version. Statements use the
# ``ha.`` prefix and are rewritten to the configured database name. Add a new
# ``Migration`` here and bump SCHEMA_VERSION when the schema changes.
MIGRATIONS: tuple[Migration, ...] = ()


def render_schema(ddl: str, database: str) -> str:
    """Rewrite the canonical ``ha`` database name to ``database``."""
    if database == "ha":
        return ddl
    ddl = ddl.replace(
        "CREATE DATABASE IF NOT EXISTS ha;",
        f"CREATE DATABASE IF NOT EXISTS {database};",
    )
    ddl = re.sub(r"(?<![\w.])ha\.", f"{database}.", ddl)
    return ddl.replace("Merge(ha,", f"Merge({database},")


def pending_migrations(
    current_version: int, migrations: tuple[Migration, ...] | None = None
) -> list[Migration]:
    """Return migrations to apply after ``current_version`` in version order."""
    if migrations is None:
        migrations = MIGRATIONS
    if current_version > SCHEMA_VERSION:
        raise SchemaVersionError(
            f"ClickHouse schema v{current_version} is newer than this version "
            f"supports (v{SCHEMA_VERSION}); upgrade ha-clickhouse"
        )
    if current_version < 1:
        raise SchemaVersionError(f"invalid schema version v{current_version}; baseline is v1")
    selected = sorted(
        (
            migration
            for migration in migrations
            if current_version < migration.version <= SCHEMA_VERSION
        ),
        key=lambda migration: migration.version,
    )
    expected = current_version + 1
    for migration in selected:
        if migration.version < 2 or migration.version != expected:
            raise SchemaVersionError(
                f"schema migrations must be consecutive: expected v{expected}, "
                f"found v{migration.version}"
            )
        if not migration.name or not migration.statements:
            raise SchemaVersionError(f"schema migration v{migration.version} is incomplete")
        expected += 1
    if expected <= SCHEMA_VERSION:
        raise SchemaVersionError(
            f"schema migrations do not reach v{SCHEMA_VERSION} (missing v{expected})"
        )
    return selected
