#!/usr/bin/env python3
"""Export ClickHouse recorder history to a stock Home Assistant SQL dump.

Targets Home Assistant's stock recorder schema (version 53, HA 2026.11/2026.12)
for MySQL or PostgreSQL. The dump contains the stock DDL plus INSERT statements
for states/states_meta/state_attributes, events/event_types/event_data,
statistics_meta and hourly/5-minute statistics. Load it into a fresh database:

    # MySQL 8.4
    python3 scripts/export_clickhouse_sql.py --target mysql --sql-path /tmp/ha.sql
    mysql -uroot -p homeassistant < /tmp/ha.sql

    # PostgreSQL 16
    python3 scripts/export_clickhouse_sql.py --target postgresql --sql-path /tmp/ha.sql
    psql -U ha -d homeassistant -f /tmp/ha.sql

The export is written to a temporary file and atomically renamed on success;
an existing target is refused unless ``--overwrite`` is passed. ``--dry-run``
prints source counts and target state without writing.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, TextIO

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from export_clickhouse_sqlite import (
        ClickHouse,
        _export_states_meta,
        export_events,
        export_states,
        export_statistics_meta,
        export_statistics_table,
        source_counts,
    )
except ImportError:  # imported as scripts.export_clickhouse_sql
    from scripts.export_clickhouse_sqlite import (
        ClickHouse,
        _export_states_meta,
        export_events,
        export_states,
        export_statistics_meta,
        export_statistics_table,
        source_counts,
    )

HA_SCHEMA_VERSION = 53
MYSQL_SCHEMA_FILE = ROOT / "scripts" / "ha_mysql_schema.sql"
POSTGRES_SCHEMA_FILE = ROOT / "scripts" / "ha_postgresql_schema.sql"
DIALECTS = ("mysql", "postgresql")
_BOOL_COLUMNS = frozenset({"has_mean", "has_sum", "closed_incorrect"})
_INSERT_RE = re.compile(
    r"^\s*INSERT\s+INTO\s+([`\"]?[A-Za-z_][\w]*[`\"]?)\s*\(([^)]*)\)\s*VALUES\s*\((.*)\)\s*;?\s*$",
    re.S,
)
_CURSOR_ID_TABLES = frozenset({"event_types", "event_data"})


def _strip_ident(value: str) -> str:
    return value.strip().strip('`"[]')


def _split_sql_list(text: str) -> list[str]:
    """Split a comma-separated SQL expression list outside quotes."""
    parts: list[str] = []
    start = 0
    quote: str | None = None
    depth = 0
    index = 0
    while index < len(text):
        char = text[index]
        if quote:
            if char == quote:
                if index + 1 < len(text) and text[index + 1] == quote:
                    index += 2
                    continue
                quote = None
        elif char in ("'", '"', "`"):
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")" and depth:
            depth -= 1
        elif char == "," and depth == 0:
            parts.append(text[start:index].strip())
            start = index + 1
        index += 1
    parts.append(text[start:].strip())
    return parts


def format_sql_value(value: Any, *, dialect: str, column: str = "") -> str:
    """Render a Python value as a MySQL/PostgreSQL SQL literal."""
    if value is None:
        return "NULL"
    if isinstance(value, bool):
        if dialect == "postgresql":
            return "TRUE" if value else "FALSE"
        return "1" if value else "0"
    if isinstance(value, int):
        if dialect == "postgresql" and column in _BOOL_COLUMNS:
            return "TRUE" if value else "FALSE"
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            return "NULL"
        if dialect == "postgresql" and column in _BOOL_COLUMNS:
            return "TRUE" if value else "FALSE"
        return repr(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        hex_value = bytes(value).hex()
        if dialect == "mysql":
            return f"X'{hex_value}'" if hex_value else "X''"
        return f"decode('{hex_value}', 'hex')"
    text = str(value)
    if dialect == "mysql":
        # Hex-encoded UTF-8 avoids MySQL backslash/NO_BACKSLASH_ESCAPES issues.
        encoded = text.encode("utf-8").hex()
        return f"CONVERT(X'{encoded}' USING utf8mb4)" if encoded else "''"
    return "'" + text.replace("'", "''") + "'"


def sql_timestamp(value: datetime, dialect: str) -> str:
    utc = value.astimezone(UTC)
    if dialect == "postgresql":
        return "'" + utc.strftime("%Y-%m-%d %H:%M:%S.%f+00") + "'"
    return "'" + utc.strftime("%Y-%m-%d %H:%M:%S.%f") + "'"


def _parse_insert(sql: str) -> tuple[str, list[str], list[str]]:
    match = _INSERT_RE.match(sql)
    if not match:
        raise ValueError(f"unsupported INSERT statement: {sql[:200]}")
    table = _strip_ident(match.group(1))
    columns = [_strip_ident(part) for part in match.group(2).split(",")]
    tokens = _split_sql_list(match.group(3))
    if len(tokens) != len(columns):
        raise ValueError(f"column/value count mismatch for {table}: {sql[:200]}")
    return table, columns, tokens


class _SqlDumpConnection:
    """Minimal DB-API-like sink that turns exporter INSERTs into SQL text."""

    def __init__(self, sink: TextIO, dialect: str) -> None:
        self.sink = sink
        self.dialect = dialect
        self.lastrowid: int | None = None
        self._ids: dict[str, int] = {}

    def cursor(self) -> _SqlDumpCursor:
        return _SqlDumpCursor(self)

    def commit(self) -> None:  # pragma: no cover - compatibility no-op
        pass

    def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        self._emit(sql, [tuple(params)])

    def executemany(self, sql: str, seq: Sequence[Sequence[Any]]) -> None:
        self._emit(sql, [tuple(row) for row in seq])

    def _emit(self, sql: str, rows: list[tuple[Any, ...]]) -> None:
        if not rows:
            return
        table, columns, tokens = _parse_insert(sql)
        if table in _CURSOR_ID_TABLES:
            first_id = self._ids.get(table, 0) + 1
            self._ids[table] = first_id + len(rows) - 1
            self.lastrowid = self._ids[table]
        else:
            self.lastrowid = 0
        rendered_rows: list[str] = []
        for row in rows:
            placeholder = 0
            rendered: list[str] = []
            for column, token in zip(columns, tokens, strict=True):
                if token == "?":
                    rendered.append(
                        format_sql_value(row[placeholder], dialect=self.dialect, column=column)
                    )
                    placeholder += 1
                else:
                    # Boolean literal columns passed directly by the exporter.
                    if self.dialect == "postgresql" and column in _BOOL_COLUMNS:
                        rendered.append("TRUE" if token not in ("0", "false", "FALSE") else "FALSE")
                    else:
                        rendered.append(token)
            if placeholder != len(row):
                raise ValueError(
                    f"placeholder count mismatch for {table}: {placeholder} != {len(row)}"
                )
            rendered_rows.append("(" + ", ".join(rendered) + ")")
            # Emit column list once per statement below.
        cols = ", ".join(f"`{c}`" if self.dialect == "mysql" else f'"{c}"' for c in columns)
        self.sink.write(f"INSERT INTO {_table_sql(table, self.dialect)} ({cols}) VALUES ")
        self.sink.write(",\n".join(rendered_rows))
        self.sink.write(";\n")


_PUBLIC_TABLES = frozenset(
    {
        "event_data",
        "event_types",
        "events",
        "migration_changes",
        "recorder_runs",
        "schema_changes",
        "state_attributes",
        "states",
        "states_meta",
        "statistics",
        "statistics_meta",
        "statistics_runs",
        "statistics_short_term",
    }
)


def _table_sql(table: str, dialect: str) -> str:
    if dialect == "mysql":
        return f"`{table}`"
    return f"public.{table}" if table in _PUBLIC_TABLES else f'"{table}"'


class _SqlDumpCursor:
    def __init__(self, connection: _SqlDumpConnection) -> None:
        self.connection = connection
        self.lastrowid: int | None = None

    def execute(self, sql: str, params: Sequence[Any] = ()) -> None:
        self.connection.execute(sql, params)
        self.lastrowid = self.connection.lastrowid

    def close(self) -> None:
        pass


def _schema_text(dialect: str) -> str:
    path = MYSQL_SCHEMA_FILE if dialect == "mysql" else POSTGRES_SCHEMA_FILE
    return path.read_text(encoding="utf-8").rstrip() + "\n\n"


def _write_fixed_width_inserts(
    sink: TextIO,
    dialect: str,
    table: str,
    columns: Sequence[str],
    rows: Sequence[Sequence[Any]],
) -> None:
    cols = ", ".join(f"`{c}`" if dialect == "mysql" else f'"{c}"' for c in columns)
    values = ",\n".join(
        "("
        + ", ".join(
            format_sql_value(v, dialect=dialect, column=c)
            for c, v in zip(columns, row, strict=True)
        )
        + ")"
        for row in rows
    )
    sink.write(f"INSERT INTO {_table_sql(table, dialect)} ({cols}) VALUES\n{values};\n")


def _sync_postgresql_sequences(sink: TextIO, counts: dict[str, int]) -> None:
    identity = {
        "event_data": "data_id",
        "event_types": "event_type_id",
        "events": "event_id",
        "recorder_runs": "run_id",
        "schema_changes": "change_id",
        "state_attributes": "attributes_id",
        "states": "state_id",
        "states_meta": "metadata_id",
        "statistics": "id",
        "statistics_meta": "id",
        "statistics_runs": "run_id",
        "statistics_short_term": "id",
    }
    for table, column in identity.items():
        if counts.get(table, 0) <= 0:
            continue
        sink.write(
            "SELECT setval(pg_get_serial_sequence("
            f"'{table}', '{column}'), COALESCE((SELECT max({column}) FROM {table}), 0) + 1, false);\n"
        )


def export_database(ch: ClickHouse, args: argparse.Namespace, tmp_path: Path) -> dict[str, Any]:
    started = time.monotonic()
    database = args.database
    dialect = args.target
    with tmp_path.open("w", encoding="utf-8", newline="\n") as sink:
        sink.write(_schema_text(dialect))
        conn = _SqlDumpConnection(sink, dialect)
        print("exporting states_meta", flush=True)
        metadata = _export_states_meta(ch, conn, database, args.batch_size)
        next_metadata_id = max(metadata.values(), default=0) + 1
        print("exporting states", flush=True)
        state_summary = export_states(
            ch, conn, database, args.batch_size, metadata, next_metadata_id
        )
        print("exporting events", flush=True)
        event_summary = export_events(ch, conn, database, args.batch_size)
        print("exporting statistics_meta", flush=True)
        stats_meta = export_statistics_meta(ch, conn, database, args.batch_size)
        print("exporting statistics (hourly)", flush=True)
        hourly = export_statistics_table(
            ch,
            conn,
            database,
            "statistics",
            "hour",
            "statistics",
            stats_meta,
            args.batch_size,
        )
        print("exporting statistics (5 minute)", flush=True)
        short_term = export_statistics_table(
            ch,
            conn,
            database,
            "statistics_5m",
            "bucket",
            "statistics_short_term",
            stats_meta,
            args.batch_size,
        )
        now = datetime.now(UTC)
        now_lit = sql_timestamp(now, dialect)
        closed_lit = "FALSE" if dialect == "postgresql" else "0"
        end_col = "`end`" if dialect == "mysql" else '"end"'
        sink.write(
            f"INSERT INTO {_table_sql('schema_changes', dialect)} (schema_version, changed) "
            f"VALUES ({HA_SCHEMA_VERSION}, {now_lit});\n"
        )
        sink.write(
            f"INSERT INTO {_table_sql('recorder_runs', dialect)} "
            f"(start, {end_col}, closed_incorrect, created) "
            f"VALUES ({now_lit}, {now_lit}, {closed_lit}, {now_lit});\n"
        )
        latest_runs: list[float] = []
        if short_term.get("max_start_ts") is not None:
            latest_runs.append(float(short_term["max_start_ts"]))
        if hourly.get("max_start_ts") is not None:
            latest_runs.append(float(hourly["max_start_ts"]) + 55 * 60)
        if latest_runs:
            latest_ts = datetime.fromtimestamp(max(latest_runs), UTC)
            sink.write(
                f"INSERT INTO {_table_sql('statistics_runs', dialect)} (start) "
                f"VALUES ({sql_timestamp(latest_ts, dialect)});\n"
            )
        counts = {
            "states": int(state_summary["states_rows"]),
            "states_meta": len(metadata),
            "state_attributes": int(state_summary["state_attributes_rows"]),
            "events": int(event_summary["events_rows"]),
            "event_types": int(event_summary["event_types_rows"]),
            "event_data": int(event_summary["event_data_rows"]),
            "statistics_meta": len(stats_meta),
            "statistics": int(hourly["rows"]),
            "statistics_short_term": int(short_term["rows"]),
            "schema_changes": 1,
            "recorder_runs": 1,
            "statistics_runs": 1 if latest_runs else 0,
        }
        if dialect == "postgresql":
            _sync_postgresql_sequences(sink, counts)
    return {
        "mode": "export",
        "target": dialect,
        "source": {"clickhouse": ch.url, "database": database},
        "output": str(args.sql_path),
        "schema_version": HA_SCHEMA_VERSION,
        "phases": {
            "states": state_summary,
            "events": event_summary,
            "statistics": hourly,
            "statistics_5m": short_term,
        },
        "tables": counts,
        "elapsed_s": round(time.monotonic() - started, 2),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ch-url", default="http://127.0.0.1:8123")
    parser.add_argument("--ch-user", default="default")
    parser.add_argument("--ch-password", default="")
    parser.add_argument(
        "--ch-password-file",
        help="read the ClickHouse password from a file instead of the command line",
    )
    parser.add_argument("--database", default="ha")
    parser.add_argument("--target", choices=DIALECTS, required=True)
    parser.add_argument("--sql-path", required=True)
    parser.add_argument("--batch-size", type=int, default=5_000)
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="replace --sql-path if it already exists",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print source counts and target state without writing anything",
    )
    args = parser.parse_args(argv)
    if args.ch_password_file:
        args.ch_password = Path(args.ch_password_file).read_text().strip()

    ch = ClickHouse(args.ch_url, args.database, args.ch_user, args.ch_password)
    target = Path(args.sql_path).expanduser()
    if target.exists() and not args.overwrite:
        print(f"error: {target} already exists; pass --overwrite to replace it", file=sys.stderr)
        return 2
    if args.dry_run:
        try:
            counts = source_counts(ch, args.database)
        except Exception as err:  # noqa: BLE001 - report in JSON
            print(json.dumps({"mode": "export", "dry_run": True, "errors": [str(err)]}, indent=2))
            return 1
        print(
            json.dumps(
                {
                    "mode": "export",
                    "dry_run": True,
                    "target": args.target,
                    "source": {"clickhouse": ch.url, "database": args.database},
                    "source_counts": counts,
                    "output": str(target),
                    "target_exists": target.exists(),
                    "schema_version": HA_SCHEMA_VERSION,
                    "errors": [],
                },
                indent=2,
            )
        )
        return 0

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f"{target.name}.tmp-{os.getpid()}")
    if tmp_path.exists():
        tmp_path.unlink()
    try:
        summary = export_database(ch, args, tmp_path)
        os.replace(tmp_path, target)
    except Exception as err:  # noqa: BLE001 - cleanup and report
        try:
            tmp_path.unlink()
        except FileNotFoundError:
            pass
        print(json.dumps({"mode": "export", "dry_run": False, "errors": [str(err)]}, indent=2))
        return 1
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
