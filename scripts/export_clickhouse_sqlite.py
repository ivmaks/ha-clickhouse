#!/usr/bin/env python3
"""Export ClickHouse recorder history back to a stock Home Assistant SQLite DB.

Creates a SQLite database with Home Assistant's recorder schema (version 53,
HA 2026.11/2026.12) and streams states, events, event/state lookup tables,
statistics metadata and materialized hourly/5-minute statistics from ClickHouse.
The resulting file can be used by the stock SQLAlchemy recorder for rollback:

    python3 scripts/export_clickhouse_sqlite.py \
        --ch-url http://127.0.0.1:8123 \
        --ch-user ha --ch-password-file /run/secrets/ch_ha \
        --sqlite-path /config/home-assistant_v2.db.new

The export is written to a temporary file and atomically renamed on success;
an existing target is refused unless ``--overwrite`` is passed. Use ``--dry-run``
to inspect source counts and target state without writing.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from import_ha_mysql import ClickHouse
except ImportError:  # imported as scripts.export_clickhouse_sqlite
    from scripts.import_ha_mysql import ClickHouse

HA_SQLITE_SCHEMA_VERSION = 53
SQLITE_SCHEMA_FILE = ROOT / "scripts" / "ha_sqlite_schema.sql"

_TAB = "\t"


def _unescape_tsv_field(field: str) -> str | None:
    if field == "\\N":
        return None
    if "\\" not in field:
        return field
    mapping = {
        "t": "\t",
        "n": "\n",
        "r": "\r",
        "0": "\0",
        "b": "\b",
        "f": "\f",
        "\\": "\\",
        "'": "'",
        '"': '"',
    }
    out: list[str] = []
    index = 0
    length = len(field)
    while index < length:
        char = field[index]
        if char == "\\" and index + 1 < length:
            nxt = field[index + 1]
            out.append(mapping.get(nxt, nxt))
            index += 2
        else:
            out.append(char)
            index += 1
    return "".join(out)


def parse_tsv_line(line: str) -> list[str | None]:
    """Parse one ClickHouse TabSeparated row (handles escapes and NULL)."""
    return [_unescape_tsv_field(field) for field in line.split(_TAB)]


def iter_tsv(ch: ClickHouse, sql: str, timeout: int = 7200) -> Iterator[list[str | None]]:
    """Stream TabSeparated rows from ClickHouse without buffering the result."""
    query = urllib.parse.urlencode({"log_queries": "0", "log_query_threads": "0"})
    url = f"{ch.url}/?{query}"
    request = urllib.request.Request(
        url, data=(sql.rstrip() + "\nFORMAT TabSeparated").encode("utf-8"), headers=ch.headers
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            for raw in response:
                if raw.endswith(b"\n"):
                    raw = raw[:-1]
                if raw.endswith(b"\r"):
                    raw = raw[:-1]
                yield parse_tsv_line(raw.decode("utf-8"))
    except urllib.error.HTTPError as err:  # pragma: no cover - network path
        body = err.read().decode("utf-8", "replace")
        raise RuntimeError(f"ClickHouse export query failed ({err.code}): {body}") from err


def fnv1a32(data: bytes) -> int:
    """FNV-1a 32-bit hash used by HA's state_attributes/event_data.hash."""
    result = 0x811C9DC5
    for byte in data:
        result ^= byte
        result = (result * 0x01000193) & 0xFFFFFFFF
    return result


def hex_to_bytes(value: str | None) -> bytes | None:
    """Convert the 32-char lower-hex context id stored in ClickHouse to BLOB."""
    if not value:
        return None
    if len(value) != 32:
        return None
    try:
        return bytes.fromhex(value)
    except ValueError:
        return None


def _float_or_none(value: str | None) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(value)
    except ValueError:
        return None
    if not math.isfinite(number):
        return None
    return number


def _int_or_none(value: str | None) -> int | None:
    number = _float_or_none(value)
    return None if number is None else int(number)


def _int_or_zero(value: str | None) -> int:
    number = _int_or_none(value)
    return 0 if number is None else number


