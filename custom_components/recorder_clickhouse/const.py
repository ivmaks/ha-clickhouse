"""Constants and runtime configuration for the ClickHouse recorder backend."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Final
from urllib.parse import parse_qs, unquote, urlparse

DOMAIN: Final = "recorder_clickhouse"
DATA_STORAGE: Final = "recorder_clickhouse_storage"
DATA_INGESTOR: Final = "recorder_clickhouse_ingestor"
DATA_INSTANCE: Final = "recorder_clickhouse_instance"

# ---------------------------------------------------------------------------
# Defaults (overridable through configuration.yaml -> recorder:)
# ---------------------------------------------------------------------------
DEFAULT_HOST: Final = "127.0.0.1"
DEFAULT_PORT: Final = 8123
DEFAULT_DATABASE: Final = "ha"
DEFAULT_USERNAME: Final = "default"
DEFAULT_SECURE: Final = False
DEFAULT_RETENTION_DAYS: Final = 1825  # 5 years
DEFAULT_STATISTICS_RETENTION_YEARS: Final = 5
DEFAULT_FLUSH_INTERVAL: Final = 3.0
DEFAULT_FLUSH_MAX_ROWS: Final = 1000
DEFAULT_MAX_PENDING_ROWS: Final = 50_000
DEFAULT_DOWNSAMPLE_AFTER_DAYS: Final = 30
DEFAULT_QUERY_TIMEOUT: Final = 60
DEFAULT_CONNECT_TIMEOUT: Final = 10

DB_NAME_RE: Final = r"^[A-Za-z_][A-Za-z0-9_]{0,62}$"

# Hard cap for a single read request coming from the frontend, to protect
# ClickHouse from a "give me 10 years of every entity" query.
DEFAULT_MAX_HISTORY_ROWS: Final = 500_000
DEFAULT_MAX_EVENTS_ROWS: Final = 100_000

# Statistics: minimum numeric samples in a bucket to emit it.
MIN_STATISTICS_SAMPLES: Final = 1


class ConfigError(ValueError):
    """Raised when the recorder configuration is invalid."""


@dataclass(frozen=True, slots=True)
class RecorderConfig:
    """Immutable, validated ClickHouse configuration."""

    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    database: str = DEFAULT_DATABASE
    username: str = DEFAULT_USERNAME
    password: str = ""
    secure: bool = DEFAULT_SECURE
    retention_days: int = DEFAULT_RETENTION_DAYS
    statistics_retention_years: int = DEFAULT_STATISTICS_RETENTION_YEARS
    # HA semantics: auto_purge=false disables automatic deletion (TTL) entirely.
    auto_purge: bool = True
    # Full-resolution raw states are kept this long; older partitions are meant
    # to be downsampled (5m/hourly) before the hard TTL removes anything.
    downsample_after_days: int = DEFAULT_DOWNSAMPLE_AFTER_DAYS
    flush_interval: float = DEFAULT_FLUSH_INTERVAL
    flush_max_rows: int = DEFAULT_FLUSH_MAX_ROWS
    max_pending_rows: int = DEFAULT_MAX_PENDING_ROWS
    query_timeout: int = DEFAULT_QUERY_TIMEOUT
    connect_timeout: int = DEFAULT_CONNECT_TIMEOUT
    async_insert: bool = False
    extra_settings: Mapping[str, Any] = field(default_factory=dict)

    # -- table names -------------------------------------------------------
    @property
    def states_table(self) -> str:
        return f"{self.database}.states"

    @property
    def states_5m_table(self) -> str:
        return f"{self.database}.states_5m"

    @property
    def states_all_table(self) -> str:
        return f"{self.database}.states_all"

    @property
    def events_table(self) -> str:
        return f"{self.database}.events"

    @property
    def statistics_table(self) -> str:
        return f"{self.database}.statistics"

    @property
    def statistics_5m_table(self) -> str:
        return f"{self.database}.statistics_5m"

    @property
    def statistics_daily_table(self) -> str:
        return f"{self.database}.statistics_daily"

    @property
    def statistics_import_table(self) -> str:
        return f"{self.database}.statistics_import"

    @property
    def statistics_meta_table(self) -> str:
        return f"{self.database}.statistics_meta"

    @property
    def statistics_adjustments_table(self) -> str:
        return f"{self.database}.statistics_adjustments"

    @property
    def insert_settings(self) -> dict[str, Any]:
        """Per-insert settings.

        When ``async_insert`` is disabled we do not send ``async_insert=0``:
        that would override a server profile which enables it. An empty
        setting leaves the server default (profile) in effect.
        """
        settings: dict[str, Any] = {}
        if self.async_insert:
            settings["async_insert"] = 1
            settings["wait_for_async_insert"] = 1
        settings.update(self.extra_settings)
        return settings


def _as_bool(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in {"1", "true", "yes", "on"}:
            return True
        if lowered in {"0", "false", "no", "off"}:
            return False
    raise ConfigError(f"Expected a boolean, got {value!r}")


def _as_int(value: Any, default: int, *, minimum: int = 0) -> int:
    if value is None:
        return default
    try:
        result = int(value)
    except (TypeError, ValueError) as err:
        raise ConfigError(f"Expected an integer, got {value!r}") from err
    if result < minimum:
        raise ConfigError(f"Expected an integer >= {minimum}, got {result}")
    return result


def parse_clickhouse_url(url: str) -> dict[str, Any]:
    """Parse ``clickhouse://user:pass@host:8123/db?secure=true``."""
    parsed = urlparse(url)
    if parsed.scheme not in {"clickhouse", "clickhouses", "http", "https"}:
        raise ConfigError(
            "recorder.db_url must use clickhouse://, clickhouses://, http:// or https://"
        )
    query = parse_qs(parsed.query)
    result: dict[str, Any] = {
        "host": parsed.hostname or DEFAULT_HOST,
        "port": parsed.port or (8443 if parsed.scheme in {"clickhouses", "https"} else 8123),
        "database": (parsed.path or "").lstrip("/") or DEFAULT_DATABASE,
        "secure": parsed.scheme in {"clickhouses", "https"},
    }
    if parsed.username:
        result["username"] = unquote(parsed.username)
    if parsed.password:
        result["password"] = unquote(parsed.password)
    if "secure" in query:
        result["secure"] = _as_bool(query["secure"][0], result["secure"])
    return result


