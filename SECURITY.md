# Security policy

## Supported versions and support policy

This is an experimental community project, not affiliated with, endorsed by, or
supported by Home Assistant or Nabu Casa.

| Version | Supported |
|---|---|
| Latest `2026.12.0.x` tag | ✅ security fixes and bug fixes |
| Older tags | ❌ upgrade to the latest release |
| Home Assistant < 2026.11 | ❌ untested/unsupported |
| Home Assistant 2026.11.x / 2026.12.x | ✅ see `docs/en/compatibility.md` |

After a new Home Assistant release, I run the smoke matrix (`overlay` and
`shim`, official images), `hassfest`, HACS validation, unit and migration
tests. Compatibility is claimed only for versions shown as verified in
`docs/en/compatibility.md`; private recorder APIs can change without notice.

## Reporting a vulnerability

Please do not open a public issue for security problems. Use GitHub's private
vulnerability reporting (Security → Report a vulnerability) on
`https://github.com/ivmaks/ha-clickhouse` with:

- affected version/tag and Home Assistant/ClickHouse versions;
- install mode (overlay/shim);
- reproduction steps and impact;
- whether credentials, query logs, or recorded history could be exposed.

Do not include real passwords, tokens, or personal history data.

## Security notes for operators

- ClickHouse HTTP/HTTPS (8123/8443) must not be exposed to the internet; use a
  firewall or reverse proxy with TLS, and a dedicated `ha` user limited to the
  `ha` database (see `docs/en/install-live.md` §2).
- Migration importers use `log_queries=0`, but MySQL/MariaDB and PostgreSQL
  credentials in `mysql()`/`postgresql()` table queries remain visible in
  `system.processes` / `SHOW PROCESSLIST` while running. Use dedicated read-only
  source users, password files, remove temporary source grants (`READ ON MYSQL`,
  `READ ON POSTGRES`, `CREATE TEMPORARY TABLE ON *.*`) afterwards, and rotate
  temporary passwords (`docs/en/install-live.md` §7.2). Revoke
  `SELECT ON system.query_log` from the `ha` user (§2.1).
- Back up ClickHouse separately: HA backups do not include ClickHouse data and
  recorder backup locks are no-ops for ClickHouse.
- The `recorder_clickhouse/status` websocket command is admin-only and never
  returns passwords or secrets.
- `scripts/import_ha_*.py` and `scripts/export_clickhouse_*.py` write to a
  temporary file/table and require explicit overwrite/cutoff flags; review
  `--dry-run` output before touching production data.
