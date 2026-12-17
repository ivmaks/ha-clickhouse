#!/usr/bin/env python3
"""End-to-end migration test: SQLite -> ClickHouse via import_ha_sqlite.py.

Started by ``scripts/run_migration_sqlite_test.sh``; the SQLite fixture is
created in the throwaway Python container and fed to the importer CLI.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
IMPORTER = ROOT / "scripts" / "import_ha_sqlite.py"

from import_ha_mysql import ClickHouse  # noqa: E402

failures: list[str] = []


def check(name: str, condition: bool, detail: str = "") -> bool:
    if condition:
        print(f"ok   {name}" + (f": {detail}" if detail else ""), flush=True)
    else:
        failures.append(name)
        print(f"FAIL {name}: {detail}", flush=True)
    return condition


def parse_json(stdout: str) -> dict[str, Any]:
    match = re.search(r"(\{.*\})\s*$", stdout, re.S)
    if not match:
        raise AssertionError(f"no JSON object in output:\n{stdout}")
    return json.loads(match.group(1))


def scalar(ch: ClickHouse, sql: str) -> str:
    return ch.scalar(sql).strip()


def count(ch: ClickHouse, table: str) -> int:
    return int(float(scalar(ch, f"SELECT count() FROM {ch.database}.{table}")))


class SqliteMigration:
    def __init__(self, args: argparse.Namespace, db_path: Path) -> None:
        self.args = args
        self.db_path = db_path

    def command(self, database: str, extra: list[str]) -> list[str]:
        return [
            sys.executable,
            str(IMPORTER),
            "--sqlite-path",
            str(self.db_path),
            "--ch-url",
            self.args.ch_url,
            "--database",
            database,
            *extra,
        ]

    def run(
        self, database: str, extra: list[str], expect: int = 0
    ) -> subprocess.CompletedProcess[str]:
        command = self.command(database, extra)
        proc = subprocess.run(
            command,
            cwd=ROOT,
            text=True,
            capture_output=True,
            timeout=300,
        )
        if proc.returncode != expect:
            check(
                "importer exit code",
                False,
                f"expected {expect}, got {proc.returncode}\n"
                f"cmd: {' '.join(command)}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
            )
        return proc

    def source(self) -> str:
        return "sqlite:" + str(self.db_path.resolve())


def create_fixture(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE states_meta (
            metadata_id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_id TEXT
        );
        CREATE TABLE state_attributes (
            attributes_id INTEGER PRIMARY KEY AUTOINCREMENT,
            shared_attrs TEXT
        );
        CREATE TABLE event_types (
            event_type_id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT
        );
        CREATE TABLE event_data (
            data_id INTEGER PRIMARY KEY AUTOINCREMENT,
            shared_data TEXT
        );
        CREATE TABLE states (
            state_id INTEGER PRIMARY KEY AUTOINCREMENT,
            entity_id TEXT,
            state TEXT,
            attributes TEXT,
            event_id INTEGER,
            last_changed TEXT,
            last_changed_ts REAL,
            last_reported_ts REAL,
            last_updated TEXT,
            last_updated_ts REAL,
            old_state_id INTEGER,
            attributes_id INTEGER,
            context_id TEXT,
            context_user_id TEXT,
            context_parent_id TEXT,
            origin_idx INTEGER,
            context_id_bin BLOB,
            context_user_id_bin BLOB,
            context_parent_id_bin BLOB,
            metadata_id INTEGER
        );
        CREATE TABLE events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            event_type TEXT,
            event_data TEXT,
            origin TEXT,
            origin_idx INTEGER,
            time_fired TEXT,
            time_fired_ts REAL,
            context_id TEXT,
            context_user_id TEXT,
            context_parent_id TEXT,
            data_id INTEGER,
            event_type_id INTEGER,
            context_id_bin BLOB,
            context_user_id_bin BLOB,
            context_parent_id_bin BLOB
        );
        CREATE TABLE statistics_meta (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            statistic_id TEXT,
            source TEXT,
            unit_of_measurement TEXT,
            unit_class TEXT,
            has_mean INTEGER,
            has_sum INTEGER,
            name TEXT,
            mean_type INTEGER NOT NULL DEFAULT 1
        );
        CREATE TABLE statistics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created TEXT,
            created_ts REAL,
            metadata_id INTEGER,
            start TEXT,
            start_ts REAL,
            mean REAL,
            min REAL,
            max REAL,
            last_reset TEXT,
            last_reset_ts REAL,
            state REAL,
            "sum" REAL,
            mean_weight REAL
        );
        CREATE TABLE statistics_short_term (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            created TEXT,
            created_ts REAL,
            metadata_id INTEGER,
            start TEXT,
            start_ts REAL,
            mean REAL,
            min REAL,
            max REAL,
            last_reset TEXT,
            last_reset_ts REAL,
            state REAL,
            "sum" REAL,
            mean_weight REAL
        );
        """
    )
    conn.executemany(
        "INSERT INTO states_meta (metadata_id, entity_id) VALUES (?, ?)",
        [(1, "sensor.temp"), (2, "binary_sensor.door")],
    )
    conn.executemany(
        "INSERT INTO state_attributes (attributes_id, shared_attrs) VALUES (?, ?)",
        [(1, '{"unit_of_measurement":"C"}'), (2, "{}")],
    )
    blobs = [bytes([i]) * 16 for i in range(1, 8)]
    conn.executemany(
        "INSERT INTO states (state_id, metadata_id, state, attributes_id, attributes, "
        "last_updated_ts, last_changed_ts, context_id_bin, context_user_id_bin, "
        "context_parent_id_bin, origin_idx) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (1, 1, "21.5", 1, None, 1797500000.0, None, blobs[0], None, None, 0),
            (2, 1, "22.0", 1, None, 1797500100.0, None, blobs[1], None, None, 0),
            (3, 1, "22.5", 1, None, 1797500300.0, 1797500100.0, blobs[2], None, None, 0),
            (4, 2, "on", None, '{"legacy":"door"}', 1797500400.0, None, blobs[3], None, None, 0),
        ],
    )
    conn.executemany(
        "INSERT INTO event_types (event_type_id, event_type) VALUES (?, ?)",
        [(1, "call_service"), (2, "state_changed"), (3, "custom_event")],
    )
    conn.executemany(
        "INSERT INTO event_data (data_id, shared_data) VALUES (?, ?)",
        [(1, '{"domain":"light","service":"turn_on"}'), (2, "{}")],
    )
    conn.executemany(
        "INSERT INTO events (event_id, event_type_id, data_id, time_fired_ts, "
        "context_id_bin, context_user_id_bin, context_parent_id_bin, origin_idx) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        [
            (1, 1, 1, 1797500050.0, blobs[4], None, None, 0),
            (2, 2, None, 1797500060.0, blobs[5], None, None, 0),
            (3, 3, 2, 1797500350.0, blobs[6], None, None, 1),
        ],
    )
    conn.execute(
        "INSERT INTO statistics_meta (id, statistic_id, source, unit_of_measurement, "
        "unit_class, has_mean, has_sum, name) VALUES (1, 'sensor.temp', "
        "'recorder', 'C', NULL, 1, 0, 'Temp')"
    )
    conn.executemany(
        "INSERT INTO statistics (metadata_id, start_ts, mean, min, max, state, "
        '"sum", last_reset_ts, mean_weight) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
        [
            (1, 1797498000.0, 21.0, 20.0, 22.0, 21.5, None, None, 1.0),
            (1, 1797501600.0, 22.0, 21.0, 23.0, 22.0, None, None, 1.0),
        ],
    )
    conn.executemany(
        "INSERT INTO statistics_short_term (metadata_id, start_ts, mean, min, max, "
        'state, "sum", last_reset_ts, mean_weight) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)',
        [
            (1, 1797499800.0, 21.2, 21.0, 21.5, 21.3, None, None, 1.0),
            (1, 1797500100.0, 21.8, 21.5, 22.0, 21.9, None, None, 1.0),
        ],
    )
    conn.commit()
    conn.close()


