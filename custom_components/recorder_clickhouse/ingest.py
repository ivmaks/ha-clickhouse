"""Batch ingestor: Home Assistant event bus -> ClickHouse.

The ingestor replaces the SQLAlchemy write path of ``recorder/core.py``:

* it subscribes to ``MATCH_ALL`` and just appends to in-memory buffers;
* a single background task flushes both buffers every ``flush_interval``
  seconds or as soon as ``flush_max_rows`` rows are pending;
* one flush == one ``INSERT`` per table, which keeps ClickHouse parts under
  control (the classic "Too many parts" failure mode of per-row inserts).

Loss policy: the buffers are in memory only. On an unclean shutdown up to
``flush_interval`` seconds of history can be lost - the same trade-off the
stock recorder makes with its commit interval.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from datetime import UTC, datetime
from functools import partial
from typing import Any

from .client import ClickHouseStorage
from .compat import callback, json_dumps
from .const import RecorderConfig
from .rows import (
    EVENT_COLUMNS,
    STATE_COLUMNS,
    STATISTICS_META_COLUMNS,
    EventRow,
    StateRow,
    StatisticsMetaRow,
    ensure_utc,
)
from .state_conv import (
    attributes_to_json,
    statistics_meta_from_attributes,
    to_state_num,
)

_LOGGER = logging.getLogger(__name__)

EVENT_STATE_CHANGED = "state_changed"
OVERFLOW_DROP_RATIO = 0.1
MAX_CONSECUTIVE_FAILURES = 5


class BatchIngestor:
    """Buffers events and writes them to ClickHouse in batches."""

    def __init__(
        self,
        *,
        hass: Any,
        storage: ClickHouseStorage,
        config: RecorderConfig,
        run_in_executor: Callable[..., Awaitable[Any]],
        entity_filter: Callable[[str], bool] | None = None,
        exclude_event_types: set[str] | None = None,
        on_states_flushed: Callable[[datetime], None] | None = None,
        on_meta_flushed: Callable[[list[StatisticsMetaRow]], None] | None = None,
    ) -> None:
        self._hass = hass
        self._storage = storage
        self._config = config
        self._run_in_executor = run_in_executor
        self._entity_filter = entity_filter
        self._exclude_event_types = exclude_event_types or set()
        self._on_states_flushed = on_states_flushed
        self._on_meta_flushed = on_meta_flushed

        self._states: deque[StateRow] = deque()
        self._events: deque[EventRow] = deque()
        self._meta: dict[str, StatisticsMetaRow] = {}

        # entity_id -> (last_updated, state) used to drop duplicate callbacks.
        self._last_seen: dict[str, tuple[datetime, str]] = {}
        # entity_id -> signature of the last statistics metadata we emitted.
        self._last_meta: dict[str, tuple[Any, ...]] = {}

        self._wake = asyncio.Event()
        self._flush_lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._unsubscribe: Callable[[], None] | None = None
        self._stopped = False
        self.enabled = True
        self._consecutive_failures = 0
        self._dropped_rows = 0
        # Observability counters exposed through BatchIngestor.status().
        self._flush_count = 0
        self._failed_flushes = 0
        self._last_flush_ts: datetime | None = None
        self._last_flush_seconds: float | None = None
        self._last_flush_rows: dict[str, int] = {
            "states": 0,
            "events": 0,
            "statistics_meta": 0,
        }
        self._total_flushed: dict[str, int] = {
            "states": 0,
            "events": 0,
            "statistics_meta": 0,
        }
        self._last_error: str | None = None
        self._last_error_ts: datetime | None = None

    # -- lifecycle ------------------------------------------------------------
    def async_start(self) -> None:
        """Subscribe to the event bus and start the flush task."""
        from homeassistant.const import MATCH_ALL  # noqa: PLC0415

        self._unsubscribe = self._hass.bus.async_listen(MATCH_ALL, self._handle_event)
        self._task = self._hass.async_create_background_task(
            self._run(), name="recorder_clickhouse_flush", eager_start=True
        )
        _LOGGER.debug(
            "ClickHouse ingestor started (interval=%ss, max_batch=%s)",
            self._config.flush_interval,
            self._config.flush_max_rows,
        )

    async def async_stop(self) -> None:
        """Stop listening and flush whatever is left."""
        self._stopped = True
        if self._unsubscribe is not None:
            self._unsubscribe()
            self._unsubscribe = None
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        await self.async_flush()

    # -- properties -----------------------------------------------------------
    @property
    def backlog(self) -> int:
        return len(self._states) + len(self._events)

    @property
    def dropped_rows(self) -> int:
        return self._dropped_rows

    def status(self) -> dict[str, Any]:
        """Return JSON-friendly ingestion/flush diagnostics."""
        return {
            "enabled": self.enabled,
            "backlog": self.backlog,
            "backlog_states": len(self._states),
            "backlog_events": len(self._events),
            "backlog_statistics_meta": len(self._meta),
            "dropped_rows": self._dropped_rows,
            "consecutive_failures": self._consecutive_failures,
            "flush_count": self._flush_count,
            "failed_flushes": self._failed_flushes,
            "last_flush_ts": (
                self._last_flush_ts.isoformat() if self._last_flush_ts is not None else None
            ),
            "last_flush_seconds": self._last_flush_seconds,
            "last_flush_rows": dict(self._last_flush_rows),
            "total_flushed": dict(self._total_flushed),
            "last_error": self._last_error,
            "last_error_ts": (
                self._last_error_ts.isoformat() if self._last_error_ts is not None else None
            ),
        }

    # -- event handling -------------------------------------------------------
    @callback
    def _handle_event(self, event: Any) -> None:
        if not self.enabled:
            return
        try:
            if event.event_type == EVENT_STATE_CHANGED:
                self._queue_state(event)
            elif event.event_type not in self._exclude_event_types:
                self._queue_event(event)
        except Exception:  # noqa: BLE001 - a listener must never break the bus
            _LOGGER.exception("Failed to buffer %s event", event.event_type)

        if self.backlog >= self._config.flush_max_rows:
            self._wake.set()
        if self.backlog > self._config.max_pending_rows:
            self._enforce_backpressure()

    def _queue_state(self, event: Any) -> None:
        new_state = event.data.get("new_state")
        if new_state is None:
            return
        entity_id: str = new_state.entity_id
        if self._entity_filter is not None and not self._entity_filter(entity_id):
            return

        last_updated = ensure_utc(new_state.last_updated or datetime.now(UTC))
        seen = self._last_seen.get(entity_id)
        if seen is not None and seen[0] == last_updated and seen[1] == new_state.state:
            # Duplicate bus callback (e.g. re-fired by an integration).
            return
        self._last_seen[entity_id] = (last_updated, new_state.state)

        attributes: Mapping[str, Any] = new_state.attributes or {}
        context = event.context
        self._states.append(
            StateRow(
                entity_id=entity_id,
                state=new_state.state,
                state_num=to_state_num(new_state.state),
                attributes=attributes_to_json(attributes),
                last_updated_ts=last_updated,
                # Same delta encoding as Home Assistant: NULL means "the
                # state changed at this update" (last_changed == last_updated).
                # Readers reconstruct lc = coalesce(lc, lu); storing NULL for
                # ~98% of rows keeps the column tiny.
                last_changed_ts=(
                    ensure_utc(new_state.last_changed)
                    if new_state.last_changed is not None
                    and new_state.last_changed != new_state.last_updated
                    else None
                ),
                context_id=context.id or "",
                context_user_id=context.user_id,
                context_parent_id=context.parent_id,
            )
        )

        if meta := statistics_meta_from_attributes(entity_id, attributes):
            statistic_id, unit, has_mean, has_sum, mean_type, name = meta
            signature = (unit, has_mean, has_sum, mean_type, name)
            if self._last_meta.get(statistic_id) != signature:
                self._last_meta[statistic_id] = signature
                self._meta[statistic_id] = StatisticsMetaRow(
                    statistic_id=statistic_id,
                    source="recorder",
                    unit_of_measurement=unit,
                    has_mean=has_mean,
                    has_sum=has_sum,
                    mean_type=mean_type,
                    name=name,
                    updated_ts=datetime.now(UTC),
                )

    def _queue_event(self, event: Any) -> None:
        context = event.context
        self._events.append(
            EventRow(
                event_type=str(event.event_type),
                event_data=json_dumps(dict(event.data)),
                time_fired_ts=ensure_utc(event.time_fired or datetime.now(UTC)),
                context_id=context.id or "",
                context_user_id=context.user_id,
                context_parent_id=context.parent_id,
            )
        )

    # -- flushing -------------------------------------------------------------
    async def _run(self) -> None:
        """Flush on a timer or as soon as the size threshold is reached."""
        try:
            while True:
                try:
                    await asyncio.wait_for(self._wake.wait(), timeout=self._config.flush_interval)
                except TimeoutError:
                    pass
                self._wake.clear()
                try:
                    await self.async_flush()
                except Exception:  # noqa: BLE001 - keep the loop alive
                    _LOGGER.exception("ClickHouse flush failed")
                    await asyncio.sleep(min(30, 2**self._consecutive_failures))
        except asyncio.CancelledError:
            raise

    def _enforce_backpressure(self) -> None:
        """Drop the oldest rows if ClickHouse is unreachable for too long."""
        total = len(self._states) + len(self._events)
        if total <= self._config.max_pending_rows:
            return
        drop_states = int(self._config.max_pending_rows * OVERFLOW_DROP_RATIO)
        dropped = 0
        while self._states and dropped < drop_states:
            self._states.popleft()
            dropped += 1
        while self._events and dropped < drop_states:
            self._events.popleft()
            dropped += 1
        self._dropped_rows += dropped
        _LOGGER.warning(
            "ClickHouse ingest backlog exceeded %s rows, dropped %s oldest rows "
            "(total dropped: %s)",
            self._config.max_pending_rows,
            dropped,
            self._dropped_rows,
        )

    async def async_flush(self) -> None:
        """Write all buffered rows as one batch per table."""
        async with self._flush_lock:
            if not (self._states or self._events or self._meta):
                return

            flush_started = time.monotonic()
            self._enforce_backpressure()
            states = list(self._states)
            events = list(self._events)
            meta = list(self._meta.values())
            self._states.clear()
            self._events.clear()
            self._meta.clear()

            try:
                if states:
                    await self._run_in_executor(
                        partial(
                            self._storage.insert_with_retry,
                            self._config.states_table,
                            STATE_COLUMNS,
                            [row.as_tuple() for row in states],
                        )
                    )
                if events:
                    await self._run_in_executor(
                        partial(
                            self._storage.insert_with_retry,
                            self._config.events_table,
                            EVENT_COLUMNS,
                            [row.as_tuple() for row in events],
                        )
                    )
                if meta:
                    await self._run_in_executor(
                        partial(
                            self._storage.insert_with_retry,
                            self._config.statistics_meta_table,
                            STATISTICS_META_COLUMNS,
                            [row.as_tuple() for row in meta],
                        )
                    )
            except Exception as err:
                # Put the batch back at the head of the buffers so the next
                # flush retries it instead of losing the data.
                self._states.extendleft(reversed(states))
                self._events.extendleft(reversed(events))
                for row in meta:
                    self._meta.setdefault(row.statistic_id, row)
                self._consecutive_failures += 1
                self._failed_flushes += 1
                self._last_error = f"{type(err).__name__}: {err}"[:300]
                self._last_error_ts = datetime.now(UTC)
                _LOGGER.error(
                    "ClickHouse batch failed (%s states, %s events), re-queued",
                    len(states),
                    len(events),
                    exc_info=True,
                )
                if self._consecutive_failures >= MAX_CONSECUTIVE_FAILURES:
                    _LOGGER.critical(
                        "ClickHouse is unreachable for %s consecutive batches; "
                        "history is being dropped once the backlog cap is hit",
                        self._consecutive_failures,
                    )
                raise
            self._consecutive_failures = 0
            self._flush_count += 1
            self._last_flush_ts = datetime.now(UTC)
            self._last_flush_seconds = round(time.monotonic() - flush_started, 4)
            self._last_flush_rows = {
                "states": len(states),
                "events": len(events),
                "statistics_meta": len(meta),
            }
            for key, value in self._last_flush_rows.items():
                self._total_flushed[key] += value
            if states and self._on_states_flushed is not None:
                try:
                    self._on_states_flushed(min(row.last_updated_ts for row in states))
                except Exception:  # noqa: BLE001 - metadata hook must not break flush
                    _LOGGER.debug("on_states_flushed callback failed", exc_info=True)
            if meta and self._on_meta_flushed is not None:
                try:
                    self._on_meta_flushed(meta)
                except Exception:  # noqa: BLE001 - metadata hook must not break flush
                    _LOGGER.debug("on_meta_flushed callback failed", exc_info=True)
            _LOGGER.debug(
                "Flushed %s states, %s events, %s statistics_meta rows",
                len(states),
                len(events),
                len(meta),
            )

    async def async_block_till_done(self) -> None:
        """Flush and wait for the in-flight flush to finish."""
        await self.async_flush()
