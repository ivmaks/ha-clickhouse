# Публикация и шансы попасть в core HA

## 1. Короткий вывод

* **PR в core «как есть» — почти наверняка нет.** Это замена внутренностей
  recorder (SQLAlchemy → ClickHouse), а не небольшая интеграция.
* **Отдельный репозиторий — да.** Это единственный практичный способ
  распространять и поддерживать проект сейчас.
* **Upstream имеет смысл только как RFC/design discussion** с бенчмарками и
  предложением абстракции storage-бэкенда, а не как готовый PR.

## 2. Что требует core от интеграции

| Требование | Наш статус |
|---|---|
| Публичные API, без monkey-patching | ❌ подмена `Recorder`, `history`, `statistics`, `logbook` |
| Поддержка SQLite/MySQL/PostgreSQL «из коробки» | ❌ только ClickHouse |
| Тесты в CI HA (SQLite + DB-матрица) | ❌ свои тесты, без HA test harness |
| Миграции схемы и обратная совместимость | ⚠️ свои, не HA |
| `backup` интеграция | ⚠️ no-op lock, CH вне снапшота HA |
| Logbook/Statistics parity | ⚠️ step-function сделана, Logbook — адаптер |
| Новая тяжёлая зависимость (`clickhouse-connect`) | ⚠️ нужен maintainer buy-in |
| Документация и поддержка | ❌ пока нет |

Core-рекордер глубоко завязан на SQLAlchemy: `db_schema`, `migration`,
`session_scope`, `Filters`, `purge`, `statistics`, `logbook/queries`. Замена
одного слоя тянет за собой все.

## 3. Оценка шансов

| Сценарий | Шанс | Комментарий |
|---|---|---|
| Drop-in замена recorder в core (текущий код) | **<5%** | ломает архитектурные инварианты, private API, нет DB-матрицы |
| Опциональный CH-бэкенд после рефакторинга storage-слоя | **10–15%** | нужен RFC и согласие maintainer’ов, multi-quarter |
| Отдельная интеграция «экспорт аналитики в CH» (не recorder) | **30–40%** | не меняет recorder, читает события/БД, проще ревью |
| Отдельный репозиторий (GitHub + HACS two-step) | **высокая** | полностью под нашим контролем |

Причины низкого шанса для core:

1. HA принципиально поддерживает транзакционные SQL-БД; ClickHouse не даёт
   транзакций/UPDATE в привычном виде, а SQL job меняет модель статистики.
2. Огромная поверхность: history, logbook, statistics, energy, purge, backup,
   миграции, сервисы, websocket API.
3. Тесты HA гоняют recorder на SQLite/MySQL/PG; CH потребует отдельной матрицы
   и поддержки в CI.
4. Наша реализация использует приватные API и переопределение домена — для
   core это красный флаг.

## 4. Что может повысить шансы (если идти в upstream)

1. **RFC/issue**: «storage abstraction for recorder» с описанием интерфейса
   (append states/events, query history, statistics reads/writes, retention).
2. **Пилотный backend** за флагом, без изменения поведения по умолчанию.
3. **Бенчмарки** (у нас есть): 8× меньше места, 9–68× быстрее UI-запросы,
   parity статистики.
4. **Поэтапные PR**: сначала интерфейс + SQLite-реализация, потом CH.
5. **Поддержка**: CI, docs, миграции, backup, Logbook.

Без согласия maintainer’ов на абстракцию любой PR с CH будет отклонён.

## 5. Как публиковать

| Вариант | Плюсы | Минусы |
|---|---|---|
| **Отдельный репозиторий (рекомендуется)** | полный контроль, быстрые релизы, можно менять private API | пользователь ставит вручную; HACS может отказать из-за домена `recorder` |
| PR в core | «официально» | почти гарантированный отказ, долгое ревью, поддержка в core |
| HACS-репозиторий | удобные обновления backend'а | HACS ставит только backend; overlay `recorder` кладётся вручную (two-step, так и сделано) |
| Форк HA | полный контроль | поддержка форка, отставание от релизов |

**Рекомендация:** отдельный репозиторий + upstream RFC/issue со ссылкой на
`clickhouse-vs-mysql.md` и `statistics-parity.md`. PR в core не
открывать, пока не принята абстракция storage.

### 5.1 Структура репозитория

```
overlay/recorder/                      # overlay (домен recorder)
custom_components/recorder_clickhouse/ # backend + schema.sql/migrations.py
docs/{ru,en}/                          # install-live, parity, strategy, demo
scripts/                               # import/export, backfill, install shim, tests
tests/                                 # unit + integration (podman)
deploy/                                # compose + users.d
```

* лицензия MIT (или Apache-2.0) — совместимо с HA;
* `manifest.json` содержит `version`, `requirements`, `documentation`;
* CI: `ruff`, `unittest`, `scripts/run_integration_test.sh` (podman);
* релизы по semver + changelog + матрица совместимости (HA 2026.11.x, CH 25.8/26.4);
* никаких реальных дампов и персональных данных в репозитории.

### 5.2 Позиционирование

Честно писать: «экспериментальный бэкенд recorder, не аффилирован с HA;
переопределяет core-интеграцию, может сломаться при апгрейде». Это снижает
ожидания и юридические риски.

## 6. Roadmap, если upstream заинтересуется

1. Согласовать интерфейс storage (RFC).
2. Вынести `history`/`statistics` чтение за интерфейс.
3. Добавить CH-бэкенд за opt-in, с SQLite по умолчанию.
4. Прогнать HA test harness, добавить CH в CI.
5. Перенести Logbook на интерфейс.
6. Только потом обсуждать «включить по умолчанию» — этого не будет.
