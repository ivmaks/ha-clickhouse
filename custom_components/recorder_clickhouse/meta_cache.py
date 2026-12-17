"""Thread-safe LRU cache for ClickHouse statistics metadata.

Home Assistant's ``StatisticsMetaManager.get_from_cache_threadsafe`` is called
from the event loop and must never open a ClickHouse connection. This cache is
attached to the storage object and kept coherent by the write paths
(``statistics_api`` mutations and the batch ingestor flush).
"""

from __future__ import annotations

import threading
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from typing import Any

DEFAULT_CACHE_SIZE = 8192

_CACHE_ATTR = "_statistics_meta_cache"


class StatisticsMetaCache:
    """Small thread-safe LRU with hit/miss counters."""

    def __init__(self, max_size: int = DEFAULT_CACHE_SIZE) -> None:
        self._lock = threading.Lock()
        self._entries: OrderedDict[str, Any] = OrderedDict()
        self._max_size = max(1, int(max_size))
        self._hits = 0
        self._misses = 0
        self._evictions = 0

    def get_many(self, statistic_ids: Iterable[str]) -> dict[str, Any]:
        """Return cached values for the requested ids."""
        result: dict[str, Any] = {}
        with self._lock:
            for statistic_id in statistic_ids:
                value = self._entries.get(statistic_id)
                if value is None:
                    self._misses += 1
                    continue
                self._entries.move_to_end(statistic_id)
                self._hits += 1
                result[statistic_id] = value
        return result

    def put_many(self, rows: Mapping[str, Any]) -> None:
        """Insert or refresh entries, evicting the least recently used."""
        with self._lock:
            for statistic_id, value in rows.items():
                self._entries[statistic_id] = value
                self._entries.move_to_end(statistic_id)
            self._trim_locked()

    def replace_all(self, rows: Mapping[str, Any]) -> None:
        """Replace the whole cache with a full metadata snapshot."""
        with self._lock:
            self._entries.clear()
            for statistic_id, value in rows.items():
                self._entries[statistic_id] = value
            self._trim_locked()

    def clear(self, statistic_ids: Iterable[str] | None = None) -> None:
        """Drop selected entries, or all entries when ids is None."""
        with self._lock:
            if statistic_ids is None:
                self._entries.clear()
                return
            for statistic_id in statistic_ids:
                self._entries.pop(statistic_id, None)

    def set_max_size(self, new_size: int) -> None:
        """Resize the cache and evict entries if needed."""
        with self._lock:
            self._max_size = max(1, int(new_size))
            self._trim_locked()

    def _trim_locked(self) -> None:
        while len(self._entries) > self._max_size:
            self._entries.popitem(last=False)
            self._evictions += 1

    def snapshot(self) -> dict[str, int]:
        """Return cache counters for the status endpoint."""
        with self._lock:
            return {
                "entries": len(self._entries),
                "max_size": self._max_size,
                "hits": self._hits,
                "misses": self._misses,
                "evictions": self._evictions,
            }


def get_meta_cache(owner: Any) -> StatisticsMetaCache:
    """Return the metadata cache attached to ``owner``, creating it once."""
    cache = getattr(owner, _CACHE_ATTR, None)
    if isinstance(cache, StatisticsMetaCache):
        return cache
    cache = StatisticsMetaCache()
    try:
        setattr(owner, _CACHE_ATTR, cache)
    except Exception:  # noqa: BLE001 - exotic/slotted test doubles
        pass
    return cache
