"""``Recorder`` replacement used by Home Assistant.

The class exposes the subset of the stock ``Recorder`` interface that other
integrations actually use (executor jobs, ``async_block_till_done``, the
statistics mutation methods, task queue, database lock). Everything DB related
is delegated to :mod:`client`, :mod:`ingest`, :mod:`history_api`,
:mod:`statistics_api` and :mod:`purge_api`.

It can be constructed in two ways:

* overlay mode (``custom_components/recorder``) - a pre-parsed
  :class:`~.const.RecorderConfig` is passed in;
* shim mode (patched ``recorder`` package) - HA's own ``async_setup`` passes the
  legacy keyword arguments, the config is then derived from ``db_url``.
"""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from functools import partial
from typing import Any

from .access import get_storage
from .client import ClickHouseStorage
from .const import DATA_INGESTOR, DATA_INSTANCE, DATA_STORAGE, RecorderConfig, parse_config
from .downsample import run_downsample
from .ingest import BatchIngestor
from .meta_cache import get_meta_cache
from .migrations import SchemaVersionError
from .purge_api import (
    apply_retention,
    purge_entity_data,
    purge_old_data,
    remove_retention,
    rename_entity,
)
from .rows import ensure_utc
from .statistics_api import (
    adjust_statistics,
    backfill_statistics_meta,
    cache_meta_rows,
    cached_metadata,
    change_statistics_unit,
    compile_missing_statistics,
    compile_statistics,
    delete_statistics_range,
    get_metadata,
    import_statistics,
    invalidate_metadata_cache,
    update_statistics_metadata,
)
from .statistics_job import run_statistics

_LOGGER = logging.getLogger(__name__)

EXECUTOR_WORKERS = 4


