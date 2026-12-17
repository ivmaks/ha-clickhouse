"""End-to-end smoke test against a real ClickHouse server.

Not part of the unit test run (it needs a live server and clickhouse-connect).
Use ``scripts/run_integration_test.sh``; it starts ClickHouse 25.8 in Podman,
installs the driver in a throwaway Python container and executes this file.

What it covers: DDL, materialized views, lagInFrame history reads, start-time
state injection, 5 minute/daily statistics reduction, imports, adjustments,
renames, TTL rewrite, dry-run and real partition drops.
"""

from __future__ import annotations

import sys
import types
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

# Home Assistant is not installed in the test container; the read path only
# needs State/Context to build objects, so provide the minimal stubs.
_ha = types.ModuleType("homeassistant")
_ha_core = types.ModuleType("homeassistant.core")


class _Context:
    def __init__(self, id=None, user_id=None, parent_id=None):
        self.id, self.user_id, self.parent_id = id, user_id, parent_id


class _State:
    def __init__(self, entity_id, state, attributes, *, last_changed, last_updated, context):
        self.entity_id = entity_id
        self.state = state
        self.attributes = attributes
        self.last_changed = last_changed
        self.last_updated = last_updated
        self.context = context


_ha_core.callback = lambda func: func
_ha_core.Context = _Context
_ha_core.State = _State
_ha.core = _ha_core
sys.modules.setdefault("homeassistant", _ha)
sys.modules.setdefault("homeassistant.core", _ha_core)

from custom_components.recorder_clickhouse import (  # noqa: E402
    history_api,
    purge_api,
    statistics_api,
)
from custom_components.recorder_clickhouse import migrations as migrations_module  # noqa: E402
from custom_components.recorder_clickhouse.client import ClickHouseStorage  # noqa: E402
from custom_components.recorder_clickhouse.const import RecorderConfig  # noqa: E402
from custom_components.recorder_clickhouse.downsample import run_downsample  # noqa: E402
from custom_components.recorder_clickhouse.migrations import SchemaVersionError  # noqa: E402
from custom_components.recorder_clickhouse.rows import (  # noqa: E402
    EVENT_COLUMNS,
    STATE_COLUMNS,
    EventRow,
    StateRow,
)
from custom_components.recorder_clickhouse.state_conv import to_state_num  # noqa: E402
from custom_components.recorder_clickhouse.statistics_job import (  # noqa: E402
    compute_bucket,
    rollup_day,
    rollup_hour,
)

# Must stay inside statistics_meta's 2-day backfill window, otherwise the
# metadata table stays empty and the statistics buckets are not generated.
T0 = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(hours=26)
ENERGY_ATTRS = (
    '{"state_class": "total_increasing", "unit_of_measurement": "kWh", "friendly_name": "Energy"}'
)


def state(entity: str, value: str, when: datetime, attrs: str = "{}") -> tuple:
    return StateRow(
        entity_id=entity,
        state=value,
        state_num=to_state_num(value),
        attributes=attrs,
        last_updated_ts=when,
        last_changed_ts=when,
        context_id="ctx",
    ).as_tuple()


def check_schema_versions(port: int) -> None:
    """Fresh install, legacy unversioned upgrade, forward migration and downgrade."""
    config = RecorderConfig(port=port, database="ha_schema")
    storage = ClickHouseStorage(config)
    storage.ensure_schema()
    version = storage.query("SELECT max(version) FROM ha_schema.schema_version")[0][0]
    assert int(version) == migrations_module.SCHEMA_VERSION, version
    engine = storage.query(
        "SELECT engine FROM system.tables WHERE database = 'ha_schema' AND name = 'states_5m'"
    )[0][0]
    assert engine == "ReplacingMergeTree", engine

    # Simulate a database created before schema versioning: no version table,
    # missing the columns that were added historically.
    storage.execute("DROP TABLE ha_schema.schema_version")
    for table, column in (
        ("statistics_meta", "mean_type"),
        ("statistics_5m", "sin_state"),
        ("statistics_5m", "cos_state"),
        ("statistics", "sin_state"),
        ("statistics", "cos_state"),
        ("statistics_daily", "sin_state"),
        ("statistics_daily", "cos_state"),
    ):
        storage.execute(f"ALTER TABLE ha_schema.{table} DROP COLUMN IF EXISTS {column}")
    upgraded = ClickHouseStorage(config)
    upgraded.ensure_schema()
    version = upgraded.query("SELECT max(version) FROM ha_schema.schema_version")[0][0]
    assert int(version) == migrations_module.SCHEMA_VERSION, version
    columns = {
        row[0]
        for row in upgraded.query("SELECT name FROM system.columns WHERE database = 'ha_schema'")
    }
    for column in ("mean_type", "sin_state", "cos_state"):
        assert column in columns, columns

    # Forward migration: pretend a newer release adds a column, then upgrade.
    next_version = migrations_module.SCHEMA_VERSION + 1
    test_migration = migrations_module.Migration(
        version=next_version,
        name="test-add-column",
        statements=(
            "ALTER TABLE ha.states ADD COLUMN IF NOT EXISTS test_migration_col UInt8 DEFAULT 0",
        ),
    )
    old_version = migrations_module.SCHEMA_VERSION
    old_migrations = migrations_module.MIGRATIONS
    try:
        migrations_module.SCHEMA_VERSION = next_version
        migrations_module.MIGRATIONS = (*old_migrations, test_migration)
        forward = ClickHouseStorage(config)
        forward.ensure_schema()
        version = forward.query("SELECT max(version) FROM ha_schema.schema_version")[0][0]
        assert int(version) == next_version, version
        state_columns = {
            row[0]
            for row in forward.query(
                "SELECT name FROM system.columns WHERE database = 'ha_schema' AND table = 'states'"
            )
        }
        assert "test_migration_col" in state_columns, state_columns
    finally:
        migrations_module.SCHEMA_VERSION = old_version
        migrations_module.MIGRATIONS = old_migrations

    # Downgrade protection: the database is now at v(next), code only knows v1.
    rejected = ClickHouseStorage(config)
    try:
        rejected.ensure_schema()
    except SchemaVersionError as err:
        assert "newer than this version" in str(err), err
    else:
        raise AssertionError("expected SchemaVersionError for newer schema")


