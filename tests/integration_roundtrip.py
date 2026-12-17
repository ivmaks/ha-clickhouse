#!/usr/bin/env python3
"""Round-trip test: SQLite -> ClickHouse -> stock HA SQLite export."""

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
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ROOT / "scripts"))

from import_ha_mysql import ClickHouse  # noqa: E402
from integration_migration_sqlite import create_fixture  # noqa: E402

IMPORTER = ROOT / "scripts" / "import_ha_sqlite.py"
EXPORTER = ROOT / "scripts" / "export_clickhouse_sqlite.py"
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


def run(command: list[str], expect: int = 0) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(command, cwd=ROOT, text=True, capture_output=True, timeout=300)
    if proc.returncode != expect:
        check(
            "command exit code",
            False,
            f"expected {expect}, got {proc.returncode}: {' '.join(command)}\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}",
        )
    return proc


def scalar(ch: ClickHouse, database: str, sql: str) -> str:
    ch.database = database
    return ch.scalar(sql).strip()


def augment_sum_statistic(path: Path) -> None:
    """Add a has_sum statistic to exercise cumulative sum export."""
    conn = sqlite3.connect(path)
    conn.execute(
        "INSERT INTO statistics_meta (id, statistic_id, source, unit_of_measurement, "
        "unit_class, has_mean, has_sum, name, mean_type) VALUES "
        "(2, 'sensor.energy', 'recorder', 'kWh', 'energy', 0, 1, 'Energy', 0)"
    )
    starts = [1797505200.0, 1797508800.0, 1797512400.0, 1797516000.0]
    values = [10.0, 12.0, 25.0, 3.0]
    for start, value in zip(starts, values, strict=True):
        conn.execute(
            "INSERT INTO statistics (metadata_id, start_ts, mean, min, max, state, "
            '"sum", last_reset_ts, mean_weight) VALUES (2, ?, ?, ?, ?, ?, NULL, NULL, 1.0)',
            (start, value, value, value, value),
        )
    conn.commit()
    conn.close()


def normalized_source_states(path: Path) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(path)
    rows = conn.execute(
        """
        SELECT m.entity_id, s.state,
               COALESCE(NULLIF(a.shared_attrs, ''), NULLIF(s.attributes, ''), '{}'),
               s.last_updated_ts, s.last_changed_ts,
               s.context_id_bin, s.context_user_id_bin, s.context_parent_id_bin,
               COALESCE(s.origin_idx, 0)
        FROM states AS s
        JOIN states_meta AS m ON s.metadata_id = m.metadata_id
        LEFT JOIN state_attributes AS a ON s.attributes_id = a.attributes_id
        ORDER BY m.entity_id, s.last_updated_ts
        """
    ).fetchall()
    conn.close()
    return rows


def normalized_exported_states(path: Path) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(path)
    rows = conn.execute(
        """
        SELECT m.entity_id, s.state, a.shared_attrs,
               s.last_updated_ts, s.last_changed_ts,
               s.context_id_bin, s.context_user_id_bin, s.context_parent_id_bin,
               COALESCE(s.origin_idx, 0)
        FROM states AS s
        JOIN states_meta AS m ON s.metadata_id = m.metadata_id
        JOIN state_attributes AS a ON s.attributes_id = a.attributes_id
        ORDER BY m.entity_id, s.last_updated_ts
        """
    ).fetchall()
    conn.close()
    return rows


def normalized_source_events(path: Path) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(path)
    rows = conn.execute(
        """
        SELECT et.event_type, COALESCE(d.shared_data, '{}'), e.time_fired_ts,
               COALESCE(e.origin_idx, 0), e.context_id_bin, e.context_user_id_bin,
               e.context_parent_id_bin
        FROM events AS e
        LEFT JOIN event_types AS et ON e.event_type_id = et.event_type_id
        LEFT JOIN event_data AS d ON e.data_id = d.data_id
        WHERE COALESCE(et.event_type, '') != 'state_changed'
        ORDER BY e.time_fired_ts
        """
    ).fetchall()
    conn.close()
    return rows