def _bool_int(value: str | None) -> int:
    if value is None:
        return 0
    return 1 if value in ("1", "true", "True") else 0


def _ch_timestamp_to_float(value: str | None) -> float | None:
    return _float_or_none(value)


class _Batcher:
    def __init__(self, conn: sqlite3.Connection, sql: str, size: int) -> None:
        self._conn = conn
        self._sql = sql
        self._size = max(1, size)
        self._rows: list[tuple[Any, ...]] = []

    def add(self, row: tuple[Any, ...]) -> None:
        self._rows.append(row)
        if len(self._rows) >= self._size:
            self.flush()

    def flush(self) -> None:
        if self._rows:
            self._conn.executemany(self._sql, self._rows)
            self._rows.clear()


def _create_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(SQLITE_SCHEMA_FILE.read_text(encoding="utf-8"))
    now = datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")
    conn.execute(
        "INSERT INTO schema_changes (schema_version, changed) VALUES (?, ?)",
        (HA_SQLITE_SCHEMA_VERSION, now),
    )
    conn.execute(
        'INSERT INTO recorder_runs (start, "end", closed_incorrect, created) VALUES (?, ?, 0, ?)',
        (now, now, now),
    )


def _export_states_meta(
    ch: ClickHouse, conn: sqlite3.Connection, database: str, batch: int
) -> dict[str, int]:
    insert = _Batcher(
        conn,
        "INSERT INTO states_meta (metadata_id, entity_id) VALUES (?, ?)",
        batch,
    )
    mapping: dict[str, int] = {}
    next_id = 1
    for row in iter_tsv(
        ch,
        f"SELECT DISTINCT entity_id FROM {database}.states_all ORDER BY entity_id",
    ):
        entity_id = row[0] or ""
        mapping[entity_id] = next_id
        insert.add((next_id, entity_id))
        next_id += 1
    insert.flush()
    return mapping


def export_states(
    ch: ClickHouse,
    conn: sqlite3.Connection,
    database: str,
    batch_size: int,
    metadata: dict[str, int],
    next_metadata_id: int,
) -> dict[str, Any]:
    sql = f"""
    SELECT entity_id, state, attributes,
           toUnixTimestamp64Milli(last_updated_ts) / 1000.0,
           if(isNull(last_changed_ts), NULL,
              toUnixTimestamp64Milli(assumeNotNull(last_changed_ts)) / 1000.0),
           context_id, context_user_id, context_parent_id, origin_idx
    FROM {database}.states_all
    ORDER BY entity_id, last_updated_ts
    """
    states_sql = (
        "INSERT INTO states (state, last_changed_ts, last_reported_ts, last_updated_ts, "
        "attributes_id, context_id_bin, context_user_id_bin, context_parent_id_bin, "
        "origin_idx, metadata_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
    )
    attr_insert = conn.cursor()
    states = _Batcher(conn, states_sql, batch_size)
    attr_map: dict[str, int] = {}
    written = 0
    next_attr_id = 1
    for row in iter_tsv(ch, sql):
        (
            entity_id,
            state,
            attributes,
            last_updated,
            last_changed,
            context_id,
            context_user,
            context_parent,
            origin_idx,
        ) = row
        entity = entity_id or ""
        meta_id = metadata.get(entity)
        if meta_id is None:
            meta_id = next_metadata_id
            next_metadata_id += 1
            metadata[entity] = meta_id
            conn.execute(
                "INSERT INTO states_meta (metadata_id, entity_id) VALUES (?, ?)",
                (meta_id, entity),
            )
        attrs = attributes or "{}"
        attr_id = attr_map.get(attrs)
        if attr_id is None:
            attr_id = next_attr_id
            next_attr_id += 1
            attr_map[attrs] = attr_id
            attr_insert.execute(
                "INSERT INTO state_attributes (attributes_id, hash, shared_attrs) VALUES (?, ?, ?)",
                (attr_id, fnv1a32(attrs.encode("utf-8")), attrs),
            )
        states.add(
            (
                state or "",
                _ch_timestamp_to_float(last_changed),
                None,
                _ch_timestamp_to_float(last_updated),
                attr_id,
                hex_to_bytes(context_id),
                hex_to_bytes(context_user),
                hex_to_bytes(context_parent),
                _int_or_zero(origin_idx),
                meta_id,
            )
        )
        written += 1
        if written % 100_000 == 0:
            print(f"  states: {written} rows exported", flush=True)
    states.flush()
    attr_insert.close()
    return {
        "states_rows": written,
        "state_attributes_rows": len(attr_map),
        "states_meta_rows": len(metadata),
    }