def check_states_5m_v2_migration(port: int) -> None:
    """A v1 MergeTree states_5m with duplicates becomes deduplicated ReplacingMergeTree."""
    db = "ha_schema_v1"
    config = RecorderConfig(port=port, database=db)
    storage = ClickHouseStorage(config)
    storage.execute(f"DROP DATABASE IF EXISTS {db}")
    storage.execute(f"CREATE DATABASE {db}")
    storage.execute(
        f"""CREATE TABLE {db}.schema_version
        (
            version    UInt32,
            applied_at DateTime64(3, 'UTC') DEFAULT now64(3),
            name       String DEFAULT ''
        )
        ENGINE = ReplacingMergeTree(applied_at)
        ORDER BY version"""
    )
    storage.execute(
        f"""CREATE TABLE {db}.states_5m
        (
            entity_id         LowCardinality(String),
            state             String                          CODEC(ZSTD(3)),
            state_num         Nullable(Float64),
            attributes        String                          CODEC(ZSTD(3)),
            last_updated_ts   DateTime64(3, 'UTC'),
            last_changed_ts   Nullable(DateTime64(3, 'UTC')),
            context_id        String                          CODEC(ZSTD(3)),
            context_user_id   Nullable(String)                CODEC(ZSTD(3)),
            context_parent_id Nullable(String)                CODEC(ZSTD(3)),
            origin_idx        UInt8 DEFAULT 0
        )
        ENGINE = MergeTree
        PARTITION BY toYYYYMM(last_updated_ts)
        ORDER BY (entity_id, last_updated_ts)"""
    )
    storage.execute(f"INSERT INTO {db}.schema_version (version, name) VALUES (1, 'baseline')")
    # Leftover from an interrupted copy must be cleaned up by the migration.
    storage.execute(f"CREATE TABLE {db}.states_5m_migrating (x UInt8) ENGINE = Memory")
    rows = [
        state("sensor.temp", "21", T0 + timedelta(minutes=1)),
        state("sensor.temp", "21", T0 + timedelta(minutes=1)),
        state("sensor.temp", "22", T0 + timedelta(minutes=4)),
        state("sensor.temp", "23", T0 + timedelta(minutes=30)),
    ]
    storage.insert(f"{db}.states_5m", STATE_COLUMNS, rows)
    assert storage.query(f"SELECT count() FROM {db}.states_5m")[0][0] == 4

    migrated = ClickHouseStorage(config)
    migrated.ensure_schema()
    assert (
        migrated.query(
            f"SELECT engine FROM system.tables WHERE database = '{db}' AND name = 'states_5m'"
        )[0][0]
        == "ReplacingMergeTree"
    )
    assert migrated.query(f"SELECT count() FROM {db}.states_5m")[0][0] == 2
    states = [
        row[0]
        for row in migrated.query(f"SELECT state FROM {db}.states_5m ORDER BY last_updated_ts")
    ]
    assert states == ["22", "23"], states
    assert (
        migrated.query(
            f"SELECT count() FROM system.tables WHERE database = '{db}' "
            "AND name = 'states_5m_migrating'"
        )[0][0]
        == 0
    )
    assert (
        int(migrated.query(f"SELECT max(version) FROM {db}.schema_version")[0][0])
        == migrations_module.SCHEMA_VERSION
    )


