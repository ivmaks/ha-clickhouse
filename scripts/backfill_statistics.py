#!/usr/bin/env python3
"""Backfill step-function statistics from raw states.

Run this **before** downsampling drops old raw partitions (``states`` must still
contain the period). The job itself only moves forward from the current time.

    python scripts/backfill_statistics.py \
        --ch-host 127.0.0.1 --ch-port 8123 --database ha \
        --days 90
"""

from __future__ import annotations

import argparse
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from custom_components.recorder_clickhouse.client import ClickHouseStorage  # noqa: E402
from custom_components.recorder_clickhouse.const import RecorderConfig  # noqa: E402
from custom_components.recorder_clickhouse.statistics_job import (  # noqa: E402
    FIVE_MINUTES,
    backfill_day,
    compute_bucket,
    rollup_day,
    rollup_hour,
    seed_carry,
)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ch-host", default="127.0.0.1")
    parser.add_argument("--ch-port", type=int, default=8123)
    parser.add_argument("--ch-user", default="default")
    parser.add_argument("--ch-password", default="")
    parser.add_argument("--database", default="ha")
    parser.add_argument("--days", type=int, default=90)
    parser.add_argument("--start", help="ISO timestamp, overrides --days")
    parser.add_argument("--end", help="ISO timestamp")
    parser.add_argument("--skip-rollup", action="store_true")
    parser.add_argument(
        "--per-bucket",
        action="store_true",
        help="slow path: one query per 5 minute bucket (debug)",
    )
    args = parser.parse_args()

    config = RecorderConfig(
        host=args.ch_host,
        port=args.ch_port,
        username=args.ch_user,
        password=args.ch_password,
        database=args.database,
    )
    storage = ClickHouseStorage(config)

    end = (
        datetime.fromisoformat(args.end).astimezone(UTC)
        if args.end
        else datetime.now(UTC).replace(second=0, microsecond=0)
    )
    start = (
        datetime.fromisoformat(args.start).astimezone(UTC)
        if args.start
        else end - timedelta(days=args.days)
    )
    start = start.replace(minute=start.minute - start.minute % 5, second=0, microsecond=0)

    hours: set[datetime] = set()
    days: set[datetime] = set()
    count = 0
    if args.per_bucket:
        seed_carry(storage, start)
        bucket = start
        while bucket < end:
            compute_bucket(storage, bucket)
            hours.add(bucket.replace(minute=0, second=0, microsecond=0))
            days.add(bucket.replace(hour=0, minute=0, second=0, microsecond=0))
            bucket += FIVE_MINUTES
            count += 1
            if count % 288 == 0:
                print(f"  {bucket.isoformat()}: {count} buckets", flush=True)
    else:
        day = start.replace(hour=0, minute=0, second=0, microsecond=0)
        while day < end:
            backfill_day(storage, day)
            for hour_offset in range(24):
                hour = day + timedelta(hours=hour_offset)
                if start <= hour < end:
                    hours.add(hour)
            days.add(day)
            count += 288
            print(f"  {day.date()}", flush=True)
            day += timedelta(days=1)

    if not args.skip_rollup:
        for hour in sorted(hours):
            rollup_hour(storage, hour)
        for day in sorted(days):
            rollup_day(storage, day)

    print(f"backfilled {count} buckets, {len(hours)} hours, {len(days)} days")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
