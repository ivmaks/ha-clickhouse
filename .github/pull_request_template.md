## Summary

<!-- What changed and why. Keep it short. -->

## Checklist

- [ ] Unit tests: `python3 -m unittest discover -s tests -t .`
- [ ] Lint/format: `ruff check .` and `ruff format --check .`
- [ ] Integration: `./scripts/run_integration_test.sh`
- [ ] Migration/round-trip when importer or schema changed:
      `./scripts/run_migration_test.sh` and `./scripts/run_migration_sqlite_test.sh`
- [ ] Live HA smoke for overlay/shim when recorder/history/logbook/statistics APIs changed:
      `./scripts/run_ha_smoke.sh` and `SMOKE_MODE=shim ./scripts/run_ha_smoke.sh`
- [ ] `python3 scripts/check_version.py` (version/changelog consistency)
- [ ] Docs/known-issues/CHANGELOG updated for user-visible changes
- [ ] No secrets, credentials, or personal data in logs/fixtures
- [ ] Conventional Commit message (English)
