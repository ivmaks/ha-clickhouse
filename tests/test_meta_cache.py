"""Thread-safe statistics metadata LRU cache."""

from __future__ import annotations

import unittest
from types import SimpleNamespace

from custom_components.recorder_clickhouse.meta_cache import (
    StatisticsMetaCache,
    get_meta_cache,
)


class TestStatisticsMetaCache(unittest.TestCase):
    def test_get_put_and_counters(self) -> None:
        cache = StatisticsMetaCache(max_size=2)
        cache.put_many({"a": 1, "b": 2})
        self.assertEqual(cache.get_many(["a", "b"]), {"a": 1, "b": 2})
        self.assertEqual(cache.get_many(["a", "missing"]), {"a": 1})
        snap = cache.snapshot()
        self.assertEqual(snap["entries"], 2)
        self.assertEqual(snap["hits"], 3)
        self.assertEqual(snap["misses"], 1)

    def test_lru_eviction_and_resize(self) -> None:
        cache = StatisticsMetaCache(max_size=2)
        cache.put_many({"a": 1, "b": 2})
        cache.get_many(["a"])  # a becomes most recently used
        cache.put_many({"c": 3})
        self.assertEqual(cache.get_many(["a", "b", "c"]), {"a": 1, "c": 3})
        self.assertEqual(cache.snapshot()["evictions"], 1)
        cache.set_max_size(1)
        self.assertEqual(len(cache.get_many(["a", "c"])), 1)
        self.assertEqual(cache.snapshot()["max_size"], 1)

    def test_replace_all_and_clear(self) -> None:
        cache = StatisticsMetaCache()
        cache.put_many({"a": 1, "b": 2})
        cache.replace_all({"b": 20, "c": 3})
        self.assertEqual(cache.get_many(["a", "b", "c"]), {"b": 20, "c": 3})
        cache.clear(["b"])
        self.assertEqual(cache.get_many(["b"]), {})
        cache.clear()
        self.assertEqual(cache.snapshot()["entries"], 0)

    def test_get_meta_cache_attaches_once(self) -> None:
        owner = SimpleNamespace()
        first = get_meta_cache(owner)
        second = get_meta_cache(owner)
        self.assertIs(first, second)
        first.put_many({"a": 1})
        self.assertEqual(second.get_many(["a"]), {"a": 1})


if __name__ == "__main__":
    unittest.main()
