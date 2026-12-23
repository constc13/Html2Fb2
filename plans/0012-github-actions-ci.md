# 0012. Включение CI в GitHub Actions

- **Проект:** Html2Fb2
- **Дата:** 2026-12-23
- **Статус:** done
- **Remote:** `constc13/Html2Fb2`
- **Целевая ветка:** `main`

## Наблюдения

- В репозитории пока нет `.github/workflows/`.
- `AGENTS.md` задаёт Python 3.13, `uv` и проверку `uv run pytest -q`.
- Локальная среда `C:\Dev\Python`: pyenv-win 3.1.1, активный Python 3.13.17,
  uv 0.14.0 (`Scripts\uv.exe`, запускается через pyenv shim). Импорты `venv`,
  OpenSSL и SQLite работают.
- `uv lock --check` проходит; lockfile разрешает 17 пакетов. `uv pip check`
  сообщает, что все установленные пакеты совместимы; `uv run --no-sync pytest
  -q -p no:cacheprovider` → 159 passed.
- В проектном `.venv` нет модуля `pip` (uv не устанавливает его по умолчанию);
  отдельный `pip check` для этого окружения не использовать — при необходимости
  проверять зависимости командой `uv pip check`.
- Проект и тесты ориентированы на Windows: обрабатываются Windows `.url` и
  обратные слеши в путях. Например, тест
  `test_resolve_output_path_directory_with_trailing_separator` проверяет
  именно Windows-поведение.
- Репозиторий приватный. Проверка GitHub API для branch protection вернула
  403 с требованием GitHub Pro или публичной видимости; пока нельзя считать
  обязательность CI-check для `main` доступной.

## Цель

Автоматически запускать тесты на PR в `main` и push в `main`, не добавляя
публикацию пакета, деплой или секреты.

## Решения

- Использовать GitHub Actions на `windows-latest`, чтобы CI совпадал с
  поддерживаемой локальной платформой и Windows-спецификой тестов.
- Устанавливать Python `3.13` (последний patch-релиз ветки 3.13) и `uv`.
  Не полагаться на локальный путь `C:\Dev\Python` и не требовать команду
  Windows launcher `py`.
- Синхронизировать зависимости в locked-режиме (`uv sync --locked`) и
  запускать единственную проверку проекта (`uv run pytest -q`).
- Ограничить workflow разрешением `contents: read`; не использовать секреты.
- Изначально CI публикует статус, но не считать его обязательным gate, пока
  ограничения плана/branch protection не разрешены. Не менять видимость
  репозитория без отдельного согласия.

## Шаги

1. Добавить `.github/workflows/ci.yml` с триггерами `pull_request` для `main`
   и `push` в `main`.
2. Настроить один job на `windows-latest`, Python 3.13 и `uv`; поставить
   зависимости командой `uv sync --locked`, выполнить `uv run pytest -q`.
   Задать минимальные permissions и разумный `timeout-minutes`.
3. Проверить workflow на PR: убедиться, что job запускается, устанавливает
   зависимости из `uv.lock`, отображает стабильное имя check и завершается
   успешно.
4. После первого успешного запуска повторно проверить доступность branch
   protection для приватного репозитория. Если API/тариф по-прежнему
   запрещает требуемый check, оставить CI информативным и записать это
   ограничение; не делать репозиторий публичным самостоятельно.

## Критерии готовности

- PR в `main` и push в `main` запускают тесты автоматически.
- CI использует Windows runner, Python 3.13 и locked-зависимости.
- `uv run pytest -q` проходит; workflow не требует секретов.
- Результат виден на PR. Статус required check настроен только если GitHub
  разрешает защиту приватной ветки; иначе ограничение явно зафиксировано.

## Вне объёма

Linux/macOS matrix, публикация в PyPI, deployment, секреты и изменение
видимости/тарифа GitHub.

## Результат

- Добавлен `.github/workflows/ci.yml`: тесты на `pull_request` и `push` в
  `main`, job `tests` на `windows-latest`, Python 3.13, `uv sync --locked` и
  `uv run pytest -q`, `permissions: contents: read`, без секретов.
- Actions обновлены до node24-версий: `actions/checkout@v7`,
  `actions/setup-python@v7`, `astral-sh/setup-uv@v10.4.2`.
- Первый прогон CI на PR #2 зелёный; после слияния прогон на `main` тоже
  зелёный. Ветка `ci/github-actions` удалена.
- Required check для `main` не настроен: приватный репозиторий на GitHub Free
  требует Pro для branch protection. CI работает, но не блокирует merge.
- Follow-up (minor): закрепить actions по SHA, зафиксировать версию `uv`,
  добавить `--locked` к `uv run`, решить вопрос кэша и `concurrency`.
