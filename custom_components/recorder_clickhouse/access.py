"""Access to the objects stored in ``hass.data``."""

from __future__ import annotations

from typing import Any

from .const import DATA_INGESTOR, DATA_STORAGE
from .ingest import BatchIngestor
from .client import ClickHouseStorage


def get_storage(hass: Any) -> ClickHouseStorage:
    storage = hass.data.get(DATA_STORAGE)
    if storage is None:
        raise RuntimeError("recorder_clickhouse storage is not initialized")
    return storage


def get_ingestor(hass: Any) -> BatchIngestor:
    ingestor = hass.data.get(DATA_INGESTOR)
    if ingestor is None:
        raise RuntimeError("recorder_clickhouse ingestor is not initialized")
    return ingestor
