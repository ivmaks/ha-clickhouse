#!/usr/bin/env python3
"""End-to-end migration test: MySQL 8.4 -> ClickHouse via import_ha_mysql.py.

Started by ``scripts/run_migration_test.sh``; both databases are reachable from
the throwaway Python container over the test podman network.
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
sys.path.insert(0, str(ROOT / "scripts"))
IMPORTER = ROOT / "scripts" / "import_ha_postgres.py"

from import_ha_postgres import ClickHouse  # noqa: E402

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


class Migration:
    """Thin wrapper around importer subprocess calls."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args

    def command(self, database: str, extra: list[str]) -> list[str]:
        args = self.args
        return [
            sys.executable,
            str(IMPORTER),
            "--pg-host",
            args.pg_host,
            "--pg-port",
            str(args.pg_port),
            "--pg-user",
            args.pg_user,
            "--pg-password",
            args.pg_password,
            "--pg-database",
            "homeassistant",
            "--ch-url",
            args.ch_url,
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
        args = self.args
        return f"postgresql://{args.pg_host}:{args.pg_port}/homeassistant"


def scalar(ch: ClickHouse, sql: str) -> str:
    return ch.scalar(sql).strip()


def count(ch: ClickHouse, table: str) -> int:
    return int(float(scalar(ch, f"SELECT count() FROM {ch.database}.{table}")))


def test_dry_run_fresh(mig: Migration, ch_url: str) -> None:
    database = "hamig_dry"
    proc = mig.run(database, ["--dry-run", "--import-ha-statistics", "--state-chunk", "1"])
    try:
        report = parse_json(proc.stdout)
    except Exception as err:  # noqa: BLE001
        check("dry-run fresh JSON", False, f"{err}\n{proc.stdout}\n{proc.stderr}")
        return
    check("dry-run fresh: exit 0", proc.returncode == 0, proc.stderr.strip())
    check("dry-run fresh: mode", report.get("mode") == "dry-run")
    check("dry-run fresh: no errors", report.get("errors") == [], json.dumps(report.get("errors")))
    check(
        "dry-run fresh: database untouched",
        report.get("target", {}).get("database_exists") is False
        and scalar(
            ClickHouse(ch_url, "system"),
            "SELECT count() FROM system.databases WHERE name = 'hamig_dry'",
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
    check(
        "dry-run fresh: statistics",
        source.get("statistics", {}).get("rows") == 2,
        str(source.get("statistics")),
    )
    check(
        "dry-run fresh: statistics_short_term",
        source.get("statistics_short_term", {}).get("rows") == 2,
        str(source.get("statistics_short_term")),
    )


def test_full_import_and_replay(mig: Migration, ch_url: str) -> None:
    database = "hamig"
    full_args = ["--state-chunk", "1", "--chunk-size", "2", "--import-ha-statistics"]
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
    daily_phase = summary.get("phases", {}).get("daily", {})
    check(
        "import: daily rollup summary",
        daily_phase.get("days_rolled_up") == daily_phase.get("days_total")
        and daily_phase.get("days_total", 0) >= 1,
        str(daily_phase),
    )
    check(
        "import: states phase summary",
        summary.get("phases", {}).get("states", {}).get("rows_added") == 4,
        str(summary.get("phases", {}).get("states")),
    )

    ch = ClickHouse(ch_url, database)
    check(
        "import: state rows per entity",
        scalar(ch, "SELECT count() FROM hamig.states WHERE entity_id = 'sensor.temp'") == "3"
        and scalar(ch, "SELECT count() FROM hamig.states WHERE entity_id = 'binary_sensor.door'")
        == "1",
    )
    check(
        "import: numeric state and attributes",
        scalar(
            ch,
            "SELECT state_num FROM hamig.states WHERE entity_id = 'sensor.temp' "
            "ORDER BY last_updated_ts LIMIT 1",
        )
        == "21.5"
        and scalar(
            ch,
            "SELECT attributes FROM hamig.states WHERE entity_id = 'sensor.temp' "
            "ORDER BY last_updated_ts LIMIT 1",
        )
        == '{"unit_of_measurement":"C"}',
    )
    check(
        "import: delta-encoded last_changed_ts",
        scalar(
            ch,
            "SELECT count() FROM hamig.states WHERE last_changed_ts IS NULL",
        )
        == "3",
    )
    check(
        "import: statistics mean_type preserved",
        scalar(
            ch,
            "SELECT mean_type FROM hamig.statistics_meta WHERE statistic_id = 'sensor.temp'",
        )
        == "2",
    )
    check(
        "import: bytea context_id converted to hex",
        scalar(
            ch,
            "SELECT context_id FROM hamig.states WHERE state = '21.5'",
        )
        == "01010101010101010101010101010101",
    )
    check(
        "import: state_changed event excluded",
        scalar(ch, "SELECT count() FROM hamig.events WHERE event_type = 'state_changed'") == "0",
    )
    check(
        "import: custom event origin_idx",
        scalar(
            ch,
            "SELECT count() FROM hamig.events WHERE event_type = 'custom_event' AND origin_idx = 1",
        )
        == "1",
    )
    check(
        "import: call_service event data",
        scalar(
            ch,
            "SELECT event_data FROM hamig.events WHERE event_type = 'call_service' LIMIT 1",
        )
        == '{"domain":"light","service":"turn_on"}',
    )
    check(
        "import: checkpoint phases",
        {
            row[0]
            for row in ch.query(
                "SELECT DISTINCT phase FROM hamig.import_checkpoint WHERE source = {source:String}",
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
    )
    show = ch.execute("SHOW CREATE TABLE hamig.states")
    check(
        "import: dedup window enabled",
        "non_replicated_deduplication_window = 10000" in show,
        show[-200:],
    )

    # Simulate a crash after the last states chunk INSERT, before its
    # checkpoint was written: the chunk replays with the same dedup token.
    ch.execute(
        "ALTER TABLE hamig.import_checkpoint DELETE "
        "WHERE source = {source:String} AND phase = 'states'",
        {"source": mig.source()},
        settings={"mutations_sync": 2},
    )
    ch.execute(
        "INSERT INTO hamig.import_checkpoint (source, phase, last_id, value) "
        "VALUES ({source:String}, 'states', 1, '')",
        {"source": mig.source()},
    )
    proc = mig.run(database, ["--resume", *full_args])
    if proc.returncode != 0:
        return
    replay = parse_json(proc.stdout)
    replay_phases = replay.get("phases", {})
    check(
        "resume replay: states chunk reran",
        replay_phases.get("states", {}).get("chunks_run") == 1,
        str(replay_phases.get("states")),
    )
    check(
        "resume replay: no duplicate rows",
        count(ch, "states") == 4
        and scalar(ch, "SELECT count() FROM hamig.states WHERE entity_id = 'sensor.temp'") == "3",
    )
    check(
        "resume replay: completed phases skipped",
        replay_phases.get("statistics_meta", {}).get("skipped") is True
        and replay_phases.get("statistics", {}).get("skipped") is True
        and replay_phases.get("statistics_5m", {}).get("skipped") is True,
    )
    check(
        "resume replay: events not rerun",
        replay_phases.get("events", {}).get("chunks_run") == 0 and count(ch, "events") == 2,
        str(replay_phases.get("events")),
    )

    # A second --resume is a no-op.
    proc = mig.run(database, ["--resume", *full_args])
    if proc.returncode == 0:
        noop = parse_json(proc.stdout)
        check(
            "resume no-op",
            noop.get("phases", {}).get("states", {}).get("chunks_run") == 0
            and noop.get("phases", {}).get("states", {}).get("rows_added") == 0
            and noop.get("tables", {}).get("states") == 4,
            str(noop.get("phases", {}).get("states")),
        )

    # A completed import refuses a non-resume rerun instead of duplicating.
    proc = mig.run(database, full_args, expect=2)
    check(
        "rerun without --resume refused",
        "import checkpoint" in proc.stderr and count(ch, "states") == 4,
        proc.stderr.strip(),
    )


def test_rollup_only(mig: Migration, ch_url: str) -> None:
    database = "hamig"
    ch = ClickHouse(ch_url, database)
    ch.execute(f"TRUNCATE TABLE {database}.statistics_daily")
    check("rollup-only: daily cleared", count(ch, "statistics_daily") == 0)

    proc = mig.run(database, ["--rollup-only", "--dry-run"])
    if proc.returncode == 0:
        plan = parse_json(proc.stdout)
        check(
            "rollup-only dry-run plan",
            plan.get("mode") == "rollup-only"
            and plan.get("dry_run") is True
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
            summary.get("days_rolled_up") == 0
            and summary.get("days_missing") == 0
            and summary.get("days_existing") == summary.get("days_total"),
            json.dumps(summary),
        )


def test_schema_only_dry_run(mig: Migration, ch_url: str) -> None:
    database = "hamig_schema_dry"
    proc = mig.run(database, ["--schema-only", "--dry-run"])
    if proc.returncode == 0:
        report = parse_json(proc.stdout)
        check(
            "schema-only dry-run",
            report.get("mode") == "schema-only"
            and report.get("statements", 0) > 0
            and scalar(
                ClickHouse(ch_url, "system"),
                "SELECT count() FROM system.databases WHERE name = 'hamig_schema_dry'",
            )
            == "0",
            json.dumps(report),
        )


def test_overlap_cutoffs(mig: Migration, ch_url: str) -> None:
    database = "hamig_overlap"
    schema_proc = mig.run(database, ["--schema-only"])
    if schema_proc.returncode != 0:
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
        "VALUES ('existing_live_event', '{}', "
        "toDateTime64(1797500200, 3, 'UTC'), 0, '', NULL, NULL)"
    )

    # Non-empty target without cutoffs is refused, dry-run reports the blocker.
    proc = mig.run(database, ["--dry-run", "--import-ha-statistics"], expect=1)
    try:
        report = parse_json(proc.stdout)
    except Exception:  # noqa: BLE001
        report = {}
    check(
        "overlap: dry-run flags non-empty target",
        bool(report.get("errors"))
        and any("already contains" in err for err in report.get("errors", [])),
        json.dumps(report.get("errors")),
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
        "--state-chunk",
        "1",
        "--chunk-size",
        "2",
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
        check(
            "overlap dry-run: existing target shown",
            report.get("target", {}).get("tables", {}).get("states", {}).get("rows") == 1
            and report.get("target", {}).get("tables", {}).get("events", {}).get("rows") == 1,
        )

    proc = mig.run(database, cutoff_args)
    if proc.returncode == 0:
        summary = parse_json(proc.stdout)
        phases = summary.get("phases", {})
        check(
            "overlap import: only rows before cutoff added",
            count(ch, "states") == 3
            and count(ch, "events") == 2
            and scalar(ch, "SELECT count() FROM hamig_overlap.states WHERE state = '99.0'") == "1"
            and scalar(
                ch,
                "SELECT count() FROM hamig_overlap.states "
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
    parser.add_argument("--pg-host", default="postgres")
    parser.add_argument("--pg-port", type=int, default=5432)
    parser.add_argument("--pg-user", default="ha")
    parser.add_argument("--pg-password", default="ha_migration_test")
    parser.add_argument("--ch-url", default="http://clickhouse:8123")
    args = parser.parse_args()

    mig = Migration(args)
    test_dry_run_fresh(mig, args.ch_url)
    test_full_import_and_replay(mig, args.ch_url)
    test_rollup_only(mig, args.ch_url)
    test_schema_only_dry_run(mig, args.ch_url)
    test_overlap_cutoffs(mig, args.ch_url)

    if failures:
        print(f"\n{len(failures)} migration checks failed:", file=sys.stderr)
        for failure in failures:
            print(f"  - {failure}", file=sys.stderr)
        return 1
    print("POSTGRES MIGRATION OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