def run(port: int) -> None:
    check_schema_versions(port)
    check_states_5m_v2_migration(port)
    config = RecorderConfig(port=port, database="ha")
    storage = ClickHouseStorage(config)
    storage.ensure_schema()
    hass = SimpleNamespace(data={"recorder_clickhouse_storage": storage})

    tables = {row[0] for row in storage.query("SHOW TABLES FROM ha")}
    assert "statistics_5m" in tables, tables

    indexes = [
        row[0]
        for row in storage.query(
            "SELECT name FROM system.data_skipping_indices WHERE database = 'ha' ORDER BY name"
        )
    ]
    assert indexes == ["idx_import_end"], indexes

    storage.insert(
        config.states_table,
        STATE_COLUMNS,
        [
            state("sensor.energy", "100", T0, ENERGY_ATTRS),
            state("sensor.energy", "101.5", T0 + timedelta(minutes=30), ENERGY_ATTRS),
            state("sensor.energy", "103", T0 + timedelta(hours=2), ENERGY_ATTRS),
            state("sensor.energy", "104", T0 + timedelta(hours=26), ENERGY_ATTRS),
            state("binary_sensor.door", "on", T0),
            state("binary_sensor.door", "off", T0 + timedelta(minutes=5)),
            state(
                "sensor.wind",
                "350",
                T0 + timedelta(minutes=1),
                '{"state_class": "measurement_angle", "unit_of_measurement": "°"}',
            ),
            state(
                "sensor.wind",
                "10",
                T0 + timedelta(minutes=2),
                '{"state_class": "measurement_angle", "unit_of_measurement": "°"}',
            ),
        ],
    )
    storage.insert(
        config.events_table,
        EVENT_COLUMNS,
        [
            EventRow(
                event_type="call_service",
                event_data='{"domain": "light", "service": "turn_on"}',
                time_fired_ts=T0 + timedelta(minutes=1),
                context_id="ctx",
            ).as_tuple()
        ],
    )

    # metadata must exist before the statistics job (entity filter by state_class)
    statistics_api.backfill_statistics_meta(hass)

    # statistics job: step-function 5m buckets, then hourly/daily rollups
    buckets = [
        row[0]
        for row in storage.query(
            f"SELECT DISTINCT toStartOfFiveMinute(last_updated_ts) FROM {config.states_table}"
        )
    ]
    for bucket in buckets:
        compute_bucket(storage, bucket)
    for hour in {b.replace(minute=0, second=0) for b in buckets}:
        rollup_hour(storage, hour)
    for day in {b.replace(hour=0, minute=0, second=0) for b in buckets}:
        rollup_day(storage, day)
    cnt5 = storage.query(f"SELECT count() FROM {config.statistics_5m_table}")[0][0]
    cnt1h = storage.query(f"SELECT count() FROM {config.statistics_table}")[0][0]
    assert cnt5 == 7, cnt5
    assert cnt1h == 4, cnt1h
    meta = statistics_api.list_statistic_ids(hass)
    energy = next(item for item in meta if item["statistic_id"] == "sensor.energy")
    assert energy["has_sum"] is True, energy
    assert energy["statistics_unit_of_measurement"] == "kWh", energy

    # history: lagInFrame + start time state + minimal_response
    history = history_api.get_significant_states(
        hass,
        T0 + timedelta(hours=1),
        T0 + timedelta(hours=3),
        ["sensor.energy"],
        include_start_time_state=True,
        minimal_response=True,
        no_attributes=True,
        compressed_state_format=True,
    )["sensor.energy"]
    assert history[0]["s"] == "101.5", history
    assert history[-1]["s"] == "103", history
    assert "a" not in history[0], history

    # hourly statistics: MV aggregation states + cumulative sum
    hourly = statistics_api.statistics_during_period(
        hass,
        T0,
        T0 + timedelta(hours=3),
        {"sensor.energy"},
        "hour",
        None,
        {"sum", "state", "change", "min", "max", "mean"},
    )["sensor.energy"]
    assert len(hourly) == 2, hourly  # 10:00 has no samples
    assert hourly[0]["change"] == 1.5 and hourly[0]["sum"] == 1.5, hourly
    assert hourly[1]["change"] == 1.5 and hourly[1]["sum"] == 3.0, hourly
    assert hourly[1]["state"] == 103.0, hourly

    # 5 minute statistics are recomputed from raw states
    five_minute = statistics_api.statistics_during_period(
        hass, T0, T0 + timedelta(hours=1), {"sensor.energy"}, "5minute", None, {"state"}
    )["sensor.energy"]
    assert len(five_minute) == 3, five_minute

    # daily rollup
    daily = statistics_api.statistics_during_period(
        hass,
        T0,
        T0 + timedelta(days=2),
        {"sensor.energy"},
        "day",
        None,
        {"sum", "change"},
    )["sensor.energy"]
    assert [row["change"] for row in daily] == [3.0, 1.0], daily

    # last states, events, logbook union
    assert len(history_api.get_last_state_changes(hass, 2, "sensor.energy")["sensor.energy"]) == 2
    assert (
        history_api.get_events(hass, T0, T0 + timedelta(hours=1))[0]["event_type"] == "call_service"
    )
    assert history_api.get_logbook_entries(hass, T0, T0 + timedelta(hours=1), ["sensor.energy"])

    # last statistics + single point reduction
    last_stats = statistics_api.get_last_statistics(
        hass, 2, "sensor.energy", True, {"sum", "state"}
    )["sensor.energy"]
    assert len(last_stats) == 2, last_stats
    assert last_stats[-1]["state"] == 104.0, last_stats
    assert last_stats[-1]["sum"] == 4.0, last_stats
    single = statistics_api.statistic_during_period(
        hass,
        T0,
        T0 + timedelta(hours=3),
        "sensor.energy",
        {"min", "max", "mean", "change"},
        None,
    )
    assert single["max"] == 103.0 and single["change"] == 3.0, single

    # imported statistics
    statistics_api.import_statistics(
        hass,
        {
            "statistic_id": "external:water",
            "source": "external",
            "unit_of_measurement": "m³",
            "has_mean": False,
            "has_sum": True,
            "name": "Water",
        },
        [{"start": T0, "end": T0 + timedelta(hours=1), "sum": 12.0, "state": 12.0}],
    )
    imported = statistics_api.statistics_during_period(
        hass, T0, T0 + timedelta(hours=1), {"external:water"}, "hour", None, {"sum"}
    )["external:water"]
    assert imported[0]["sum"] == 12.0, imported

    # UI sum adjustment shifts the cumulative sum from its start
    instance = SimpleNamespace(storage=storage)
    statistics_api.adjust_statistics(instance, "sensor.energy", T0, 100.0, "kWh")
    adjusted = statistics_api.statistics_during_period(
        hass, T0, T0 + timedelta(hours=3), {"sensor.energy"}, "hour", None, {"sum"}
    )["sensor.energy"]
    assert adjusted[0]["sum"] == 101.5 and adjusted[1]["sum"] == 103.0, adjusted

    # rename (key columns are immutable -> copy + delete)
    statistics_api.update_statistics_metadata(
        instance, "external:water", new_statistic_id="external:water_renamed"
    )
    renamed = statistics_api.statistics_during_period(
        hass,
        T0,
        T0 + timedelta(hours=1),
        {"external:water_renamed"},
        "hour",
        None,
        {"sum"},
    )["external:water_renamed"]
    assert renamed[0]["sum"] == 12.0, renamed

    # downsampling: raw older than "now" is aggregated into states_5m and dropped,
    # while history keeps reading it through the states_all merge table
    downsample_now = T0 + timedelta(days=3)
    result = run_downsample(storage, after_days=0, now=downsample_now)
    assert result["inserted"] > 0, result
    assert storage.query(f"SELECT count() FROM {config.states_table}")[0][0] == 0
    count_5m = storage.query(f"SELECT count() FROM {config.states_5m_table}")[0][0]
    assert count_5m > 0, count_5m
    repeat = run_downsample(storage, after_days=0, now=downsample_now)
    assert repeat["inserted"] == 0, repeat
    assert storage.query(f"SELECT count() FROM {config.states_5m_table}")[0][0] == count_5m
    watermark = storage.query(
        f"SELECT max(bucket) FROM {config.database}.statistics_watermark WHERE name = 'states_5m'"
    )[0][0]
    if watermark.tzinfo is None:
        watermark = watermark.replace(tzinfo=UTC)
    assert watermark == downsample_now, (watermark, downsample_now)
    history_after = history_api.get_significant_states(
        hass,
        T0,
        T0 + timedelta(hours=3),
        ["sensor.energy"],
        include_start_time_state=False,
        compressed_state_format=True,
    )
    assert history_after.get("sensor.energy"), history_after

    # retention + cleanup + real partition drop
    purge_api.apply_retention(storage, keep_days=30, statistics_years=10)
    statistics_api.delete_statistics_range(storage, ["sensor.energy"])
    remaining = storage.query(
        f"SELECT count() FROM {config.statistics_table} WHERE entity_id = 'sensor.energy'"
    )
    assert remaining[0][0] == 0, remaining

    purge_api.drop_old_partitions(storage, table="states", cutoff=datetime(2027, 1, 1, tzinfo=UTC))
    assert storage.query(f"SELECT count() FROM {config.states_table}")[0][0] == 0

    print("INTEGRATION OK")


if __name__ == "__main__":
    run(int(sys.argv[1]) if len(sys.argv) > 1 else 18123)
