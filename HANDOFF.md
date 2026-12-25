# HANDOFF — Html2Fb2

- **Дата:** 2026-12-25
- **Ветка:** `main` (закрытие плана 0023 доставляется веткой `docs/close-plan-0023`)
- **Последний коммит:** см. `git log -1` (план 0023 слит PR #26, squash `41bec7c`)
- **Рабочее дерево:** на `main` чистое, ветки плана 0023 удалены
- **Пуш:** выполнен; `main` синхронизирован с `origin/main`

## Выполнено

Планы `0003` (книга TypeScript в FB2), `0004` (устранение замечаний
Standards/Spec ревью), `0005` (краевые случаи Habr-серий), `0006` (minor
замечания ревью 0005), `0007` (дочистка замечаний 0004–0006), `0008`
(минор-замечания ревью 0007) и `0009` (оставшиеся minor ревью 0008)
реализованы, проверены и отмечены `done`. Планы `0010` (адаптация
`mr`/`mr-full` под GitHub), `0011` (замечания аудита репозитория), `0012`
(CI в GitHub Actions), `0013` (остаточные follow-up: лимит Habr, ZIP
case-collisions, тесты атомарности, SHA-пины CI), `0014` (лимит номера части
только для подтверждённых ссылок серии), `0015` (даты глав в FB2, баланс
скобок и смежные ссылки в очистке навигации, ZIP `xb`+NFC, POSIX job в CI)
и `0016` (обход источников: `--crawl` Habr-иерархии и GitHub README-адаптер
с единым FB2-сборником, opt-in `--images` с бюджетом) реализованы и
проверены; `0017` (устранение follow-up'ов 0016: ручные redirect'ы обхода,
README discovery через GitHub API, табличные изображения без бинарников)
реализован и проверен этим коммитом; `0018` (декомпозиция `convert.py`
на модули и дедуп fetch-циклов, поведение побайтно прежнее) реализован и
проверен этим коммитом; `0019` (внутренние ссылки оглавления GitHub README
в FB2) и `0020` (отображение code blocks и таблиц в FB2, схема 4 картинкой)
реализованы и слиты PR #17 (`1a26378`), закрыты `done` в PR #18/#19;
`0021` (отрисовка всех 12 Mermaid-диаграмм Harness_ru встроенными PNG)
реализован, слит PR #22 (`d3e34ce`) и закрыт `done` после визуальной
проверки в FBReader. После PR #24 (`7c6d423`) `0022` (устранение находок
двухосевого ревью: Spec 1–4, Standards 1–4 и 6–15) реализован и закрыт
`done`. После PR #26 (`41bec7c`) `0023` (остаточные замечания ревью 0022 и
прошлых планов: `srcset`/`<picture>`, версия/`USER_AGENT`, вложенные списки
навигации, warnings/fallback Mermaid и схемы 4, мелочи 0018, `compare_text`
vs `U+00B7`, `ruff` и CI `lint`) реализован и закрыт `done`. Все планы
0001–0023 отмечены `done`.

Итоговое поведение сборщика Habr-серий (`src/html2fb2/convert.py`):

- **Режим книги.** Серия признаётся при ≥2 различных номерах «Часть N» на тот
  же блог либо при подписи «Другие/Остальные части [серии|книги]» (точный
  fullmatch, формы `p`, целиком жирный `p`, `h3`–`h6`; вложенные в
  `li`/`ul`/`ol`/`table`/`pre` подписи не считаются). Случайная одиночная
  ссылка «Часть N» не создаёт книгу. Проверки конфликтов («часть → разные
  статьи», «статья → разные части/названия») выполняются до гейта серии.
- **Навигация.** В части 1 первый распознанный список остаётся оглавлением:
  ссылка становится `#part-N` только при совпадении текста «Часть N» и `href`
  ровно со включённой статьёй (`chapter_keys` — блог + id); посторонние пункты
  и ссылки остаются внешними. Повторные списки в части 1 и списки в частях 2+
  теряют только chapter-ссылки (рекурсивно, включая вложенные списки);
  непустой список и его подпись сохраняются, опустевший список и смежная
  подпись удаляются. Пустые исходные обёртки не считаются удалёнными ссылками;
  whitespace после закрывающей скобки сохраняется, пустой opener и остаточный
  разделитель снимаются только при отсутствии выжившего содержимого.
