#!/usr/bin/env python3
"""Import Home Assistant recorder history from PostgreSQL into ClickHouse.

ClickHouse pulls the rows itself through the ``postgresql()`` table function, so
no PostgreSQL driver is needed on the machine running the import. Chunks are selected
by primary key (``states_meta.metadata_id`` for states, ``events.event_id`` for
events): that works on a stock PostgreSQL database (HA recorder schema) without extra indexes and
keeps ClickHouse parts bounded.

Example (both databases reachable from the ClickHouse server):

    python3 scripts/import_ha_postgres.py \
        --pg-host 127.0.0.1 --pg-port 5432 \
        --pg-user ha_ro --pg-password-file /run/secrets/pg_ha_ro \
        --ch-url http://127.0.0.1:8124 \
        --ch-user ha --ch-password-file /run/secrets/ch_ha \
        --chunk-size 2000000

The importer sets ``log_queries=0`` so PostgreSQL credentials embedded in the
``postgresql()`` table function are not written to ``system.query_log``. Use a
dedicated read-only PostgreSQL user (``GRANT SELECT`` on the HA recorder
tables, default schema ``public``) and remove that grant after the import.

The script creates the ClickHouse schema if missing, stages the lookup tables
(states_meta, state_attributes, event_types, event_data), imports states and
events, and optionally copies the existing ``statistics`` /
``statistics_short_term`` rows into ``stats_postgres`` / ``stats_short_postgres`` as
an oracle for comparing the materialized views with what Home Assistant
computed.

Safety features:

* ``--dry-run`` prints source counts/bounds, target state, checkpoint status and
  blocking errors without writing anything;
* ``--resume`` continues a previous import from the ``import_checkpoint`` table.
  Every chunk uses a deterministic ``insert_deduplication_token``, so retrying
  a chunk that was inserted just before a crash is a no-op instead of creating
  duplicates;
* a non-empty target database is refused unless the user explicitly resumes or
  passes a cutoff (``--states-before`` / ``--events-before`` /
  ``--statistics-before``) to import only older PostgreSQL rows;
* ``--rollup-only`` recomputes missing ``statistics_daily`` days from already
  imported hourly statistics without touching states/events or requiring PostgreSQL.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SCHEMA = ROOT / "custom_components" / "recorder_clickhouse" / "schema.sql"

CHECKPOINT_TABLE = "import_checkpoint"
DEDUP_WINDOW = 10_000


def esc(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


class ClickHouse:
    def __init__(self, url: str, database: str, user: str = "default", password: str = "") -> None:
        self.url = url.rstrip("/")
        self.database = database
        self.headers: dict[str, str] = {}
        if user:
            self.headers["X-ClickHouse-User"] = user
        if password:
            self.headers["X-ClickHouse-Key"] = password

    def execute(
        self,
        sql: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: int = 7200,
        settings: dict[str, Any] | None = None,
    ) -> str:
        # No default database: the DDL creates it, and every statement uses
        # fully qualified names. Do not persist migration queries in
        # system.query_log: postgresql() contains the PostgreSQL credentials.
        query: dict[str, Any] = {"log_queries": "0", "log_query_threads": "0"}
        for key, value in (settings or {}).items():
            query[key] = "1" if value is True else "0" if value is False else str(value)
        for key, value in (params or {}).items():
            if isinstance(value, datetime):
                value = value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
            query[f"param_{key}"] = str(value)
        url = f"{self.url}/?{urllib.parse.urlencode(query)}"
        request = urllib.request.Request(url, data=sql.encode("utf-8"), headers=self.headers)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read().decode("utf-8")
        except urllib.error.HTTPError as err:
            body = err.read().decode("utf-8", "replace")
            raise RuntimeError(f"ClickHouse error {err.code}: {body}") from err

    def scalar(self, sql: str, params: dict[str, Any] | None = None) -> str:
        return self.execute(sql, params).strip().split("\t")[0]

    def query(self, sql: str, params: dict[str, Any] | None = None) -> list[tuple[str, ...]]:
        out = self.execute(sql, params)
        return [tuple(line.split("\t")) for line in out.splitlines() if line]


def pg_hex(column: str, *, nullable: bool) -> str:
    """Convert a PostgreSQL BYTEA column (rendered as ``\\xHEX``) to HA hex.

    ClickHouse's ``postgresql()`` table function exposes BYTEA as a String in
    PostgreSQL's text output format (``\\x0a0b...``), unlike ``mysql()`` which
    exposes binary columns as raw bytes. ``substring(..., 3)`` skips the ``\\x``.
    """
    expr = f"lower(ifNull(substring({column}, 3), ''))"
    return f"nullIf({expr}, '')" if nullable else expr


def postgresql_table(args: argparse.Namespace, table: str) -> str:
    return (
        "postgresql("
        f"'{esc(args.pg_host)}:{args.pg_port}', "
        f"'{esc(args.pg_database)}', "
        f"'{esc(table)}', "
        f"'{esc(args.pg_user)}', "
        f"'{esc(args.pg_password)}'"
        ")"
    )


STATES_SQL = """
INSERT INTO {database}.states
    (entity_id, state, state_num, attributes, last_updated_ts,
     last_changed_ts, context_id, context_user_id, context_parent_id, origin_idx)