class ClickHouseRecorder:
    """ClickHouse backed recorder instance."""

    database_engine: Any = None

    def __init__(
        self,
        hass: Any,
        *,
        config: RecorderConfig | None = None,
        storage: ClickHouseStorage | None = None,
        entity_filter: Any = None,
        exclude_event_types: set[str] | None = None,
        **legacy: Any,
    ) -> None:
        self.hass = hass
        self.config = config or _config_from_legacy(
            legacy, hass.data.get("recorder_clickhouse_raw_config")
        )
        self.storage = storage or ClickHouseStorage(self.config)
        hass.data[DATA_STORAGE] = self.storage
        hass.data[DATA_INSTANCE] = self
        self.keep_days = self.config.retention_days
        self.database_engine: Any = None
        self.states_manager = _StatesManager(self.storage)
        self.statistics_meta_manager = _StatisticsMetaManager(self)
        self._entity_filter = entity_filter
        self._exclude_event_types = exclude_event_types or set()
        self._pool: ThreadPoolExecutor | None = ThreadPoolExecutor(
            max_workers=EXECUTOR_WORKERS, thread_name_prefix="clickhouse"
        )
        self._ingestor: BatchIngestor | None = None
        self._recording = True
        self._stopped = False
        self._stop_listener: Any = None
        self._db_max_retries = int(legacy.get("db_max_retries") or 10)
        self._db_retry_wait = int(legacy.get("db_retry_wait") or 3)
        self._async_insert_checked = False
        self.async_db_ready: asyncio.Future[bool] = hass.loop.create_future()
        self.async_db_connected: asyncio.Future[bool] = hass.loop.create_future()
        self.migration_in_progress = False
        self.migration_is_live = False
        # HA 2026.12 ``recorder/info`` waits for this future. The overlay must
        # resolve it as soon as the ClickHouse connection is ready, otherwise
        # the frontend launch screen never disappears.
        self.async_db_connected: asyncio.Future[bool] | None = None
        try:
            from homeassistant.helpers.recorder import DATA_RECORDER  # noqa: PLC0415

            recorder_data = hass.data.get(DATA_RECORDER)
            if recorder_data is not None:
                self.async_db_connected = recorder_data.db_connected
        except Exception:  # noqa: BLE001 - older HA without RecorderData
            pass
        self.migration_in_progress = False
        self.migration_is_live = False
        self.is_running = True
        self.max_backlog = self.config.max_pending_rows

    def _set_db_connected(self, value: bool) -> None:
        if self.async_db_connected is None:
            try:
                from homeassistant.helpers.recorder import DATA_RECORDER  # noqa: PLC0415

                recorder_data = self.hass.data.get(DATA_RECORDER)
                if recorder_data is not None:
                    self.async_db_connected = recorder_data.db_connected
            except Exception:  # noqa: BLE001
                pass
        if self.async_db_connected is None or self.async_db_connected.done():
            return
        self.async_db_connected.set_result(value)

    # -- compatibility attributes -------------------------------------------
    @property
    def backing_db_integrity_ok(self) -> bool:
        return True

    @property
    def entity_filter(self) -> Any:
        """Exposed for ``recorder.entity_options.is_entity_recorded``."""
        return self._entity_filter

    @property
    def db_url(self) -> str:
        """Synthetic URL, used by the ``sql`` integration and diagnostics."""
        scheme = "clickhouses" if self.config.secure else "clickhouse"
        return f"{scheme}://{self.config.host}:{self.config.port}/{self.config.database}"

    @property
    def dialect_name(self) -> str:
        return "clickhouse"

    @property
    def use_legacy_events_index(self) -> bool:
        return False

    @property
    def backlog(self) -> int:
        return self._ingestor.backlog if self._ingestor is not None else 0

    @property
    def recording(self) -> bool:
        return self._recording

    @property
    def ingestor(self) -> BatchIngestor:
        if self._ingestor is None:
            raise RuntimeError("ClickHouse ingestor is not started yet")
        return self._ingestor

    # -- lifecycle -----------------------------------------------------------
    def async_initialize(self) -> None:
        """Start the connection/DDL bootstrap in the background."""
        self.hass.async_create_background_task(
            self._async_initialize(), name="recorder_clickhouse_init", eager_start=True
        )

    async def _async_initialize(self) -> None:
        for attempt in range(1, self._db_max_retries + 1):
            try:
                await self.async_add_executor_job(self.storage.ensure_schema)
                await self.async_add_executor_job(self._check_async_insert)
                if self.config.auto_purge:
                    await self.async_add_executor_job(
                        apply_retention,
                        self.storage,
                        keep_days=self.config.retention_days,
                        statistics_years=self.config.statistics_retention_years,
                    )
                else:
                    await self.async_add_executor_job(remove_retention, self.storage)
                await self.async_add_executor_job(backfill_statistics_meta, self.hass)
                await self.async_add_executor_job(self.statistics_meta_manager.refresh)
                await self.async_add_executor_job(self.states_manager.refresh_oldest_ts)
                break
            except SchemaVersionError as err:
                _LOGGER.error("Incompatible ClickHouse schema: %s", err)
                self._set_db_connected(False)
                if not self.async_db_ready.done():
                    self.async_db_ready.set_result(False)
                if self.async_db_connected is not None and not self.async_db_connected.done():
                    self.async_db_connected.set_result(False)
                return
            except Exception as err:  # noqa: BLE001 - connection bootstrap
                _LOGGER.error(
                    "ClickHouse is not ready (attempt %s/%s): %s",
                    attempt,
                    self._db_max_retries,
                    err,
                )
                if attempt >= self._db_max_retries:
                    self._set_db_connected(False)
                    if not self.async_db_ready.done():
                        self.async_db_ready.set_result(False)
                    if not self.async_db_connected.done():
                        self.async_db_connected.set_result(False)
                    return
                await asyncio.sleep(self._db_retry_wait)

        _LOGGER.info(
            "ClickHouse recorder connected to %s:%s/%s",
            self.config.host,
            self.config.port,
            self.config.database,
        )
        self._set_db_connected(True)
        if not self.async_db_ready.done():
            self.async_db_ready.set_result(True)
        if not self.async_db_connected.done():
            self.async_db_connected.set_result(True)
        self._start_ingestor()
        await self._async_downsample()
        await self._async_statistics()

    def _start_ingestor(self) -> None:
        if self._ingestor is not None or self._stopped:
            return
        self._ingestor = BatchIngestor(
            hass=self.hass,
            storage=self.storage,
            config=self.config,
            run_in_executor=self.async_add_executor_job,
            entity_filter=self._entity_filter,
            exclude_event_types=self._exclude_event_types,
            on_states_flushed=self.states_manager.note_state_ts,
            on_meta_flushed=partial(cache_meta_rows, self.storage),
        )
        self.hass.data[DATA_INGESTOR] = self._ingestor
        self._ingestor.async_start()

    def async_register(self) -> None:
        """Register shutdown listener, periodic jobs and diagnostic websocket."""
        from homeassistant.const import EVENT_HOMEASSISTANT_STOP  # noqa: PLC0415

        try:  # pragma: no cover - inside Home Assistant
            from .status_api import register_status

            register_status(self.hass)
        except Exception:  # noqa: BLE001 - diagnostics must not block startup
            _LOGGER.debug("Status websocket command not registered", exc_info=True)

        self._stop_listener = self.hass.bus.async_listen_once(
            EVENT_HOMEASSISTANT_STOP, self._handle_stop
        )
        try:  # pragma: no cover - inside Home Assistant
            from datetime import timedelta

            from homeassistant.helpers.event import async_track_time_interval

            async_track_time_interval(
                self.hass,
                self._async_downsample,
                timedelta(hours=6),
                name="recorder_clickhouse_downsample",
            )
            async_track_time_interval(
                self.hass,
                self._async_statistics,
                timedelta(minutes=5),
                name="recorder_clickhouse_statistics",
            )
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Periodic downsampling is not available", exc_info=True)

    def start(self) -> None:
        """Nothing to start: no writer thread, writes happen in the flush task."""

    async def _handle_stop(self, _event: Any) -> None:
        await self.async_stop()

    def _check_async_insert(self) -> None:
        """Warn once at startup if async inserts are not effective."""
        if self._async_insert_checked:
            return
        self._async_insert_checked = True
        if self.config.async_insert:
            return
        try:
            value = self.storage.get_setting("async_insert")
            wait = self.storage.get_setting("wait_for_async_insert")
        except Exception:  # noqa: BLE001 - diagnostics must not block startup
            _LOGGER.debug("Could not read async_insert setting", exc_info=True)
            return
        if value in (None, "0", "false"):
            _LOGGER.warning(
                "ClickHouse async_insert is disabled. Under write bursts this can "
                "lead to 'Too many parts'. Recommended: set recorder.clickhouse."
                "async_insert: true, or enable it in the server profile with "
                "wait_for_async_insert=1, async_insert_busy_timeout_max_ms=2000, "
                "async_insert_max_data_size=10485760"
            )
        elif wait in (None, "0", "false"):
            _LOGGER.warning(
                "ClickHouse async_insert is enabled but wait_for_async_insert=0; "
                "failed asynchronous inserts will not be reported. Set "
                "wait_for_async_insert=1 unless you accept silent drops"
            )

    async def _async_statistics(self, _now: Any = None) -> None:
        """Advance the 5 minute/hourly/daily statistics."""
        try:
            result = await self.async_add_executor_job(run_statistics, self.storage)
            if result["buckets"]:
                _LOGGER.debug("Statistics job: %s", result)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Statistics job failed")

    async def _async_downsample(self, _now: Any = None) -> None:
        """Aggregate raw states older than the configured threshold."""
        if not self.config.auto_purge:
            return
        try:
            result = await self.async_add_executor_job(
                run_downsample,
                self.storage,
                after_days=self.config.downsample_after_days,
            )
            if result["inserted"] or result["dropped_partitions"]:
                _LOGGER.info("ClickHouse downsampling result: %s", result)
        except Exception:  # noqa: BLE001
            _LOGGER.exception("ClickHouse downsampling failed")

    async def async_stop(self) -> None:
        if self._stopped:
            return
        self._stopped = True
        self.is_running = False
        if self._ingestor is not None:
            await self._ingestor.async_stop()
        if self._pool is not None:
            try:
                await self.async_add_executor_job(self.storage.close)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Error while closing ClickHouse storage", exc_info=True)
            self._pool.shutdown(wait=False)
            self._pool = None
        _LOGGER.info("ClickHouse recorder stopped")

    # -- executor ------------------------------------------------------------
    def async_add_executor_job(self, target: Any, *args: Any, **kwargs: Any) -> asyncio.Future[Any]:
        """Submit ``target`` to the dedicated ClickHouse pool.

        Keeping ClickHouse queries out of HA's shared executor matters: a slow
        analytical query must not starve the rest of Home Assistant. Returns a
        Future (like the stock recorder) so both ``await`` and
        ``add_done_callback`` callers work.
        """
        if self._pool is None:
            raise RuntimeError("recorder_clickhouse executor is shut down")
        return self.hass.loop.run_in_executor(self._pool, partial(target, *args, **kwargs))

    def get_session(self) -> Any:
        raise RuntimeError("SQLAlchemy sessions are not available with the ClickHouse backend")

    async def async_block_till_done(self) -> None:
        if self._ingestor is not None:
            await self._ingestor.async_block_till_done()

    def async_get_commit_future(self) -> asyncio.Future[None] | None:
        return None

    async def lock_database(self) -> bool:
        """No exclusive lock is needed: ClickHouse handles concurrent writes."""
        return True

    def unlock_database(self) -> bool:
        # Backups require a truthy return value ("was locked"). We never take an
        # exclusive lock, so always report success.
        return True

    def set_enable(self, enable: bool) -> None:
        self._recording = enable
        if self._ingestor is not None:
            self._ingestor.enabled = enable

    def queue_task(self, task: Any) -> None:
        """Dispatch the stock recorder task dataclasses without SQLAlchemy."""
        name = type(task).__name__
        if name == "PurgeTask":
            self._schedule(
                self._async_purge(
                    task.purge_before, task.repack, getattr(task, "apply_filter", False)
                ),
                "clickhouse_purge",
            )
        elif name == "PurgeEntitiesTask":
            self._schedule(
                self._async_purge_entities(task.entity_filter, task.purge_before),
                "clickhouse_purge_entities",
            )
        elif name == "UpdateStatesMetadataTask":
            self._schedule(
                self.async_update_states_metadata(task.entity_id, task.new_entity_id),
                "clickhouse_rename_entity",
            )
        else:
            _LOGGER.debug("Ignoring recorder task %s", name)

    def _schedule(self, coro: Any, name: str) -> None:
        self.hass.async_create_background_task(coro, name=name, eager_start=True)

    async def _async_purge(self, purge_before: datetime, repack: bool, apply_filter: bool) -> None:
        await self.async_add_executor_job(purge_old_data, self, purge_before, repack, apply_filter)

    async def _async_purge_entities(self, entity_filter: Any, purge_before: datetime) -> None:
        entity_ids = await self.async_add_executor_job(
            _matching_entities, self.storage, entity_filter
        )
        await self.async_add_executor_job(purge_entity_data, self, entity_ids, purge_before)

    # -- statistics mutation API used by recorder services / websocket --------
    def async_clear_statistics(
        self,
        statistic_ids: list[str],
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        on_done: Any = None,
    ) -> None:
        async def _run() -> None:
            await self.async_add_executor_job(
                delete_statistics_range, self.storage, statistic_ids, start_time, end_time
            )
            if on_done is not None:
                on_done()

        self._schedule(_run(), "clickhouse_clear_statistics")

    def async_update_statistics_metadata(self, statistic_id: str, **kwargs: Any) -> None:
        self._schedule(
            self.async_add_executor_job(
                partial(update_statistics_metadata, self, statistic_id, **kwargs)
            ),
            "clickhouse_update_statistics_metadata",
        )

    def async_change_statistics_unit(self, statistic_id: str, **kwargs: Any) -> None:
        self._schedule(
            self.async_add_executor_job(
                partial(change_statistics_unit, self, statistic_id, **kwargs)
            ),
            "clickhouse_change_statistics_unit",
        )

    def async_adjust_statistics(
        self,
        statistic_id: str,
        start_time: datetime,
        adjustment: float,
        adjustment_unit: str,
    ) -> None:
        self._schedule(
            self.async_add_executor_job(
                adjust_statistics,
                self,
                statistic_id,
                start_time,
                adjustment,
                adjustment_unit,
            ),
            "clickhouse_adjust_statistics",
        )

    def async_import_statistics(
        self, metadata: Any, statistics: Any, unit_to_convert: str | None = None
    ) -> None:
        del unit_to_convert
        self._schedule(
            self.async_add_executor_job(import_statistics, self.hass, metadata, statistics),
            "clickhouse_import_statistics",
        )

    def async_update_states_metadata(self, entity_id: str, new_entity_id: str) -> None:
        self._schedule(
            self.async_add_executor_job(rename_entity, self.storage, entity_id, new_entity_id),
            "clickhouse_update_states_metadata",
        )

    def async_periodic_statistics(self) -> None:
        """No periodic statistics: the materialized views do it on INSERT."""

    def async_nightly_tasks(self, now: datetime | None = None) -> None:
        """No nightly jobs: TTL and merges are handled by ClickHouse."""


