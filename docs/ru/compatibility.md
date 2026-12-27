# Совместимость с Home Assistant

Бэкенд переопределяет встроенную интеграцию `recorder` и патчит приватные
API `recorder`, `history`, `statistics` и `logbook`, поэтому он привязан к
проверенным релизам HA.

## Поддерживаемые релизы

| Серия HA | Статус | Проверено |
|---|---|---|
| 2026.11.x | поддерживается | живой read-path smoke overlay + shim, патчи и unit-тесты на 2026.11.2; приватные API не менялись в 2026.11.3 |
| 2026.12.x | поддерживается | живой read-path smoke overlay + shim на 2026.12.0, 2026.12.2 и 2026.12.3 (официальные образы, Python 3.14.10) |
| < 2026.11 | не поддерживается | не тестировалось, приватные API отличаются |

Эталонное окружение — официальные образы HA. HA 2026.12.x требует Python
3.14.2+, поэтому `pip install homeassistant==2026.12.2` на старом интерпретаторе
заведомо не сработает.

## Варианты установки

| Вариант | Как ставится | HA 2026.11.2 | HA 2026.12.0 | HA 2026.12.2 | HA 2026.12.3 |
|---|---|---|---|---|---|
| Overlay (HACS/ручной backend + `overlay/recorder`) | `custom_components/recorder_clickhouse` + вручную скопированный `custom_components/recorder` | ✅ live smoke | ✅ live smoke | ✅ live smoke | ✅ live smoke |
| Shim (`scripts/install.py --apply`) | Патчит встроенный `homeassistant/components/recorder/__init__.py`; нужен `clickhouse-connect` в окружении HA | ✅ live smoke | ✅ live smoke | ✅ live smoke | ✅ live smoke |

Оба варианта проверяются `./scripts/run_ha_smoke.sh` (`SMOKE_MODE=shim` для
shim). HACS ставит только backend; overlay `recorder` копируется вручную
(`docs/ru/install-live.md` §3).

## ClickHouse, Python и драйвер

| Компонент | Проверено | Как |
|---|---|---|
| ClickHouse **25.8.33.6**, **26.4.5.143**, **26.5.7.64**, **26.8.78.4 LTS**, **26.10.3.7**, **26.11.32.9**, **26.12.9.19** | совместимо | интеграционный тест: DDL, downsampling, job статистики, history, импорт, adjustments, rename, TTL, drop partitions |
| Python **3.13**, **3.14.10** (образы HA 2026.12.2/2026.12.3), **3.14.11**, **3.15.3** | unit-тесты OK | локальный прогон и CI-матрица; HA 2026.12.x требует Python 3.14.2+ |
| `clickhouse-connect` **1.14.0** | закреплён в манифестах | последний стабильный релиз; `1.15.0rc2` — pre-release и не используется |

Интеграционный тест берёт относительную дату `T0`, чтобы фикстуры попадали в
2-дневное окно `backfill_statistics_meta()` и тест не «протухал».

## Схема версий и тегов

Теги — CalVer в стиле HA с дополнительным счётчиком релиза и без префикса `v`:

```text
<HA_YEAR>.<HA_MONTH>.<HA_PATCH>.<BACKEND_RELEASE>
```

| Компонент | Значение |
|---|---|
| `2026.12` | серия HA, под которую собран бэкенд |
| `0` | patch-версия HA, с которой проверена серия (`0` = вся серия) |
| `1` | номер релиза бэкенда внутри серии HA, растёт при исправлениях |

Примеры:

| Тег | Серия HA | Значение |
|---|---|---|
| `2026.12.0.1` | 2026.12.x | первый релиз бэкенда для HA 2026.12 |
| `2026.12.0.2` | 2026.12.x | исправление бэкенда, та же серия HA |
| `2027.1.0.1` | 2027.1.x | счётчик сбрасывается с новой серией HA |

Правила:

* тег, `version` в обоих `custom_components/recorder_clickhouse/manifest.json` + `overlay/recorder/manifest.json` и в
  `pyproject.toml` совпадают; это проверяет `scripts/check_version.py` в CI;
* у каждого релиза есть секция `## [<version>]` в `CHANGELOG.md`;
* `scripts/release.py <version>` поднимает версии, делает коммит и тег;
* push тега — отдельный ручной шаг.

`2026.12.0.1` разбирается как CalVer в `awesomeversion` 25.8.0, поэтому HACS
корректно сравнивает версии. Четвёртый компонент не даёт спутать наш релиз с
патчами HA вида `2026.12.2`.

## Что проверяется в каждом релизе

| Проверка | Как |
|---|---|
| Импорт и патчи recorder/history/statistics/logbook | `scripts/check_ha_compat.py` внутри официального образа |
| Unit-тесты на интерпретаторе HA и Python 3.13/3.14/3.15 | `python -m unittest discover -s tests -t .`, CI-матрица |
| Полный старт HA, создание схемы, запись состояний | контейнер с примонтированным `custom_components/` |
| Живой read path: `history/history_during_period`, `history/stream`, `logbook/get_events`, `logbook/get_action_calls`, `recorder/list_statistic_ids`, `recorder/statistics_during_period` (5minute/hour), `recorder/info`, `recorder/database_usage`, `recorder_clickhouse/status` | `./scripts/run_ha_smoke.sh` (overlay) / `SMOKE_MODE=shim` в официальном образе HA |
| DDL, downsampling, job статистики, history в ClickHouse | `./scripts/run_integration_test.sh` |

Прогон API-пробы на любом поддерживаемом образе:

```bash
podman run --rm --network host -e PYTHONPATH=/src \
  -v "$PWD":/src:ro --entrypoint bash \
  ghcr.io/home-assistant/home-assistant:2026.12.3 \
  -c 'python /src/scripts/check_ha_compat.py'
```

## Живой read-path smoke-тест

`scripts/run_ha_smoke.sh` поднимает ClickHouse и официальный образ Home Assistant
(по умолчанию overlay, `SMOKE_MODE=shim` для shim-установки), управляет
тестовыми сущностями (`input_boolean`, `input_number`, template sensor), ждёт
flush в ClickHouse и опрашивает websocket API реального фронтенда. Также
проверяется `recorder_clickhouse/status` (админ-диагностика). Живыми проверяются `logbook/get_events` и
`logbook/get_action_calls`, streaming-путь History и команда
`recorder/database_usage` из 2026.12 (на старых HA пропускается).

```bash
./scripts/run_ha_smoke.sh
HA_IMAGE=ghcr.io/home-assistant/home-assistant:2026.11.2 ./scripts/run_ha_smoke.sh
```

Известные проблемы и заметки по API HA 2026.12: [`known-issues.md`](known-issues.md).
