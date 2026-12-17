"""Synchronous ClickHouse client wrapper.

Why synchronous: Home Assistant hands every read path to a thread pool
(``Recorder.async_add_executor_job``), and our recorder routes those calls to a
dedicated pool. A synchronous ``clickhouse-connect`` client per worker thread is
therefore the natural fit, keeps the query code trivial to test and avoids
mixing an asyncio HTTP client with HA's executor model.

``clickhouse-connect`` clients are not thread safe, hence ``threading.local``.
The pool used by the recorder is deliberately small (see ``instance.py``), so
the number of ClickHouse connections stays bounded.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any, TypeVar

try:  # the driver is optional at import time (unit tests, DDL tooling)
    import clickhouse_connect
except ImportError:  # pragma: no cover
    clickhouse_connect = None  # type: ignore[assignment]

from .const import RecorderConfig
from .migrations import (
    LEGACY_UNVERSIONED_STATEMENTS,
    SCHEMA_VERSION,
    pending_migrations,
    render_schema,
)

_LOGGER = logging.getLogger(__name__)

_T = TypeVar("_T")

try:  # pragma: no cover - import shape differs between driver releases
    from clickhouse_connect.driver.exceptions import (
        ClickHouseError as _ClickHouseError,
    )
    from clickhouse_connect.driver.exceptions import (
        OperationalError as _OperationalError,
    )
except ImportError:  # pragma: no cover
    _ClickHouseError = Exception  # type: ignore[assignment,misc]
    _OperationalError = OSError  # type: ignore[assignment,misc]

try:  # pragma: no cover - driver always ships this list
    from clickhouse_connect.driver.compression import (
        available_compression as _available_compression,
    )
except ImportError:  # pragma: no cover
    _available_compression = ()

# lz4 is the fastest option, but it is an optional native dependency: the
# official HA image (Alpine/musl) cannot build it. gzip is always available via
# zlib and works with the ClickHouse HTTP interface.
COMPRESSION = "lz4" if "lz4" in _available_compression else "gzip"

MAX_RETRIES = 3
RETRY_BASE_DELAY = 0.5

SCHEMA_FILE = Path(__file__).with_name("schema.sql")


class ClickHouseError(Exception):
    """Raised when ClickHouse rejects a query or is unreachable."""


def split_statements(ddl: str) -> list[str]:
    """Split a DDL file into statements, ignoring ``--`` comment lines."""
    lines = []
    for line in ddl.splitlines():
        stripped = line.lstrip()
        if not stripped or stripped.startswith("--"):
            continue
        lines.append(line)
    statements = []
    for chunk in "\n".join(lines).split(";"):
        if statement := chunk.strip():
            statements.append(statement)
    return statements


class ClickHouseStorage:
    """Thread local ClickHouse connection with retries for writes."""

    def __init__(
        self,
        config: RecorderConfig,
        *,
        schema_path: Path | None = None,
    ) -> None:
        self.config = config
        self._schema_path = schema_path or SCHEMA_FILE
        self._local = threading.local()
        self._clients: list[Any] = []
        self._clients_lock = threading.Lock()
        self._schema_lock = threading.Lock()
        self._schema_ready = False

    # -- connection management ------------------------------------------------
    def _create_client(self) -> Any:
        if clickhouse_connect is None:  # pragma: no cover - misconfiguration
            raise ClickHouseError(
                "clickhouse-connect is not installed; "
                "pip install clickhouse-connect==1.14.0 inside the HA environment"
            )
        client = clickhouse_connect.get_client(
            host=self.config.host,
            port=self.config.port,
            username=self.config.username,
            password=self.config.password,
            # Always connect to `default` and fully qualify table names, so the
            # very first connection can still CREATE DATABASE.
            database="default",
            secure=self.config.secure,
            connect_timeout=self.config.connect_timeout,
            send_receive_timeout=self.config.query_timeout,
            compress=COMPRESSION,
            autogenerate_session_id=False,
        )
        with self._clients_lock:
            self._clients.append(client)
        return client

    @property
    def client(self) -> Any:
        client = getattr(self._local, "client", None)
        if client is None:
            client = self._create_client()
            self._local.client = client
        return client

    def close(self) -> None:
        with self._clients_lock:
            clients, self._clients = self._clients, []
        for client in clients:
            try:
                client.close()
            except Exception:  # noqa: BLE001 - closing must never raise
                _LOGGER.debug("Ignoring error while closing ClickHouse client")
        self._local = threading.local()

    # -- primitives -----------------------------------------------------------
    def execute(
        self,
        sql: str,
        parameters: dict[str, Any] | None = None,
        settings: dict[str, Any] | None = None,
    ) -> Any:
        try:
            return self.client.command(sql, parameters=parameters, settings=settings)
        except (_ClickHouseError, OSError) as err:
            raise ClickHouseError(f"ClickHouse command failed: {err}") from err

    def query(
        self,
        sql: str,
        parameters: dict[str, Any] | None = None,
        settings: dict[str, Any] | None = None,
    ) -> list[tuple[Any, ...]]:
        try:
            result = self.client.query(sql, parameters=parameters, settings=settings)
        except (_ClickHouseError, OSError) as err:
            raise ClickHouseError(f"ClickHouse query failed: {err}") from err
        return list(result.result_rows)

    def query_dicts(
        self,
        sql: str,
        parameters: dict[str, Any] | None = None,
        settings: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        try:
            result = self.client.query(sql, parameters=parameters, settings=settings)
        except (_ClickHouseError, OSError) as err:
            raise ClickHouseError(f"ClickHouse query failed: {err}") from err
        return list(result.named_results())

    def insert(
        self,
        table: str,
        columns: Sequence[str],
        rows: Iterable[Sequence[Any]],
        *,
        settings: dict[str, Any] | None = None,
    ) -> None:
        """Insert one batch. Empty batches are a no-op."""
        data = list(rows)
        if not data:
            return
        insert_settings = dict(self.config.insert_settings)
        if settings:
            insert_settings.update(settings)
        try:
            self.client.insert(
                table,
                data,
                column_names=list(columns),
                settings=insert_settings,
            )
        except (_ClickHouseError, OSError) as err:
            raise ClickHouseError(f"Insert into {table} failed ({len(data)} rows): {err}") from err

    def insert_with_retry(
        self,
        table: str,
        columns: Sequence[str],
        rows: Sequence[Sequence[Any]],
        *,
        settings: dict[str, Any] | None = None,
    ) -> None:
        """Insert a batch, retrying transient transport failures.

        Writes are at-least-once: a retry after a partially acknowledged batch
        can duplicate rows. History reads collapse duplicate timestamps, and
        duplicate statistics samples are neutral for min/max/mean aggregation
        (they double weight a single sample - acceptable for a rare retry).
        """

        def _attempt() -> None:
            self.insert(table, columns, rows, settings=settings)

        self._retry(_attempt)

    def _retry(self, func: Callable[[], _T]) -> _T:
        last_error: Exception | None = None
        for attempt in range(MAX_RETRIES):
            try:
                return func()
            except ClickHouseError as err:
                cause = err.__cause__
                if not isinstance(cause, (_OperationalError, OSError, TimeoutError)):
                    raise
                last_error = err
                delay = RETRY_BASE_DELAY * (2**attempt)
                _LOGGER.warning(
                    "ClickHouse write failed (attempt %s/%s): %s; retrying in %.1fs",
                    attempt + 1,
                    MAX_RETRIES,
                    err,
                    delay,
                )
                time.sleep(delay)
        assert last_error is not None
        raise last_error

    # -- schema ---------------------------------------------------------------
    def load_schema(self) -> str:
        """Return the DDL with the configured database name substituted.

        ``schema.sql`` is written for the default ``ha`` database so it can be
        applied by hand; the backend may point at any valid database name.
        """
        ddl = self._schema_path.read_text(encoding="utf-8")
        return render_schema(ddl, self.config.database)

    def schema_version(self) -> int:
        """Return the applied schema version (0 when unversioned/absent)."""
        tables = self.query(
            "SELECT count() FROM system.tables "
            "WHERE database = {database:String} AND name = 'schema_version'",
            parameters={"database": self.config.database},
        )
        if not tables or not int(tables[0][0]):
            return 0
        rows = self.query(f"SELECT max(version) FROM {self.config.database}.schema_version")
        if not rows or rows[0][0] is None:
            return 0
        return int(rows[0][0])

    def _record_schema_version(self, version: int, name: str) -> None:
        self.insert(
            f"{self.config.database}.schema_version",
            ("version", "name"),
            [(int(version), name)],
        )

    def ensure_schema(self) -> None:
        """Create or migrate the schema to ``SCHEMA_VERSION``.

        Fresh and pre-versioning databases receive the baseline schema and the
        historical column additions, then pending migrations from
        ``migrations.py`` are applied in order and recorded in
        ``schema_version``.
        """
        with self._schema_lock:
            if self._schema_ready:
                return
            previous = self.schema_version()
            fresh = previous == 0
            if fresh:
                statements = split_statements(self.load_schema())
                _LOGGER.debug(
                    "Applying ClickHouse baseline schema (%s statements)",
                    len(statements),
                )
                for statement in statements:
                    self.execute(statement)
                for statement in LEGACY_UNVERSIONED_STATEMENTS:
                    self.execute(render_schema(statement, self.config.database))
                self._record_schema_version(1, "baseline")
                previous = 1
            pending = pending_migrations(previous)
            for migration in pending:
                _LOGGER.info(
                    "Applying ClickHouse schema migration v%s (%s)",
                    migration.version,
                    migration.name,
                )
                for statement in migration.statements:
                    self.execute(render_schema(statement, self.config.database))
                self._record_schema_version(migration.version, migration.name)
            if fresh:
                _LOGGER.info("ClickHouse schema initialized at v%s", SCHEMA_VERSION)
            elif pending:
                _LOGGER.info(
                    "ClickHouse schema upgraded v%s -> v%s",
                    previous,
                    SCHEMA_VERSION,
                )
            else:
                _LOGGER.debug("ClickHouse schema v%s is up to date", previous)
            self._schema_ready = True

    def get_setting(self, name: str) -> str | None:
        """Return an effective server setting value (profile/session)."""
        rows = self.query(
            "SELECT value FROM system.settings WHERE name = {name:String}",
            {"name": name},
        )
        return str(rows[0][0]) if rows else None

    def ping(self) -> bool:
        try:
            self.execute("SELECT 1")
        except ClickHouseError:
            return False
        return True

    # -- maintenance helpers --------------------------------------------------
    def optimize_partition(self, table: str, partition: str) -> None:
        self.execute(
            f"OPTIMIZE TABLE {table} PARTITION {{partition:String}} FINAL",
            parameters={"partition": partition},
        )
