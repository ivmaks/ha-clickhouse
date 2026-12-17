# Contributing

Thanks for helping improve the ClickHouse recorder backend. This is an
experimental community project, not affiliated with Home Assistant or Nabu
Casa.

## Development setup

Requirements: Python 3.13+ (HA 2026.12 runtime uses 3.14), Podman, `ruff==0.17.6`.
No Home Assistant installation is required for unit tests; live tests use
official HA images.

```bash
python3 -m unittest discover -s tests -t .
ruff check .
ruff format --check .
```

## Test matrix

| Change touches | Run |
|---|---|
| Any Python code | unit tests, `ruff check .`, `ruff format --check .` |
| Schema/statistics/read path | `./scripts/run_integration_test.sh` |
| MySQL importer/schema/export | `./scripts/run_migration_test.sh` (import + reverse round-trip) |
| PostgreSQL importer/schema/export | `./scripts/run_migration_postgres_test.sh` (import + reverse round-trip) |
| SQLite importer/export | `./scripts/run_migration_sqlite_test.sh` (both import and round-trip) |
| Recorder/history/logbook/statistics API patches | `./scripts/run_ha_smoke.sh` (overlay) and `SMOKE_MODE=shim ./scripts/run_ha_smoke.sh` |
| Manifest/version/docs | `python3 scripts/check_version.py`, `hassfest` and HACS validation workflows |

## Architecture and compatibility rules

- `custom_components/` must contain exactly one integration
  (`recorder_clickhouse`) for HACS. The `recorder` domain override lives in
  `overlay/recorder/` and is copied manually by users.
- Never hardcode Home Assistant private API assumptions without guarding them
  for supported versions (2026.11.x / 2026.12.x). Add a smoke check when a new
  private API is patched.
- Schema changes use `custom_components/recorder_clickhouse/migrations.py`:
  bump `SCHEMA_VERSION`, add an idempotent forward migration, update
  `schema.sql` for fresh installs, and add an integration test for the upgrade
  path.
- Migration importers must keep checkpoint/resume, deterministic dedup tokens,
  dry-run, cutoffs, and an explicit summary. Never silently duplicate data.
- Statistics reads follow HA step-function semantics (time-weighted mean,
  min/max, state, sum/change, circular mean via `mean_type=2`).
- Documentation is bilingual: update both `docs/en/` and `docs/ru/` (and README
  files where relevant).

## Commits and releases

- Use Conventional Commits in English (`feat(scope): ...`, `fix(...)`, `docs:`,
  `ci:`, `chore(release): ...`).
- Versions follow HA-aligned CalVer `<YYYY>.<MM>.<HA_PATCH>.<RELEASE>`, e.g.
  `2026.12.0.2`. `scripts/release.py <version>` bumps manifests/pyproject,
  updates CHANGELOG, commits and creates an annotated tag; pushing is manual.
- CI must be green (unit, integration, smoke matrix, migration, hassfest, HACS).
  Release notes follow `docs/release-notes-template.md`.

## Reporting issues and security

Use the GitHub issue templates and include HA version, install mode
(overlay/HACS/shim), ClickHouse version, `recorder_clickhouse/status` output
(no secrets) and the relevant logs. Report vulnerabilities privately as
described in [`SECURITY.md`](SECURITY.md).
