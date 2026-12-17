# Release notes template

Copy this template into the GitHub Release body for a tag
`<HA_YEAR>.<HA_MONTH>.<HA_PATCH>.<BACKEND_RELEASE>` (see
`docs/en/compatibility.md`).

```markdown
ClickHouse recorder backend for Home Assistant **<HA_SERIES>** (also verified on
<previous supported series>).

## Compatibility

| | |
|---|---|
| Home Assistant | <supported series and tested patch versions> |
| Install variants | overlay (HACS backend + `overlay/recorder`), shim (`scripts/install.py --apply`) |
| ClickHouse | 25.8 LTS, 26.x (see docs/en/compatibility.md) |
| Python | 3.13, 3.14, 3.15 (HA 2026.12 requires 3.14.2+) |
| clickhouse-connect | 1.14.0 |

Version scheme: `<HA_YEAR>.<HA_MONTH>.<HA_PATCH>.<RELEASE>` — first three
components name the HA series, the fourth is the backend release. See
`docs/en/known-issues.md` for private API caveats and limitations.

## Highlights

* ...

## Changes

<copy the matching CHANGELOG section>

## Upgrade / migration notes

* Schema upgrades run automatically (`ha.schema_version`, `migrations.py`);
  take a ClickHouse snapshot before upgrading across schema versions.
* Importers: `scripts/import_ha_mysql.py`, `scripts/import_ha_postgres.py`,
  `scripts/import_ha_sqlite.py`.
  Reverse rollback: `scripts/export_clickhouse_sqlite.py` (SQLite) and
  `scripts/export_clickhouse_sql.py --target mysql|postgresql` (SQL dump).
* HACS installs only `custom_components/recorder_clickhouse`; re-copy
  `overlay/recorder/` to `<config>/custom_components/recorder/` when it changed.

## Verification

* Unit tests: Ran N tests ... OK
* Integration: `INTEGRATION OK`
* Migration: `MIGRATION OK`, `POSTGRES MIGRATION OK`, `SQLITE MIGRATION OK`,
  `ROUNDTRIP OK`, `ROUNDTRIP SQL OK`
* Live HA smoke: overlay + shim on <versions>
* Hassfest and HACS validation: green; full Ruff + `ruff format --check`

## Install

* English: [`docs/en/install-live.md`](en/install-live.md)
* Русский: [`docs/ru/install-live.md`](ru/install-live.md)
```
