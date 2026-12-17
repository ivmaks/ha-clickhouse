#!/usr/bin/env python3
"""Live read-path smoke test for the ClickHouse recorder on a running HA.

Exercises the real Home Assistant websocket APIs against a live instance:

* ``history/history_during_period`` (compressed significant states);
* ``history/stream`` with a past end_time (HA 2026.12 serialized path);
* ``logbook/get_events`` (state changes + service calls);
* ``recorder/list_statistic_ids`` and ``recorder/statistics_during_period``;
* ``recorder/database_usage`` and ``recorder/info``.

Run it from the smoke harness (``scripts/run_ha_smoke.sh``), which starts
ClickHouse and an official HA image with the config directory mounted. The
script itself is executed inside the HA container:

    podman exec ha-2026-12-2 python /src/scripts/smoke_ha_read.py \
        --url http://127.0.0.1:18125 --username smoke --password smoke-pass \
        --ch-port 18123 --database ha --fill-statistics

``--fill-statistics`` computes the current 5 minute bucket and hourly rollup
with the project's statistics job, so the test does not wait for the 5 minute
scheduler of a disposable instance.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

ENTITY_BOOLEAN = "input_boolean.smoke_test"
ENTITY_NUMBER = "input_number.smoke_test"
ENTITY_SENSOR = "sensor.recorder_smoke_power"

failures: list[str] = []


def ok(name: str, detail: str = "") -> None:
    """Record a passed check."""
    print(f"ok   {name}{': ' + detail if detail else ''}")


def fail(name: str, detail: str) -> None:
    """Record a failed check."""
    failures.append(f"{name}: {detail}")
    print(f"FAIL {name}: {detail}")


def check(name: str, condition: bool, detail: str = "") -> bool:
    """Pass/fail helper."""
    if condition:
        ok(name, detail)
    else:
        fail(name, detail or "condition is false")
    return condition


def iso(value: datetime) -> str:
    """Format a UTC datetime for the HA websocket API."""
    return value.astimezone(UTC).isoformat()


async def async_login(
    session: aiohttp.ClientSession,
    base_url: str,
    username: str,
    password: str,
) -> str:
    """Obtain an access token through the Home Assistant auth flow."""
    client_id = base_url.rstrip("/") + "/"
    async with session.post(
        f"{base_url}/auth/login_flow",
        json={
            "client_id": client_id,
            "handler": ["homeassistant", None],
            "redirect_uri": client_id,
        },
    ) as response:
        response.raise_for_status()
        flow = await response.json()
    async with session.post(
        f"{base_url}/auth/login_flow/{flow['flow_id']}",
        json={
            "client_id": client_id,
            "username": username,
            "password": password,
        },
    ) as response:
        response.raise_for_status()
        step = await response.json()
    if step.get("type") != "create_entry":
        raise RuntimeError(f"login flow did not finish: {step}")
    async with session.post(
        f"{base_url}/auth/token",
        data={
            "grant_type": "authorization_code",
            "code": step["result"],
            "client_id": client_id,
        },
    ) as response:
        response.raise_for_status()
        token = await response.json()
    return token["access_token"]


class WebSocket:
    """Minimal HA websocket client for JSON commands."""

    def __init__(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self._ws = ws
        self._next_id = 1

    @classmethod
    async def connect(cls, session: aiohttp.ClientSession, base_url: str, token: str) -> WebSocket:
        """Open and authenticate a websocket connection."""
        ws_url = base_url.replace("http://", "ws://").replace("https://", "wss://")
        ws_url = ws_url.rstrip("/") + "/api/websocket"
        client = cls(await session.ws_connect(ws_url, heartbeat=30))
        first = await asyncio.wait_for(client._ws.receive_json(), timeout=30)
        if first.get("type") != "auth_required":
            raise RuntimeError(f"unexpected websocket greeting: {first}")
        await client._ws.send_json({"type": "auth", "access_token": token})
        reply = await asyncio.wait_for(client._ws.receive_json(), timeout=30)
        if reply.get("type") != "auth_ok":
            raise RuntimeError(f"websocket auth failed: {reply}")
        return client

    async def _send(self, payload: dict[str, Any]) -> int:
        msg_id = self._next_id
        self._next_id += 1
        await self._ws.send_json({"id": msg_id, **payload})
        return msg_id

    async def call(self, payload: dict[str, Any], timeout: float = 60) -> Any:
        """Send a command and return its result payload."""
        msg_id = await self._send(payload)
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"no result for {payload['type']}")
            message = await asyncio.wait_for(self._ws.receive_json(), timeout=remaining)
            if message.get("id") != msg_id:
                continue
            if message.get("type") == "result":
                if not message.get("success", True):
                    raise RuntimeError(f"{payload['type']} failed: {message.get('error')}")
                return message.get("result")
            if message.get("type") == "event":
                return message.get("event")
            raise RuntimeError(f"unexpected message for {payload['type']}: {message}")

    async def call_event(self, payload: dict[str, Any], timeout: float = 60) -> dict[str, Any]:
        """Send a streaming command and return its first event message."""
        msg_id = await self._send(payload)
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"no event for {payload['type']}")
            message = await asyncio.wait_for(self._ws.receive_json(), timeout=remaining)
            if message.get("id") != msg_id:
                continue
            if message.get("type") == "result" and not message.get("success", True):
                raise RuntimeError(f"{payload['type']} failed: {message.get('error')}")
            if message.get("type") == "event":
                return message["event"]

    async def close(self) -> None:
        """Close the websocket."""
        await self._ws.close()


async def call_service(
    ws: WebSocket,
    domain: str,
    service: str,
    entity_id: str,
    **service_data: Any,
) -> None:
    """Call an HA service through the websocket API."""
    await ws.call(
        {
            "type": "call_service",
            "domain": domain,
            "service": service,
            "service_data": {"entity_id": entity_id, **service_data},
        }
    )


async def get_state(ws: WebSocket, entity_id: str) -> dict[str, Any] | None:
    """Return the current state object for an entity."""
    states = await ws.call({"type": "get_states"})
    for state in states:
        if state.get("entity_id") == entity_id:
            return state
    return None


async def trigger_changes(ws: WebSocket) -> datetime:
    """Drive input helpers to produce states, events and statistics."""
    started = datetime.now(UTC)
    await call_service(ws, "input_boolean", "turn_on", ENTITY_BOOLEAN)
    await asyncio.sleep(1.1)
    await call_service(ws, "input_boolean", "turn_off", ENTITY_BOOLEAN)
    await asyncio.sleep(1.1)
    await call_service(ws, "input_number", "set_value", ENTITY_NUMBER, value=42)
    await asyncio.sleep(1.1)
    await call_service(ws, "input_number", "set_value", ENTITY_NUMBER, value=77)

    # The template sensor follows input_number asynchronously.
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        sensor = await get_state(ws, ENTITY_SENSOR)
        boolean = await get_state(ws, ENTITY_BOOLEAN)
        if sensor is not None and boolean is not None and boolean.get("state") == "off":
            try:
                if float(sensor.get("state")) == 77.0:
                    return started
            except (TypeError, ValueError):
                pass
        await asyncio.sleep(0.5)
    sensor = await get_state(ws, ENTITY_SENSOR)
    raise RuntimeError(f"test entities did not settle: {sensor}")


async def wait_for_history(ws: WebSocket, started: datetime) -> dict[str, Any]:
    """Poll history/history_during_period until the test states are ingested."""
    deadline = time.monotonic() + 45
    last: Any = None
    while time.monotonic() < deadline:
        last = await ws.call(
            {
                "type": "history/history_during_period",
                "start_time": iso(started - timedelta(seconds=5)),
                "end_time": iso(datetime.now(UTC) + timedelta(seconds=5)),
                "entity_ids": [ENTITY_BOOLEAN],
                "include_start_time_state": True,
                "significant_changes_only": True,
                "minimal_response": False,
                "no_attributes": True,
            }
        )
        states = last.get(ENTITY_BOOLEAN, []) if isinstance(last, dict) else []
        values = {item.get("s") for item in states}
        if {"on", "off"} <= values:
            return last
        await asyncio.sleep(1)
    raise RuntimeError(f"history did not return on/off states: {last}")


def fill_statistics(args: argparse.Namespace) -> None:
    """Compute the current 5 minute bucket and hourly rollup via the job."""
    from custom_components.recorder_clickhouse.client import (  # noqa: PLC0415
        ClickHouseStorage,
    )
    from custom_components.recorder_clickhouse.const import (  # noqa: PLC0415
        RecorderConfig,
    )
    from custom_components.recorder_clickhouse.statistics_job import (  # noqa: PLC0415
        compute_bucket,
        rollup_hour,
    )

    storage = ClickHouseStorage(
        RecorderConfig(
            host=args.ch_host,
            port=args.ch_port,
            username=args.ch_user,
            password=args.ch_password,
            database=args.database,
        )
    )
    try:
        now = datetime.now(UTC)
        bucket = now.replace(minute=now.minute - now.minute % 5, second=0, microsecond=0)
        compute_bucket(storage, bucket)
        rollup_hour(storage, now.replace(minute=0, second=0, microsecond=0))
    finally:
        storage.close()


async def async_ha_version(session: aiohttp.ClientSession, base_url: str, token: str) -> str:
    """Return the Home Assistant version from ``/api/config``."""
    async with session.get(
        f"{base_url}/api/config",
        headers={"Authorization": f"Bearer {token}"},
    ) as response:
        response.raise_for_status()
        config = await response.json()
    return str(config.get("version", ""))


def version_at_least(version: str, major: int, minor: int) -> bool:
    """Return True when ``version`` (YYYY.M.patch) is >= major.minor."""
    parts = version.split(".")
    try:
        return (int(parts[0]), int(parts[1])) >= (major, minor)
    except (ValueError, IndexError):
        return False


async def run(args: argparse.Namespace) -> int:
    """Execute all smoke checks against a running HA instance."""
    async with aiohttp.ClientSession() as session:
        token = await async_login(session, args.url, args.username, args.password)
        ha_version = await async_ha_version(session, args.url, token)
        print(f"HA {ha_version}: {args.url}")
        ws = await WebSocket.connect(session, args.url, token)
        try:
            await check_entities(ws)
            started = await trigger_changes(ws)

            history = await wait_for_history(ws, started)
            check_history(history)

            await check_history_stream(ws, started)
            await check_logbook(ws, started)
            await check_recorder_info(ws)
            await check_status(ws)
            await check_statistics_meta(ws)

            if args.fill_statistics:
                await asyncio.to_thread(fill_statistics, args)
                await check_statistics(ws, started)
            else:
                print("skip statistics values (--fill-statistics not set)")

            if version_at_least(ha_version, 2026, 12):
                await check_database_usage(ws)
            else:
                print("skip database_usage (HA < 2026.12)")
        finally:
            await ws.close()

    if failures:
        for failure in failures:
            print(f"FAIL {failure}", file=sys.stderr)
        return 1
    print("read-path smoke OK")
    return 0


async def check_entities(ws: WebSocket) -> None:
    """Wait for the smoke entities created by the config to load."""
    deadline = time.monotonic() + 120
    missing: list[str] = []
    while time.monotonic() < deadline:
        missing = [
            entity_id
            for entity_id in (ENTITY_BOOLEAN, ENTITY_NUMBER, ENTITY_SENSOR)
            if await get_state(ws, entity_id) is None
        ]
        if not missing:
            ok("entities", "input_boolean, input_number, template sensor")
            return
        await asyncio.sleep(2)
    raise RuntimeError(f"missing test entities: {missing}")


def check_history(history: Any) -> None:
    """Validate the history/history_during_period response."""
    states = history.get(ENTITY_BOOLEAN, []) if isinstance(history, dict) else []
    check(
        "history_during_period",
        {"on", "off"} <= {item.get("s") for item in states},
        f"{len(states)} states",
    )
    check(
        "history_compressed_shape",
        all(
            {"s", "lu"} <= set(item) and isinstance(item.get("lu"), (int, float)) for item in states
        ),
        json.dumps(states[:2], default=str)[:120],
    )


async def check_history_stream(ws: WebSocket, started: datetime) -> None:
    """Validate history/stream using a past end_time (serialized path)."""
    event = await ws.call_event(
        {
            "type": "history/stream",
            "start_time": iso(started - timedelta(seconds=5)),
            "end_time": iso(datetime.now(UTC) + timedelta(seconds=5)),
            "entity_ids": [ENTITY_BOOLEAN],
            "include_start_time_state": True,
            "significant_changes_only": True,
            "minimal_response": False,
            "no_attributes": True,
        }
    )
    states_map = event.get("states", {}) if isinstance(event, dict) else {}
    states = states_map.get(ENTITY_BOOLEAN, [])
    check(
        "history_stream",
        {"on", "off"} <= {item.get("s") for item in states},
        f"{len(states)} states",
    )
    check(
        "history_stream_shape",
        bool(states) and {"s", "lu"} <= set(states[0]),
        json.dumps(states[:1], default=str)[:120],
    )


async def check_logbook(ws: WebSocket, started: datetime) -> None:
    """Validate logbook/get_events for the boolean entity."""
    events = await ws.call(
        {
            "type": "logbook/get_events",
            "start_time": iso(started - timedelta(seconds=5)),
            "end_time": iso(datetime.now(UTC) + timedelta(seconds=5)),
            "entity_ids": [ENTITY_BOOLEAN],
        }
    )
    check(
        "logbook_get_events",
        isinstance(events, list) and bool(events),
        f"{len(events) if isinstance(events, list) else type(events).__name__} entries",
    )
    if isinstance(events, list):
        entity_entries = [item for item in events if item.get("entity_id") == ENTITY_BOOLEAN]
        check(
            "logbook_state_changes",
            {"on", "off"} <= {item.get("state") for item in entity_entries},
            f"{len(entity_entries)} entries: "
            + ", ".join(str(item.get("state")) for item in entity_entries[:4]),
        )
        check(
            "logbook_entry_shape",
            bool(events)
            and all(
                isinstance(item.get("when"), (int, float)) and isinstance(item.get("state"), str)
                for item in entity_entries
            ),
            "when/state present",
        )

    deadline = time.monotonic() + 20
    actions: Any = []
    while time.monotonic() < deadline:
        actions = await ws.call(
            {
                "type": "logbook/get_action_calls",
                "start_time": iso(started - timedelta(seconds=5)),
                "end_time": iso(datetime.now(UTC) + timedelta(seconds=5)),
            }
        )
        if isinstance(actions, list):
            calls = {
                (item.get("domain"), item.get("service"))
                for item in actions
                if isinstance(item, dict)
            }
            if {
                ("input_boolean", "turn_on"),
                ("input_boolean", "turn_off"),
            } <= calls:
                break
        await asyncio.sleep(0.5)
    check(
        "logbook_action_calls",
        isinstance(actions, list)
        and any(
            item.get("domain") == "input_boolean" and item.get("service") == "turn_on"
            for item in actions
            if isinstance(item, dict)
        ),
        f"{len(actions) if isinstance(actions, list) else type(actions).__name__} calls",
    )


async def check_recorder_info(ws: WebSocket) -> None:
    """Validate recorder/info for the ClickHouse instance."""
    info = await ws.call({"type": "recorder/info"})
    check(
        "recorder_info",
        isinstance(info, dict)
        and info.get("recording") is True
        and isinstance(info.get("backlog"), int)
        and info.get("migration_in_progress") is False,
        json.dumps(info),
    )


async def check_status(ws: WebSocket) -> None:
    """Validate the recorder_clickhouse/status diagnostic endpoint."""
    status = await ws.call({"type": "recorder_clickhouse/status"})
    ingestor = status.get("ingestor", {}) if isinstance(status, dict) else {}
    check(
        "recorder_clickhouse_status",
        isinstance(status, dict)
        and status.get("backend") == "clickhouse"
        and status.get("available") is True
        and status.get("schema_version") == status.get("schema_target_version")
        and status.get("clickhouse", {}).get("ok") is True
        and bool(status.get("tables"))
        and ingestor.get("flush_count", 0) >= 1
        and isinstance(ingestor.get("backlog"), int)
        and ingestor.get("backlog", -1) >= 0
        and isinstance(status.get("cache", {}).get("statistics_meta"), dict),
        json.dumps(
            {
                "schema": status.get("schema_version"),
                "flush_count": ingestor.get("flush_count"),
                "backlog": ingestor.get("backlog"),
                "tables": len(status.get("tables", {})),
            }
        ),
    )
    check(
        "recorder_clickhouse_status_no_secrets",
        "password" not in json.dumps(status).lower() and "secret" not in json.dumps(status).lower(),
    )


async def check_statistics_meta(ws: WebSocket) -> None:
    """The template sensor must be listed as a statistic id."""
    deadline = time.monotonic() + 20
    stats: list[dict[str, Any]] = []
    while time.monotonic() < deadline:
        stats = await ws.call({"type": "recorder/list_statistic_ids"})
        if any(
            item.get("statistic_id") == ENTITY_SENSOR for item in stats if isinstance(item, dict)
        ):
            break
        await asyncio.sleep(1)
    check(
        "list_statistic_ids",
        any(item.get("statistic_id") == ENTITY_SENSOR for item in stats if isinstance(item, dict)),
        f"{len(stats)} statistics",
    )


async def check_statistics(ws: WebSocket, started: datetime) -> None:
    """Validate recorder/statistics_during_period for 5m and hour periods."""
    start = iso(started - timedelta(minutes=15))
    end = iso(datetime.now(UTC) + timedelta(minutes=10))
    for period in ("5minute", "hour"):
        result = await ws.call(
            {
                "type": "recorder/statistics_during_period",
                "start_time": start,
                "end_time": end,
                "statistic_ids": [ENTITY_SENSOR],
                "period": period,
                "types": ["state", "mean", "min", "max"],
            }
        )
        rows = result.get(ENTITY_SENSOR, []) if isinstance(result, dict) else []
        check(
            f"statistics_during_period[{period}]",
            bool(rows)
            and all(
                isinstance(row.get("start"), (int, float)) and row.get("mean") is not None
                for row in rows
            ),
            f"{len(rows)} rows, last mean={rows[-1].get('mean') if rows else None}",
        )


async def check_database_usage(ws: WebSocket) -> None:
    """Validate the 2026.12 recorder/database_usage adapter."""
    usage = await ws.call({"type": "recorder/database_usage", "refresh": True}, timeout=120)
    check(
        "database_usage",
        isinstance(usage, dict)
        and usage.get("total_bytes", 0) > 0
        and bool(usage.get("tables"))
        and any(
            item.get("entity_id") == ENTITY_BOOLEAN
            for item in usage.get("entities", [])
            if isinstance(item, dict)
        )
        and any(
            item.get("statistic_id") == ENTITY_SENSOR
            for item in usage.get("statistics", [])
            if isinstance(item, dict)
        ),
        f"{len(usage.get('tables', []))} tables, {usage.get('total_bytes', 0)} bytes"
        if isinstance(usage, dict)
        else type(usage).__name__,
    )


def main() -> int:
    """Parse arguments and run the smoke test."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="http://127.0.0.1:8123")
    parser.add_argument("--username", default="smoke")
    parser.add_argument("--password", default="smoke-pass")
    parser.add_argument("--fill-statistics", action="store_true")
    parser.add_argument("--ch-host", default="127.0.0.1")
    parser.add_argument("--ch-port", type=int, default=8123)
    parser.add_argument("--ch-user", default="default")
    parser.add_argument("--ch-password", default="")
    parser.add_argument("--database", default="ha")
    args = parser.parse_args()
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