def export_events(
    ch: ClickHouse, conn: sqlite3.Connection, database: str, batch_size: int
) -> dict[str, Any]:
    sql = f"""
    SELECT event_type, event_data,
           toUnixTimestamp64Milli(time_fired_ts) / 1000.0,
           origin_idx, context_id, context_user_id, context_parent_id
    FROM {database}.events
    """
    event_type_ids: dict[str, int] = {}
    event_data_ids: dict[str, int] = {}
    cursor = conn.cursor()
    events = _Batcher(
        conn,
        "INSERT INTO events (event_type_id, data_id, time_fired_ts, origin_idx, "
        "context_id_bin, context_user_id_bin, context_parent_id_bin) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        batch_size,
    )
    written = 0
    for row in iter_tsv(ch, sql):
        (
            event_type,
            event_data,
            fired,
            origin_idx,
            context_id,
            context_user,
            context_parent,
        ) = row
        etype = event_type or ""
        type_id = event_type_ids.get(etype)
        if type_id is None:
            cursor.execute(
                "INSERT INTO event_types (event_type) VALUES (?)",
                (etype,),
            )
            type_id = int(cursor.lastrowid)
            event_type_ids[etype] = type_id
        data = event_data or "{}"
        data_id = event_data_ids.get(data)
        if data_id is None:
            cursor.execute(
                "INSERT INTO event_data (hash, shared_data) VALUES (?, ?)",
                (fnv1a32(data.encode("utf-8")), data),
            )
            data_id = int(cursor.lastrowid)
            event_data_ids[data] = data_id
        events.add(
            (
                type_id,
                data_id,
                _ch_timestamp_to_float(fired),
                _int_or_zero(origin_idx),
                hex_to_bytes(context_id),
                hex_to_bytes(context_user),
                hex_to_bytes(context_parent),
            )
        )
        written += 1
        if written % 100_000 == 0:
            print(f"  events: {written} rows exported", flush=True)
    events.flush()
    cursor.close()
    return {
        "events_rows": written,
        "event_types_rows": len(event_type_ids),
        "event_data_rows": len(event_data_ids),
    }


def export_statistics_meta(
    ch: ClickHouse, conn: sqlite3.Connection, database: str, batch_size: int
) -> dict[str, tuple[int, int, bool, bool]]:
    sql = f"""
    SELECT statistic_id, source, unit_of_measurement, unit_class,
           has_mean, has_sum, name, mean_type
    FROM {database}.statistics_meta FINAL
    ORDER BY statistic_id
    """
    insert = _Batcher(
        conn,
        "INSERT INTO statistics_meta (id, statistic_id, source, unit_of_measurement, "
        "unit_class, has_mean, has_sum, name, mean_type) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        batch_size,
    )
    mapping: dict[str, tuple[int, int, bool, bool]] = {}
    next_id = 1
    for row in iter_tsv(ch, sql):
        statistic_id, source, unit, unit_class, has_mean, has_sum, name, mean_type = row
        stat_id = statistic_id or ""
        meta_id = next_id
        next_id += 1
        mean_type_value = _int_or_zero(mean_type)
        has_mean_bool = bool(_bool_int(has_mean))
        has_sum_bool = bool(_bool_int(has_sum))
        mapping[stat_id] = (meta_id, mean_type_value, has_mean_bool, has_sum_bool)
        insert.add(
            (
                meta_id,
                stat_id,
                source or "recorder",
                unit,
                unit_class,
                int(has_mean_bool),
                int(has_sum_bool),
                name,
                mean_type_value,
            )
        )
    insert.flush()
    return mapping