def test_dry_run_fresh(mig: SqliteMigration, ch_url: str) -> None:
    proc = mig.run("hsql_dry", ["--dry-run", "--import-ha-statistics", "--chunk-size", "1"])
    report = parse_json(proc.stdout)
    check("dry-run fresh: exit 0", proc.returncode == 0, proc.stderr.strip())
    check("dry-run fresh: mode", report.get("mode") == "dry-run")
    check("dry-run fresh: no errors", report.get("errors") == [], str(report.get("errors")))
    check(
        "dry-run fresh: database untouched",
        report.get("target", {}).get("database_exists") is False
        and scalar(
            ClickHouse(ch_url, "system"),
            "SELECT count() FROM system.databases WHERE name = 'hsql_dry'",
        )
        == "0",
    )
    source = report.get("source_counts", {})
    check(
        "dry-run fresh: states count",
        source.get("states", {}).get("rows") == 4,
        str(source.get("states")),
    )
    check(
        "dry-run fresh: events count",
        source.get("events", {}).get("rows") == 2,
        str(source.get("events")),
    )
    check("dry-run fresh: states_meta", source.get("states_meta", {}).get("rows") == 2)
    check("dry-run fresh: statistics_meta", source.get("statistics_meta", {}).get("rows") == 1)
    check("dry-run fresh: statistics", source.get("statistics", {}).get("rows") == 2)
    check(
        "dry-run fresh: statistics_short_term",
        source.get("statistics_short_term", {}).get("rows") == 2,
    )


