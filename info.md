# ClickHouse Recorder Backend

A ClickHouse storage backend for the Home Assistant recorder: columnar
`MergeTree`/`AggregatingMergeTree` tables, native TTL retention, a 5-minute
step-function statistics job and migrations from MySQL/PostgreSQL/SQLite
(reverse exports back to stock HA SQLite/MySQL/PostgreSQL are included).

## Installation (two steps)

HACS installs only the backend integration in
`custom_components/recorder_clickhouse`. The recorder override
`overlay/recorder/` must be copied manually to
`<config>/custom_components/recorder/` (it replaces the built-in `recorder`
domain; HACS cannot install a second domain override).

1. Add this repository as a custom **Integration** repository in HACS and
   install **ClickHouse Recorder Backend**.
2. Copy `overlay/recorder` from the repository into
   `<config>/custom_components/recorder`.
3. Add `recorder:` with a `clickhouse://` `db_url` to `configuration.yaml`
   (see `docs/en/install-live.md`; Russian: `docs/ru/install-live.md`).
4. Restart Home Assistant.

Requires Home Assistant 2026.11.x or 2026.12.x and `clickhouse-connect==1.14.0`.
This is an experimental community project, not affiliated with or supported by
Home Assistant.
