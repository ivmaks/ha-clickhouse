#!/usr/bin/env python3
"""Import Home Assistant recorder history from MySQL into ClickHouse.

ClickHouse pulls the rows itself through the ``mysql()`` table function, so no
MySQL driver is needed on the machine running the import. Chunks are selected
by primary key (``states.state_id`` / ``events.event_id``): that works on a
stock MySQL database without extra indexes and keeps ClickHouse parts bounded.

Example (both databases reachable from the ClickHouse server):

    python3 scripts/import_ha_mysql.py \
        --mysql-host 127.0.0.1 --mysql-port 3306 \
        --mysql-user ha_ro --mysql-password-file /run/secrets/mysql_ha_ro \
        --ch-url http://127.0.0.1:8124 \
        --ch-user ha --ch-password-file /run/secrets/ch_ha \
        --chunk-size 2000000

The importer sets ``log_queries=0`` so MySQL credentials embedded in the
``mysql()`` table function are not written to ``system.query_log``. Use a
dedicated read-only MySQL user and remove the temporary MYSQL/TEMPORARY TABLE
grants after the import.

The script creates the ClickHouse schema if missing, stages the lookup tables
(states_meta, state_attributes, event_types, event_data), imports states and
events, and optionally copies the existing ``statistics`` /
``statistics_short_term`` rows into ``stats_mysql`` / ``stats_short_mysql`` as
an oracle for comparing the materialized views with what Home Assistant
computed.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from types import SimpleNamespace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
SCHEMA = ROOT / "custom_components" / "recorder_clickhouse" / "schema.sql"


def esc(value: str) -> str:
    return value.replace("\\", "\\\\").replace("'", "\\'")


class ClickHouse:
    def __init__(
        self, url: str, database: str, user: str = "default", password: str = ""
    ) -> None:
        self.url = url.rstrip("/")
        self.database = database
        self.headers: dict[str, str] = {}
        if user:
            self.headers["X-ClickHouse-User"] = user
        if password:
            self.headers["X-ClickHouse-Key"] = password

    def execute(
        self, sql: str, params: dict[str, Any] | None = None, *, timeout: int = 7200
    ) -> str:
        # No default database: the DDL creates it, and every statement uses
        # fully qualified names. Do not persist migration queries in
        # system.query_log: mysql() contains the MySQL credentials.
        query: dict[str, Any] = {"log_queries": "0", "log_query_threads": "0"}
        for key, value in (params or {}).items():
            if isinstance(value, datetime):
                value = value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
            query[f"param_{key}"] = str(value)
        url = f"{self.url}/?{urllib.parse.urlencode(query)}"
        request = urllib.request.Request(
            url, data=sql.encode("utf-8"), headers=self.headers
        )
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
        return [
            tuple(line.split("\t")) for line in out.splitlines() if line
        ]


def mysql_table(args: argparse.Namespace, table: str) -> str:
    return (
        "mysql("
        f"'{esc(args.mysql_host)}:{args.mysql_port}', "
        f"'{esc(args.mysql_database)}', "
        f"'{esc(table)}', "
        f"'{esc(args.mysql_user)}', "
        f"'{esc(args.mysql_password)}'"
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
    coalesce(lower(hex(s.context_id_bin)), ''),
    nullIf(lower(hex(s.context_user_id_bin)), ''),
    nullIf(lower(hex(s.context_parent_id_bin)), ''),
    toUInt8(coalesce(s.origin_idx, 0))
FROM {mysql_states} AS s
INNER JOIN {database}._stage_states_meta AS m ON s.metadata_id = m.metadata_id
LEFT JOIN {database}._stage_attributes AS a ON s.attributes_id = a.attributes_id
WHERE s.metadata_id > {{lo:Int64}} AND s.metadata_id <= {{hi:Int64}}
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
    coalesce(lower(hex(e.context_id_bin)), ''),
    nullIf(lower(hex(e.context_user_id_bin)), ''),
    nullIf(lower(hex(e.context_parent_id_bin)), '')
FROM {mysql_events} AS e
LEFT JOIN {database}._stage_event_types AS et ON e.event_type_id = et.event_type_id
LEFT JOIN {database}._stage_event_data AS d ON e.data_id = d.data_id
WHERE e.event_id > {{lo:Int64}} AND e.event_id <= {{hi:Int64}}
  AND coalesce(et.event_type, '') != 'state_changed'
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
    ch.execute(
        f"CREATE TABLE {ch.database}.{name} ({columns}) "
        "ENGINE = MergeTree ORDER BY tuple()"
    )
    ch.execute(f"INSERT INTO {ch.database}.{name} {select}")
    print(f"  staged {name}: {ch.scalar(f'SELECT count() FROM {ch.database}.{name}')}", flush=True)


def import_chunked(  # noqa: PLR0913
    ch: ClickHouse,
    label: str,
    table: str,
    pk: str,
    end_pk: int,
    chunk: int,
    sql_template: str,
    sql_kwargs: dict[str, str],
    counter_sql: str,
    start: int = 0,
) -> None:
    current = start - 1
    while current < end_pk:
        hi = min(current + chunk, end_pk)
        ch.execute(
            sql_template.format(database=ch.database, **sql_kwargs),
            {"lo": current, "hi": hi},
        )
        current = hi
        print(f"  {label} pk<={hi}: {ch.scalar(counter_sql)} total", flush=True)


def main() -> int:  # noqa: PLR0915
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mysql-host", default="127.0.0.1")
    parser.add_argument("--mysql-port", type=int, default=3306)
    parser.add_argument("--mysql-user", default="root")
    parser.add_argument("--mysql-password", default="")
    parser.add_argument(
        "--mysql-password-file",
        help="read the MySQL password from a file instead of the command line",
    )
    parser.add_argument("--mysql-database", default="homeassistant")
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
    args = parser.parse_args()
    if args.mysql_password_file:
        args.mysql_password = Path(args.mysql_password_file).read_text().strip()
    if args.ch_password_file:
        args.ch_password = Path(args.ch_password_file).read_text().strip()

    ch = ClickHouse(args.ch_url, args.database, args.ch_user, args.ch_password)
    schema = _render_schema(SCHEMA.read_text(encoding="utf-8"), args.database)
    for statement in _statements(schema):
        ch.execute(statement)
    if args.no_ttl:
        ch.execute(f"ALTER TABLE {ch.database}.states REMOVE TTL")
        ch.execute(f"ALTER TABLE {ch.database}.events REMOVE TTL")
    if args.schema_only:
        print("schema applied")
        return 0

    print("staging lookup tables", flush=True)
    stage(
        ch,
        "_stage_states_meta",
        "metadata_id Nullable(Int64), entity_id String",
        f"SELECT metadata_id, entity_id FROM {mysql_table(args, 'states_meta')}",
    )
    stage(
        ch,
        "_stage_attributes",
        "attributes_id Nullable(Int64), shared_attrs String",
        f"SELECT attributes_id, coalesce(shared_attrs, '') "
        f"FROM {mysql_table(args, 'state_attributes')}",
    )
    stage(
        ch,
        "_stage_event_types",
        "event_type_id Nullable(Int64), event_type String",
        f"SELECT event_type_id, coalesce(event_type, '') "
        f"FROM {mysql_table(args, 'event_types')}",
    )
    stage(
        ch,
        "_stage_event_data",
        "data_id Nullable(Int64), shared_data String",
        f"SELECT data_id, coalesce(shared_data, '') "
        f"FROM {mysql_table(args, 'event_data')}",
    )

    print("importing statistics_meta", flush=True)
    ch.execute(
        f"INSERT INTO {ch.database}.statistics_meta "
        "(statistic_id, source, unit_of_measurement, unit_class, has_mean, has_sum, name, updated_ts) "
        "SELECT statistic_id, coalesce(source, 'recorder'), unit_of_measurement, "
        "unit_class, toBool(has_mean), toBool(has_sum), name, now64(3) "
        f"FROM {mysql_table(args, 'statistics_meta')}"
    )

    if not args.skip_states:
        min_id = int(
            ch.scalar(f"SELECT min(metadata_id) FROM {mysql_table(args, 'states_meta')}")
            or 0
        )
        max_id = int(
            ch.scalar(f"SELECT max(metadata_id) FROM {mysql_table(args, 'states_meta')}")
            or 0
        )
        if args.state_id_end:
            max_id = min(max_id, args.state_id_end)
        print(f"importing states for metadata_id {min_id}..{max_id}", flush=True)
        import_chunked(
            ch,
            "states",
            "states",
            "metadata_id",
            max_id,
            args.state_chunk,
            STATES_SQL,
            {"mysql_states": mysql_table(args, "states")},
            f"SELECT count() FROM {ch.database}.states",
            start=min_id,
        )

    if not args.skip_events:
        end_pk = args.event_id_end or int(
            ch.scalar(f"SELECT max(event_id) FROM {mysql_table(args, 'events')}") or 0
        )
        print(f"importing events up to event_id={end_pk}", flush=True)
        import_chunked(
            ch,
            "events",
            "events",
            "event_id",
            end_pk,
            args.chunk_size,
            EVENTS_SQL,
            {"mysql_events": mysql_table(args, "events")},
            f"SELECT count() FROM {ch.database}.events",
        )

    if args.stats_days:
        cutoff = datetime.now(UTC) - timedelta(days=args.stats_days)
        for name, source in (
            ("stats_mysql", "statistics"),
            ("stats_short_mysql", "statistics_short_term"),
        ):
            print(f"importing {name}", flush=True)
            ch.execute(f"DROP TABLE IF EXISTS {ch.database}.{name}")
            ch.execute(STATS_DDL.format(database=ch.database, name=name))
            ch.execute(
                f"INSERT INTO {ch.database}.{name} "
                "SELECT m.statistic_id, toDateTime(ifNull(st.start_ts, 0), 'UTC'), st.mean, st.min, "
                "st.max, st.state, st.`sum`, "
                "if(st.last_reset_ts IS NULL OR st.last_reset_ts = 0, NULL, "
                "toDateTime(st.last_reset_ts, 'UTC')), st.mean_weight "
                f"FROM {mysql_table(args, source)} AS st "
                f"INNER JOIN {mysql_table(args, 'statistics_meta')} AS m "
                "ON st.metadata_id = m.id "
                "WHERE st.start_ts >= {cutoff:Float64}",
                {"cutoff": cutoff.timestamp()},
            )

    if args.import_ha_statistics:
        print("importing Home Assistant statistics", flush=True)
        for target, source in (
            ("statistics", "statistics"),
            ("statistics_5m", "statistics_short_term"),
        ):
            bucket = "hour" if target == "statistics" else "bucket"
            ch.execute(
                f"INSERT INTO {ch.database}.{target} "
                f"(entity_id, {bucket}, min_state, max_state, mean_state, sum_state, samples, "
                "first_state, last_state_num, last_state_text, max_updated_ts) "
                "SELECT m.statistic_id, toDateTime(ifNull(st.start_ts, 0), 'UTC'), "
                "minState(st.min), maxState(st.max), avgState(st.mean), sumState(st.mean), countState(), "
                "argMinState(st.min, toDateTime64(ifNull(st.start_ts, 0), 3, 'UTC')), "
                "argMaxState(st.state, toDateTime64(ifNull(st.start_ts, 0), 3, 'UTC')), "
                "argMaxState(CAST('' AS String), toDateTime64(ifNull(st.start_ts, 0), 3, 'UTC')), "
                "maxState(toDateTime64(ifNull(st.start_ts, 0), 3, 'UTC')) "
                f"FROM {mysql_table(args, source)} AS st "
                f"INNER JOIN {mysql_table(args, 'statistics_meta')} AS m "
                "ON st.metadata_id = m.id "
                "WHERE st.start_ts >= {cutoff:Float64} "
                "GROUP BY m.statistic_id, st.start_ts",
                {"cutoff": (datetime.now(UTC) - timedelta(days=max(args.stats_days, 3650))).timestamp()},
            )
        # daily rollups from the imported hourly data
        from custom_components.recorder_clickhouse.statistics_job import rollup_day  # noqa: PLC0415

        days = [
            row[0]
            for row in ch.query(
                f"SELECT DISTINCT toDate(hour) FROM {ch.database}.statistics"
            )
        ]
        for day in days:
            rollup_day(_ChStorage(ch), datetime.fromisoformat(day).replace(tzinfo=UTC))

    if not args.keep_stage:
        for name in (
            "_stage_states_meta",
            "_stage_attributes",
            "_stage_event_types",
            "_stage_event_data",
        ):
            ch.execute(f"DROP TABLE IF EXISTS {ch.database}.{name}")

    print(
        json.dumps(
            {
                "states": ch.scalar(f"SELECT count() FROM {ch.database}.states"),
                "events": ch.scalar(f"SELECT count() FROM {ch.database}.events"),
                "statistics_meta": ch.scalar(
                    f"SELECT count() FROM {ch.database}.statistics_meta"
                ),
            },
            indent=2,
        )
    )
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


if __name__ == "__main__":
    raise SystemExit(main())