def test_full_import_and_replay(mig: SqliteMigration, ch_url: str) -> None:
    database = "hsql"
    full_args = ["--chunk-size", "1", "--import-ha-statistics"]
    proc = mig.run(database, full_args)
    if proc.returncode != 0:
        return
    summary = parse_json(proc.stdout)
    tables = summary.get("tables", {})
    check("import: states", tables.get("states") == 4, str(tables))
    check("import: events", tables.get("events") == 2, str(tables))
    check("import: statistics_meta", tables.get("statistics_meta") == 1, str(tables))
    check("import: statistics", tables.get("statistics") == 2, str(tables))
    check("import: statistics_5m", tables.get("statistics_5m") == 2, str(tables))
    daily = summary.get("phases", {}).get("daily", {})
    check(
        "import: daily rollup summary",
        daily.get("days_rolled_up") == daily.get("days_total") and daily.get("days_total", 0) >= 1,
        str(daily),
    )
    ch = ClickHouse(ch_url, database)
    check(
        "import: state rows per entity",
        scalar(ch, "SELECT count() FROM hsql.states WHERE entity_id = 'sensor.temp'") == "3"
        and scalar(ch, "SELECT count() FROM hsql.states WHERE entity_id = 'binary_sensor.door'")
        == "1",
    )
    check(
        "import: numeric state",
        scalar(
            ch,
            "SELECT state_num FROM hsql.states WHERE entity_id = 'sensor.temp' "
            "ORDER BY last_updated_ts LIMIT 1",
        )
        == "21.5",
    )
    check(
        "import: shared attributes",
        scalar(
            ch,
            "SELECT attributes FROM hsql.states WHERE entity_id = 'sensor.temp' "
            "ORDER BY last_updated_ts LIMIT 1",
        )
        == '{"unit_of_measurement":"C"}',
    )
    check(
        "import: legacy attributes fallback",
        scalar(
            ch,
            "SELECT attributes FROM hsql.states WHERE entity_id = 'binary_sensor.door' "
            "ORDER BY last_updated_ts LIMIT 1",
        )
        == '{"legacy":"door"}',
    )
    check(
        "import: delta-encoded last_changed_ts",
        scalar(ch, "SELECT count() FROM hsql.states WHERE last_changed_ts IS NULL") == "3",
    )
    check(
        "import: state_changed excluded",
        scalar(ch, "SELECT count() FROM hsql.events WHERE event_type = 'state_changed'") == "0",
    )
    check(
        "import: custom event origin_idx",
        scalar(
            ch,
            "SELECT count() FROM hsql.events WHERE event_type = 'custom_event' AND origin_idx = 1",
        )
        == "1",
    )
    check(
        "import: call_service data",
        scalar(
            ch,
            "SELECT event_data FROM hsql.events WHERE event_type = 'call_service' LIMIT 1",
        )
        == '{"domain":"light","service":"turn_on"}',
    )
    check(
        "import: statistics buckets",
        scalar(
            ch,
            "SELECT count() FROM hsql.statistics WHERE entity_id = 'sensor.temp'",
        )
        == "2"
        and scalar(
            ch,
            "SELECT count() FROM hsql.statistics_5m WHERE entity_id = 'sensor.temp'",
        )
        == "2",
    )
    phases = summary.get("phases", {})
    check(
        "import: checkpoint phases",
        {
            row[0]
            for row in ch.query(
                "SELECT DISTINCT phase FROM hsql.import_checkpoint WHERE source = {source:String}",
                {"source": mig.source()},
            )
        }
        >= {
            "meta",
            "statistics_meta",
            "states",
            "events",
            "statistics",
            "statistics_5m",
        },
        str(phases),
    )
    check(
        "import: dedup window enabled",
        "non_replicated_deduplication_window = 10000"
        in ch.execute("SHOW CREATE TABLE hsql.states"),
    )

    ch.execute(
        "ALTER TABLE hsql.import_checkpoint DELETE "
        "WHERE source = {source:String} AND phase = 'states'",
        {"source": mig.source()},
        settings={"mutations_sync": 2},
    )
    ch.execute(
        "INSERT INTO hsql.import_checkpoint (source, phase, last_id, value) "
        "VALUES ({source:String}, 'states', 2, '')",
        {"source": mig.source()},
    )
    proc = mig.run(database, ["--resume", *full_args])
    if proc.returncode != 0:
        return
    replay = parse_json(proc.stdout)
    replay_phases = replay.get("phases", {})
    check(
        "resume replay: states chunks reran",
        replay_phases.get("states", {}).get("chunks_run") == 2,
        str(replay_phases.get("states")),
    )
    check(
        "resume replay: no duplicates",
        count(ch, "states") == 4
        and scalar(ch, "SELECT count() FROM hsql.states WHERE entity_id = 'sensor.temp'") == "3",
    )
    check(
        "resume replay: completed phases skipped",
        replay_phases.get("statistics_meta", {}).get("skipped") is True
        and replay_phases.get("statistics", {}).get("skipped") is True
        and replay_phases.get("statistics_5m", {}).get("skipped") is True
        and replay_phases.get("events", {}).get("chunks_run") == 0,
    )
    proc = mig.run(database, ["--resume", *full_args])
    if proc.returncode == 0:
        noop = parse_json(proc.stdout)
        check(
            "resume no-op",
            noop.get("phases", {}).get("states", {}).get("chunks_run") == 0
            and noop.get("phases", {}).get("states", {}).get("rows_added") == 0,
            str(noop.get("phases", {}).get("states")),
        )
    proc = mig.run(database, full_args, expect=2)
    check(
        "rerun without --resume refused",
        "import checkpoint" in proc.stderr and count(ch, "states") == 4,
        proc.stderr.strip(),
    )