def parse_config(raw: Mapping[str, Any] | None) -> RecorderConfig:
    """Build a :class:`RecorderConfig` from the ``recorder:`` YAML block.

    Supported keys (a superset of the stock recorder keys, so an existing
    ``configuration.yaml`` keeps working):

    .. code-block:: yaml

        recorder:
          db_url: clickhouse://ha@127.0.0.1:8123/ha
          purge_keep_days: 1825      # hard TTL, 5 years
          commit_interval: 2          # -> batch flush interval, seconds
          clickhouse:
            password: !secret clickhouse_password
            secure: false
            query_timeout: 60
            async_insert: true
            flush_max_rows: 1000
            max_pending_rows: 50000
            statistics_retention_years: 5
            downsample_after_days: 30
    """
    raw = dict(raw or {})
    ch_raw = raw.get("clickhouse") or {}
    if not isinstance(ch_raw, Mapping):
        raise ConfigError("recorder.clickhouse must be a mapping")

    values: dict[str, Any] = {}
    if db_url := raw.get("db_url"):
        values.update(parse_clickhouse_url(str(db_url)))

    # Explicit keys win over db_url, both at top level and inside `clickhouse`.
    for key in ("host", "port", "database", "username", "password", "secure"):
        for source in (raw, ch_raw):
            if key in source:
                values[key] = source[key]

    host = str(values.get("host", DEFAULT_HOST))
    database = str(values.get("database", DEFAULT_DATABASE))
    if not database or not all(part.isidentifier() for part in database.split(".")):
        raise ConfigError(f"Invalid ClickHouse database name: {database!r}")

    return RecorderConfig(
        host=host,
        port=_as_int(values.get("port"), DEFAULT_PORT, minimum=1),
        database=database,
        username=str(values.get("username", DEFAULT_USERNAME)),
        password=str(values.get("password", "")),
        secure=_as_bool(values.get("secure"), DEFAULT_SECURE),
        retention_days=_as_int(
            raw.get("purge_keep_days", ch_raw.get("retention_days")),
            DEFAULT_RETENTION_DAYS,
            minimum=1,
        ),
        auto_purge=_as_bool(raw.get("auto_purge"), True),
        statistics_retention_years=_as_int(
            ch_raw.get("statistics_retention_years"),
            DEFAULT_STATISTICS_RETENTION_YEARS,
            minimum=1,
        ),
        downsample_after_days=_as_int(
            ch_raw.get("downsample_after_days"),
            DEFAULT_DOWNSAMPLE_AFTER_DAYS,
            minimum=1,
        ),
        flush_interval=float(
            _as_int(
                raw.get("commit_interval", ch_raw.get("flush_interval")),
                int(DEFAULT_FLUSH_INTERVAL),
                minimum=1,
            )
        ),
        flush_max_rows=_as_int(ch_raw.get("flush_max_rows"), DEFAULT_FLUSH_MAX_ROWS, minimum=1),
        max_pending_rows=_as_int(
            ch_raw.get("max_pending_rows"), DEFAULT_MAX_PENDING_ROWS, minimum=1000
        ),
        query_timeout=_as_int(ch_raw.get("query_timeout"), DEFAULT_QUERY_TIMEOUT, minimum=1),
        connect_timeout=_as_int(ch_raw.get("connect_timeout"), DEFAULT_CONNECT_TIMEOUT, minimum=1),
        async_insert=_as_bool(ch_raw.get("async_insert"), False),
    )