class _StatisticsMetaManager:
    """HA 2026.12 compatible statistics metadata manager backed by ClickHouse.

    Event-loop audit (HA 2026.12 callers):

    * ``get_from_cache_threadsafe`` is called from the event loop by
      ``recorder.statistics.async_list_statistic_ids``; it only reads the
      in-memory LRU and never opens a ClickHouse connection.
    * ``get_many`` / ``get`` / ``load`` / ``reset`` / ``adjust_lru_size`` are
      called from HA executors or the recorder setup and may query ClickHouse
      through ``load_meta`` (which also populates the shared cache).
    * Writes (ingestor flush, import, unit change, metadata update/rename,
      clear, backfill) keep the shared cache coherent; see ``statistics_api``
      and ``BatchIngestor.on_meta_flushed``.
    """

    def __init__(self, recorder: Any) -> None:
        self._recorder = recorder

    @property
    def _storage(self) -> Any:
        return getattr(self._recorder, "storage", None)

    def _load(
        self,
        statistic_ids: set[str] | None = None,
        statistic_type: str | None = None,
        statistic_source: str | None = None,
    ) -> dict[str, tuple[int, dict[str, Any]]]:
        return get_metadata(
            self._recorder.hass,
            statistic_ids=statistic_ids,
            statistic_type=statistic_type,
            statistic_source=statistic_source,
        )

    def refresh(self) -> int:
        """Warm the cache with all metadata rows (run in executor)."""
        return len(self._load())

    def get_from_cache_threadsafe(
        self, statistic_ids: set[str]
    ) -> dict[str, tuple[int, dict[str, Any]]]:
        """Memory-only lookup safe for the Home Assistant event loop."""
        storage = self._storage
        if storage is None:
            return {}
        return cached_metadata(storage, statistic_ids)

    def get_many(
        self,
        session: Any,
        statistic_ids: set[str] | None = None,
        statistic_type: str | None = None,
        statistic_source: str | None = None,
    ) -> dict[str, tuple[int, dict[str, Any]]]:
        del session
        ids = set(statistic_ids) if statistic_ids is not None else None
        return self._load(ids, statistic_type, statistic_source)

    def get(self, session: Any, statistic_id: str) -> tuple[int, dict[str, Any]] | None:
        return self.get_many(session, statistic_ids={statistic_id}).get(statistic_id)

    def load(self, session: Any) -> None:
        """Load all metadata into the cache (HA startup; executor only)."""
        del session
        self.refresh()

    def reset(self) -> None:
        """Drop cached metadata (HA shutdown/reset)."""
        storage = self._storage
        if storage is not None:
            invalidate_metadata_cache(storage)

    def adjust_lru_size(self, new_size: int) -> None:
        storage = self._storage
        if storage is not None:
            get_meta_cache(storage).set_max_size(new_size)