def test_rollup_only(mig: SqliteMigration, ch_url: str) -> None:
    database = "hsql"
    ch = ClickHouse(ch_url, database)
    ch.execute(f"TRUNCATE TABLE {database}.statistics_daily")
    check("rollup-only: daily cleared", count(ch, "statistics_daily") == 0)
    proc = mig.run(database, ["--rollup-only", "--dry-run"])
    if proc.returncode == 0:
        plan = parse_json(proc.stdout)
        check(
            "rollup-only dry-run plan",
            plan.get("mode") == "rollup-only"
            and plan.get("days_missing") == plan.get("days_total")
            and plan.get("days_rolled_up") == 0
            and count(ch, "statistics_daily") == 0,
            json.dumps(plan),
        )
    proc = mig.run(database, ["--rollup-only"])
    if proc.returncode == 0:
        summary = parse_json(proc.stdout)
        check(
            "rollup-only restores daily",
            summary.get("days_rolled_up") == summary.get("days_total")
            and summary.get("days_total", 0) >= 1
            and count(ch, "statistics_daily") > 0,
            json.dumps(summary),
        )
    proc = mig.run(database, ["--rollup-only"])
    if proc.returncode == 0:
        summary = parse_json(proc.stdout)
        check(
            "rollup-only is idempotent",
            summary.get("days_rolled_up") == 0 and summary.get("days_missing") == 0,
            json.dumps(summary),
        )