def normalized_exported_events(path: Path) -> list[tuple[Any, ...]]:
    conn = sqlite3.connect(path)
    rows = conn.execute(
        """
        SELECT et.event_type, COALESCE(d.shared_data, '{}'), e.time_fired_ts,
               COALESCE(e.origin_idx, 0), e.context_id_bin, e.context_user_id_bin,
               e.context_parent_id_bin
        FROM events AS e
        JOIN event_types AS et ON e.event_type_id = et.event_type_id
        JOIN event_data AS d ON e.data_id = d.data_id
        ORDER BY e.time_fired_ts
        """
    ).fetchall()
    conn.close()
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ch-url", default="http://clickhouse:8123")
    parser.add_argument("--export-dir", help="copy the exported DB here for HA boot test")
    args = parser.parse_args()

    ch = ClickHouse(args.ch_url, "rt")
    with tempfile.TemporaryDirectory(prefix="ha-roundtrip-") as tmp:
        source = Path(tmp) / "home-assistant_v2.db"
        exported = Path(tmp) / "exported-ha.db"
        create_fixture(source)
        augment_sum_statistic(source)

        proc = run(
            [
                sys.executable,
                str(IMPORTER),
                "--sqlite-path",
                str(source),
                "--ch-url",
                args.ch_url,
                "--database",
                "rt",
                "--chunk-size",
                "2",
                "--import-ha-statistics",
            ]
        )
        check("import exit 0", proc.returncode == 0, proc.stderr.strip())

        proc = run(
            [
                sys.executable,
                str(EXPORTER),
                "--ch-url",
                args.ch_url,
                "--database",
                "rt",
                "--sqlite-path",
                str(exported),
                "--dry-run",
            ]
        )
        plan = parse_json(proc.stdout)
        check(
            "export dry-run counts and no target",
            plan.get("mode") == "export"
            and plan.get("dry_run") is True
            and plan.get("source_counts", {}).get("states") == 4
            and plan.get("source_counts", {}).get("events") == 2
            and plan.get("source_counts", {}).get("statistics_meta") == 2
            and plan.get("source_counts", {}).get("statistics") == 6
            and plan.get("source_counts", {}).get("statistics_5m") == 2
            and plan.get("target_exists") is False
            and not exported.exists(),
            json.dumps(plan),
        )

        proc = run(
            [
                sys.executable,
                str(EXPORTER),
                "--ch-url",
                args.ch_url,
                "--database",
                "rt",
                "--sqlite-path",
                str(exported),
                "--batch-size",
                "2",
            ]
        )
        summary = parse_json(proc.stdout)
        check(
            "export summary",
            proc.returncode == 0
            and summary.get("schema_version") == 53
            and summary.get("tables", {}).get("states") == 4
            and summary.get("tables", {}).get("events") == 2
            and summary.get("tables", {}).get("statistics") == 6
            and summary.get("tables", {}).get("statistics_short_term") == 2
            and exported.exists(),
            json.dumps(summary.get("tables")),
        )

        conn = sqlite3.connect(exported)
        schema_versions = conn.execute(
            "SELECT schema_version FROM schema_changes ORDER BY change_id DESC"
        ).fetchall()
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
        }
        orphan_states = conn.execute(
            "SELECT count() FROM states s LEFT JOIN states_meta m "
            "ON s.metadata_id = m.metadata_id WHERE m.metadata_id IS NULL"
        ).fetchone()[0]
        conn.close()
        check(
            "exported schema version 53 and stock tables",
            schema_versions[0][0] == 53
            and {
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
            <= tables
            and orphan_states == 0,
            f"version={schema_versions}, orphan_states={orphan_states}",
        )

        source_states = normalized_source_states(source)
        exported_states = normalized_exported_states(exported)
        check(
            "round-trip states equal",
            source_states == exported_states,
            f"source={source_states[:1]} exported={exported_states[:1]}",
        )
        check(
            "round-trip state count and delta encoding",
            len(exported_states) == 4
            and sum(1 for row in exported_states if row[4] is None) == 3
            and any(row[4] == 1797500100.0 for row in exported_states),
        )
        source_events = normalized_source_events(source)
        exported_events = normalized_exported_events(exported)
        check(
            "round-trip events equal",
            source_events == exported_events,
            f"source={source_events} exported={exported_events}",
        )

        conn = sqlite3.connect(exported)
        meta_rows = conn.execute(
            "SELECT statistic_id, has_mean, has_sum, mean_type FROM statistics_meta ORDER BY id"
        ).fetchall()
        hourly = conn.execute(
            'SELECT m.statistic_id, s.start_ts, s."mean", s."min", s."max", s."state", '
            's."sum", s."last_reset_ts" FROM statistics s '
            "JOIN statistics_meta m ON s.metadata_id = m.id "
            "ORDER BY m.statistic_id, s.start_ts"
        ).fetchall()
        short_term = conn.execute(
            'SELECT m.statistic_id, s.start_ts, s."mean", s."min", s."max", s."state", '
            's."sum" FROM statistics_short_term s '
            "JOIN statistics_meta m ON s.metadata_id = m.id "
            "ORDER BY m.statistic_id, s.start_ts"
        ).fetchall()
        runs = conn.execute("SELECT count() FROM statistics_runs").fetchone()[0]
        conn.close()
        check("export has latest statistics_runs marker", runs == 1, str(runs))
        check(
            "round-trip statistics metadata",
            meta_rows
            == [
                ("sensor.energy", 0, 1, 0),
                ("sensor.temp", 1, 0, 1),
            ],
            str(meta_rows),
        )
        temp_hourly = [row for row in hourly if row[0] == "sensor.temp"]
        check(
            "round-trip hourly statistics",
            len(temp_hourly) == 2
            and temp_hourly[0][1:] == (1797498000.0, 21.0, 20.0, 22.0, 21.5, None, None)
            and temp_hourly[1][1:] == (1797501600.0, 22.0, 21.0, 23.0, 22.0, None, None),
            str(temp_hourly),
        )
        energy_hourly = [row for row in hourly if row[0] == "sensor.energy"]
        check(
            "round-trip cumulative sum and reset",
            len(energy_hourly) == 4
            and [row[1] for row in energy_hourly]
            == [1797505200.0, 1797508800.0, 1797512400.0, 1797516000.0]
            and [row[6] for row in energy_hourly] == [0.0, 2.0, 15.0, 18.0]
            and [row[7] for row in energy_hourly] == [None, None, None, 1797516000.0]
            and all(row[2] is None for row in energy_hourly),
            str(energy_hourly),
        )
        check(
            "round-trip 5m statistics",
            len(short_term) == 2
            and short_term[0][1:] == (1797499800.0, 21.2, 21.0, 21.5, 21.3, None)
            and short_term[1][1:] == (1797500100.0, 21.8, 21.5, 22.0, 21.9, None),
            str(short_term),
        )

        proc = run(
            [
                sys.executable,
                str(EXPORTER),
                "--ch-url",
                args.ch_url,
                "--database",
                "rt",
                "--sqlite-path",
                str(exported),
            ],
            expect=2,
        )
        check(
            "export refuses existing target",
            "already exists" in proc.stderr and exported.exists(),
            proc.stderr.strip(),
        )

        # min/max timestamps directly from ClickHouse for boundary checks
        check(
            "clickhouse timestamp bounds",
            scalar(
                ch,
                "rt",
                "SELECT toUnixTimestamp64Milli(min(last_updated_ts)) / 1000.0 FROM rt.states_all",
            )
            == "1797500000"
            and scalar(
                ch,
                "rt",
                "SELECT toUnixTimestamp64Milli(max(last_updated_ts)) / 1000.0 FROM rt.states_all",
            )
            == "1797500400",
        )

        if args.export_dir:
            out_dir = Path(args.export_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            target = out_dir / "home-assistant_v2.db"
            if target.exists():
                target.unlink()
            target.write_bytes(exported.read_bytes())

    if failures:
        print(f"\n{len(failures)} round-trip checks failed:", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1
    print("ROUNDTRIP OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