def export_statistics_table(
    ch: ClickHouse,
    conn: sqlite3.Connection,
    database: str,
    source_table: str,
    time_column: str,
    target_table: str,
    metadata: dict[str, tuple[int, int, bool, bool]],
    batch_size: int,
) -> dict[str, Any]:
    sql = f"""
    SELECT entity_id,
           toUnixTimestamp({time_column}),
           minMerge(min_state), maxMerge(max_state), avgMerge(mean_state),
           argMaxMerge(last_state_num), argMinMerge(first_state),
           sumMerge(sin_state), sumMerge(cos_state), countMerge(samples)
    FROM {database}.{source_table}
    GROUP BY entity_id, {time_column}
    ORDER BY entity_id, {time_column}
    """
    insert = _Batcher(
        conn,
        "INSERT INTO "
        + target_table
        + ' (created_ts, metadata_id, start_ts, "mean", "mean_weight", "min", "max", '
        '"last_reset_ts", "state", "sum") VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        batch_size,
    )
    next_meta_id = max((meta[0] for meta in metadata.values()), default=0) + 1
    now = time.time()
    written = 0
    max_start: float | None = None
    current_entity: str | None = None
    prev_last: float | None = None
    cumulative = 0.0
    for row in iter_tsv(ch, sql):
        (
            entity_id,
            start_ts,
            min_v,
            max_v,
            mean_v,
            last_v,
            first_v,
            sin_v,
            cos_v,
            samples_v,
        ) = row
        entity = entity_id or ""
        meta = metadata.get(entity)
        if meta is None:
            meta_id = next_meta_id
            next_meta_id += 1
            mean_type, has_mean, has_sum = 0, False, False
            metadata[entity] = (meta_id, mean_type, has_mean, has_sum)
            conn.execute(
                "INSERT INTO statistics_meta (id, statistic_id, source, has_mean, "
                "has_sum, mean_type) VALUES (?, ?, 'recorder', 0, 0, 0)",
                (meta_id, entity),
            )
        else:
            meta_id, mean_type, has_mean, has_sum = meta
        if entity != current_entity:
            current_entity = entity
            prev_last = None
            cumulative = 0.0
        start = _ch_timestamp_to_float(start_ts)
        if start is not None and (max_start is None or start > max_start):
            max_start = start
        mean_number = _float_or_none(mean_v)
        sin_number = _float_or_none(sin_v) or 0.0
        cos_number = _float_or_none(cos_v) or 0.0
        samples_number = _float_or_none(samples_v) or 0.0
        if mean_type == 2:
            if sin_number or cos_number:
                mean_number = (math.degrees(math.atan2(sin_number, cos_number)) + 360.0) % 360.0
            else:
                mean_number = None
            mean_weight = math.hypot(sin_number, cos_number) if samples_number else None
        elif has_mean:
            mean_weight = None
        else:
            mean_number = None
            mean_weight = None
        last = _float_or_none(last_v)
        first = _float_or_none(first_v)
        sum_value: float | None = None
        reset_ts: float | None = None
        if has_sum and last is not None:
            reset = False
            if prev_last is None:
                delta = max(0.0, last - first) if first is not None else 0.0
            elif last < prev_last or (first is not None and first < prev_last):
                # HA starts a new cycle at 0: the whole new reading is added.
                reset = True
                delta = max(0.0, last)
            else:
                delta = max(0.0, last - prev_last)
            prev_last = last
            cumulative += delta
            sum_value = cumulative
            reset_ts = start if reset else None
        insert.add(
            (
                now,
                meta_id,
                start,
                mean_number,
                mean_weight,
                _float_or_none(min_v),
                _float_or_none(max_v),
                reset_ts,
                last,
                sum_value,
            )
        )
        written += 1
        if written % 100_000 == 0:
            print(f"  {target_table}: {written} rows exported", flush=True)
    insert.flush()
    return {"rows": written, "max_start_ts": max_start}