def test_overlap_cutoffs(mig: SqliteMigration, ch_url: str) -> None:
    database = "hsql_overlap"
    proc = mig.run(database, ["--schema-only"])
    if proc.returncode != 0:
        return
    ch = ClickHouse(ch_url, database)
    ch.execute(
        f"INSERT INTO {database}.states "
        "(entity_id, state, state_num, attributes, last_updated_ts, "
        "last_changed_ts, context_id, context_user_id, context_parent_id, origin_idx) "
        "VALUES ('sensor.temp', '99.0', 99.0, '{}', "
        "toDateTime64(1797500200, 3, 'UTC'), NULL, '', NULL, NULL, 0)"
    )
    ch.execute(
        f"INSERT INTO {database}.events "
        "(event_type, event_data, time_fired_ts, origin_idx, context_id, "
        "context_user_id, context_parent_id) "
        "VALUES ('existing_live_event', '{}', toDateTime64(1797500200, 3, 'UTC'), "
        "0, '', NULL, NULL)"
    )
    proc = mig.run(database, ["--dry-run", "--import-ha-statistics"], expect=1)
    report = parse_json(proc.stdout)
    check(
        "overlap: dry-run flags non-empty target",
        bool(report.get("errors"))
        and any("already contains" in error for error in report.get("errors", [])),
        str(report.get("errors")),
    )
    proc = mig.run(database, ["--import-ha-statistics"], expect=2)
    check(
        "overlap: real import without cutoffs refused",
        "already contains" in proc.stderr and count(ch, "states") == 1 and count(ch, "events") == 1,
        proc.stderr.strip(),
    )
    cutoff_args = [
        "--states-before",
        "1797500200",
        "--events-before",
        "1797500200",
        "--statistics-before",
        "1797500000",
        "--chunk-size",
        "1",
        "--import-ha-statistics",
    ]
    proc = mig.run(database, ["--dry-run", *cutoff_args])
    if proc.returncode == 0:
        report = parse_json(proc.stdout)
        source = report.get("source_counts", {})
        check(
            "overlap dry-run: filtered source counts",
            source.get("states", {}).get("rows") == 2
            and source.get("events", {}).get("rows") == 1
            and source.get("statistics", {}).get("rows") == 1
            and source.get("statistics_short_term", {}).get("rows") == 1,
            json.dumps(source),
        )
    proc = mig.run(database, cutoff_args)
    if proc.returncode == 0:
        summary = parse_json(proc.stdout)
        phases = summary.get("phases", {})
        check(
            "overlap import: only rows before cutoff added",
            count(ch, "states") == 3
            and count(ch, "events") == 2
            and scalar(ch, "SELECT count() FROM hsql_overlap.states WHERE state = '99.0'") == "1"
            and scalar(
                ch,
                "SELECT count() FROM hsql_overlap.states "
                "WHERE last_updated_ts >= toDateTime64(1797500300, 3, 'UTC')",
            )
            == "0"
            and phases.get("states", {}).get("rows_added") == 2
            and phases.get("events", {}).get("rows_added") == 1
            and count(ch, "statistics") == 1
            and count(ch, "statistics_5m") == 1,
            json.dumps({"tables": summary.get("tables"), "phases": phases}),
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ch-url", default="http://clickhouse:8123")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="ha-sqlite-mig-") as tmp:
        db_path = Path(tmp) / "home-assistant_v2.db"
        create_fixture(db_path)
        mig = SqliteMigration(args, db_path)
        test_dry_run_fresh(mig, args.ch_url)
        test_full_import_and_replay(mig, args.ch_url)
        test_rollup_only(mig, args.ch_url)
        test_overlap_cutoffs(mig, args.ch_url)

    if failures:
        print(f"\n{len(failures)} SQLite migration checks failed:", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1
    print("SQLITE MIGRATION OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