SELECT
    m.entity_id,
    coalesce(s.state, ''),
    multiIf(
        s.state IS NULL, NULL,
        lowerUTF8(trimBoth(s.state)) IN
            ('', 'unknown', 'unavailable', 'none', 'null', 'nan', 'inf', '-inf', '+inf'), NULL,
        lowerUTF8(trimBoth(s.state)) IN
            ('on', 'true', 'yes', 'open', 'locked', 'home'), 1.0,
        lowerUTF8(trimBoth(s.state)) IN
            ('off', 'false', 'no', 'closed', 'unlocked', 'not_home'), 0.0,
        NOT isFinite(toFloat64OrNull(trimBoth(s.state))), NULL,
        toFloat64OrNull(trimBoth(s.state))
    ),
    coalesce(nullIf(a.shared_attrs, ''), nullIf(s.attributes, ''), '{{}}'),
    toDateTime64(s.last_updated_ts, 3, 'UTC'),
    -- Keep the same delta encoding as Home Assistant: NULL = the state
    -- changed at this update, non-null = unchanged since that timestamp.
    if(s.last_changed_ts IS NULL, NULL,
       toDateTime64(s.last_changed_ts, 3, 'UTC')),
    {context_id},
    {context_user_id},
    {context_parent_id},
    toUInt8(coalesce(s.origin_idx, 0))
FROM {source_states} AS s
INNER JOIN {database}._stage_states_meta AS m ON s.metadata_id = m.metadata_id
LEFT JOIN {database}._stage_attributes AS a ON s.attributes_id = a.attributes_id
WHERE s.metadata_id > {{lo:Int64}} AND s.metadata_id <= {{hi:Int64}}{extra_where}
"""

EVENTS_SQL = """
INSERT INTO {database}.events
    (event_type, event_data, time_fired_ts, origin_idx,
     context_id, context_user_id, context_parent_id)
SELECT
    coalesce(et.event_type, ''),
    coalesce(d.shared_data, '{{}}'),
    toDateTime64(e.time_fired_ts, 3, 'UTC'),
    toUInt8(coalesce(e.origin_idx, 0)),
    {context_id},
    {context_user_id},
    {context_parent_id}
FROM {source_events} AS e
LEFT JOIN {database}._stage_event_types AS et ON e.event_type_id = et.event_type_id
LEFT JOIN {database}._stage_event_data AS d ON e.data_id = d.data_id
WHERE e.event_id > {{lo:Int64}} AND e.event_id <= {{hi:Int64}}
  AND coalesce(et.event_type, '') != 'state_changed'{extra_where}
