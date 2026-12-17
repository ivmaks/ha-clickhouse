# Publishing and upstream chances

## Short answer

* A PR to HA core **as-is** will almost certainly be rejected: it replaces the
  internals of the recorder, not a small integration.
* A **separate repository** is the only practical distribution model today.
* Upstream is worth an **RFC / design discussion**, not a finished PR.

## What core requires

| Requirement | Our status |
|---|---|
| Public APIs, no monkey-patching | ❌ replaces `Recorder`, `history`, `statistics`, `logbook` |
| SQLite / MySQL / PostgreSQL support | ❌ ClickHouse only |
| HA CI test harness | ❌ own tests only |
| Schema migrations / compatibility | ⚠️ own |
| `backup` integration | ⚠️ no-op lock, CH outside HA snapshots |
| Logbook / statistics parity | ⚠️ statistics done, Logbook adapter |
| New dependency (`clickhouse-connect`) | ⚠️ needs maintainer buy-in |

The recorder is deeply tied to SQLAlchemy (`db_schema`, `migration`,
`session_scope`, `Filters`, purge, statistics, logbook queries).

## Probability

| Scenario | Chance | Why |
|---|---|---|
| Drop-in recorder replacement in core | **<5%** | breaks architectural invariants, private APIs, no DB matrix |
| Optional CH backend after storage abstraction | **10–15%** | needs RFC + maintainer buy-in, multi-quarter |
| Separate analytics/export integration | **30–40%** | does not replace recorder |
| Standalone repository / manual install | high | under our control |

## What could improve the odds

1. RFC: a storage abstraction for the recorder (append states/events, history,
   statistics reads/writes, retention).
2. A pilot backend behind a flag, default behaviour unchanged.
3. Benchmarks (we have them): 8× less space, 9–68× faster UI queries, parity.
4. Incremental PRs: interface first, then SQLite, then ClickHouse.
5. CI, docs, migrations, backup, Logbook support.

## How to publish

| Option | Pros | Cons |
|---|---|---|
| **Separate repository (recommended)** | full control, fast releases | manual install; HACS may reject a core-domain override |
| PR to core | official | almost certain rejection, long review |
| HACS repository | easy backend updates | HACS installs only the backend; `recorder` overlay is copied manually (two-step, implemented) |
| HA fork | full control | maintain a fork, lag behind releases |

**Recommendation:** separate repository + upstream RFC/issue referencing
`clickhouse-vs-mysql.md` and `statistics-parity.md`. Do not open a core PR until
the storage abstraction is accepted.

### Repository layout

```
overlay/recorder/                     # overlay (core domain)
custom_components/recorder_clickhouse/ # backend/library
docs/{ru,en}/                          # documentation
scripts/                               # import, backfill, shim installer
tests/                                 # unit + Podman integration
deploy/                                # compose + users.d
```

* MIT or Apache-2.0 license;
* semantic versions, changelog, compatibility matrix (HA 2026.11.x,
  ClickHouse 25.8/26.4);
* CI: ruff, unittest, integration script;
* no real dumps or personal data in the repository.

### Positioning

Be explicit: “experimental recorder backend, not affiliated with Home
Assistant, overrides a core integration and may break on upgrades”. This sets
expectations and reduces support risk.

## If upstream gets interested

1. Agree on the storage interface (RFC).
2. Move history/statistics reads behind the interface.
3. Add ClickHouse as an opt-in backend, SQLite by default.
4. Run the HA test harness, add ClickHouse to CI.
5. Port Logbook to the interface.
6. Only then discuss defaults — which will never change.
