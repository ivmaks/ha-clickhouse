# Home Assistant compatibility

The backend overrides the core `recorder` integration and patches private
`recorder`, `history`, `statistics` and `logbook` APIs, so it is pinned to the
HA releases it was tested against.

## Supported releases

| HA series | Status | Verified |
|---|---|---|
| 2026.11.x | supported | overlay + shim live read-path smoke, patches and unit tests on 2026.11.2; private APIs unchanged in 2026.11.3 |
| 2026.12.x | supported | overlay + shim live read-path smoke on 2026.12.0, 2026.12.2 and 2026.12.3 (official images, Python 3.14.10) |
| < 2026.11 | not supported | untested, private APIs differ |

Official HA images are the reference environment. HA 2026.12.x requires
Python 3.14.2 or newer, so `pip install homeassistant==2026.12.2` in an older
interpreter fails by design.

## Install variants

| Variant | How it is installed | HA 2026.11.2 | HA 2026.12.0 | HA 2026.12.2 | HA 2026.12.3 |
|---|---|---|---|---|---|
| Overlay (HACS/manual backend + `overlay/recorder`) | `custom_components/recorder_clickhouse` + manually copied `custom_components/recorder` | ✅ live smoke | ✅ live smoke | ✅ live smoke | ✅ live smoke |
| Shim (`scripts/install.py --apply`) | Patches stock `homeassistant/components/recorder/__init__.py`; requires `clickhouse-connect` in the HA environment | ✅ live smoke | ✅ live smoke | ✅ live smoke | ✅ live smoke |

Both variants are checked by `./scripts/run_ha_smoke.sh` (set
`SMOKE_MODE=shim` for the shim path). HACS installs the backend only; the
`recorder` overlay is copied manually (`docs/en/install-live.md` §3).

## ClickHouse, Python and driver

| Component | Verified | How |
|---|---|---|
| ClickHouse **25.8.33.6**, **26.4.5.143**, **26.5.7.64**, **26.8.78.4 LTS**, **26.10.3.7**, **26.11.32.9**, **26.12.9.19** | compatible | integration test: DDL, downsampling, statistics job, history, imports, adjustments, rename, TTL, partition drops |
| Python **3.13**, **3.14.10** (HA 2026.12.2/2026.12.3 images), **3.14.11**, **3.15.3** | unit tests OK | local runs and CI matrix; HA 2026.12.x requires Python 3.14.2+ |
| `clickhouse-connect` **1.14.0** | pinned in manifests | latest stable; `1.15.0rc2` is a pre-release and is not used |

The integration test uses a rolling `T0` so fixtures stay inside the 2-day
window of `backfill_statistics_meta()` and the test does not rot over time.

## Version and tag scheme

Tags use HA-style CalVer with an extra release counter and no `v` prefix:

```text
<HA_YEAR>.<HA_MONTH>.<HA_PATCH>.<BACKEND_RELEASE>
```

| Component | Meaning |
|---|---|
| `2026.12` | HA release series the backend targets |
| `0` | HA patch level the series is verified from (`0` = the whole series) |
| `1` | backend release inside that HA series, incremented on backend fixes |

Examples:

| Tag | HA series | Meaning |
|---|---|---|
| `2026.12.0.1` | 2026.12.x | first backend release for HA 2026.12 |
| `2026.12.0.2` | 2026.12.x | backend fix, same HA series |
| `2027.1.0.1` | 2027.1.x | counter resets with the new HA series |

Rules:

* the tag, `version` in both `custom_components/recorder_clickhouse/manifest.json` + `overlay/recorder/manifest.json` and
  `pyproject.toml` are identical; `scripts/check_version.py` enforces this in
  CI;
* every release has a `## [<version>]` section in `CHANGELOG.md`;
* `scripts/release.py <version>` bumps the files, commits and creates the tag;
* pushing the tag is a separate manual step.

`2026.12.0.1` is parsed as CalVer by `awesomeversion` 25.8.0, so HACS compares
versions correctly. The fourth component keeps backend numbering distinct from
HA's own `2026.12.2` patches.

## What each release verifies

| Check | How |
|---|---|
| Import and patch of recorder/history/statistics/logbook | `scripts/check_ha_compat.py` inside the official image |
| Unit tests on the HA interpreter and Python 3.13/3.14/3.15 | `python -m unittest discover -s tests -t .`, CI matrix |
| Full HA startup, schema creation, state ingest | container with `custom_components/` mounted |
| Live read path: `history/history_during_period`, `history/stream`, `logbook/get_events`, `logbook/get_action_calls`, `recorder/list_statistic_ids`, `recorder/statistics_during_period` (5minute/hour), `recorder/info`, `recorder/database_usage`, `recorder_clickhouse/status` | `./scripts/run_ha_smoke.sh` (overlay) / `SMOKE_MODE=shim` inside an official HA image |
| ClickHouse DDL, downsampling, statistics job, history | `./scripts/run_integration_test.sh` |

Run the API probe against any supported image:

```bash
podman run --rm --network host -e PYTHONPATH=/src \
  -v "$PWD":/src:ro --entrypoint bash \
  ghcr.io/home-assistant/home-assistant:2026.12.3 \
  -c 'python /src/scripts/check_ha_compat.py'
```

## Live read-path smoke test

`scripts/run_ha_smoke.sh` starts ClickHouse and an official Home Assistant image
(in overlay mode by default, `SMOKE_MODE=shim` for the shim installer), drives
test entities (`input_boolean`, `input_number`, template sensor), waits for the
ClickHouse flush and then queries the websocket APIs a real frontend uses.
It also checks `recorder_clickhouse/status` (admin diagnostics). `logbook/get_events` and `logbook/get_action_calls`
are verified live, as are the streaming History path and the 2026.12
`recorder/database_usage` command (skipped on older HA).

```bash
./scripts/run_ha_smoke.sh
HA_IMAGE=ghcr.io/home-assistant/home-assistant:2026.11.2 ./scripts/run_ha_smoke.sh
```

Known issues and HA 2026.12 API notes: [`known-issues.md`](known-issues.md).