- **Метаданные.** Одиночная Habr-статья получает `annotation` из
  `og:description`/`description`; сборник аннотации не имеет. Локальный HTML
  сохраняет локальный `src-url`; внутренний якорь исходной части добавляется
  только при однозначном part/title-совпадении в оглавлениях загруженных глав
  (при 0 или ≥2 — не угадывается). Для сетевого источника — прежний canonical.
- **Чистка:** общие `_add_document_info`/`_serialize_fb2`, переиспользование
  `is_http_url`, удалена мёртвая ветка `candidate is body`, единый
  caption-предикат, ошибка о пропуске одной части в единственном числе.

`save_fb2` остаётся атомарным при ошибке загрузки части и при пропуске серии.

Поведение расширения источников (план 0016):

- **GitHub-адаптер.** Корень `github.com/<owner>/<repo>` (без флага) конвертируется
  через README-адаптер: поиск README корня (main→master), свой markdown-конвертер
  без зависимостей (заголовки, вложенные списки, GFM-таблицы, fenced code,
  mermaid остаётся кодом), относительные пути заключены в репозиторий/ветку.
- **`--crawl`.** Единый FB2-сборник BFS от стартового URL: Habr — иерархия блога,
  GitHub — достижимые `.md` того же репозитория; глубина 2, ≤30 документов
  (seed считается), ≤5 MiB/страница и ≤50 MiB HTML/Markdown, пауза 1 с/домен,
  кросс-хост redirect отсекается (контент не включается), недоступная страница
  остаётся разделом-заметкой с предупреждением, лимиты дают `CrawlLimitError`
  без частичного вывода, предупреждения не теряются при ошибке; `--crawl` на
  неприменимом источнике — предупреждение в stderr, одиночная статья.
- **`--images`.** Opt-in встраивание JPEG/PNG/GIF: сигнатура первична над
  generic/missing MIME, конкретный несовпадающий MIME отвергается; встроенные
  CDN Habr (`habrastorage.org`, `*.habrastorage.org`, `i.habr.com`) и
  `--image-host` (exact) для прочих; бюджет 50 файлов / 3 MiB / 30 MiB на
  сборник с доменной паузой; пропуск файла даёт alt/caption + warning;
  `<binary>`+`<image>` резолвятся, XSD проходит.
- **Совместимость.** Запуск без новых флагов байт-идентичен базе на существующих
  fixtures (проверено хешами); Habr-книга без `--crawl` не изменена.

Уточнения плана 0017:

- **Ручные redirect'ы обхода.** `_CrawlSession.fetch_text` и чтение API-метаданных
  следуют переходам вручную (`follow_redirects=False`): схема и хост проверяются
  до каждого hop, между hop'ами — доменная пауза, максимум 5 переходов, `303`
  продолжается GET; кросс-хост переход даёт `_CrossHostRedirectError` (заметка +
  warning), запрос на неразрешённый хост не отправляется вовсе. Одиночные загрузки
  и `_build_book` не менялись.
- **README GitHub.** Быстрый путь main→master без изменений по запросам; при двух
  404 — один вызов `api.github.com/repos/<owner>/<repo>/readme` (лимит метаданных
  1 MiB, вне HTML-бюджета). `ref` берётся из query-параметра `ref` поля `url`
  (или `_links.self`), поэтому ветки со слэшем (`feature/x`) корректны; `path`
  валидируется (без ведущих `/`, `..`), `download_url` — перекрёстная проверка
  хоста/репозитория и фолбэк. Перебор 5 имён × 2 ref удалён.
- **Таблицы и `--images`.** Изображения в ячейках не скачиваются (alt остаётся в
  ASCII-таблице, `<binary>` не создаётся); тот же URL вне таблицы встраивается
  как раньше.

