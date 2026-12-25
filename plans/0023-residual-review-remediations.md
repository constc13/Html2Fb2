# 0023. Устранение остаточных замечаний ревью 0022 и прошлых планов

- **Проект:** Html2Fb2
- **Дата:** 2026-12-25
- **Статус:** done
- **Remote:** `constc13/Html2Fb2`
- **Основание:** остаточные замечания после плана 0022 (PR #24, `7c6d423`) и
  закрытия 0022 (PR #25, `d764037`): отложенные находки Standards 5 и 16
  двухосевого `code-review`, замечания 0006/0018/0021 и старые follow-up
  (`compare_text` vs `U+00B7`, подключение `ruff`).
- **База на момент планирования:** `main` (`d764037`)
- **Ветка:** `fix/0023-review-followups`
- **План в репозитории:** `plans/0023-residual-review-remediations.md`

## Наблюдения

- **Standards 5 (`html_blocks.py`, фактчек по коду):** `_srcset_best_url`
  делит `srcset` наивным `split(",")` (ломает URL с запятой), смешивает `w`
  и `x` через `*1000`, принимает невалидные/нулевые/отрицательные
  дескрипторы, по умолчанию считает неизвестный дескриптор `1x`, при равном
  счёте побеждает более поздний кандидат. Разбор `srcset` для `<img>` и
  `<picture>` продублирован в `_image_from_tag`; `<source>` и `<img srcset>`
  смешиваются без единого правила, `img src` имеет синтетический счёт `-1`.
- **Standards 16 (`settings.py`, `cli.py`, `pyproject.toml`):** в
  `settings.USER_AGENT` жёстко зашито `html2fb2/0.1`, хотя `__version__` и
  `pyproject.toml` — `0.1.0`; версия объявлена в двух местах (`__init__.py` и
  `pyproject.toml`), CLI `--version` печатает только номер без имени
  программы.
- **Вложенные списки первой навигации (0006):** `_localize_navigation_list`
  обрабатывает только `item.inlines` и не рекурсирует в `item.children`;
  ссылки на главы во вложенных `<ul>`/`<ol>` первого оглавления части 1
  остаются внешними, хотя повторные списки уже чистятся рекурсивно
  (`_strip_navigation_list`).
- **Mermaid/схема 4 (0021):** `_mermaid_image` ловит только
  `FileNotFoundError` и молча возвращает `None` (нет warning), `_asset_bytes`
  для схемы 4 вызывается без guard; при `images=True` тест проверяет только
  счётчики `<image>`/`<binary>`, а не отсутствие Mermaid-текста в `<body>`.
- **Мелочи 0018 (`html_blocks.py`, `fetch.py`):** аннотация
  `_iter_inline_links` — `list[Inline]` вместо `Sequence[Inline]`; проверка
  `max_bytes is None` для `count_in_budget=False` находится внутри цикла
  чтения; два внутренних `RuntimeError` имеют английский текст; не на всех
  регресс-тестах ошибки URL закреплён `match="Некорректный URL"`.
- **`compare_text.py` vs `U+00B7`:** рендер code block/таблиц заменяет
  ведущие пробелы и заполнители на видимый `U+00B7`, поэтому
  `compare_text.py` показывает ожидаемые отличия layout как отличия текста.
  Нормализации `U+00B7` в сравнении нет.
- **Линтер:** `ruff` не подключён; при подключении `F401` подсветит 22
  реэкспорта фасадов `convert.py` (8 имён) и `extract.py` (14 имён), а `F541`
  — 2 f-строки без подстановок в тестах. При выбранном минимальном наборе
  `E4,E7,E9,F` других нарушений нет (проверено `uvx ruff 0.17.8`); широкий
  набор (`SIM`, `I`, `UP`, `B` и др.) даёт 101 замечание и в объём не входит.

## Цель

Закрыть перечисленные остаточные замечания в одной ветке батчами спарринга,
сохранив офлайн-тесты, Python 3.13, `>=3.13`, отсутствие новых runtime-
зависимостей и поведение вне исправляемых дефектов; разрешить только
необходимые изменения `pyproject.toml`/`uv.lock` (версия и dev-зависимость
`ruff`) и `.github/workflows/ci.yml` (job `lint`).

## Границы и решения

- **Спарринг — бесплатный режим** (платный OpenCode Go ранее упёрся в
  недельный лимит; возврат только по отдельной команде пользователя).
  Coder и Reviewer — модели из бесплатных пулов скилла `sparring`, разные
  модели; Reviewer строго read-only. На каждый батч свой цикл Coder →
  CODE_GATE → Reviewer, лимит ≤3 запусков Coder, батчи последовательны;
  коммит после `ACCEPT` и зелёного гейта. Пуш/PR/auto-merge — только после
  отдельного разрешения пользователя.
- Багфиксы и изменение поведения сначала подтверждаются красным тестом
  (или зафиксированным воспроизведением), затем зелёным.
- Не менять исходный README, PNG-ассеты, `In/`, `Out/`, `init.txt`;
  `pyproject.toml` и `uv.lock` меняются только в батчах 2 и 5 под версию,
  `ruff` и его конфиг; `ruff` — dev-зависимость, не runtime.
- Вне объёма — осознанно принятые ограничения из HANDOFF (см. ниже); они
  остаются в документации без изменения поведения.

## Шаги

### Батч 1 — Standards 5: `srcset` и `<picture>` (`html_blocks.py`, тесты)

1. Зафиксировать политику выбора статического конвертера (без viewport):
   - разбирать `srcset` по правилам HTML-кандидатов, не деля наивно по
     запятым: URL может содержать запятую; разделитель — запятая вне URL;
   - кандидат без дескриптора — `1x`; допустимы ровно один `Nw` (целое > 0)
     или `Nx` (конечное > 0); `data:` и пустые URL пропускаются; кандидат с
     невалидным/лишним дескриптором игнорируется, а не получает `1x`;
   - не сравнивать `w` и `x` численно: при наличии валидных `w`-кандидатов
     выбирается максимальная ширина, иначе среди `x` — максимальная
     плотность; при равном счёте побеждает раньше объявленный кандидат;
   - для `<img>`: лучший валидный кандидат `srcset`, иначе `src`; для
     `<picture>`: единый список из `<source srcset>` в порядке документа и
     `<img srcset>`, `img src` — только fallback при отсутствии кандидатов.
2. Красные тесты через извлечение HTML/`extract_article`: URL с запятой;
   `0w`/`-1x`/`abc`/лишний дескриптор игнорируются и дают fallback `src`;
   `w` и `x` не смешиваются через `*1000`; ничья выбирает первый; `<picture>`
   с несколькими `<source>`, `<img srcset>` и fallback `img src`; `data:`
   пропускается. Существующий `test_images.py` и его выбор `/img/big.png`
   остаются без изменения ожиданий.
3. Заменить дублирующийся разбор в `_image_from_tag` общим парсером и
   селектором. Побайтовый гейт: книга Harness_ru (README-only) и офлайн-
   фикстуры без смешанных `srcset` не меняются, кроме `<date>`.

### Батч 2 — Standards 16: версия и `USER_AGENT` (`__init__.py`, `settings.py`, `cli.py`, `pyproject.toml`, `uv.lock`)

1. Единственный источник версии — `__version__` в
   `src/html2fb2/__init__.py`: в `pyproject.toml` перевести версию в
   `dynamic = ["version"]` и `[tool.hatch.version] path =
   "src/html2fb2/__init__.py"` (без новых зависимостей), обновить `uv.lock`
   (`uv lock`) и проверить `uv lock --check`, сборку wheel и `Version:` в
   `METADATA` (ожидается `0.1.0`).
2. `settings.USER_AGENT` собирать из `__version__` (суффикс
   `html2fb2/{__version__}`), убрать литерал `html2fb2/0.1`; убедиться, что
   `fetch.py`/`images.py` читают `settings.USER_AGENT` динамически.
3. `cli.py --version` печатать как `html2fb2 {__version__}` (через
   `%(prog)s`), не голый номер.
4. Тесты red→green: `importlib.metadata.version("html2fb2") == __version__`;
   суффикс `USER_AGENT`; реальный HTTP-заголовок `User-Agent` содержит новую
   версию; `main(["--version"])` → stdout `html2fb2 0.1.0`, код 0. Старый
   `test_version` усилить, а не ослаблять.

### Батч 3 — вложенные `<ul>` и warning/guard Mermaid (`habr.py`, `render.py`, `convert.py`, `crawl.py`, тесты)

1. `_localize_navigation_list` рекурсивно обрабатывать `item.children` тем же
   правилом (`_localize_navigation_list(child, chapter_index)`), сохраняя
   `_localize_nav_inlines` для inline-обёрток. Тест: в первом оглавлении
   части 1 вложенный `<ul>` со ссылкой на включённую часть получает
   локальный `#part-N`, внешняя ссылка остаётся внешней; XSD и
   `check_references == []`; существующие тесты 0006 не меняют ожиданий.
2. В `render.py` добавить опциональный сбор `warnings` в
   `render_fb2`/`render_book_fb2` (и передачу в `_apply_block_overrides` →
   `_code_block_image`); вызовы из `convert.py`/`crawl.py` передают общий
   список warnings. Для Mermaid и для схемы 4 ловить `OSError` (не только
   `FileNotFoundError`) при чтении встроенного PNG, откатываться в
   poem-текст и добавлять предупреждение с именем файла (без абсолютного
   пути); без переданного списка поведение fallback остаётся прежним, без
   падения. Убрать отдельный небезопасный вызов `_asset_bytes` для схемы 4
   или закрыть его тем же helper'ом.
3. Тесты: отсутствующий PNG Mermaid в `convert_source`/`render_fb2` с
   `warnings` даёт warning, poem-текст, валидный XSD и восстановление после
   monkeypatch; отсутствующий PNG схемы 4 даёт warning и poem-fallback;
   в `test_harness_mermaid_readme_embeds_with_images_flag` добавить проверку
   отсутствия строк `flowchart`/`stateDiagram` и исходников блоков в
   `<body>`, сохранив проверки 12/12.

### Батч 4 — мелочи 0018 и `compare_text` vs `U+00B7` (`html_blocks.py`, `fetch.py`, `compare_text.py`, тесты)

1. `_iter_inline_links(nodes: Sequence[Inline])`; импортировать `Sequence`
   из `collections.abc` по стилю проекта.
2. В `fetch.py` проверку инварианта `count_in_budget=False` → обязательный
   `max_bytes` (положительный целый) вынести до сетевого запроса/цикла; оба
   внутренних `RuntimeError` перевести на понятный русский текст; тест
   внутреннего guard'а (например, через `_CrawlSession.fetch_bytes`/
   `_fetch_raw` с некорректным сочетанием) и проверка, что запрос не уходит.
3. Найти регресс-тест декодирования без `match` и закрепить
   `match="Некорректный URL"` (и для `InvalidURL`, и для ошибок декодирования
   `fetch_text`), не ослабляя остальные проверки.
4. В `.opencode/skills/fb-skill/scripts/compare_text.py` нормализовать
   видимый заполнитель `U+00B7` в пробелы только при сравнении (не меняя
   вывод `extract_text.py`): после извлечения строк заменять `\u00b7` на
   пробел и схлопывать пробелы/края строки; описать это в docstring.
   Тесты через `load_fb_script("compare_text")`: файл с ведущими пробелами и
   файл с `U+00B7`-заполнителем дают `is_identical=True`; реальная потеря
   текста по-прежнему даёт `False` и diff; `extract_text` сохраняет
   `U+00B7` как раньше.

### Батч 5 — линтер `ruff` (`pyproject.toml`, `uv.lock`, CI, фасады, тесты)

1. Добавить `ruff` в `[dependency-groups] dev` и обновить `uv.lock`
   (`uv add --dev ruff` или эквивалент; runtime-зависимости не меняются).
   В `pyproject.toml` задать `[tool.ruff] target-version = "py313"` и
   `[tool.ruff.lint] select = ["E4", "E7", "E9", "F"]` — минимальный
   pyflakes/pycodestyle-errorbaseline; широкие `SIM/I/UP/B` осознанно не
   включаются, чтобы не устраивать стилевой рефакторинг всего кода.
2. В `convert.py` и `extract.py` объявить явный `__all__` для всех
   реэкспортируемых имён (8 + 14), сохранив импорты, monkeypatch-швы и
   внешний API; исправить 2 `F541` в `tests/test_extract.py` и
   `tests/test_github_adapter.py` (убрать лишний `f`).
3. Добавить в `.github/workflows/ci.yml` job `lint` (Ubuntu, те же pinned
   SHA actions, `uv sync --locked`, `uv run --locked ruff check src tests`).
   Локально `uv run --locked ruff check src tests` → 0 ошибок; полный
   `pytest` остаётся зелёным.

### Финализация и закрытие плана

После `ACCEPT` всех батчей и отдельного разрешения пользователя: push
ветки, PR в `main`, дождаться зелёных `tests`, `posix` и `lint`, squash
auto-merge (approve пропускается по правилу self-approval), вернуться в
`main` ff-only, удалить ветки. Затем отдельной веткой `docs/close-plan-0023`
перевести `0023` в `done` с разделом «Результат», обновить `HANDOFF.md`
(снять закрытые пункты, оставить только принятые ограничения), строку в
`plans/README.md`, открыть отдельный docs-PR.

## Проверка

- На каждом батче `CODE_GATE`: границы изменённых файлов, `git diff --check`,
  `uv run --locked pytest -q` (Windows), целевые red→green тесты, при
  необходимости побайтовый слепок XML/warnings/URL. Reviewer `ACCEPT`.
- Батч 1: старые и новые тесты `srcset`/`picture`; Harness_ru и офлайн-
  фикстуры без смешанных `srcset` не меняются, кроме `<date>`.
- Батч 2: `uv lock --check`; wheel `METADATA` `Version: 0.1.0`; тест
  `User-Agent` на реальном `MockTransport`-запросе; `--version`.
- Батч 3: XSD/`check_references` для вложенных списков и fallback;
  `warnings` в `convert_source`; 12/12 Mermaid при `images=True` и
  отсутствие Mermaid-текста в `<body>`.
- Батч 4: тесты guard'а без сетевого запроса; `compare_text` идентичен для
  `U+00B7` и ловит реальное отличие; `extract_text` не изменён.
- Батч 5: `uv run --locked ruff check src tests` — 0; CI job `lint` зелёный;
  `__all__` содержит все 22 имени, которые импортируют тесты/CLI.
- Финально перед PR: `uv run --locked pytest -q` зелёный; `uv lock --check`
  и `git diff --check` чистые; `uv build --out-dir` вне репо содержит
  `habr.py`, `mermaid_assets.py`, 12 Mermaid PNG, схему 4, а `METADATA` —
  версию `0.1.0`; пересобранная книга Harness_ru — `VALID`, 13 `<image>`/
  13 `<binary>` побайтово равны ассетам, 55+13 внутренних ссылок без
  dangling, Mermaid-кода в `<body>` нет.

## Критерии готовности

- Standards 5 и 16 закрыты с тестами; вложенные списки первой навигации
  локализуются; fallback Mermaid/схемы 4 предупреждает и не падает; мелочи
  0018 и `compare_text` закрыты; `ruff` и CI job `lint` зелёные.
- Существующие 270 тестов не ослаблены; новые проверки красные до фикса и
  зелёные после; поведение вне перечисленных изменений сохранено.
- Новых runtime-зависимостей нет; README-источник, PNG-ассеты и
  gitignored-файлы не изменены; `pyproject.toml`/`uv.lock` изменены только
  под версию, `ruff` и его конфиг.
- Спарринг всех батчей завершён `ACCEPT` в бесплатном режиме; CI PR
  (`tests`, `posix`, `lint`) зелёный; план 0023 в `main` — `done` с
  «Результатом».

## Вне объёма (принятые ограничения, остаются в HANDOFF)

- Одиночная загрузка `--crawl`-сида по URL вне Habr/GitHub идёт прежним
  `follow_redirects=True` (предупреждение о неприменимости `--crawl`
  сохраняется); ограничение `allowed_hosts` относится к `_CrawlSession`.
- Анонимный GitHub API rate limit; 403 отдаётся понятным текстом.
- Прочие сайты, произвольные GitHub-страницы не из корня репозитория,
  авторизованный контент и видео.
- Ручная перерисовка Mermaid PNG при изменении диаграмм в живом README и
  сигнатурная привязка схемы 4; ведущий `U+00B7` в прочих code blocks
  остаётся видимым символом в читалках, не схлопывающих пробелы.
- Широкие правила `ruff` (`SIM`, `I`, `UP`, `B`, `ISC`, `PIE` и др.) —
  возможный отдельный план, не часть 0023.

## Риски

- Смена семантики `srcset` может изменить выбранную картинку в фикстурах:
  покрыть старые и краевые случаи тестами и сравнить Harness_ru/офлайн-
  фикстуры; при ожидаемом отличии зафиксировать его в отчёте батча.
- Динамическая версия через hatchling может потребовать обновления lock или
  иначе собрать wheel: проверить `uv lock --check`, `uv build` и `METADATA`
  до PR; при несовместимости оставить статическую версию в `pyproject.toml`
  и брать `__version__` из metadata с тестом согласованности (не дублировать
  литерал в `USER_AGENT`).
- Передача `warnings` в рендер затрагивает много вызовов: сделать параметр
  опциональным, обновить все call-sites, прогнать полный suite и проверить
  отсутствие изменения XML.
- Включение `ruff` может выявить неожиданные F-ошибки на CI: локально
  прогнать `uv run --locked ruff check src tests` на том же lock; `__all__`
  не удалять, чтобы не сломать monkeypatch-швы тестов.

## Результат

- Реализация слита в `main` через PR #26 (squash `41bec7c`); CI `lint`,
  `posix` и `tests` зелёные (run `51734309217`), `approve` пропущен по
  правилу self-approval (автор PR — `constc13`). Ветка
  `fix/0023-review-followups` удалена локально и на remote, `main` обновлён
  ff-only.
- Коммиты: `76f1abe` (план), `78b636a` (батч 1, Standards 5), `600eaef`
  (батч 2, Standards 16), `c48a171` (батч 3, вложенные списки и
  warnings/fallback Mermaid/схемы 4), `cea9f6b` (батч 4, мелочи 0018 и
  `compare_text` vs `U+00B7`), `008c144` (батч 5, `ruff`/CI `lint` + 2 minor
  батча 4).
- Спарринг (бесплатный режим): Coder всех 5 батчей —
  `opencode/deepseek-v4.1-flash-free` → `DONE`; Reviewer
  `opencode/muse-ember-1.1-free`: батчи 1, 2, 5 → `ACCEPT` (0 findings),
  батч 3 → `CHANGES_REQUESTED` (отступ в `crawl.py`), после фикса `ACCEPT`;
  батч 4 → `ACCEPT` с 2 minor (кейсы `bool`/не-int для guard'а `max_bytes` и
  docstring статистики `compare_text`), оба закрыты в батче 5.
- Standards 5: `_parse_srcset`/`_select_srcset_url` в `html_blocks.py` не
  делят `srcset` наивно по запятым, допускают ровно один положительный `Nw`
  или конечный `Nx`, пропускают пустые URL и `data:`, отбрасывают кандидата
  с невалидным/лишним дескриптором; `w` приоритетнее `x` без `*1000`,
  максимум по ширине/плотности, ничья — первый кандидат; `<picture>`
  объединяет `<source srcset>` в порядке документа с `<img srcset>`,
  `img src` — fallback; добавлен `tests/test_srcset.py` (+тесты).
- Standards 16: `__version__` в `__init__.py` — единственный источник
  версии, `[tool.hatch.version]` в `pyproject.toml`, `USER_AGENT` собирается
  из версии, CLI `--version` печатает `html2fb2 0.1.0`; wheel `METADATA` —
  `Version: 0.1.0`.
- Остальные пункты: рекурсивная локализация вложенных `<ul>/<ol>` первого
  оглавления; опциональный `warnings` в `render_fb2`/`render_book_fb2`,
  `OSError` → poem-fallback + предупреждение с именем файла для Mermaid и
  схемы 4; `Sequence[Inline]`, guard `max_bytes` до сетевого запроса, русские
  внутренние `RuntimeError`, `match="Некорректный URL"`; нормализация
  `U+00B7`/пробелов только в `compare_text.py` (статистика по
  нормализованному тексту), `extract_text.py` не изменён; `ruff` 0.17.8 в
  `dev`, конфиг `E4/E7/E9/F`, `__all__` в `convert.py` (8) и `extract.py`
  (14), 2 `F541` исправлены, CI job `lint`.
- Проверки: `uv run --locked pytest -q` → `297 passed, 1 skipped` (+27 к
  базе 270); `uv run --locked ruff check src tests` → `All checks passed!`;
  `uv lock --check` и `git diff --check` чистые; wheel `html2fb2-0.1.0`
  содержит `habr.py`, `mermaid_assets.py`, 12 Mermaid PNG и схему 4.
- README-only пересборка Harness_ru (2 867 031 байт, 59 `<section id>`) —
  `validate_fb2.py` → `VALID`: 13 `<image>`/13 `<binary>` побайтово равны
  ассетам, 55 внутренних ссылок на секции + 13 на изображения, 0 dangling,
  `flowchart`/`stateDiagram` в `<body>` нет; отличие от прежнего `Out/`-файла
  (+121 байт) — новая ссылка `harness-tests` в живом README. Живая сборка
  `--crawl --images` (2 909 421 байт, 62 `<section id>`) также `VALID`,
  13/13 ассетов и 0 dangling, но 2 Mermaid-блока из дополнительных `.md`
  репозитория вне реестра штатно остаются poem-текстом (ручная перерисовка
  вне объёма).
- Осознанно оставшиеся пункты из раздела «Вне объёма» перенесены в
  `HANDOFF.md`; закрытые пункты (Standards 5/16, вложенные списки, warnings
  Mermaid/схемы 4, мелочи 0018, `compare_text`, `ruff`) из остаточных
  замечаний сняты.
