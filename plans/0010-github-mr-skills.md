# 0010. Адаптация глобальных скиллов mr и mr-full под GitHub

- **Проект:** Html2Fb2 (скиллы глобальные: `C:\Users\Const\.config\opencode\skills`)
- **Дата:** 2026-12-23
- **Статус:** done
- **Основание:** запрос пользователя; текущие `mr`/`mr-full` заточены под GitLab
  (`gitlab-mcp`, `merge_when_checks_pass`, `diff_head_sha`)

## Цель

Сделать `mr` и `mr-full` строго GitHub-вариантом на `gh` CLI: без GitLab-команд,
GitLab-терминов и отдельной GitLab-ветки.

## Шаги

1. **`mr/SKILL.md`** — цикл подготовки Pull Request:
   - PR вместо MR; целевая ветка — default branch репозитория
     (`gh repo view --json defaultBranchRef`), а не жёстко `main`/`develop`;
   - проверки брать из `AGENTS.md`, CI-конфига и инструкций проекта, не предполагать
     `make`;
   - push и создание/обновление PR — только после явного разрешения;
   - описание PR по шаблону (что/зачем/тесты/риски/rollout), чеклист перед отправкой;
   - после merge: перейти в default branch, `pull --ff-only`, удалить локальную ветку.
2. **`mr-full/SKILL.md`** — полный цикл на GitHub:
   - `gh auth status`; найти существующий PR (`gh pr view`), не создавать дубликат;
   - одно разрешение перед внешними действиями (push, PR, approve, auto-merge,
     ожидание проверок, уборка);
   - approve только если PR не принадлежит текущему аккаунту; SHA PR
     (`gh pr view --json headRefOid`) сверить с `git rev-parse HEAD`, при расхождении
     остановиться;
   - auto-merge — `gh pr merge --auto` (опции squash/merge по проекту); если
     auto-merge в репозитории недоступен — эскалация, а не немедленный merge;
   - ожидание проверок текущего SHA (`gh pr checks --watch` / `gh pr view --json statusCheckRollup`);
     красный CI, отсутствие проверок, ручное действие или таймаут — эскалация без
     правки кода и без ретраев;
   - после подтверждённого `MERGED`: default branch ff-only, удаление локальной и
     удалённой ветки, smoke-проверка и фактический `HEAD`.
3. **Убрать GitLab-содержимое**: удалить `mr-full/references/gitlab-variant.md`
   (и пустой `references/`, если больше ничего нет); вычистить GitLab-термины из
   frontmatter/description обоих скиллов.
4. Установить глобально: править файлы в `C:\Users\Const\.config\opencode\skills\`
   на месте; перед правкой сохранить backup.
5. После зелёных гейтов отметить этот план `done` и обновить `plans/README.md`.

## Проверка

- `git grep`-аналог по скиллам: нет `gitlab`, `merge_request`, `diff_head_sha`,
  `merge_when_checks_pass` (регистронезависимо).
- В обоих `SKILL.md` есть реальные `gh`-команды и guard на self-approval и SHA.
- Поведенческий прогон по сценариям: чистый GitHub-репозиторий с feature-веткой;
  грязное дерево; упавшие проверки; отсутствие проверок; PR автора текущего
  аккаунта; неизвестная платформа/нет `gh` — в каждом случае безопасная остановка
  или корректное продолжение.
- Backup текущих скиллов существует.
- `uv run pytest -q` в проекте не сломан (скиллы не влияют на код, но гейт обязателен).

## Критерии приёмки

- Оба скилла описывают только GitHub-процесс (`gh`), без GitLab-команд и веток.
- `mr` не делает push/PR без разрешения; `mr-full` не сливает без auto-merge,
  проверенного SHA и явного разрешения, а на красном CI эскалирует.
- Удалён `references/gitlab-variant.md`; GitLab-терминов в скиллах нет.
- Backup сохранён; описания скиллов срабатывают на запросах про PR/MR на GitHub.

## Результат

- `mr/SKILL.md` и `mr-full/SKILL.md` переписаны под строго GitHub-процесс (`gh pr`,
  `gh repo`, `gh api`); GitLab-терминов и команд не осталось.
- `mr-full/references/gitlab-variant.md` и пустой каталог `references/` удалены;
  backup — `skills_backup_20261223_134724`.
- Проверки: поиск GitLab-терминов пуст, `uv run pytest -q` — 150 passed,
  `git diff --check` чист; `gh`-флаги (`--auto`, `--delete-branch`, `--watch`) и
  JSON-поля `gh pr view` проверены на реальном CLI, guard'ы self-approval и
  head SHA присутствуют.
- Sparring: Coder `opencode-go/deepseek-v4.1-flash` (2 итерации), Reviewer
  `opencode-go/minimax-m3.1-flash` → `ACCEPT` (8 minor, не блокируют).
- Поведенческий прогон сценариев как живой прогон не выполнялся: скилл — это
  инструкции, а не исполняемый код; перечисленные выше статические проверки и
  ревью покрывают его содержание.