class _StatesManager:
    """Minimal stand-in for HA's table manager (``oldest_ts`` is used by history).

    ``oldest_ts`` is read synchronously on the event loop by HA's
    ``history.helpers.has_states_before``, so the property must never touch
    ClickHouse. The value is loaded in the recorder executor during bootstrap
    and lowered as new states are inserted.
    """

    def __init__(self, storage: ClickHouseStorage) -> None:
        self._storage = storage
        self._oldest_ts: float | None = None

    @property
    def oldest_ts(self) -> float | None:
        return self._oldest_ts

    def refresh_oldest_ts(self) -> None:
        """Load the oldest state timestamp; run in the recorder executor."""
        try:
            rows = self._storage.query(
                f"SELECT min(last_updated_ts) FROM {self._storage.config.states_all_table}"
            )
        except Exception:  # noqa: BLE001 - diagnostics helper must not raise
            _LOGGER.debug("Failed to query oldest state timestamp", exc_info=True)
            return
        value = rows[0][0] if rows else None
        self._oldest_ts = ensure_utc(value).timestamp() if value is not None else None

    def note_state_ts(self, ts: datetime) -> None:
        """Track the oldest inserted state; called from the event loop."""
        epoch = ensure_utc(ts).timestamp()
        if self._oldest_ts is None or epoch < self._oldest_ts:
            self._oldest_ts = epoch


def _matching_entities(storage: Any, entity_filter: Any) -> list[str]:
    rows = storage.query(f"SELECT DISTINCT entity_id FROM {storage.config.states_table}")
    return [entity_id for (entity_id,) in rows if entity_filter(entity_id)]


def _config_from_legacy(
    legacy: dict[str, Any], raw_config: dict[str, Any] | None = None
) -> RecorderConfig:
    """Build the config from HA's legacy ``Recorder(...)`` keyword arguments."""
    uri = str(legacy.get("uri") or "")
    raw: dict[str, Any] = dict(raw_config or {})
    if uri.startswith(("clickhouse://", "clickhouses://")):
        raw["db_url"] = uri
    elif uri:
        _LOGGER.warning(
            "recorder.db_url=%r is not a clickhouse:// URL; using ClickHouse defaults "
            "from environment/defaults instead",
            uri,
        )
    for key, value in {
        "purge_keep_days": legacy.get("keep_days"),
        "commit_interval": legacy.get("commit_interval"),
        "auto_purge": legacy.get("auto_purge"),
    }.items():
        if value is not None:
            raw[key] = value
    return parse_config(raw)


__all__ = ["ClickHouseRecorder", "get_storage", "compile_statistics", "compile_missing_statistics"]
