#!/usr/bin/env python3
"""Import Home Assistant recorder history from SQLite into ClickHouse.

Reads a Home Assistant ``home-assistant_v2.db`` directly (read-only) with the
Python stdlib ``sqlite3`` module and writes into the ClickHouse schema through
its HTTP interface. No external Python driver is required.

Example:

    python3 scripts/import_ha_sqlite.py \
        --sqlite-path /config/home-assistant_v2.db \
        --ch-url http://127.0.0.1:8123 \
        --ch-user ha --ch-password-file /run/secrets/ch_ha \
        --import-ha-statistics --chunk-size 50000

Safety behaviour mirrors ``import_ha_mysql.py``:

* ``--dry-run`` prints source counts/bounds, target state, checkpoint status and
  blocking errors as JSON and writes nothing;
* ``--resume`` continues from the ``import_checkpoint`` table; every chunk is
  written with a deterministic ``insert_deduplication_token`` so replaying the
  chunk inserted just before a crash is a no-op;
* ``--states-before`` / ``--events-before`` / ``--statistics-before`` select a
  strict timestamp cutoff for overlap with an already populated ClickHouse;
* a non-empty target is refused unless ``--resume`` or explicit cutoffs are
  passed;
* ``--rollup-only`` computes missing ``statistics_daily`` days from already
  imported ``statistics`` without reading SQLite.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import time
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:  # executed as ``python3 scripts/import_ha_sqlite.py``
    from import_ha_mysql import (
        ClickHouse,
        _blocking_phases,
        _iso,
        _render_schema,
        _statements,
        dedup_token,
        enable_dedup,
        ensure_checkpoint_table,
        load_checkpoint_phases,
        parse_timestamp,
        rollup_missing_days,
        run_rollup_only,
        set_checkpoint,
        table_count,
        target_report,
    )
except ImportError:  # imported as ``scripts.import_ha_sqlite`` in tests
    from scripts.import_ha_mysql import (
        ClickHouse,
        _blocking_phases,
        _iso,
        _render_schema,
        _statements,
        dedup_token,
        enable_dedup,
        ensure_checkpoint_table,
        load_checkpoint_phases,
        parse_timestamp,
        rollup_missing_days,
        run_rollup_only,
        set_checkpoint,
        table_count,
        target_report,
    )

from custom_components.recorder_clickhouse.rows import (  # noqa: E402
    EVENT_COLUMNS,
    STATE_COLUMNS,
    ensure_utc,
)
from custom_components.recorder_clickhouse.state_conv import to_state_num  # noqa: E402

SCHEMA = ROOT / "custom_components" / "recorder_clickhouse" / "schema.sql"

STATES_SQL = (
    "SELECT s.state_id, m.entity_id, s.state, a.shared_attrs, "
    "{legacy_attr} AS legacy_attributes, s.last_updated_ts, s.last_changed_ts, "
    "s.context_id_bin, s.context_user_id_bin, s.context_parent_id_bin, s.origin_idx "
    "FROM states AS s "
    "INNER JOIN states_meta AS m ON s.metadata_id = m.metadata_id "
    "LEFT JOIN state_attributes AS a ON s.attributes_id = a.attributes_id"
)
EVENTS_SQL = (
    "SELECT e.event_id, et.event_type, d.shared_data, {legacy_event_type} AS legacy_type, "
    "{legacy_event_data} AS legacy_data, e.time_fired_ts, e.context_id_bin, "
    "e.context_user_id_bin, e.context_parent_id_bin, e.origin_idx "
    "FROM events AS e "
    "LEFT JOIN event_types AS et ON e.event_type_id = et.event_type_id "
    "LEFT JOIN event_data AS d ON e.data_id = d.data_id"
)
STATS_SQL = (
    "SELECT m.statistic_id, s.start_ts, s.{mean_col}, s.{min_col}, s.{max_col}, "
    "s.{state_col}, s.{sum_col} "
    "FROM {table} AS s "
    "INNER JOIN statistics_meta AS m ON s.metadata_id = m.id"
)

STAGE_DDL = """
CREATE TABLE {database}.{name}
(
    statistic_id String,
    start_ts DateTime64(3, 'UTC'),
    mean Nullable(Float64),
    min Nullable(Float64),
    max Nullable(Float64),
    state Nullable(Float64),
    sum Nullable(Float64)
)
ENGINE = MergeTree
ORDER BY (statistic_id, start_ts)
"""

HA_STATS_TARGETS = (
    ("statistics", "statistics", "hour", "_stage_sqlite_statistics"),
    (
        "statistics_5m",
        "statistics_short_term",
        "bucket",
        "_stage_sqlite_statistics_short_term",
    ),
)


class ImportErrorWithHint(RuntimeError):
    """Raised when the SQLite source is missing or incompatible."""


# ---------------------------------------------------------------------------
# SQLite helpers
# ---------------------------------------------------------------------------


def connect_sqlite(path: str) -> sqlite3.Connection:
    absolute = Path(path).expanduser().resolve()
    if not absolute.is_file():
        raise ImportErrorWithHint(f"SQLite database not found: {absolute}")
    uri = f"file:{quote(str(absolute))}?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=30)


def table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ? LIMIT 1",
        (table,),
    ).fetchone()
    return row is not None


def columns(conn: sqlite3.Connection, table: str) -> set[str]:
    if not table_exists(conn, table):
        return set()
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})")}


def _require_tables(conn: sqlite3.Connection, tables: Iterable[str]) -> None:
    missing = [table for table in tables if not table_exists(conn, table)]
    if missing:
        raise ImportErrorWithHint(
            "SQLite database is missing recorder tables: " + ", ".join(missing)
        )


def _sqlite_source_number(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):
        return None
    return number


def _sqlite_timestamp(value: Any) -> datetime:
    number = _sqlite_source_number(value)
    if number is None:
        return datetime.fromtimestamp(0, UTC)
    return datetime.fromtimestamp(number, UTC)


def _sqlite_timestamp_or_none(value: Any) -> datetime | None:
    number = _sqlite_source_number(value)
    if number is None:
        return None
    return datetime.fromtimestamp(number, UTC)


def _tsv_value(value: Any) -> str:
    if value is None:
        return "\\N"
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, datetime):
        return ensure_utc(value).strftime("%Y-%m-%d %H:%M:%S.%f")
    text = str(value)
    return text.replace("\\", "\\\\").replace("\t", "\\t").replace("\n", "\\n").replace("\r", "\\r")


def _tsv_line(values: Iterable[Any]) -> str:
    return "\t".join(_tsv_value(value) for value in values)


def _bin_hex(value: Any, *, nullable: bool) -> str | None:
    if value is None or value == b"" or value == "":
        return None if nullable else ""
    if isinstance(value, (bytes, bytearray, memoryview)):
        return bytes(value).hex()
    return str(value).lower()


def _legacy_expr(columns_set: set[str], column: str, alias: str) -> str:
    return f"{alias}.{column}" if column in columns_set else "NULL"


def _mysql_quote(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


# ---------------------------------------------------------------------------
# Reporting and preflight
# ---------------------------------------------------------------------------


def source_name(path: str) -> str:
    return "sqlite:" + str(Path(path).expanduser().resolve())


def fingerprint(args: argparse.Namespace) -> dict[str, Any]:
    return {
        "source": source_name(args.sqlite_path),
        "database": args.database,
        "states_before": _iso(args.states_before),
        "events_before": _iso(args.events_before),
        "statistics_before": _iso(args.statistics_before),
        "chunk_size": args.chunk_size,
    }


def _range_stats(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...]) -> dict[str, Any]:
    row = conn.execute(sql, params).fetchone()
    if row is None:
        return {"rows": 0, "min_ts": None, "max_ts": None}
    count = int(row[0] or 0)
    return {
        "rows": count,
        "min_ts": _sqlite_source_number(row[1]) if count else None,
        "max_ts": _sqlite_source_number(row[2]) if count else None,
    }


def sqlite_source_report(
    conn: sqlite3.Connection, args: argparse.Namespace, ha_min_ts: float
) -> dict[str, Any]:
    report: dict[str, Any] = {}
    _require_tables(
        conn,
        (
            "states",
            "states_meta",
            "state_attributes",
            "events",
            "event_types",
            "event_data",
            "statistics_meta",
            "statistics",
            "statistics_short_term",
        ),
    )
    states_where = ""
    states_params: list[Any] = []
    if args.states_before is not None:
        states_where = " WHERE last_updated_ts < ?"
        states_params.append(args.states_before.timestamp())
    report["states"] = _range_stats(
        conn,
        "SELECT count(), min(last_updated_ts), max(last_updated_ts) FROM states" + states_where,
        tuple(states_params),
    )
    events_where = ["COALESCE(et.event_type, '') != 'state_changed'"]
    events_params: list[Any] = []
    if args.events_before is not None:
        events_where.append("e.time_fired_ts < ?")
        events_params.append(args.events_before.timestamp())
    report["events"] = _range_stats(
        conn,
        "SELECT count(), min(e.time_fired_ts), max(e.time_fired_ts) "
        "FROM events AS e LEFT JOIN event_types AS et "
        "ON e.event_type_id = et.event_type_id WHERE " + " AND ".join(events_where),
        tuple(events_params),
    )
    report["states_meta"] = {
        "rows": int(conn.execute("SELECT count() FROM states_meta").fetchone()[0] or 0)
    }
    report["statistics_meta"] = {
        "rows": int(conn.execute("SELECT count() FROM statistics_meta").fetchone()[0] or 0)
    }
    for table in ("statistics", "statistics_short_term"):
        where = ["s.start_ts >= ?"]
        params: list[Any] = [ha_min_ts]
        if args.statistics_before is not None:
            where.append("s.start_ts < ?")
            params.append(args.statistics_before.timestamp())
        report[table] = _range_stats(
            conn,
            "SELECT count(), min(s.start_ts), max(s.start_ts) "
            f"FROM {table} AS s INNER JOIN statistics_meta AS m "
            "ON s.metadata_id = m.id WHERE " + " AND ".join(where),
            tuple(params),
        )
    return report


def preflight(
    args: argparse.Namespace,
    target: dict[str, Any],
    checkpoint: dict[str, tuple[int, str]],
    source: str,
) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    warnings: list[str] = []
    expected = fingerprint(args)
    meta = checkpoint.get("meta")
    tables = target["tables"]
    if args.resume:
        if meta is None:
            blocking = _blocking_phases(args, tables)
            if blocking:
                errors.append(
                    f"--resume: no checkpoint metadata for {source!r}; target already has data "
                    f"for {', '.join(blocking)}; pass cutoff options or use a clean database"
                )
        else:
            try:
                saved = json.loads(meta[1])
            except (TypeError, ValueError):
                errors.append(
                    "checkpoint metadata is corrupt; remove import_checkpoint rows or use a clean database"
                )
            else:
                changed = [
                    key
                    for key in sorted(set(expected) | set(saved))
                    if expected.get(key) != saved.get(key)
                ]
                if changed:
                    errors.append(
                        "--resume options differ from the original import: "
                        + ", ".join(changed)
                        + "; reuse the original flags or start a new import"
                    )
    else:
        if meta is not None:
            errors.append(f"import checkpoint for {source!r} exists; use --resume to continue it")
        else:
            blocking = _blocking_phases(args, tables)
            if blocking:
                errors.append(
                    "target ClickHouse database already contains rows in "
                    + ", ".join(blocking)
                    + "; pass --states-before/--events-before/--statistics-before "
                    "cutoff(s), use a clean database, or --resume for a previous import"
                )
            if args.import_ha_statistics and tables["statistics_daily"]["rows"] > 0:
                warnings.append(
                    "statistics_daily already has rows; only missing days will be rolled up"
                )
    return errors, warnings


def build_dry_run_report(
    ch: ClickHouse,
    conn: sqlite3.Connection,
    args: argparse.Namespace,
    source: str,
    schema: str,
    ha_min_ts: float,
) -> dict[str, Any]:
    errors: list[str] = []
    warnings: list[str] = []
    target = target_report(ch)
    checkpoint: dict[str, tuple[int, str]] = {}
    try:
        checkpoint = load_checkpoint_phases(ch, source)
    except Exception as err:  # noqa: BLE001 - report probe failure in JSON
        errors.append(f"checkpoint probe failed: {err}")
    try:
        source_stats: dict[str, Any] | None = sqlite_source_report(conn, args, ha_min_ts)
    except Exception as err:  # noqa: BLE001 - bad/missing SQLite schema
        source_stats = None
        errors.append(f"SQLite probe failed: {err}")
    preflight_errors, preflight_warnings = preflight(args, target, checkpoint, source)
    errors.extend(preflight_errors)
    warnings.extend(preflight_warnings)
    return {
        "mode": "dry-run",
        "dry_run": True,
        "database": args.database,
        "source": source,
        "cutoffs": {
            "states_before": _iso(args.states_before),
            "events_before": _iso(args.events_before),
            "statistics_before": _iso(args.statistics_before),
        },
        "would_apply_schema_statements": len(_statements(_render_schema(schema, args.database))),
        "would_import_ha_statistics": args.import_ha_statistics,
        "resume": args.resume,
        "source_counts": source_stats,
        "target": target,
        "checkpoint": {
            "exists": "meta" in checkpoint,
            "phases": {phase: entry[0] for phase, entry in sorted(checkpoint.items())},
        },
        "warnings": warnings,
        "errors": errors,
    }


# ---------------------------------------------------------------------------
# Import phases
# ---------------------------------------------------------------------------


def _insert_rows(
    ch: ClickHouse,
    table: str,
    columns_sql: Iterable[str],
    lines: list[str],
    *,
    token: str | None = None,
) -> None:
    if not lines:
        return
    sql = (
        f"INSERT INTO {ch.database}.{table} ({', '.join(columns_sql)}) FORMAT TSV\n"
        + "\n".join(lines)
        + "\n"
    )
    settings = {"insert_deduplication_token": token} if token else None
    ch.execute(sql, settings=settings)


def run_states_phase(
    ch: ClickHouse,
    conn: sqlite3.Connection,
    args: argparse.Namespace,
    source: str,
    phases: dict[str, tuple[int, str]],
) -> dict[str, Any]:
    before = table_count(ch, "states")
    if args.skip_states:
        print("states: skipped (--skip-states)", flush=True)
        return {
            "skipped": True,
            "rows_before": before,
            "rows_after": before,
            "rows_added": 0,
        }
    _require_tables(conn, ("states", "states_meta", "state_attributes"))
    state_cols = columns(conn, "states")
    row = conn.execute("SELECT min(state_id), max(state_id) FROM states").fetchone()
    min_id = int(row[0]) if row and row[0] is not None else 0
    max_id = int(row[1]) if row and row[1] is not None else 0
    if max_id <= 0:
        print("states: source has no state rows", flush=True)
        return {
            "rows_before": before,
            "rows_after": before,
            "rows_added": 0,
            "chunks_run": 0,
        }
    base_sql = STATES_SQL.format(legacy_attr=_legacy_expr(state_cols, "attributes", "s"))
    extra_where = ""
    extra_params: list[Any] = []
    if args.states_before is not None:
        extra_where = " AND s.last_updated_ts < ?"
        extra_params.append(args.states_before.timestamp())
    cutoff = f", last_updated_ts < {_iso(args.states_before)}" if args.states_before else ""
    checkpoint = phases.get("states")
    last_hi = checkpoint[0] if checkpoint is not None else min_id - 1
    last_hi = max(last_hi, min_id - 1)
    print(
        f"importing states for state_id {min_id}..{max_id} starting after {last_hi}{cutoff}",
        flush=True,
    )
    started = time.monotonic()
    chunks = 0
    while last_hi < max_id:
        lo = last_hi
        hi = min(lo + args.chunk_size, max_id)
        rows = conn.execute(
            base_sql
            + " WHERE s.state_id > ? AND s.state_id <= ?"
            + extra_where
            + " ORDER BY s.state_id",
            (lo, hi, *extra_params),
        )
        lines: list[str] = []
        for (
            _state_id,
            entity_id,
            state,
            shared_attrs,
            legacy_attrs,
            last_updated,
            last_changed,
            context_id,
            context_user,
            context_parent,
            origin_idx,
        ) in rows:
            state_text = state or ""
            attributes = shared_attrs or legacy_attrs or "{}"
            values = (
                entity_id or "",
                state_text,
                to_state_num(state_text),
                attributes,
                _sqlite_timestamp(last_updated),
                _sqlite_timestamp_or_none(last_changed),
                _bin_hex(context_id, nullable=False),
                _bin_hex(context_user, nullable=True),
                _bin_hex(context_parent, nullable=True),
                int(origin_idx or 0),
            )
            lines.append(_tsv_line(values))
        token = dedup_token(source, "states", lo, hi, _iso(args.states_before))
        _insert_rows(ch, "states", STATE_COLUMNS, lines, token=token)
        last_hi = hi
        chunks += 1
        set_checkpoint(ch, source, "states", last_hi)
        phases["states"] = (last_hi, "")
        total = table_count(ch, "states")
        print(
            f"  states state_id<={hi}/{max_id}: {total} rows total "
            f"({chunks} chunks, {time.monotonic() - started:.1f}s)",
            flush=True,
        )
    after = table_count(ch, "states")
    elapsed = time.monotonic() - started
    print(
        f"states done: +{after - before} rows ({before} -> {after}) in {elapsed:.1f}s",
        flush=True,
    )
    return {
        "rows_before": before,
        "rows_after": after,
        "rows_added": after - before,
        "last_state_id": last_hi,
        "chunks_run": chunks,
        "elapsed_s": round(elapsed, 2),
    }


def run_events_phase(
    ch: ClickHouse,
    conn: sqlite3.Connection,
    args: argparse.Namespace,
    source: str,
    phases: dict[str, tuple[int, str]],
) -> dict[str, Any]:
    before = table_count(ch, "events")
    if args.skip_events:
        print("events: skipped (--skip-events)", flush=True)
        return {
            "skipped": True,
            "rows_before": before,
            "rows_after": before,
            "rows_added": 0,
        }
    _require_tables(conn, ("events", "event_types", "event_data"))
    event_cols = columns(conn, "events")
    row = conn.execute("SELECT min(event_id), max(event_id) FROM events").fetchone()
    min_id = int(row[0]) if row and row[0] is not None else 0
    max_id = int(row[1]) if row and row[1] is not None else 0
    if max_id <= 0:
        print("events: source has no event rows", flush=True)
        return {
            "rows_before": before,
            "rows_after": before,
            "rows_added": 0,
            "chunks_run": 0,
        }
    base_sql = EVENTS_SQL.format(
        legacy_event_type=_legacy_expr(event_cols, "event_type", "e"),
        legacy_event_data=_legacy_expr(event_cols, "event_data", "e"),
    )
    where = " WHERE e.event_id > ? AND e.event_id <= ?"
    extra_where = ""
    extra_params: list[Any] = []
    if args.events_before is not None:
        extra_where = " AND e.time_fired_ts < ?"
        extra_params.append(args.events_before.timestamp())
    exclude_where = (
        " AND COALESCE(et.event_type, "
        + _legacy_expr(event_cols, "event_type", "e")
        + ", '') != 'state_changed'"
    )
    cutoff = f", time_fired_ts < {_iso(args.events_before)}" if args.events_before else ""
    checkpoint = phases.get("events")
    last_hi = checkpoint[0] if checkpoint is not None else min_id - 1
    last_hi = max(last_hi, min_id - 1)
    print(
        f"importing events for event_id {min_id}..{max_id} starting after {last_hi}{cutoff}",
        flush=True,
    )
    started = time.monotonic()
    chunks = 0
    while last_hi < max_id:
        lo = last_hi
        hi = min(lo + args.chunk_size, max_id)
        rows = conn.execute(
            base_sql + where + extra_where + exclude_where + " ORDER BY e.event_id",
            (lo, hi, *extra_params),
        )
        lines: list[str] = []
        for (
            _event_id,
            event_type,
            shared_data,
            legacy_type,
            legacy_data,
            time_fired,
            context_id,
            context_user,
            context_parent,
            origin_idx,
        ) in rows:
            event_type_text = event_type or legacy_type or ""
            event_data = shared_data or legacy_data or "{}"
            values = (
                event_type_text,
                event_data,
                _sqlite_timestamp(time_fired),
                int(origin_idx or 0),
                _bin_hex(context_id, nullable=False),
                _bin_hex(context_user, nullable=True),
                _bin_hex(context_parent, nullable=True),
            )
            lines.append(_tsv_line(values))
        token = dedup_token(source, "events", lo, hi, _iso(args.events_before))
        _insert_rows(ch, "events", EVENT_COLUMNS, lines, token=token)
        last_hi = hi
        chunks += 1
        set_checkpoint(ch, source, "events", last_hi)
        phases["events"] = (last_hi, "")
        total = table_count(ch, "events")
        print(
            f"  events event_id<={hi}/{max_id}: {total} rows total "
            f"({chunks} chunks, {time.monotonic() - started:.1f}s)",
            flush=True,
        )
    after = table_count(ch, "events")
    elapsed = time.monotonic() - started
    print(
        f"events done: +{after - before} rows ({before} -> {after}) in {elapsed:.1f}s",
        flush=True,
    )
    return {
        "rows_before": before,
        "rows_after": after,
        "rows_added": after - before,
        "last_event_id": last_hi,
        "chunks_run": chunks,
        "elapsed_s": round(elapsed, 2),
    }


def run_statistics_meta_phase(
    ch: ClickHouse,
    conn: sqlite3.Connection,
    args: argparse.Namespace,
    source: str,
    phases: dict[str, tuple[int, str]],
) -> dict[str, Any]:
    before = table_count(ch, "statistics_meta")
    checkpoint = phases.get("statistics_meta")
    if checkpoint is not None and checkpoint[0] >= 1:
        print("statistics_meta: already imported (checkpoint), skipping", flush=True)
        return {
            "skipped": True,
            "rows_before": before,
            "rows_after": before,
            "rows_added": 0,
        }
    _require_tables(conn, ("statistics_meta",))
    print("importing statistics_meta", flush=True)
    started = time.monotonic()
    meta_cols = columns(conn, "statistics_meta")
    mean_type_expr = (
        "COALESCE(mean_type, CASE WHEN has_sum THEN 0 ELSE 1 END)"
        if "mean_type" in meta_cols
        else "CASE WHEN has_sum THEN 0 ELSE 1 END"
    )
    lines: list[str] = []
    for row in conn.execute(
        "SELECT statistic_id, COALESCE(source, 'recorder'), unit_of_measurement, "
        f"unit_class, has_mean, has_sum, {mean_type_expr}, name "
        "FROM statistics_meta ORDER BY id"
    ):
        lines.append(
            _tsv_line(
                (
                    row[0] or "",
                    row[1] or "recorder",
                    row[2],
                    row[3],
                    bool(row[4]) if row[4] is not None else True,
                    bool(row[5]) if row[5] is not None else False,
                    int(row[6]) if row[6] is not None else 1,
                    row[7],
                    datetime.now(UTC),
                )
            )
        )
    token = dedup_token(source, "statistics_meta")
    _insert_rows(
        ch,
        "statistics_meta",
        (
            "statistic_id",
            "source",
            "unit_of_measurement",
            "unit_class",
            "has_mean",
            "has_sum",
            "mean_type",
            "name",
            "updated_ts",
        ),
        lines,
        token=token,
    )
    set_checkpoint(ch, source, "statistics_meta", 1)
    phases["statistics_meta"] = (1, "")
    after = table_count(ch, "statistics_meta")
    elapsed = time.monotonic() - started
    print(
        f"statistics_meta done: +{after - before} rows ({before} -> {after}) in {elapsed:.1f}s",
        flush=True,
    )
    return {
        "rows_before": before,
        "rows_after": after,
        "rows_added": after - before,
        "elapsed_s": round(elapsed, 2),
    }


def _stage_statistics_rows(
    ch: ClickHouse,
    conn: sqlite3.Connection,
    table: str,
    stage: str,
    args: argparse.Namespace,
    ha_min_ts: float,
) -> int:
    _require_tables(conn, (table, "statistics_meta"))
    ch.execute(f"DROP TABLE IF EXISTS {ch.database}.{stage}")
    ch.execute(STAGE_DDL.format(database=ch.database, name=stage))
    cols = columns(conn, table)
    if not cols:
        raise ImportErrorWithHint(f"SQLite table not found: {table}")
    sql = STATS_SQL.format(
        table=table,
        mean_col=_mysql_quote("mean"),
        min_col=_mysql_quote("min"),
        max_col=_mysql_quote("max"),
        state_col=_mysql_quote("state"),
        sum_col=_mysql_quote("sum"),
    )
    where = ["s.start_ts >= ?"]
    params: list[Any] = [ha_min_ts]
    if args.statistics_before is not None:
        where.append("s.start_ts < ?")
        params.append(args.statistics_before.timestamp())
    cursor = conn.execute(sql + " WHERE " + " AND ".join(where), tuple(params))
    staged = 0
    while batch := cursor.fetchmany(args.chunk_size):
        lines: list[str] = []
        for (
            statistic_id,
            start_ts,
            mean,
            min_value,
            max_value,
            state,
            total,
        ) in batch:
            values = (
                statistic_id or "",
                _sqlite_timestamp(start_ts),
                _sqlite_source_number(mean),
                _sqlite_source_number(min_value),
                _sqlite_source_number(max_value),
                _sqlite_source_number(state),
                _sqlite_source_number(total),
            )
            lines.append(_tsv_line(values))
        _insert_rows(
            ch,
            stage,
            ("statistic_id", "start_ts", "mean", "min", "max", "state", "sum"),
            lines,
        )
        staged += len(batch)
        print(f"  {stage}: staged {staged} rows", flush=True)
    return staged


def run_ha_statistics_phase(
    ch: ClickHouse,
    conn: sqlite3.Connection,
    args: argparse.Namespace,
    source: str,
    phases: dict[str, tuple[int, str]],
    ha_min_ts: float,
) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for target, source_table, bucket, stage in HA_STATS_TARGETS:
        before = table_count(ch, target)
        checkpoint = phases.get(target)
        if checkpoint is not None and checkpoint[0] >= 1:
            print(f"{target}: already imported (checkpoint), skipping", flush=True)
            results[target] = {
                "skipped": True,
                "rows_before": before,
                "rows_after": before,
                "rows_added": 0,
            }
            continue
        cutoff = f", start_ts < {_iso(args.statistics_before)}" if args.statistics_before else ""
        print(f"importing HA {target} from SQLite {source_table}{cutoff}", flush=True)
        started = time.monotonic()
        staged = _stage_statistics_rows(ch, conn, source_table, stage, args, ha_min_ts)
        token = dedup_token(source, target, _iso(args.statistics_before))
        ch.execute(
            f"INSERT INTO {ch.database}.{target} "
            f"(entity_id, {bucket}, min_state, max_state, mean_state, sum_state, samples, "
            "first_state, last_state_num, last_state_text, max_updated_ts) "
            "SELECT "
            "statistic_id, start_ts, "
            "minState(min), maxState(max), avgState(mean), sumState(mean), countState(), "
            "argMinState(min, start_ts), argMaxState(state, start_ts), "
            "argMaxState(CAST('' AS String), start_ts), maxState(start_ts) "
            f"FROM {ch.database}.{stage} "
            "GROUP BY statistic_id, start_ts",
            settings={"insert_deduplication_token": token},
        )
        ch.execute(f"DROP TABLE IF EXISTS {ch.database}.{stage}")
        set_checkpoint(ch, source, target, 1)
        phases[target] = (1, "")
        after = table_count(ch, target)
        elapsed = time.monotonic() - started
        print(
            f"{target} done: +{after - before} rows ({before} -> {after}) in {elapsed:.1f}s",
            flush=True,
        )
        results[target] = {
            "rows_before": before,
            "rows_after": after,
            "rows_added": after - before,
            "rows_staged": staged,
            "elapsed_s": round(elapsed, 2),
        }
    return results


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def apply_schema(ch: ClickHouse, args: argparse.Namespace, schema: str) -> None:
    for statement in _statements(_render_schema(schema, args.database)):
        ch.execute(statement)
    if args.no_ttl:
        ch.execute(f"ALTER TABLE {ch.database}.states REMOVE TTL")
        ch.execute(f"ALTER TABLE {ch.database}.events REMOVE TTL")


def run_import(
    ch: ClickHouse, conn: sqlite3.Connection, args: argparse.Namespace, schema: str
) -> int:
    started = time.monotonic()
    source = source_name(args.sqlite_path)
    ha_min_ts = (datetime.now(UTC) - timedelta(days=3650)).timestamp()

    target_before = target_report(ch)
    checkpoint = load_checkpoint_phases(ch, source)
    errors, warnings = preflight(args, target_before, checkpoint, source)
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    if errors:
        for error in errors:
            print(f"error: {error}", file=sys.stderr)
        return 2

    apply_schema(ch, args, schema)
    ensure_checkpoint_table(ch)
    phases = checkpoint if args.resume else {}
    if "meta" not in phases:
        meta_value = json.dumps(fingerprint(args), sort_keys=True)
        set_checkpoint(ch, source, "meta", 0, meta_value)
        phases["meta"] = (0, meta_value)

    dedup_tables = ["states", "events", "statistics_meta", "statistics", "statistics_5m"]
    enable_dedup(ch, dedup_tables)
    summary_phases: dict[str, Any] = {}
    summary_phases["statistics_meta"] = run_statistics_meta_phase(ch, conn, args, source, phases)
    summary_phases["states"] = run_states_phase(ch, conn, args, source, phases)
    summary_phases["events"] = run_events_phase(ch, conn, args, source, phases)
    if args.import_ha_statistics:
        summary_phases.update(run_ha_statistics_phase(ch, conn, args, source, phases, ha_min_ts))
        summary_phases["daily"] = rollup_missing_days(ch)

    tables = {
        table: table_count(ch, table)
        for table in (
            "states",
            "events",
            "statistics_meta",
            "statistics",
            "statistics_5m",
            "statistics_daily",
        )
    }
    summary = {
        "mode": "import",
        "source": source,
        "database": args.database,
        "resumed": args.resume,
        "cutoffs": {
            "states_before": _iso(args.states_before),
            "events_before": _iso(args.events_before),
            "statistics_before": _iso(args.statistics_before),
        },
        "phases": summary_phases,
        "tables": tables,
        "elapsed_s": round(time.monotonic() - started, 2),
        **tables,
    }
    print(json.dumps(summary, indent=2))
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--sqlite-path",
        help="path to Home Assistant home-assistant_v2.db (not needed for --rollup-only)",
    )
    parser.add_argument("--ch-url", default="http://127.0.0.1:8123")
    parser.add_argument("--ch-user", default="default")
    parser.add_argument("--ch-password", default="")
    parser.add_argument(
        "--ch-password-file",
        help="read the ClickHouse password from a file instead of the command line",
    )
    parser.add_argument("--database", default="ha")
    parser.add_argument(
        "--chunk-size",
        type=int,
        default=50_000,
        help="SQLite rows per state_id/event_id/statistics batch",
    )
    parser.add_argument("--skip-states", action="store_true")
    parser.add_argument("--skip-events", action="store_true")
    parser.add_argument(
        "--import-ha-statistics",
        action="store_true",
        help="copy statistics/statistics_short_term into statistics/statistics_5m",
    )
    parser.add_argument("--schema-only", action="store_true")
    parser.add_argument(
        "--no-ttl",
        action="store_true",
        help="remove states/events TTL before importing (keeps the full history)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print the migration plan, counts and blocking errors; write nothing",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="continue a previous import from its import_checkpoint state",
    )
    parser.add_argument(
        "--rollup-only",
        action="store_true",
        help="only compute missing statistics_daily days from imported hourly statistics",
    )
    parser.add_argument(
        "--states-before",
        type=parse_timestamp,
        help="import SQLite states strictly before this UTC timestamp (overlap cutoff)",
    )
    parser.add_argument(
        "--events-before",
        type=parse_timestamp,
        help="import SQLite events strictly before this UTC timestamp (overlap cutoff)",
    )
    parser.add_argument(
        "--statistics-before",
        type=parse_timestamp,
        help="import HA statistics with start_ts strictly before this UTC timestamp",
    )
    args = parser.parse_args()
    if args.ch_password_file:
        args.ch_password = Path(args.ch_password_file).read_text().strip()

    ch = ClickHouse(args.ch_url, args.database, args.ch_user, args.ch_password)
    schema = SCHEMA.read_text(encoding="utf-8")

    if args.schema_only:
        if args.dry_run:
            print(
                json.dumps(
                    {
                        "mode": "schema-only",
                        "dry_run": True,
                        "database": args.database,
                        "statements": len(_statements(_render_schema(schema, args.database))),
                    },
                    indent=2,
                )
            )
            return 0
        apply_schema(ch, args, schema)
        print("schema applied")
        return 0

    if args.rollup_only:
        return run_rollup_only(ch, args)

    if not args.sqlite_path:
        parser.error("--sqlite-path is required unless --rollup-only/--schema-only is used")

    ha_min_ts = (datetime.now(UTC) - timedelta(days=3650)).timestamp()
    source = source_name(args.sqlite_path)
    try:
        conn = connect_sqlite(args.sqlite_path)
    except Exception as err:  # noqa: BLE001
        print(f"error: {err}", file=sys.stderr)
        return 2
    try:
        if args.dry_run:
            report = build_dry_run_report(ch, conn, args, source, schema, ha_min_ts)
            print(json.dumps(report, indent=2))
            return 1 if report["errors"] else 0
        return run_import(ch, conn, args, schema)
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