"""

STATS_DDL = """
CREATE TABLE {database}.{name}
(
    statistic_id LowCardinality(String),
    start        DateTime('UTC'),
    mean         Nullable(Float64),
    min          Nullable(Float64),
    max          Nullable(Float64),
    state        Nullable(Float64),
    total        Nullable(Float64),
    last_reset   Nullable(DateTime('UTC')),
    mean_weight  Nullable(Float64)
)
ENGINE = MergeTree
ORDER BY (statistic_id, start)
"""


def stage(  # noqa: PLR0913
    ch: ClickHouse, name: str, columns: str, select: str
) -> None:
    ch.execute(f"DROP TABLE IF EXISTS {ch.database}.{name}")
    ch.execute(f"CREATE TABLE {ch.database}.{name} ({columns}) ENGINE = MergeTree ORDER BY tuple()")
    ch.execute(f"INSERT INTO {ch.database}.{name} {select}")
    print(
        f"  staged {name}: {ch.scalar(f'SELECT count() FROM {ch.database}.{name}')}",
        flush=True,
    )


# ---------------------------------------------------------------------------
# Helpers: timestamps, credentials, checkpoint, dedup
# ---------------------------------------------------------------------------


def parse_timestamp(value: str) -> datetime:
    """Parse an ISO-8601 timestamp (or epoch seconds) as a UTC datetime."""
    text = value.strip()
    try:
        return datetime.fromtimestamp(float(text), UTC)
    except ValueError:
        pass
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as err:
        raise argparse.ArgumentTypeError(
            f"invalid timestamp {value!r}; use ISO-8601 or epoch seconds"
        ) from err
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(UTC).isoformat() if value is not None else None


def _to_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def dedup_token(source: str, phase: str, *parts: Any) -> str:
    """Deterministic insert_deduplication_token for one import chunk."""
    payload = "|".join([source, phase, *("" if part is None else str(part) for part in parts)])
    return "ha-imp-" + hashlib.sha256(payload.encode("utf-8")).hexdigest()[:40]


def source_name(args: argparse.Namespace) -> str:
    return f"postgresql://{args.pg_host}:{args.pg_port}/{args.pg_database}"


def fingerprint(args: argparse.Namespace) -> dict[str, Any]:
    """Options that determine the imported rows; resume must reuse them."""
    return {
        "source": source_name(args),
        "database": args.database,
        "states_before": _iso(args.states_before),
        "events_before": _iso(args.events_before),
        "statistics_before": _iso(args.statistics_before),
        "state_chunk": args.state_chunk,
        "chunk_size": args.chunk_size,
        "state_id_end": args.state_id_end,
        "event_id_end": args.event_id_end,
        "stats_days": args.stats_days,
    }


def database_exists(ch: ClickHouse) -> bool:
    return (
        ch.scalar(
            "SELECT count() FROM system.databases WHERE name = {db:String}",
            {"db": ch.database},
        )
        == "1"
    )


def table_exists(ch: ClickHouse, table: str) -> bool:
    if not database_exists(ch):
        return False
    return (
        ch.scalar(
            "SELECT count() FROM system.tables "
            "WHERE database = {db:String} AND name = {table:String}",
            {"db": ch.database, "table": table},
        )
        == "1"
    )


def table_count(ch: ClickHouse, table: str) -> int:
    return _to_int(ch.scalar(f"SELECT count() FROM {ch.database}.{table}")) or 0


def target_report(ch: ClickHouse) -> dict[str, Any]:
    """Describe the current ClickHouse database without writing anything."""
    exists = database_exists(ch)
    columns: dict[str, str | None] = {
        "states": "last_updated_ts",
        "states_5m": "last_updated_ts",
        "events": "time_fired_ts",
        "statistics": "hour",
        "statistics_5m": "bucket",
        "statistics_daily": "day",
        "statistics_meta": None,
    }
    tables: dict[str, dict[str, Any]] = {}
    for table, time_column in columns.items():
        info: dict[str, Any] = {"exists": False, "rows": 0}
        if exists and table_exists(ch, table):
            info["exists"] = True
            if time_column is not None:
                rows = ch.query(
                    f"SELECT count(), min({time_column}), max({time_column}) "
                    f"FROM {ch.database}.{table}"
                )
                row = rows[0] if rows else ("0", "", "")
                count = _to_int(row[0]) or 0
                info["rows"] = count
                if count:
                    info["min_time"] = row[1] if len(row) > 1 and row[1] else None
                    info["max_time"] = row[2] if len(row) > 2 and row[2] else None
            else:
                info["rows"] = table_count(ch, table)
        tables[table] = info
    return {"database_exists": exists, "tables": tables}


def ensure_checkpoint_table(ch: ClickHouse) -> None:
    ch.execute(
        f"""
        CREATE TABLE IF NOT EXISTS {ch.database}.{CHECKPOINT_TABLE}
        (
            source String,
            phase LowCardinality(String),
            last_id Int64,
            value String,
            updated_ts DateTime64(3, 'UTC') DEFAULT now64(3)
        )
        ENGINE = ReplacingMergeTree(updated_ts)
        ORDER BY (source, phase)
        """
    )


def load_checkpoint_phases(ch: ClickHouse, source: str) -> dict[str, tuple[int, str]]:
    if not table_exists(ch, CHECKPOINT_TABLE):
        return {}
    rows = ch.query(
        f"""
        SELECT phase, argMax(last_id, updated_ts), argMax(value, updated_ts)
        FROM {ch.database}.{CHECKPOINT_TABLE}
        WHERE source = {{source:String}}
        GROUP BY phase
        """,
        {"source": source},
    )
    phases: dict[str, tuple[int, str]] = {}
    for row in rows:
        if not row or not row[0]:
            continue
        phases[row[0]] = (
            _to_int(row[1]) or 0,
            row[2] if len(row) > 2 else "",
        )
    return phases


def set_checkpoint(ch: ClickHouse, source: str, phase: str, last_id: int, value: str = "") -> None:
    ch.execute(
        f"INSERT INTO {ch.database}.{CHECKPOINT_TABLE} "
        "(source, phase, last_id, value) "
        "VALUES ({source:String}, {phase:String}, {last_id:Int64}, {value:String})",
        {
            "source": source,
            "phase": phase,
            "last_id": last_id,
            "value": value,
        },
    )


def _dedup_setting(ch: ClickHouse, table: str) -> int:
    text = ch.execute(f"SHOW CREATE TABLE {ch.database}.{table}")
    match = re.search(r"non_replicated_deduplication_window\s*=\s*(\d+)", text)
    return int(match.group(1)) if match else 0


def enable_dedup(ch: ClickHouse, tables: list[str]) -> None:
    """Enable non-replicated dedup so retried chunks are idempotent.

    The setting persists: a later ``--resume`` replays the in-flight chunk with
    the same ``insert_deduplication_token`` and ClickHouse skips blocks that
    were already inserted before the crash.
    """
    for table in tables:
        if not table_exists(ch, table):
            continue
        if _dedup_setting(ch, table) != DEDUP_WINDOW:
            ch.execute(
                f"ALTER TABLE {ch.database}.{table} MODIFY SETTING "
                f"non_replicated_deduplication_window = {DEDUP_WINDOW}"
            )


# ---------------------------------------------------------------------------
# Dry-run and preflight
# ---------------------------------------------------------------------------


def _pg_range(ch: ClickHouse, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    rows = ch.query(sql, params)
    row = rows[0] if rows else ("0", "", "")
    row = (*row, "", "", "") if len(row) < 3 else row
    count = _to_int(row[0]) or 0
    return {
        "rows": count,
        "min_ts": _to_float(row[1]) if count else None,
        "max_ts": _to_float(row[2]) if count else None,
    }


def postgresql_source_report(
    ch: ClickHouse, args: argparse.Namespace, ha_min_ts: float
) -> dict[str, Any]:
    report: dict[str, Any] = {}
    states_where = ""
    states_params: dict[str, Any] = {}
    if args.states_before is not None:
        states_where = " WHERE last_updated_ts < {states_before:Float64}"
        states_params["states_before"] = args.states_before.timestamp()
    report["states"] = _pg_range(
        ch,
        "SELECT count(), min(last_updated_ts), max(last_updated_ts) "
        f"FROM {postgresql_table(args, 'states')}{states_where}",
        states_params,
    )
    events_where = "coalesce(et.event_type, '') != 'state_changed'"
    events_params: dict[str, Any] = {}
    if args.events_before is not None:
        events_where += " AND e.time_fired_ts < {events_before:Float64}"
        events_params["events_before"] = args.events_before.timestamp()
    report["events"] = _pg_range(
        ch,
        "SELECT count(), min(e.time_fired_ts), max(e.time_fired_ts) "
        f"FROM {postgresql_table(args, 'events')} AS e "
        f"LEFT JOIN {postgresql_table(args, 'event_types')} AS et "
        "ON e.event_type_id = et.event_type_id "
        f"WHERE {events_where}",
        events_params,
    )
    for table in ("states_meta", "statistics_meta"):
        report[table] = {
            "rows": _to_int(ch.scalar(f"SELECT count() FROM {postgresql_table(args, table)}")) or 0
        }
    for table in ("statistics", "statistics_short_term"):
        where = "start_ts >= {ha_min_ts:Float64}"
        params: dict[str, Any] = {"ha_min_ts": ha_min_ts}
        if args.statistics_before is not None:
            where += " AND start_ts < {statistics_before:Float64}"
            params["statistics_before"] = args.statistics_before.timestamp()
        report[table] = _pg_range(
            ch,
            "SELECT count(), min(start_ts), max(start_ts) "
            f"FROM {postgresql_table(args, table)} WHERE {where}",
            params,
        )
    return report


def _blocking_phases(args: argparse.Namespace, tables: dict[str, dict[str, Any]]) -> list[str]:
    blocking: list[str] = []
    if not args.skip_states and tables["states"]["rows"] > 0 and args.states_before is None:
        blocking.append("states")
    if not args.skip_events and tables["events"]["rows"] > 0 and args.events_before is None:
        blocking.append("events")
    if args.import_ha_statistics and args.statistics_before is None:
        for table in ("statistics", "statistics_5m"):
            if tables[table]["rows"] > 0:
                blocking.append(table)
    return blocking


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


# ---------------------------------------------------------------------------
# Statistics rollups
# ---------------------------------------------------------------------------


def rollup_missing_days(ch: ClickHouse, *, dry_run: bool = False) -> dict[str, Any]:
    """Compute statistics_daily for days present in statistics but missing daily."""
    from custom_components.recorder_clickhouse.statistics_job import (  # noqa: PLC0415
        rollup_day,
    )

    if not table_exists(ch, "statistics") or not table_exists(ch, "statistics_daily"):
        raise RuntimeError(
            f"tables {ch.database}.statistics and {ch.database}.statistics_daily are required"
        )
    rows = ch.query(f"SELECT DISTINCT toDate(hour) FROM {ch.database}.statistics ORDER BY 1")
    all_days = [row[0] for row in rows if row and row[0]]
    existing_rows = ch.query(
        f"SELECT DISTINCT toDate(day) FROM {ch.database}.statistics_daily ORDER BY 1"
    )
    existing = {row[0] for row in existing_rows if row and row[0]}
    missing = [day for day in all_days if day not in existing]
    before = table_count(ch, "statistics_daily")
    result: dict[str, Any] = {
        "days_total": len(all_days),
        "days_existing": len(all_days) - len(missing),
        "days_missing": len(missing),
        "days_rolled_up": 0,
        "rows_before": before,
        "rows_after": before,
        "rows_added": 0,
    }
    if dry_run:
        return result
    started = time.monotonic()
    for index, day in enumerate(missing, 1):
        rollup_day(_ChStorage(ch), datetime.fromisoformat(day).replace(tzinfo=UTC))
        print(f"  daily rollup {index}/{len(missing)} {day}", flush=True)
    after = table_count(ch, "statistics_daily")
    elapsed = time.monotonic() - started
    result.update(
        {
            "days_rolled_up": len(missing),
            "rows_after": after,
            "rows_added": after - before,
            "elapsed_s": round(elapsed, 2),
        }
    )
    print(
        f"statistics_daily done: {len(missing)} days rolled up "
        f"({result['days_existing']} already present), "
        f"+{after - before} rows in {elapsed:.1f}s",
        flush=True,
    )
    return result


def run_rollup_only(ch: ClickHouse, args: argparse.Namespace) -> int:
    try:
        result = rollup_missing_days(ch, dry_run=args.dry_run)
    except Exception as err:  # noqa: BLE001 - report as JSON error
        print(
            json.dumps(
                {
                    "mode": "rollup-only",
                    "dry_run": args.dry_run,
                    "database": args.database,
                    "errors": [str(err)],
                },
                indent=2,
            )
        )
        return 1
    summary = {
        "mode": "rollup-only",
        "dry_run": args.dry_run,
        "database": args.database,
        **result,
        "statistics_daily": table_count(ch, "statistics_daily"),
    }
    print(json.dumps(summary, indent=2))
    return 0


# ---------------------------------------------------------------------------
# Phase runners
# ---------------------------------------------------------------------------


def run_states_phase(
    ch: ClickHouse,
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
    min_value = ch.scalar(f"SELECT min(metadata_id) FROM {postgresql_table(args, 'states_meta')}")
    max_value = ch.scalar(f"SELECT max(metadata_id) FROM {postgresql_table(args, 'states_meta')}")
    min_id = _to_int(min_value) or 0
    max_id = _to_int(max_value) or 0
    if args.state_id_end:
        max_id = min(max_id, args.state_id_end)
    cutoff = f", last_updated_ts < {_iso(args.states_before)}" if args.states_before else ""
    if not max_value or max_id < min_id:
        print("states: source has no metadata ids", flush=True)
        return {
            "rows_before": before,
            "rows_after": before,
            "rows_added": 0,
            "chunks_run": 0,
        }
    extra_where = ""
    params: dict[str, Any] = {}
    if args.states_before is not None:
        extra_where = " AND s.last_updated_ts < {states_before:Float64}"
        params["states_before"] = args.states_before.timestamp()
    checkpoint = phases.get("states")
    last_hi = checkpoint[0] if checkpoint is not None else min_id - 1
    last_hi = max(last_hi, min_id - 1)
    print(
        f"importing states for metadata_id {min_id}..{max_id} starting after {last_hi}{cutoff}",
        flush=True,
    )
    started = time.monotonic()
    chunks = 0
    while last_hi < max_id:
        lo = last_hi
        hi = min(lo + args.state_chunk, max_id)
        token = dedup_token(source, "states", lo, hi, _iso(args.states_before))
        ch.execute(
            STATES_SQL.format(
                database=ch.database,
                source_states=postgresql_table(args, "states"),
                extra_where=extra_where,
                context_id=pg_hex("s.context_id_bin", nullable=False),
                context_user_id=pg_hex("s.context_user_id_bin", nullable=True),
                context_parent_id=pg_hex("s.context_parent_id_bin", nullable=True),
            ),
            {"lo": lo, "hi": hi, **params},
            settings={"insert_deduplication_token": token},
        )
        last_hi = hi
        chunks += 1
        set_checkpoint(ch, source, "states", last_hi)
        phases["states"] = (last_hi, "")
        total = ch.scalar(f"SELECT count() FROM {ch.database}.states")
        print(
            f"  states metadata_id<={hi}/{max_id}: {total} rows total "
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
        "last_metadata_id": last_hi,
        "chunks_run": chunks,
        "elapsed_s": round(elapsed, 2),
    }


def run_events_phase(
    ch: ClickHouse,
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
    if args.event_id_end:
        end_pk = args.event_id_end
    else:
        end_pk = (
            _to_int(ch.scalar(f"SELECT max(event_id) FROM {postgresql_table(args, 'events')}")) or 0
        )
    cutoff = f", time_fired_ts < {_iso(args.events_before)}" if args.events_before else ""
    if end_pk <= 0:
        print("events: source has no events", flush=True)
        return {
            "rows_before": before,
            "rows_after": before,
            "rows_added": 0,
            "chunks_run": 0,
        }
    extra_where = ""
    params: dict[str, Any] = {}
    if args.events_before is not None:
        extra_where = " AND e.time_fired_ts < {events_before:Float64}"
        params["events_before"] = args.events_before.timestamp()
    checkpoint = phases.get("events")
    last_hi = checkpoint[0] if checkpoint is not None else -1
    last_hi = max(last_hi, -1)
    print(
        f"importing events up to event_id={end_pk} starting after {last_hi}{cutoff}",
        flush=True,
    )
    started = time.monotonic()
    chunks = 0
    while last_hi < end_pk:
        lo = last_hi
        hi = min(lo + args.chunk_size, end_pk)
        token = dedup_token(source, "events", lo, hi, _iso(args.events_before))
        ch.execute(
            EVENTS_SQL.format(
                database=ch.database,
                source_events=postgresql_table(args, "events"),
                extra_where=extra_where,
                context_id=pg_hex("e.context_id_bin", nullable=False),
                context_user_id=pg_hex("e.context_user_id_bin", nullable=True),
                context_parent_id=pg_hex("e.context_parent_id_bin", nullable=True),
            ),
            {"lo": lo, "hi": hi, **params},
            settings={"insert_deduplication_token": token},
        )
        last_hi = hi
        chunks += 1
        set_checkpoint(ch, source, "events", last_hi)
        phases["events"] = (last_hi, "")
        total = ch.scalar(f"SELECT count() FROM {ch.database}.events")
        print(
            f"  events event_id<={hi}/{end_pk}: {total} rows total "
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
    print("importing statistics_meta", flush=True)
    started = time.monotonic()
    token = dedup_token(source, "statistics_meta")
    ch.execute(
        f"INSERT INTO {ch.database}.statistics_meta "
        "(statistic_id, source, unit_of_measurement, unit_class, has_mean, has_sum, "
        "mean_type, name, updated_ts) "
        "SELECT statistic_id, coalesce(source, 'recorder'), unit_of_measurement, "
        "unit_class, toBool(ifNull(has_mean, 0)), toBool(ifNull(has_sum, 0)), "
        "toUInt8(ifNull(mean_type, 1)), name, now64(3) "
        f"FROM {postgresql_table(args, 'statistics_meta')}",
        settings={"insert_deduplication_token": token},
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


def run_oracle_stats(ch: ClickHouse, args: argparse.Namespace) -> dict[str, Any]:
    """Copy HA statistics into stats_postgres/stats_short_postgres oracle tables."""
    results: dict[str, Any] = {}
    if not args.stats_days:
        return results
    cutoff = datetime.now(UTC) - timedelta(days=args.stats_days)
    for name, source_table in (
        ("stats_postgres", "statistics"),
        ("stats_short_postgres", "statistics_short_term"),
    ):
        print(f"importing {name}", flush=True)
        started = time.monotonic()
        ch.execute(f"DROP TABLE IF EXISTS {ch.database}.{name}")
        ch.execute(STATS_DDL.format(database=ch.database, name=name))
        ch.execute(
            f"INSERT INTO {ch.database}.{name} "
            "SELECT m.statistic_id, toDateTime(ifNull(st.start_ts, 0), 'UTC'), st.mean, st.min, "
            "st.max, st.state, st.`sum`, "
            "if(st.last_reset_ts IS NULL OR st.last_reset_ts = 0, NULL, "
            "toDateTime(st.last_reset_ts, 'UTC')), st.mean_weight "
            f"FROM {postgresql_table(args, source_table)} AS st "
            f"INNER JOIN {postgresql_table(args, 'statistics_meta')} AS m "
            "ON st.metadata_id = m.id "
            "WHERE st.start_ts >= {cutoff:Float64}",
            {"cutoff": cutoff.timestamp()},
        )
        count = table_count(ch, name)
        elapsed = time.monotonic() - started
        print(f"{name} done: {count} rows in {elapsed:.1f}s", flush=True)
        results[name] = {"rows": count, "elapsed_s": round(elapsed, 2)}
    return results


def run_ha_statistics_phase(
    ch: ClickHouse,
    args: argparse.Namespace,
    source: str,
    phases: dict[str, tuple[int, str]],
    ha_min_ts: float,
) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for target, source_table in (
        ("statistics", "statistics"),
        ("statistics_5m", "statistics_short_term"),
    ):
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
        bucket = "hour" if target == "statistics" else "bucket"
        where = "st.start_ts >= {min_ts:Float64}"
        params: dict[str, Any] = {"min_ts": ha_min_ts}
        cutoff = ""
        if args.statistics_before is not None:
            where += " AND st.start_ts < {statistics_before:Float64}"
            params["statistics_before"] = args.statistics_before.timestamp()
            cutoff = f", start_ts < {_iso(args.statistics_before)}"
        print(
            f"importing HA {target} from PostgreSQL {source_table}{cutoff}",
            flush=True,
        )
        started = time.monotonic()
        token = dedup_token(
            source,
            target,
            _iso(args.statistics_before),
            args.stats_days,
        )
        ch.execute(
            f"INSERT INTO {ch.database}.{target} "
            f"(entity_id, {bucket}, min_state, max_state, mean_state, sum_state, sin_state, "
            "cos_state, samples, first_state, last_state_num, last_state_text, max_updated_ts) "
            "SELECT m.statistic_id, toDateTime(ifNull(st.start_ts, 0), 'UTC'), "
            "minState(st.min), maxState(st.max), avgState(st.mean), sumState(st.mean), "
            "sumState(if(m.mean_type = 2 AND st.mean IS NOT NULL, "
            "sin(radians(st.mean)), NULL)), "
            "sumState(if(m.mean_type = 2 AND st.mean IS NOT NULL, "
            "cos(radians(st.mean)), NULL)), countState(), "
            "argMinState(st.min, toDateTime64(ifNull(st.start_ts, 0), 3, 'UTC')), "
            "argMaxState(st.state, toDateTime64(ifNull(st.start_ts, 0), 3, 'UTC')), "
            "argMaxState(CAST('' AS String), toDateTime64(ifNull(st.start_ts, 0), 3, 'UTC')), "
            "maxState(toDateTime64(ifNull(st.start_ts, 0), 3, 'UTC')) "
            f"FROM {postgresql_table(args, source_table)} AS st "
            f"INNER JOIN {postgresql_table(args, 'statistics_meta')} AS m "
            "ON st.metadata_id = m.id "
            f"WHERE {where} "
            "GROUP BY m.statistic_id, m.mean_type, st.start_ts",
            params,
            settings={"insert_deduplication_token": token},
        )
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


def build_dry_run_report(
    ch: ClickHouse,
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
        source_stats: dict[str, Any] | None = postgresql_source_report(ch, args, ha_min_ts)
    except Exception as err:  # noqa: BLE001 - source might be unreachable/missing
        source_stats = None
        errors.append(f"PostgreSQL probe failed: {err}")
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


def run_import(  # noqa: PLR0915
    ch: ClickHouse, args: argparse.Namespace, schema: str
) -> int:
    started = time.monotonic()
    source = source_name(args)
    ha_min_ts = (datetime.now(UTC) - timedelta(days=max(args.stats_days, 3650))).timestamp()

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

    if not (args.skip_states and args.skip_events):
        print("staging lookup tables", flush=True)
        stage(
            ch,
            "_stage_states_meta",
            "metadata_id Nullable(Int64), entity_id String",
            f"SELECT metadata_id, entity_id FROM {postgresql_table(args, 'states_meta')}",
        )
        stage(
            ch,
            "_stage_attributes",
            "attributes_id Nullable(Int64), shared_attrs String",
            f"SELECT attributes_id, coalesce(shared_attrs, '') "
            f"FROM {postgresql_table(args, 'state_attributes')}",
        )
        stage(
            ch,
            "_stage_event_types",
            "event_type_id Nullable(Int64), event_type String",
            f"SELECT event_type_id, coalesce(event_type, '') "
            f"FROM {postgresql_table(args, 'event_types')}",
        )
        stage(
            ch,
            "_stage_event_data",
            "data_id Nullable(Int64), shared_data String",
            f"SELECT data_id, coalesce(shared_data, '') FROM {postgresql_table(args, 'event_data')}",
        )

    summary_phases["statistics_meta"] = run_statistics_meta_phase(ch, args, source, phases)
    summary_phases["states"] = run_states_phase(ch, args, source, phases)
    summary_phases["events"] = run_events_phase(ch, args, source, phases)
    if args.stats_days:
        summary_phases["oracle_stats"] = run_oracle_stats(ch, args)
    if args.import_ha_statistics:
        summary_phases.update(run_ha_statistics_phase(ch, args, source, phases, ha_min_ts))
        summary_phases["daily"] = rollup_missing_days(ch)

    if not args.keep_stage:
        for name in (
            "_stage_states_meta",
            "_stage_attributes",
            "_stage_event_types",
            "_stage_event_data",
        ):
            ch.execute(f"DROP TABLE IF EXISTS {ch.database}.{name}")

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


class _ChStorage:
    """Minimal adapter so job helpers can reuse the HTTP client."""

    def __init__(self, ch: ClickHouse) -> None:
        self._ch = ch
        self.config = SimpleNamespace(database=ch.database)

    def execute(self, sql: str, params: dict | None = None, settings: dict | None = None) -> None:
        self._ch.execute(sql, params)

    def query(self, sql: str, params: dict | None = None, settings: dict | None = None):
        return self._ch.query(sql, params)


def _render_schema(ddl: str, database: str) -> str:
    if database == "ha":
        return ddl
    ddl = ddl.replace(
        "CREATE DATABASE IF NOT EXISTS ha;",
        f"CREATE DATABASE IF NOT EXISTS {database};",
    )
    ddl = re.sub(r"(?<![\w.])ha\.", f"{database}.", ddl)
    return ddl.replace("Merge(ha,", f"Merge({database},")


def _statements(ddl: str) -> list[str]:
    lines = []
    for line in ddl.splitlines():
        stripped = line.lstrip()
        if not stripped or stripped.startswith("--"):
            continue
        lines.append(line)
    return [chunk.strip() for chunk in "\n".join(lines).split(";") if chunk.strip()]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pg-host", default="127.0.0.1")
    parser.add_argument("--pg-port", type=int, default=5432)
    parser.add_argument("--pg-user", default="postgres")
    parser.add_argument("--pg-password", default="")
    parser.add_argument(
        "--pg-password-file",
        help="read the PostgreSQL password from a file instead of the command line",
    )
    parser.add_argument("--pg-database", default="homeassistant")
    parser.add_argument("--ch-url", default="http://127.0.0.1:8123")
    parser.add_argument("--ch-user", default="default")
    parser.add_argument("--ch-password", default="")
    parser.add_argument(
        "--ch-password-file",
        help="read the ClickHouse password from a file instead of the command line",
    )
    parser.add_argument("--database", default="ha")
    parser.add_argument("--chunk-size", type=int, default=2_000_000, help="events chunk")
    parser.add_argument(
        "--state-chunk", type=int, default=100, help="metadata_id range per states INSERT"
    )
    parser.add_argument("--state-id-end", type=int, default=0)
    parser.add_argument("--event-id-end", type=int, default=0)
    parser.add_argument("--skip-states", action="store_true")
    parser.add_argument("--skip-events", action="store_true")
    parser.add_argument("--stats-days", type=int, default=0, help="0 -> skip")
    parser.add_argument(
        "--import-ha-statistics",
        action="store_true",
        help="copy statistics/statistics_short_term into statistics/statistics_5m",
    )
    parser.add_argument("--keep-stage", action="store_true")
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
        help="import PostgreSQL states strictly before this UTC timestamp (overlap cutoff)",
    )
    parser.add_argument(
        "--events-before",
        type=parse_timestamp,
        help="import PostgreSQL events strictly before this UTC timestamp (overlap cutoff)",
    )
    parser.add_argument(
        "--statistics-before",
        type=parse_timestamp,
        help="import HA statistics with start_ts strictly before this UTC timestamp",
    )
    args = parser.parse_args()
    if args.pg_password_file:
        args.pg_password = Path(args.pg_password_file).read_text().strip()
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

    ha_min_ts = (datetime.now(UTC) - timedelta(days=max(args.stats_days, 3650))).timestamp()
    source = source_name(args)
    if args.dry_run:
        report = build_dry_run_report(ch, args, source, schema, ha_min_ts)
        print(json.dumps(report, indent=2))
        return 1 if report["errors"] else 0

    return run_import(ch, args, schema)


if __name__ == "__main__":
    raise SystemExit(main())