Уточнения планов 0019/0020 (PR #17, `1a26378`):

- **Якоря GitHub README.** Локальный slugger в `markdown.py` строит
  GitHub-compatible slugs (Unicode, пунктуация, повторы `-1`/`-2`); ID секций
  получают префикс документа (`gh-…` для `README.md`), чтобы начинающиеся с
  цифры slug'ы были допустимыми `xs:ID`. `crawl.py::_resolve_markdown_href`
  сохраняет только same-document фрагменты, реально совпавшие с заголовками;
  неизвестные фрагменты остаются текстом. Anchor/уровень заголовка проходят
  через `html_blocks.py`/`model.py`; h3+ становятся вложенными `<section id>`
  только если являются целью перехода; Habr/generic HTML не менялись.
- **Code blocks и таблицы.** Оба типа выводятся плотным
  `<poem><stanza><v><code>…</code></v></stanza></poem>` (пустая строка
  code block закрывает stanza) без межабзацных отступов; таблицы получили
  Unicode box-drawing рамку `┌─┬─┐`/`│`/`├─┼─┤`/`└─┴─┘` с сохранением
  `rowspan`/`colspan`, переносов и бюджета `TABLE_MAX_WIDTH`. Ведущие пробелы
  строк code block заменяются на видимый заполнитель `U+00B7`: FBReader
  обрезает и обычные пробелы, и NBSP в начале строки.
- **Схема 4 картинкой.** «Схема 4. Как падает надёжность прогона» заменена
  встроенной PNG `src/html2fb2/assets/schema4-run-reliability.png`:
  `render.py::_apply_block_overrides` распознаёт этот code block по содержимому
  (заголовок, четыре группы `p = …`, 17 непустых строк) и подставляет `Image`
  с `data`/`content_type`, не завися от `--images`. Причина — FBReader
  схлопывает серии внутренних пробелов, из-за чего столбцы текстовой
  псевдографики разъезжаются. Остальные code blocks сохраняют poem-вывод.

План 0021 (done, PR #22, squash `d3e34ce` в `main`):

- Запрос пользователя: «во всех подобных случаях отрисовывать» и вставить
  исходную картинку из источника вместо текстового flowchart (схемы 3 и 5,
  затем все 12 Mermaid-блоков README Harness_ru) отдельной веткой проекта.
- Решение: 12 точных Mermaid-блоков (11 `flowchart` + 1 `stateDiagram-v2`)
  одноразово отрисованы в PNG (`@mermaid-js/mermaid-cli`, тёмная тема, scale 2)
  и закоммичены как `src/html2fb2/assets/mermaid/<sha256>.png` (~1,69 МБ);
  реестр `src/html2fb2/mermaid_assets.py` связывает SHA-256 нормализованного
  Mermaid-текста с файлом и `alt`; `render.py::_mermaid_image` подключается к
  `_apply_block_overrides`, схема 4 сохранена, неизвестный Mermaid остаётся
  poem-текстом, отсутствующий на диске PNG даёт poem-fallback без падения.
  Конвертация офлайн, без новых зависимостей; все PNG входят в wheel.
- Спарринг (OpenCode Go): два цикла Coder `deepseek-v4.1-flash` → `DONE` /
  Reviewer `minimax-m3.1-flash` → `ACCEPT` — вторым циклом закрыты minor с
  именем теста `images=True` и guard'ом отсутствующего PNG. CI `tests` и
  `posix` зелёные (run `51556633252`); `approve` не выполнялся (self-approval).
- Пересобранная книга Harness_ru (2 866 910 байт) — `VALID` (XSD и
  references), 13 `<image>`/13 `<binary>` (`image/png`, побайтово равны
  12 Mermaid PNG + схеме 4), Mermaid-кода в `<body>` нет, 55 внутренних
  ссылок без dangling. Визуальная проверка в FBReader выполнена пользователем
  и принята.

План 0022 (done, PR #24, squash `7c6d423` в `main`):

- Spec 1–3: `Image` учитывается как листовой inline (не читает `.children`,
  сохраняется в пунктах при `--images`), исправлены пробелы вокруг удалённых
  ссылок/обёрток (`До B`, `A (B)`), GitHub-slug считается по видимому тексту
  заголовка без `alt` картинок с сохранением `_`; добавлен сквозной офлайн
  CLI-тест недоступной страницы (`exit_code == 0`, заметка, warning).
- Standards 1–3: `DEFAULT_TIMEOUT`, `RU_MONTHS`, хосты Habr/GitHub читаются из
  `settings.*` динамически; добавлены `GITHUB_WEB_HOSTS`, `MD_ANCHOR_ATTR`,
  `MD_INTERNAL_LINK_ATTR`; `resolve_output_path` учитывает ОС; CI-job `posix`
  запускает полный `pytest -q`.
- Standards 6–15: удалены `preserve_image_alt`/`_image_alt_text` и
  `_SourceAdapter`; `_markdown_to_html` → `str`; `_chapter_anchor` в
  `model.py`, `_normalize_image_url` в `fetch.py`; выделен
  `src/html2fb2/habr.py` (~874 строки), `extract.py` (~318 строк) оставлен
  фасадом generic/Tilda с реэкспортами Habr; общий FIFO BFS
  `_run_bfs_articles` (PEP 695), `_collect_unique_authors`,
  `_process_images_if_enabled`; общий redirect-стриминг
  `fetch._stream_get_redirects` с `.strip()` у `Location` и `_display_url`
  в warnings; тестовые хелперы в `tests/conftest.py`/`tests/helpers.py`
  (кэш XSD-схемы, загрузка скриптов `fb-skill` через `sys.modules` без
  `sys.path`).
- Спарринг: Coder `opencode-go/deepseek-v4.1-flash` ×5 → `DONE`; Reviewer
  батчей 1–4 `opencode-go/minimax-m3.1-flash` → `ACCEPT` (5, 2, 1 и 2 minor),
  батч 5 после недельного лимита OpenCode Go — бесплатный режим,
  `opencode/muse-ember-1.1-free` → `ACCEPT` (0 findings); два minor батча 4
  (пустая строка в `habr.py`, PEP 695 в `_run_bfs_articles`) закрыты в
  батче 5.
- Проверки: `uv run --locked pytest -q` → 270 passed, 1 skipped; CI `tests` +
  `posix` (полный suite на Ubuntu) зелёные (run `51728583769`); побайтовые
  слепки 11 офлайн-сценариев — 11/11; wheel содержит `habr.py`,
  `mermaid_assets.py`, 12 Mermaid PNG и схему 4; книга Harness_ru — `VALID`,
  13 `<image>`/13 `<binary>` побайтово равны ассетам, 55 внутренних ссылок
  на секции + 13 на изображения без dangling; живая сборка `--crawl --images`
  побайтово равна `origin/main` до 0022.

План 0023 (done, PR #26, squash `41bec7c` в `main`):

- Standards 5: `_parse_srcset`/`_select_srcset_url` в `html_blocks.py` не
  делят `srcset` наивно по запятым (URL с запятой), допускают ровно один
  положительный `Nw` или конечный `Nx`, пропускают пустые URL и `data:`,
  отбрасывают кандидата с невалидным/лишним дескриптором; `w` приоритетнее
  `x` без `*1000`, максимум по ширине/плотности, ничья — первый кандидат;
  `<picture>` объединяет `<source srcset>` в порядке документа с
  `<img srcset>`, `img src` — fallback; `tests/test_srcset.py`.
- Standards 16: `__version__` в `__init__.py` — единственный источник
  версии (`[tool.hatch.version]` в `pyproject.toml`), `USER_AGENT` собирается
  из версии, CLI `--version` печатает `html2fb2 0.1.0`; wheel `METADATA` —
  `Version: 0.1.0`.
- 0006/0018/0021: рекурсивная локализация вложенных `<ul>/<ol>` первого
  оглавления (`_localize_navigation_list`); опциональный `warnings` в
  `render_fb2`/`render_book_fb2` (передаётся из `convert.py`/`crawl.py`),
  для Mermaid и схемы 4 ловится `OSError`, poem-fallback + warning с именем
  файла без абсолютного пути; `_iter_inline_links(nodes: Sequence[Inline])`,
  guard `max_bytes` до сетевого запроса с русскими внутренними
  `RuntimeError`, `match="Некорректный URL"`; `compare_text.py` нормализует
  `U+00B7`/пробелы только при сравнении (статистика по нормализованному
  тексту), `extract_text.py` не изменён.
- `ruff` 0.17.8 в `[dependency-groups] dev`, конфиг `E4/E7/E9/F` и
  `target-version = "py313"`; явные `__all__` в `convert.py` (8) и
  `extract.py` (14), 2 `F541` исправлены; CI job `lint` (Ubuntu, те же
  pinned actions, `uv sync --locked`, `uv run --locked ruff check src tests`);
  широкие правила `SIM/I/UP/B` осознанно вне объёма.
- Спарринг (бесплатный режим): Coder всех 5 батчей
  `opencode/deepseek-v4.1-flash-free` → `DONE` (батч 3 — 2 итерации из-за
  `CHANGES_REQUESTED`, остальные по 1); Reviewer
  `opencode/muse-ember-1.1-free`: батчи 1, 2, 5 → `ACCEPT` (0 findings),
  батч 3 `CHANGES_REQUESTED` (отступ в `crawl.py`) → `ACCEPT`, батч 4
  `ACCEPT` с 2 minor (кейсы `bool`/не-int guard'а `max_bytes`, docstring
  статистики `compare_text`), оба закрыты в батче 5.
- Проверки: `uv run --locked pytest -q` → 297 passed, 1 skipped; `uv run
  --locked ruff check src tests` → All checks passed!; `uv lock --check` и
  `git diff --check` чистые; CI PR #26 (`lint`, `posix`, `tests`) зелёный
  (run `51734309217`); wheel содержит `habr.py`, `mermaid_assets.py`,
  12 Mermaid PNG и схему 4. README-only пересборка Harness_ru (2 867 031
  байт, 59 `<section id>`) — `VALID`, 13 `<image>`/13 `<binary>` побайтово
  равны ассетам, 55 внутренних ссылок на секции + 13 на изображения без
  dangling, Mermaid-текста в `<body>` нет; единственное отличие от прежнего
  `Out/`-файла (+121 байт) — новая ссылка `harness-tests` в живом README.
  Живая сборка `--crawl --images` (2 909 421 байт, 62 `<section id>`) также
  `VALID`, 13/13 ассетов и 0 dangling; 2 Mermaid-блока из дополнительных
  `.md` репозитория вне реестра остаются poem-текстом.

## Ключевые файлы

- `src/html2fb2/convert.py` — фасад и пайплайн (~465 строк): `save_fb2`,
  `convert_source`, `html_to_fb2`, сборка Habr-книги (`_build_book`) и
  реэкспорт имён, импортируемых CLI/тестами.
- `src/html2fb2/settings.py` / `errors.py` — константы (лимиты, хосты,
  namespace'ы, `GITHUB_WEB_HOSTS`, `MD_ANCHOR_ATTR`, `MD_INTERNAL_LINK_ATTR`)
  и семейство `ConversionError`; весь код читает их динамически как
  `settings.X`, монкейпатчи тестов — на `html2fb2.settings`.
- `src/html2fb2/model.py`, `text.py`, `markdown.py`, `extract.py`
  (+ `habr.py`, `html_blocks.py`), `render.py`, `fetch.py`, `images.py`,
  `crawl.py` — модель (включая `_chapter_anchor`), текст/даты,
  markdown-конвертер, HTML-extraction (generic/Tilda в `extract.py`,
  Habr/серии/навигация в `habr.py`), FB2-рендер, загрузка/обход
  (`_CrawlSession`, `_stream_get_redirects`, `_run_bfs_articles`), общий
  image-пайплайн (`_process_images_if_enabled`), адаптеры источников.
- `src/html2fb2/cli.py` — флаги `--crawl`, `--images`, `--image-host`,
  `--version` (`html2fb2 0.1.0`).
- `pyproject.toml`, `uv.lock`, `.github/workflows/ci.yml` — динамическая
  версия через `[tool.hatch.version]`, dev-зависимость `ruff` 0.17.8 и конфиг
  `E4/E7/E9/F`; CI jobs `tests`, `posix`, `lint` (план 0023).
- `tests/test_habr.py` — 49 тестов по Habr-сценарию (офлайн, `MockTransport`).
- `tests/test_github_adapter.py`, `test_habr_crawl.py`, `test_images.py`,
  `test_cli_expansion.py` — тесты расширения источников, follow-up'ов
  0016/0017/0018, якорей 0019 и рендера 0020 (офлайн).
- `tests/test_srcset.py` — краевые случаи `srcset` и `<picture>` (план 0023).
- `tests/conftest.py`, `tests/helpers.py` — общие тестовые хелперы (кэш
  XSD-схемы, загрузка скриптов `fb-skill` через `sys.modules` без
  `sys.path`), план 0022.
- `tests/fixtures/habr_part1.html`, `habr_part2.html`, `habr_part3.html`,
  `habr_single.html`, `github_readme.md`, `harness_schema4_diagram.txt` —
  локальные fixtures.
- `src/html2fb2/assets/schema4-run-reliability.png` — встроенная картинка
  для схемы 4 (побайтово совпадает с образцом пользователя).
- `src/html2fb2/mermaid_assets.py` (реестр 12 SHA-256 → PNG + `alt`),
  `src/html2fb2/assets/mermaid/*.png` (12), `tests/test_mermaid_assets.py`,
  `tests/fixtures/harness_mermaid_readme.md` — план 0021 (в `main`, PR #22).
- `plans/0004-review-remediations.md` … `plans/0023-residual-review-remediations.md` —
  планы 0004–0023 со статусом `done` и разделами «Результат»;
  `plans/0003-karmannaya-kniga-typescript.md` — критерий про список частей
  уточнён.

## Проверки

- На `main` (`41bec7c`, PR #26): `uv run --locked pytest -q` → `297 passed,
  1 skipped` (Windows; skip — POSIX file mode check в `test_fb_skill_scripts.py`);
  `uv run --locked ruff check src tests` → `All checks passed!`; `uv lock --check`
  и `git diff --check` чистые; CI PR #26 (`lint`, `posix`, `tests`) зелёные
  (run `51734309217`).
- Офлайн-проверки на Windows; полный suite на Linux выполняется в CI-job
  `posix` (Ubuntu, `uv run --locked pytest -q`) с батча 2 плана 0022 и
  зелёный в PR #24 и PR #26.
- Проверки плана 0022: побайтовые слепки 11 офлайн-сценариев (SHA-256 XML,
  warnings, журнал URL) — батчи 3 и 5 и финальный слепок 11/11 (в батче 4
  единственное отличие — ожидаемый успех redirect-цепочки после `.strip()`);
  список nodeid `--collect-only` в батче 5 совпал 1-в-1 (271); XSD-кэш
  `misses=1` при отрицательном контроле; wheel содержит `habr.py`,
  `mermaid_assets.py`, 12 Mermaid PNG и схему 4.
- Проверки плана 0023: `uv run --locked pytest -q` → 297 passed, 1 skipped
  (+27 тестов); `uv run --locked ruff check src tests` → All checks passed!;
  `uv lock --check`, `git diff --check` и сборка wheel `0.1.0` с `habr.py`,
  `mermaid_assets.py`, 12 Mermaid PNG и схемой 4 проверены; README-only
  пересборка Harness_ru (2 867 031 байт, 59 `<section id>`) — `VALID`,
  13/13 `<binary>` равны ассетам, 55 внутренних ссылок без dangling,
  Mermaid-текста в `<body>` нет; живая `--crawl --images` сборка (2 909 421
  байт, 62 `<section id>`) — `VALID`, 13/13 ассетов, 0 dangling, 2 новых
  Mermaid-блока из дополнительных `.md` остаются poem-текстом.
- Живые проверки плана 0016: `html2fb2 <Habr 1076594> --images` → 2 `<binary>`,
  `validate_fb2.py` → `VALID`; `html2fb2 https://github.com/justxor/Harness_ru
  --crawl --images` → `VALID` (пропущенные SVG/внешние — warnings в stderr).
- Байт-совместимость дефолта: вывод без новых флагов хеш-в-хеш равен базе
  `2a195b6` на `pytex_article.html`/`semantic_article.html` (и подтверждено
  повторно против `98e9934` после плана 0017).
- Live-проверки плана 0017 (вне CI): `https://github.com/justxor/Harness_ru` —
  README за 1 запрос без GitHub API, `validate_fb2.py` → `VALID`;
  `habr.com/ru/articles/1076594/ --crawl --images` → `VALID`; форма ответа
  `api.github.com/repos/justxor/Harness_ru/readme` (`name`/`path`/`download_url`/
  `url?ref=`) сверена с парсером.
- Проверки плана 0018: побайтовый хеш-слепок `html_to_fb2` на всех
  `tests/fixtures/*.html` против базы `a843582` — IDENTICAL (включая штатные
  `ExtractionError`/`FetchError` на `habr_part1/2/3`); дифференциальная
  проба база↔HEAD по 21 сетевому сценарию (`MockTransport`) — все совпали;
  suite зелёный на HEAD и на промежуточных коммитах (`refactor:` шаг за
  шагом); живой прогон одиночной статьи → `VALID`.
- Проверки планов 0019/0020: CI `tests` + `posix` зелёные (PR #17), `uv lock
  --check` и `git diff --check` чистые; пересобранная книга
  `Out/Harness Engenerring - полный курс на русском -Github-justxor.fb2`
  проходит `validate_fb2.py` → `VALID`, содержит 55 внутренних
  `xlink:href="#…"` на 59 `<section id>` без dangling refs, 1 `<image>` для
  схемы 4 с `<binary>` побайтово равным asset (текстовой poem-версии нет).
  Визуально в FBReader проверено текстовое отображение; после замены схемы 4
  на PNG проверка выполнена структурно и побайтово (отдельного скриншота
  картинки в ридере нет).
- `uv run html2fb2 "In\Карманная книга по TypeScript.url"` → файл собран;
  `validate_fb2.py` → `VALID`
- Независимый аудит FB2: 8 верхних секций `part-1`…`part-8`; ровно 8
  внутренних ссылок `#part-1`…`#part-8` (все резолвятся); подписи «Другие
  части»/«Остальные части» и интерфейс страницы отсутствуют; 44 внешние
  ссылки сохранены (среди них 1 habr-ссылка на пост 310172, ссылок на статьи
  книги нет); аннотации в сборнике нет; `src-url` =
  `https://habr.com/ru/companies/macloud/articles/559902/`.
- Аудит покрытия текста (живые страницы 8 частей): 772 блока сравнены,
  0 потерь.
- Независимые behavior-гейты 0004–0008: ложная серия, аннотация, локальный
  `src-url`, смешанный/вложенный навигационный список, сохранение пробелов
  после удалённых скобок, хвостовые разделители, пустые обёртки, конфликт на
  одном номере части, пропуск части (ошибка, файл не создан), h3-подпись —
  все OK.

## Спарринг

- План 0004: Coder `opencode-go/deepseek-v4.1-flash` → `DONE`; Reviewer
  `opencode-go/minimax-m3.1-flash` → `ACCEPT` (5 minor, закрыты планом 0005).
- План 0005: Coder → `DONE` (134 passed); Reviewer `opencode-go/qwen3.8-flash`
  (первый запуск — сетевой сбой, один повтор) → `ACCEPT` (4 minor, закрыты
  планом 0006).
- План 0006: реализован оркестратором по согласованному плану; CODE_GATE
  зелёный (137 passed, XSD VALID, гейты 0005 и 0006 OK).
- План 0007: Coder `opencode-go/deepseek-v4.1-flash` → `DONE` (141 passed);
  Reviewer `opencode-go/qwen3.8-flash` → `ACCEPT` (4 minor, закрыты планом 0008).
- План 0008: Coder `opencode-go/deepseek-v4.1-flash` — 3 итерации (2 фикса после
  замечаний Reviewer и CODE_GATE); Reviewer `opencode-go/minimax-m3.1-flash` →
  `ACCEPT` (147 passed, XSD VALID, 8/8/44).
- План 0009: Coder `opencode-go/deepseek-v4.1-flash` → `DONE` (150 passed);
  Reviewer `opencode-go/minimax-m3.1-flash` → `ACCEPT` (5 minor, не блокируют).
- Итоговое двухосевое ревью `2191212..` (code-review): Standards — `ACCEPT`
  с замечаниями; Spec — `Pass with findings`; оба учтены в 0007/0008.
- План 0011: Coder `opencode-go/deepseek-v4.1-flash` → `DONE`; Reviewer
  `opencode-go/minimax-m3.1-flash` → `ACCEPT` (5 minor follow-up, закрыты
  планами 0013–0014).
- План 0012: Coder `opencode-go/deepseek-v4.1-flash` → `DONE`; Reviewer
  `opencode-go/minimax-m3.1-flash` → `ACCEPT` после фикса node20 (actions
  обновлены до node24).
- План 0013: 3 параллельных Coder'а `opencode-go/deepseek-v4.1-flash` →
  `DONE`; Reviewer `opencode-go/minimax-m3.1-flash` → `ACCEPT`.
- План 0014: Coder `opencode-go/deepseek-v4.1-flash`, 1 итерация → `DONE`;
  Reviewer `opencode-go/minimax-m3.1-flash` → `ACCEPT`.
- План 0015: 3 параллельных Coder'а `opencode-go/deepseek-v4.1-flash`,
  3 итерации → `DONE`; Reviewer `opencode-go/minimax-m3.1-flash` → раунды 1–2
  `ACCEPT`, minors финального раунда закрыты этим же коммитом доставки.
- План 0016: Coder `opencode-go/deepseek-v4.1-flash`, 3 итерации (обход,
  GitHub-адаптер, изображения) → `DONE`; Reviewer
  `opencode-go/minimax-m3.1-flash` → раунд 1 `CHANGES_REQUESTED` (3 major),
  раунды 2–3 `ACCEPT`.
- План 0017: Coder `opencode-go/deepseek-v4.1-flash`, 2 итерации → `DONE`;
  Reviewer `opencode-go/minimax-m3.1-flash` → раунд 1 `ACCEPT` (6 minor,
  два кодовых закрыты итерацией 2, остальные — тексты плана/`HANDOFF` и
  follow-up'ы 0018).
- План 0018: Coder `opencode-go/deepseek-v4.1-flash`, 2 итерации (12
  refactor-коммитов + фикс-коммит) → `DONE`; Reviewer
  `opencode-go/minimax-m3.1-flash` → раунд 1 `CHANGES_REQUESTED` (blocker:
  дедуп изменил тип ошибки декодирования), раунд 2 `ACCEPT` (4 minor,
  не блокируют).
- План 0021: цикл 1 — Coder `opencode-go/deepseek-v4.1-flash` → `DONE`,
  Reviewer `opencode-go/minimax-m3.1-flash` → `ACCEPT` (5 minor); цикл 2
  (два кодовых minor: имя теста `images=True`, guard отсутствующего PNG) —
  Coder `opencode-go/deepseek-v4.1-flash` (1 итерация) → `DONE`, Reviewer
  `opencode-go/minimax-m3.1-flash` → `ACCEPT` (неблокирующие minor).
- План 0022: 5 батчей, Coder `opencode-go/deepseek-v4.1-flash` (по 1 итерации)
  → `DONE`; Reviewer батчей 1–4 `opencode-go/minimax-m3.1-flash` → `ACCEPT`
  (5, 2, 1 и 2 minor); батч 5 — платный запуск упёрся в недельный лимит
  OpenCode Go, по команде пользователя бесплатный режим,
  `opencode/muse-ember-1.1-free` → `ACCEPT` (0 findings); два minor батча 4
  закрыты в батче 5.
- План 0023: 5 батчей в бесплатном режиме, Coder
  `opencode/deepseek-v4.1-flash-free` → `DONE` (батч 3 — 2 итерации: фикс
  отступа после `CHANGES_REQUESTED`, остальные по 1); Reviewer
  `opencode/muse-ember-1.1-free`: батчи 1, 2, 5 → `ACCEPT` (0 findings),
  батч 3 `CHANGES_REQUESTED` → `ACCEPT`, батч 4 `ACCEPT` с 2 minor (закрыты
  в батче 5).

## Остаточные замечания / follow-up

- Критерий «ни один запрос вне allowed_hosts» выполнен для `_CrawlSession`
  (обход); сид `--crawl` по URL вне Habr/GitHub грузится предсуществующим
  одиночным загрузчиком `follow_redirects=True` (вне объёма 0017/0018).
- Анонимный GitHub API имеет rate limit; к нему обращаемся только при двух
  404 быстрого пути, при 403 ошибка текстовая и понятна.
- Поддержка прочих сайтов, произвольных GitHub-страниц (не корень репо),
  авторизованного контента и видео — вне объёма планов 0003–0023.
- Замена схемы 4 идёт по сигнатуре текста code block (заголовок, четыре
  группы `p = …`, 17 непустых строк): при заметном изменении диаграммы в
  исходном README замена перестанет срабатывать и блок вернётся к poem-выводу
  (потребуется обновить asset/сигнатуру). Ведущий `U+00B7` в других code
  blocks виден как отдельный символ в читалках, не схлопывающих пробелы.
- Ручная перерисовка Mermaid PNG при изменении диаграмм в живом README:
  Mermaid-блоки, отсутствующие в `MERMAID_ASSETS`, штатно остаются
  poem-текстом. В живом `--crawl`-сборе Harness_ru 2026-12-25 таких блоков
  два (разделы «Зачем тестировать harness» и «Петля, в которой это живёт» из
  дополнительных `.md` репозитория); README-only сборка их не содержит.
  При изменении Mermaid перерисовывать PNG и обновлять `mermaid_assets.py`.
- Широкие правила `ruff` (`SIM`, `I`, `UP`, `B`, `ISC`, `PIE` и др.) —
  возможный отдельный план, не часть 0023.

## Среда

- Глобальные скиллы OpenCode (`C:\Users\Const\.config\opencode\skills`, 16
  скиллов / 60 файлов) забэкаплены побайтово в
  `C:\Users\Const\.config\opencode\skills_backup_20261224_121126` (бэкап
  сделан до правки `sparring/SKILL.md`: добавлены режимы моделей — по
  умолчанию бесплатный пул, команда «бесплатный режим», команда «платный
  режим» включает пулы OpenCode Go).
- FBReader на машине уже установлен как пакет `2.5.2.0` (MSIX), а также
  распакован portable ZIP в `C:\Users\Const\AppData\Local\Temp\opencode\
  fbreader-2.5.2` (процессы FBReader не запущены; пользователь просил не
  запускать FBReader автоматически — проверяет сам).
- OpenCode CLI и desktop обновлены до `v2.6.7` (`@opencode/cli` в
  `C:\ai\opencode\npm`, desktop `C:\AI\opencode\desktop`, Rune CLI
  `2.6.7-x64-28499b3e75ea`); установщик `v2.6.3` в
  `C:\ai\opencode\updater\pending\` не применялся и может быть удалён.

## Как продолжить

1. Для доработок использовать `uv run pytest -q` как основную проверку.
2. Реальную конвертацию и XSD-проверку выполнять командами из раздела
   «Проверки».
