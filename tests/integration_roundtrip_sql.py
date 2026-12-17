#!/usr/bin/env python3
"""Round-trip test for SQL reverse exports: source DB -> ClickHouse -> source DB.

Run in two phases from ``scripts/run_migration_test.sh`` (MySQL) and
``scripts/run_migration_postgres_test.sh`` (PostgreSQL):

* ``prepare`` imports the source fixture into ClickHouse and exports a stock-HA
  SQL dump (including dry-run and overwrite protection checks);
* after the shell loads the dump into a fresh target database, ``verify``
  compares counts, timestamp bounds, normalized states/events and statistics
  between the source and exported databases.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts"))

from import_ha_mysql import ClickHouse  # noqa: E402

failure_count = 0


def check(name: str, condition: bool, detail: str = "") -> bool:
    global failure_count
    if condition:
        print(f"ok   {name}" + (f": {detail}" if detail else ""), flush=True)
    else:
        failure_count += 1
        print(f"FAIL {name}: {detail}", flush=True)
    return condition


def parse_json(stdout: str) -> dict[str, Any]:
    match = re.search(r"(\{.*\})\s*$", stdout, re.S)
    if not match:
        raise AssertionError(f"no JSON object in output:\n{stdout}")
    return json.loads(match.group(1))


def run(command: list[str], *, expect: int = 0) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(command, cwd=ROOT, text=True, capture_output=True, timeout=300)
    if proc.returncode != expect:
        check(
            "command exit code",
            False,
            f"expected {expect}, got {proc.returncode}: {' '.join(command)}\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )
    return proc


def quote_ident(name: str, target: str) -> str:
    return f"`{name}`" if target == "mysql" else f'"{name}"'


def normalize(value: Any) -> Any:
    if isinstance(value, memoryview):
        return bytes(value).hex()
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).hex()
    if isinstance(value, float):
        return round(value, 6)
    return value


def normalize_row(row: tuple[Any, ...]) -> tuple[Any, ...]:
    return tuple(normalize(value) for value in row)


def connect_db(args: argparse.Namespace, database: str):  # noqa: ANN201
    if args.target == "mysql":
        import pymysql  # noqa: PLC0415

        return pymysql.connect(
            host=args.source_host,
            port=args.source_port,
            user=args.source_user,
            password=args.source_password,
            database=database,
            charset="utf8mb4",
        )
    import psycopg2  # noqa: PLC0415

    return psycopg2.connect(
        host=args.source_host,
        port=args.source_port,
        user=args.source_user,
        password=args.source_password,
        dbname=database,
    )


def db_rows(conn: Any, sql: str) -> list[tuple[Any, ...]]:
    cursor = conn.cursor()
    try:
        cursor.execute(sql)
        return [normalize_row(tuple(row)) for row in cursor.fetchall()]
    finally:
        cursor.close()


def db_scalar(conn: Any, sql: str) -> Any:
    rows = db_rows(conn, sql)
    return rows[0][0] if rows else None


def hex_bin(column: str, target: str) -> str:
    if target == "mysql":
        return f"HEX({column})"
    return f"encode({column}, 'hex')"


def prepare(args: argparse.Namespace) -> int:
    importer = (
        ROOT
        / "scripts"
        / ("import_ha_mysql.py" if args.target == "mysql" else "import_ha_postgres.py")
    )
    if args.target == "mysql":
        source_flags = [
            "--mysql-host",
            args.source_host,
            "--mysql-port",
            str(args.source_port),
            "--mysql-user",
            args.source_user,
            "--mysql-password",
            args.source_password,
            "--mysql-database",
            args.source_database,
        ]
    else:
        source_flags = [
            "--pg-host",
            args.source_host,
            "--pg-port",
            str(args.source_port),
            "--pg-user",
            args.source_user,
            "--pg-password",
            args.source_password,
            "--pg-database",
            args.source_database,
        ]
    proc = run(
        [
            sys.executable,
            str(importer),
            *source_flags,
            "--ch-url",
            args.ch_url,
            "--database",
            "rt_sql",
            "--chunk-size",
            "2",
            "--state-chunk",
            "1",
            "--import-ha-statistics",
        ]
    )
    if proc.returncode == 0:
        try:
            imported = parse_json(proc.stdout)
        except Exception as err:  # noqa: BLE001
            check("import summary JSON", False, f"{err}\n{proc.stdout}")
        else:
            counts = imported.get("tables", {})
            check(
                "import fixture into ClickHouse",
                counts.get("states") == 4
                and counts.get("events") == 2
                and counts.get("statistics") == 2
                and counts.get("statistics_5m") == 2,
                json.dumps(counts),
            )

    exporter = ROOT / "scripts" / "export_clickhouse_sql.py"
    sql_path = Path(args.sql_path)
    proc = run(
        [
            sys.executable,
            str(exporter),
            "--target",
            args.target,
            "--ch-url",
            args.ch_url,
            "--database",
            "rt_sql",
            "--sql-path",
            str(sql_path),
            "--dry-run",
        ]
    )
    if proc.returncode == 0:
        plan = parse_json(proc.stdout)
        check(
            "export dry-run counts and no target",
            plan.get("target") == args.target
            and plan.get("dry_run") is True
            and plan.get("schema_version") == 53
            and plan.get("source_counts", {}).get("states") == 4
            and plan.get("source_counts", {}).get("events") == 2
            and plan.get("source_counts", {}).get("statistics_meta") == 1
            and plan.get("source_counts", {}).get("statistics") == 2
            and plan.get("source_counts", {}).get("statistics_5m") == 2
            and plan.get("target_exists") is False
            and not sql_path.exists(),
            json.dumps(plan),
        )

    proc = run(
        [
            sys.executable,
            str(exporter),
            "--target",
            args.target,
            "--ch-url",
            args.ch_url,
            "--database",
            "rt_sql",
            "--sql-path",
            str(sql_path),
            "--batch-size",
            "2",
        ]
    )
    if proc.returncode == 0:
        summary = parse_json(proc.stdout)
        tables = summary.get("tables", {})
        check(
            "export summary",
            summary.get("schema_version") == 53
            and summary.get("target") == args.target
            and tables.get("states") == 4
            and tables.get("events") == 2
            and tables.get("statistics") == 2
            and tables.get("statistics_short_term") == 2
            and tables.get("statistics_meta") == 1
            and tables.get("schema_changes") == 1
            and tables.get("recorder_runs") == 1
            and tables.get("statistics_runs") == 1
            and sql_path.exists()
            and sql_path.stat().st_size > 0,
            json.dumps(tables),
        )

    proc = run(
        [
            sys.executable,
            str(exporter),
            "--target",
            args.target,
            "--ch-url",
            args.ch_url,
            "--database",
            "rt_sql",
            "--sql-path",
            str(sql_path),
        ],
        expect=2,
    )
    check(
        "export refuses existing target",
        "already exists" in proc.stderr and sql_path.exists(),
        proc.stderr.strip(),
    )

    ch = ClickHouse(args.ch_url, "rt_sql")
    check(
        "clickhouse timestamp bounds",
        ch.scalar(
            "SELECT toUnixTimestamp64Milli(min(last_updated_ts)) / 1000.0 FROM rt_sql.states_all"
        )
        == "1797500000"
        and ch.scalar(
            "SELECT toUnixTimestamp64Milli(max(last_updated_ts)) / 1000.0 FROM rt_sql.states_all"
        )
        == "1797500400"
        and ch.scalar(
            "SELECT toUnixTimestamp64Milli(min(time_fired_ts)) / 1000.0 FROM rt_sql.events"
        )
        == "1797500050"
        and ch.scalar(
            "SELECT toUnixTimestamp64Milli(max(time_fired_ts)) / 1000.0 FROM rt_sql.events"
        )
        == "1797500350",
    )
    print("ROUNDTRIP PREPARE OK" if failure_count == 0 else "ROUNDTRIP PREPARE FAILED")
    return 0 if failure_count == 0 else 1


def verify(args: argparse.Namespace) -> int:
    source = connect_db(args, args.source_database)
    exported = connect_db(args, args.exported_database)
    try:
        for conn, label in ((source, "source"), (exported, "exported")):
            if conn is None:
                check(f"{label} connection", False)
        table_names = [
            "states",
            "states_meta",
            "state_attributes",
            "events",
            "event_types",
            "event_data",
            "statistics",
            "statistics_meta",
            "statistics_short_term",
        ]
        exported_counts = {
            table: db_scalar(exported, f"SELECT count(*) FROM {table}") for table in table_names
        }
        check(
            "exported table counts",
            exported_counts
            == {
                "states": 4,
                "states_meta": 2,
                "state_attributes": 2,
                "events": 2,
                "event_types": 2,
                "event_data": 2,
                "statistics": 2,
                "statistics_meta": 1,
                "statistics_short_term": 2,
            },
            json.dumps(exported_counts),
        )
        source_counts = {
            table: db_scalar(source, f"SELECT count(*) FROM {table}")
            for table in ("states", "states_meta", "state_attributes", "statistics_meta")
        }
        check(
            "source/exported structural row counts",
            all(source_counts[key] == exported_counts[key] for key in source_counts),
            f"source={source_counts} exported={exported_counts}",
        )

        check(
            "stock schema version 53 and run rows",
            db_scalar(exported, "SELECT max(schema_version) FROM schema_changes") == 53
            and db_scalar(exported, "SELECT count(*) FROM recorder_runs") == 1
            and db_scalar(exported, "SELECT count(*) FROM statistics_runs") == 1,
            f"version={db_scalar(exported, 'SELECT max(schema_version) FROM schema_changes')}",
        )

        ctx_cols = ("context_id_bin", "context_user_id_bin", "context_parent_id_bin")
        source_state_sql = f"""
            SELECT m.entity_id, s.state, a.shared_attrs, s.last_updated_ts, s.last_changed_ts,
                   {", ".join(hex_bin("s." + c, args.target) for c in ctx_cols)},
                   COALESCE(s.origin_idx, 0)
            FROM states AS s
            JOIN states_meta AS m ON s.metadata_id = m.metadata_id
            LEFT JOIN state_attributes AS a ON s.attributes_id = a.attributes_id
            ORDER BY m.entity_id, s.last_updated_ts
        """
        exported_state_sql = f"""
            SELECT m.entity_id, s.state, a.shared_attrs, s.last_updated_ts, s.last_changed_ts,
                   {", ".join(hex_bin("s." + c, args.target) for c in ctx_cols)},
                   COALESCE(s.origin_idx, 0)
            FROM states AS s
            JOIN states_meta AS m ON s.metadata_id = m.metadata_id
            JOIN state_attributes AS a ON s.attributes_id = a.attributes_id
            ORDER BY m.entity_id, s.last_updated_ts
        """
        source_states = db_rows(source, source_state_sql)
        exported_states = db_rows(exported, exported_state_sql)
        check(
            "round-trip states equal",
            source_states == exported_states,
            f"source={source_states[:1]} exported={exported_states[:1]}",
        )
        check(
            "round-trip states delta encoding and sample",
            len(exported_states) == 4
            and sum(1 for row in exported_states if row[4] is None) == 3
            and exported_states[0][0] == "binary_sensor.door"
            and exported_states[-1][1] == "22.5",
            f"rows={exported_states}",
        )

        event_sql = f"""
            SELECT et.event_type, d.shared_data, e.time_fired_ts, COALESCE(e.origin_idx, 0),
                   {", ".join(hex_bin("e." + c, args.target) for c in ctx_cols)}
            FROM events AS e
            JOIN event_types AS et ON e.event_type_id = et.event_type_id
            JOIN event_data AS d ON e.data_id = d.data_id
            WHERE et.event_type != 'state_changed'
            ORDER BY e.time_fired_ts
        """
        source_events = db_rows(source, event_sql)
        exported_events = db_rows(exported, event_sql)
        check(
            "round-trip events equal",
            source_events == exported_events,
            f"source={source_events} exported={exported_events}",
        )

        meta_cols = "statistic_id, has_mean, has_sum, mean_type, unit_of_measurement, name, source"
        source_meta = db_rows(
            source, f"SELECT {meta_cols} FROM statistics_meta ORDER BY statistic_id"
        )
        exported_meta = db_rows(
            exported, f"SELECT {meta_cols} FROM statistics_meta ORDER BY statistic_id"
        )

        def norm_meta(rows: list[tuple[Any, ...]]) -> list[tuple[Any, ...]]:
            return [
                (
                    row[0],
                    bool(row[1]),
                    bool(row[2]),
                    int(row[3]),
                    row[4],
                    row[5],
                    row[6],
                )
                for row in rows
            ]

        check(
            "round-trip statistics metadata",
            norm_meta(source_meta) == norm_meta(exported_meta),
            f"source={norm_meta(source_meta)} exported={norm_meta(exported_meta)}",
        )

        sum_col = quote_ident("sum", args.target)
        mean_col = quote_ident("mean", args.target)
        min_col = quote_ident("min", args.target)
        max_col = quote_ident("max", args.target)
        state_col = quote_ident("state", args.target)
        stats_sql = f"""
            SELECT m.statistic_id, s.start_ts, s.{mean_col}, s.{min_col}, s.{max_col},
                   s.{state_col}, s.{sum_col}, s.last_reset_ts
            FROM statistics AS s
            JOIN statistics_meta AS m ON s.metadata_id = m.id
            ORDER BY m.statistic_id, s.start_ts
        """
        short_sql = f"""
            SELECT m.statistic_id, s.start_ts, s.{mean_col}, s.{min_col}, s.{max_col},
                   s.{state_col}, s.{sum_col}, s.last_reset_ts
            FROM statistics_short_term AS s
            JOIN statistics_meta AS m ON s.metadata_id = m.id
            ORDER BY m.statistic_id, s.start_ts
        """
        source_hourly = db_rows(source, stats_sql)
        exported_hourly = db_rows(exported, stats_sql)
        source_short = db_rows(source, short_sql)
        exported_short = db_rows(exported, short_sql)
        check(
            "round-trip hourly statistics and boundaries",
            source_hourly == exported_hourly
            and len(exported_hourly) == 2
            and exported_hourly[0][1] == 1797498000.0
            and exported_hourly[-1][1] == 1797501600.0,
            f"source={source_hourly} exported={exported_hourly}",
        )
        check(
            "round-trip 5m statistics and boundaries",
            source_short == exported_short
            and len(exported_short) == 2
            and exported_short[0][1] == 1797499800.0
            and exported_short[-1][1] == 1797500100.0,
            f"source={source_short} exported={exported_short}",
        )

        bounds_sql = """
            SELECT (SELECT min(last_updated_ts) FROM states),
                   (SELECT max(last_updated_ts) FROM states),
                   (SELECT min(time_fired_ts) FROM events),
                   (SELECT max(time_fired_ts) FROM events),
                   (SELECT min(start_ts) FROM statistics),
                   (SELECT max(start_ts) FROM statistics),
                   (SELECT min(start_ts) FROM statistics_short_term),
                   (SELECT max(start_ts) FROM statistics_short_term)
        """
        source_bounds = db_rows(source, bounds_sql)
        exported_bounds = db_rows(exported, bounds_sql)
        check(
            "round-trip timestamp bounds",
            source_bounds == exported_bounds
            and exported_bounds
            == [
                (
                    1797500000.0,
                    1797500400.0,
                    1797500050.0,
                    1797500350.0,
                    1797498000.0,
                    1797501600.0,
                    1797499800.0,
                    1797500100.0,
                )
            ],
            f"source={source_bounds} exported={exported_bounds}",
        )

        cursor = exported.cursor()
        try:
            cursor.execute("INSERT INTO states_meta (entity_id) VALUES ('sensor.roundtrip_probe')")
            cursor.execute(
                "SELECT metadata_id FROM states_meta WHERE entity_id = 'sensor.roundtrip_probe'"
            )
            probe_meta_id = cursor.fetchone()[0]
            cursor.execute(
                "INSERT INTO statistics_meta (statistic_id, source, mean_type) "
                "VALUES ('sensor.roundtrip_probe', 'recorder', 1)"
            )
            cursor.execute(
                "SELECT id FROM statistics_meta WHERE statistic_id = 'sensor.roundtrip_probe'"
            )
            probe_stats_id = cursor.fetchone()[0]
            cursor.execute(
                "INSERT INTO states (state, last_updated_ts, metadata_id, attributes_id, origin_idx) "
                "VALUES ('probe', 1797500500.0, %s, 1, 0)"
                if args.target == "mysql"
                else "INSERT INTO states (state, last_updated_ts, metadata_id, attributes_id, origin_idx) "
                "VALUES ('probe', 1797500500.0, %s, 1, 0)",
                (probe_meta_id,),
            )
            cursor.execute("SELECT max(state_id) FROM states")
            probe_state_id = cursor.fetchone()[0]
            check(
                "identity/auto-increment continues after export",
                probe_meta_id > 2 and probe_stats_id > 1 and probe_state_id > 4,
                f"meta={probe_meta_id} stats={probe_stats_id} state={probe_state_id}",
            )
        finally:
            exported.rollback()
            cursor.close()
    finally:
        source.close()
        exported.close()
    print("ROUNDTRIP SQL OK" if failure_count == 0 else "ROUNDTRIP SQL FAILED")
    return 0 if failure_count == 0 else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target", choices=("mysql", "postgresql"), required=True)
    parser.add_argument("--phase", choices=("prepare", "verify"), required=True)
    parser.add_argument("--ch-url", default="http://clickhouse:8123")
    parser.add_argument("--source-host", default="mysql")
    parser.add_argument("--source-port", type=int, default=3306)
    parser.add_argument("--source-user", default="root")
    parser.add_argument("--source-password", default="")
    parser.add_argument("--source-database", default="homeassistant")
    parser.add_argument("--exported-database", default="exported")
    parser.add_argument("--sql-path", default="/work/export.sql")
    args = parser.parse_args()
    return prepare(args) if args.phase == "prepare" else verify(args)


if __name__ == "__main__":
    raise SystemExit(main())