def source_counts(ch: ClickHouse, database: str) -> dict[str, int]:
    return {
        "states": int(float(ch.scalar(f"SELECT count() FROM {database}.states_all"))),
        "events": int(float(ch.scalar(f"SELECT count() FROM {database}.events"))),
        "statistics_meta": int(float(ch.scalar(f"SELECT count() FROM {database}.statistics_meta"))),
        "statistics": int(float(ch.scalar(f"SELECT count() FROM {database}.statistics"))),
        "statistics_5m": int(float(ch.scalar(f"SELECT count() FROM {database}.statistics_5m"))),
    }


def export_database(ch: ClickHouse, args: argparse.Namespace, tmp_path: Path) -> dict[str, Any]:
    started = time.monotonic()
    database = args.database
    conn = sqlite3.connect(tmp_path)
    try:
        conn.execute("PRAGMA journal_mode=OFF")
        conn.execute("PRAGMA synchronous=OFF")
        conn.execute("PRAGMA temp_store=MEMORY")
        conn.execute("PRAGMA foreign_keys=OFF")
        _create_schema(conn)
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
        # Stock HA's compile_missing_statistics starts from the newest
        # statistics_runs.start; without this row it would recompile history
        # and hit UNIQUE(metadata_id, start_ts) on already exported rows.
        latest_runs: list[float] = []
        if short_term.get("max_start_ts") is not None:
            latest_runs.append(float(short_term["max_start_ts"]))
        if hourly.get("max_start_ts") is not None:
            latest_runs.append(float(hourly["max_start_ts"]) + 55 * 60)
        if latest_runs:
            latest = max(latest_runs)
            conn.execute(
                "INSERT INTO statistics_runs (start) VALUES (?)",
                (datetime.fromtimestamp(latest, UTC).strftime("%Y-%m-%d %H:%M:%S.%f"),),
            )
        conn.commit()
        counts = {
            table: int(conn.execute(f'SELECT count() FROM "{table}"').fetchone()[0])
            for table in (
                "states",
                "states_meta",
                "state_attributes",
                "events",
                "event_types",
                "event_data",
                "statistics_meta",
                "statistics",
                "statistics_short_term",
            )
        }
    finally:
        conn.close()
    return {
        "mode": "export",
        "source": {"clickhouse": ch.url, "database": database},
        "target": str(args.sqlite_path),
        "schema_version": HA_SQLITE_SCHEMA_VERSION,
        "phases": {
            "states": state_summary,
            "events": event_summary,
            "statistics": hourly,
            "statistics_5m": short_term,
        },
        "tables": counts,
        "elapsed_s": round(time.monotonic() - started, 2),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ch-url", default="http://127.0.0.1:8123")
    parser.add_argument("--ch-user", default="default")
    parser.add_argument("--ch-password", default="")
    parser.add_argument(
        "--ch-password-file",
        help="read the ClickHouse password from a file instead of the command line",
    )
    parser.add_argument("--database", default="ha")
    parser.add_argument("--sqlite-path", required=True)
    parser.add_argument("--batch-size", type=int, default=50_000)
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="replace --sqlite-path if it already exists",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print source counts and target state without writing anything",
    )
    args = parser.parse_args()
    if args.ch_password_file:
        args.ch_password = Path(args.ch_password_file).read_text().strip()

    ch = ClickHouse(args.ch_url, args.database, args.ch_user, args.ch_password)
    target = Path(args.sqlite_path).expanduser()
    if target.exists() and not args.overwrite:
        print(
            f"error: {target} already exists; pass --overwrite to replace it",
            file=sys.stderr,
        )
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
                    "source": {"clickhouse": ch.url, "database": args.database},
                    "source_counts": counts,
                    "target": str(target),
                    "target_exists": target.exists(),
                    "schema_version": HA_SQLITE_SCHEMA_VERSION,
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
        print(f"error: export failed: {err}", file=sys.stderr)
        raise
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
