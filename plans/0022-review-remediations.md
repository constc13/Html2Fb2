# 0022. Устранение находок двухосевого ревью code-review

- **Проект:** Html2Fb2
- **Дата:** 2026-12-24
- **Статус:** done
- **Remote:** `constc13/Html2Fb2`
- **Основание:** двухосевое ревью `code-review` всего проекта на `main`
  (`7bf6844`): Standards — 16 находок (2 hard violation по `settings.X`,
  1 judgement call по `posix` CI, 13 baseline smells); Spec — 4 основные
  находки (3 `(c) wrong implementation`, 1 `(a)` пробел тестового покрытия
  0016, scope creep 0). Пользователь выбрал закрыть все основные находки
  сразу, кроме `srcset` (Standards 5) и `USER_AGENT`/версии (Standards 16),
  отдельной веткой проекта.
- **База на момент планирования:** `main` (`7bf6844`)
- **Ветка:** `fix/0022-review-remediations`

## Наблюдения

- **Spec 1 (`extract.py`, фактчек воспроизведён):** в `_cleanup_orphan_punctuation`
  ветка `else` читает `node.children` у любого узла кроме `Text` и маркера;
  `Image` — `Inline` без `children` → при `images=True` в повторном списке
  Habr-серии падает `AttributeError` (не ловится `cli.py`). `_has_inline_content`
  игнорирует `Image` и удаляет пункт только с картинкой как пустой.
- **Spec 2 (`extract.py`, фактчек воспроизведён):** соседи маркера проверяются
  только как `Text`, `_rstrip_link_ws` срезает пробел, цикл разделителя съедает
  `, ` до пустой строки, а `_is_orphan_link_tail("")` возвращает `True` →
  ветка удаления opener срабатывает перед выжившим `Link`/обёрткой. Выход:
  `«ДоB»` вместо `«До B»` и `«AB)»` вместо `«A (B)»`.
- **Spec 3 (`markdown.py`, фактчек воспроизведён):** `_github_heading_slug`
  строится через `_md_plain_text`, которая подставляет `alt` картинок и
  удаляет все `_` (`re.sub(r"[`*_~]", "", value)`), делая проверку `char in "-_"`
  мёртвой. `## foo_bar` → `foobar`, `#foo_bar` не резолвится;
  `## ![logo](logo.png) Установка` → `logo-установка` вместо `установка`.
- **Spec 4 (тест):** план 0016 требует один тест недоступной связанной страницы,
  проверяющий сохранение URL, заметку в FB2, предупреждение CLI и успешную
  сборку остальных материалов. Сейчас части проверены разрозненно, а сквозной
  CLI-прогон реального обхода есть только на пути ошибки (`exit_code == 1`).
- **Standards 1 (hard):** дефолты `timeout: float = settings.DEFAULT_TIMEOUT`
  (`convert.py` в `convert_source`/`html_to_fb2`/`save_fb2`, `fetch.py` в
  `fetch_html`/`_fetch_html_document`) и `_RU_DATE_RE` (`text.py`) фиксируют
  значения при импорте, а не читают `settings.X` динамически (`HANDOFF.md`).
- **Standards 2 (hard):** литералы `("habr.com", "www.habr.com")` в
  `extract.py` (2 места), `crawl.py` и `images.py`, литералы GitHub-хостов в
  `images.py` и `crawl.py` вместо констант `settings.*`. При этом
  `settings.GITHUB_PAGE_HOSTS` равен `IMAGE_HOSTS_BY_SITE["github"]` и
  включает `raw.githubusercontent.com` — его нельзя напрямую использовать
  для разбора URL веб-страниц GitHub.
- **Standards 3:** job `posix` запускает только `test_fb_skill_scripts.py`
  из-за `test_resolve_output_path_directory_with_trailing_separator`. Причина
  не только в тесте: `resolve_output_path` (`convert.py:282`) считает `\`
  завершающим разделителем и на POSIX, где `Path("newdir\\")` сохраняет `\`
  в имени каталога.
- **Smells Standards (в объёме):** 4 (дубль HTTP/redirect-конвейера в
  `images.py` без `_display_url(str(exc))` и `.strip()` у `location`), 6
  (недостижимая ветка и мёртвый `preserve_image_alt`/`_image_alt_text`), 7
  (неиспользуемый `source_url` в `_convert_github`, tuple-возврат и
  `None`-fallback `_markdown_to_html`), 8 (фиктивный `_SourceAdapter` с
  разбором через `is` в `convert.py`), 9 (дубль строк `data-html2fb2-*`),
  10 (`render.py` импортирует `extract`/`images` ради `_chapter_anchor` и
  `_normalize_image_url`), 11 (шесть одинаковых inline `if`), 12 (дубли
  BFS-скелета, вызовов `_process_images` и сбора авторов), 13 (`extract.py`
  на 1131 строку со смешением Habr/generic/Tilda), 14 (6 копий XSD-хелпера с
  пересборкой схемы ~94 раза, разошедшийся `freezetime`, `sys.path.insert`,
  `monkeypatch.undo()`), 15 (имя `_decode_url_bytes` и теста `…_nbsp_…`).

## Цель

Закрыть все перечисленные в «Наблюдениях» находки в одной ветке через 5
последовательных батчей спарринга (OpenCode Go), сохранив поведение вне
исправляемых багов и без новых зависимостей и правок README/PNG-ассетов.

## Границы и решения

- **Спарринг (OpenCode Go):** по умолчанию Coder `opencode-go/deepseek-v4.1-flash`,
  Reviewer `opencode-go/minimax-m3.1-flash` (core-модели разные; при ротации
  Coder Reviewer пересчитывается по правилу пула). Код (продуктовый и тестовый)
  в спарринге меняет только Coder; Reviewer строго read-only и не запускает
  тесты. Каждый из 5 батчей — свой цикл Coder → CODE_GATE (оркестратор) →
  Reviewer с лимитом ≤3 запусков Coder на батч. Батчи идут строго
  последовательно; после `ACCEPT` и зелёного гейта батч коммитится локально.
  Пуш/PR/auto-merge — только после отдельного разрешения пользователя.
- Багфиксы (батч 1) выполняются до переносов кода (батчи 3–4); новые тесты на
  баги сначала подтверждаются красным прогоном, затем зелёным.
- Рефакторинги (батчи 3–4) проверяются побайтовым сравнением XML, warnings и
  журнала сетевых URL на `MockTransport` до и после при фиксированной дате.
- Швы монкейпатчей (`html2fb2.settings.*`, шов `fetch_html`, внутренние цели
  `monkeypatch` в `tests/`) не должны молча перестать работать после переносов.
- Вне объёма: `srcset` разбор/скоринг/tie-break (Standards 5), `USER_AGENT` и
  источник версии (Standards 16), рекурсивная локализация вложенных `<ul>`
  части 1 (пограничный Spec пункт — ограничено планом 0006), зависимости,
  `pyproject.toml`/`uv.lock`, исходный README, PNG-ассеты, `In/`, `Out/`,
  `init.txt`.

## Шаги

### Батч 1 — баги Spec 1, 2, 3 и сквозной тест Spec 4 (файлы `extract.py`, `markdown.py` и назначенные тесты)

1. В `_cleanup_orphan_punctuation` и `_has_inline_content` явно обрабатывать
   листовой `Image` (сохранять узел, считать содержимым; не обращаться к
   `.children`). Различать «пустой `next_text` из-за съеденного разделителя
   перед выжившим нетекстовым узлом» и «выжившего содержимого справа нет»:
   `A (<removed>, <ext:B>)` → `A (B)`, `До <removed>, <ext:B>` → `До B` для
   соседей `Text`, `Link` и обёрток. Все существующие тесты `test_habr.py`
   проходят без изменения ожиданий. Тесты red→green: блочные с `Link`/обёрткой
   и сквозной офлайн-тест Habr-серии `images=True` с картинками в повторном
   списке (XSD, `check_references`, `<image>`/`<binary>`).
2. GitHub-slug считать по видимому текстовому содержимому заголовка (без
   `alt` картинок и маркеров разметки, с сохранением литерального `_`):
   `foo_bar` → `foo_bar`, `` `foo_bar` `` → `foo_bar`, повтор → `foo_bar-1`,
   `![logo](logo.png) Установка` → `установка`. Прежние slug без `_`/картинок
   не меняются. Тесты red→green через `convert_source` (`MockTransport`) со
   ссылками оглавления на эти фрагменты: `<a>` резолвятся в `section/@id`,
   `check_references == []`, `validate_against_xsd` зелёный.
3. Добавить один сквозной офлайн CLI-тест `main([...])` без мока `save_fb2`
   (через сетевой шов/`MockTransport`): `--crawl` с доступным материалом и
   недоступной страницей (ветка `_unavailable_article`) → `exit_code == 0`,
   FB2 валиден и содержит заметку с исходным URL и секцию доступного материала,
   в `stderr` есть warning. Коммит после `ACCEPT`.

### Батч 2 — Standards 1, 2, 3 (настройки и `posix` CI)

1. В 5 функциях (`convert_source`, `html_to_fb2`, `save_fb2`, `fetch_html`,
   `_fetch_html_document`) дефолт `timeout: float | None = None` и подстановка
   `settings.DEFAULT_TIMEOUT` в начале тела до любого использования/передачи.
   В `text.py` regex и номер месяца берутся из текущего `settings.RU_MONTHS`
   (regex кэшируется по ключам месяцев), без снимка на импорте.
2. Литералы хостов заменить на `settings.HABR_PAGE_HOSTS`,
   `settings.IMAGE_HOSTS_BY_SITE["github"]`; добавить
   `settings.GITHUB_WEB_HOSTS = frozenset({"github.com", "www.github.com"})`
   и использовать в `_parse_github_repo_url` и втором месте `crawl.py`.
   `GITHUB_PAGE_HOSTS` и сетевые `allowed_hosts` не менять.
3. `resolve_output_path` использует разделители по `os.name` (`("/", "\\")`
   на Windows, `("/",)` на POSIX); тест с `os.sep`; `posix` job в
   `.github/workflows/ci.yml` выполняет `uv run --locked pytest -q`.
   Провести аудит остальных тестов на Windows-зависимости и зафиксировать
   риски/правки в handoff. Тесты на `monkeypatch` `settings.*` (timeout,
   месяцы, хосты) и отрицание регресса URL хостов. Коммит после `ACCEPT`.

### Батч 3 — Standards 6, 7, 8, 9, 10, 11, 15 (без сетевого рефакторинга и переноса `habr.py`)

1. `html_blocks.py`: удалить `preserve_image_alt`, ветку и `_image_alt_text`;
   6 inline `if` заменить словарём тег→обёртка с именем, не занятым
   `_INLINE_WRAPPERS` из `model.py`.
2. Единая точка строк `data-html2fb2-anchor` и `data-html2fb2-internal` в
   модуле без циклических зависимостей (например, `settings.py`).
3. `_chapter_anchor` перенести в общее низкое место (`model.py`), а
   `_normalize_image_url` — к чистым URL-утилитам в `fetch.py` (с сохранением
   шва `images._normalize_image_url` при наличии ссылок/патчей); убрать из
   `render.py` импорты `extract` и `images`.
4. `_decode_url_bytes` → `_decode_text_bytes`; тест переименовать в
   `test_code_block_leading_spaces_become_visible_pad_and_round_trip`.
5. Убрать `source_url` из `_convert_github` (включая вызов в `convert.py`);
   `_markdown_to_html` возвращает `str` и требует `analysis` (обновить вызов
   `crawl.py` и тестовые вызовы). Удалить `_SourceAdapter` и `_detect_adapter`
   (экземпляры тоже), в `convert.py` диспетчеризация прямыми проверками с
   точным сохранением прежнего порядка ветвей GitHub → Habr(crawl) → generic.
   Все внешние обращения/патчи из `grep` по `tests/`/`src/` учесть. Коммит
   после `ACCEPT` и побайтового гейта.

### Батч 4 — Standards 4, 12, 13 (стриминг картинок, дедуп обходов, `habr.py`)

1. Общий HTTP/redirect-стриминг в `fetch.py` для использования в `images.py`
   `_fetch_image_bytes`: `str(exc)` ошибок через `_display_url`, `location`
   через `.strip()`, лимит редиректов из настроек (сверить с тестами
   `test_images.py`, не сломать их ожидания молча), без внешнего вызова
   `session._wait_for_host`. Все бюджеты (50 файлов / 3 MiB / 30 MiB), проверки
   сигнатур/MIME, allowlist хостов, dedup и тексты warnings, кроме очистки
   кредов через `_display_url`, сохраняются. Тест на отсутствие userinfo в
   warning при ошибке картинки.
2. Общий хелпер `_collect_unique_authors` для `convert.py` и `crawl.py`, единый
   внутренний вызов `_process_images` для списка статей/глав вместо 5 копий, и
   общий скелет FIFO BFS (очередь, `preloaded`, fetch/`_unavailable_article`/
   `CrawlLimitError`, проверка глубины и лимита `CRAWL_MAX_DOCUMENTS` с тем же
   текстом ошибки и порядком проверок) с колбэками различий GitHub и Habr.
3. Выделить `src/html2fb2/habr.py` (URL-парсеры с `settings.HABR_PAGE_HOSTS`,
   правила серий/конфликтов, `_extract_habr_article`, локализация и зачистка
   навигации с `_cleanup_orphan_punctuation` из батча 1). В `extract.py`
   остаются generic/Tilda и `extract_article` с прежним порядком маршрутизации.
   Граф импортов направленный без циклов; все `monkeypatch` и импорты
   `html2fb2.extract.*` из тестов/`src` проверены `grep` и продолжают работать
   (реэкспорт или корректный модульный вызов `habr.*`). Коммит после `ACCEPT`
   и побайтового гейта (XML + warnings + журнал URL запросов; проверка wheel с
   `habr.py` вне репо).

### Батч 5 — Standards 14 (тестовая инфраструктура в `conftest.py`)

1. `tests/conftest.py` (+ `tests/helpers.py` при необходимости, без
   `sys.path.insert`): единые `validate_against_xsd` с кэшированной на всю
   сессию `etree.XMLSchema` (сохраняет `pytest.skip` при отсутствии XSD и
   реальную проверку — проверить отрицательным контролем), `parse_fb2`,
   `normalize_text`, `load_fixture`, `make_client` (с сохранением сигнатур
   вызовов). Общие функции импортируются в тестах вместо 6 локальных копий.
2. Единый `freezetime` с возвращаемым `(sleeps, clock)` (поправить распаковку в
   тесте `test_github_adapter.py` без ослабления ассертов).
3. Загрузка скриптов `.opencode/skills/fb-skill/scripts/` в одном месте через
   `importlib.util.spec_from_file_location` с регистрацией в `sys.modules` под
   исходными именами (`fb2_utils` первым, затем зависимые модули) — без
   `sys.path.insert`, с сохранением идентичности объектов/исключений.
4. В `test_mermaid_assets.py` заменить `monkeypatch.undo()` на
   `with monkeypatch.context() as m:` с проверкой восстановления `<image>`
   после выхода из блока. Гейт: список nodeid `pytest --collect-only` до и
   после батча совпадает 1-в-1; `uv run pytest -q` зелёный. Коммит после
   `ACCEPT`.

### Финализация и закрытие плана (после мержа реализации, отдельной веткой)

По практике планов 0019–0021: основная ветка мержится с `0022` в `in-progress`
после зелёного CI; затем отдельная ветка `docs/close-plan-0022` от обновлённого
`main` переводит `0022` в `done` с разделом «Результат» (merge SHA, номер PR,
CI runs `tests`+`posix` с полным suite на Ubuntu, коммиты/модели/вердикты
спарринга, числа тестов, итоги побайтовых гейтов и перечень осознанно оставшихся
пунктов) и обновляет `HANDOFF.md` (карта модулей с `habr.py`, проверки с
полным `posix` CI, закрытые и оставшиеся замечания) и `plans/README.md`.

## Проверка

- На каждом батче `CODE_GATE` оркестратора: `git status`/`git diff` на границы
  файлов, `uv run pytest -q` (Windows) зелёный, `git diff --check` чистый,
  независимые поведенческие скрипты вне репозитория; Reviewer `ACCEPT`.
- На батчах 3–4 — побайтовый слепок XML/warnings/URL запросов на offline
  fixtures (с фиксированной датой) до и после батча: совпадение 100%.
- На батче 5 — список nodeid `--collect-only` до/после совпадает 1-в-1 и
  отрицательный контроль общей XSD отвергает невалидный XML.
- Перед PR: `uv run --locked pytest -q`, `uv lock --check`, `git diff --check`
  зелёные; `uv build --out-dir` вне репо содержит `habr.py`, `mermaid_assets.py`,
  все 12 Mermaid PNG и схему 4; пересобранная книга Harness_ru — `VALID`,
  13 `<image>`/13 `<binary>` побайтово равны ассетам, `flowchart`/`stateDiagram`
  в `<body>` нет, 0 dangling внутренних ссылок (прежние 55 или больше только
  за счёт новых валидных ссылок из slug с `_` — проверить списком).
- В PR на GitHub до включения auto-merge: `tests` (Windows) и `posix`
  (Ubuntu, полный `pytest -q`) — `SUCCESS`. После `MERGED` — возврат в `main`
  (`ff-only`), удаление веток и smoke `uv run pytest -q`.

## Критерии готовности

- Все пункты объёма (Spec 1–4, Standards 1–3 и smells 4, 6–15) закрыты и
  покрыты зелёными тестами без ослабления существующих проверок.
- Пункты «Вне объёма» не изменялись (`pyproject.toml`, `uv.lock`, README
  источника, PNG-ассеты, `srcset`, `USER_AGENT`/версия, вложенные `<ul>`).
- Спарринг всех 5 батчей завершён вердиктом `ACCEPT` моделей OpenCode Go с
  соблюдением лимита ≤3 итераций Coder на батч.
- CI `tests` и `posix` (полный suite) зелёные в PR реализации и на `main`
  после слияния; план в итоговом `main` — `done` с «Результатом».

## Вне объёма

- Разбор и скоринг `srcset` и tie-break `<img>`/`<picture>` (Standards 5).
- Источник версии и литерал `html2fb2/0.1` в `USER_AGENT` (Standards 16).
- Рекурсивная локализация вложенных `<ul>` в оглавлении части 1 (план 0006).
- Прочие старые follow-up (`compare_text` vs `U+00B7`, настройка `ruff` и т.д.).

## Риски

- Большой суммарный diff (фиксы + рефакторинги + `conftest.py`): снимается
  разбиением на 5 последовательных коммитов-батчей с ревью и побайтовыми
  гейтами после каждого рефакторинг-батча.
- Разрыв швов `monkeypatch` при переносе в `habr.py`/`model.py`/`fetch.py`:
  grep всех патчей до переноса, сохранение модульных имён/реэкспортов или
  корректный модульный вызов `habr.*`, прогон полного suite.
- Скрытое изменение лимитов/текстов при обобщении BFS и image-стриминга:
  сохранение FIFO-порядка, порядка проверок бюджета, текстов `CrawlLimitError`
  и формата warnings, проверка журнала запросов на `MockTransport`.
- Первый полный прогон `pytest` на Ubuntu в `posix`: аудит тестов в батче 2 и
  ожидание зелёных CI до включения auto-merge.

## Результат

- Реализация слита в `main` через PR #24 (squash `7c6d423`); CI `tests` и
  `posix` зелёные (run `51728583769`), `approve` пропущен по правилу
  self-approval. Ветка `fix/0022-review-remediations` удалена локально и на
  remote, `main` обновлён ff-only.
- Коммиты: `16fe7bc` (план), `7fed259` (батч 1, Spec 1–4),
  `e06f17b` (батч 2, Standards 1–3), `55e73c8` (батч 3, Standards 6–11, 15),
  `ea813a0` (батч 4, Standards 4, 12, 13), `160b177` (батч 5, Standards 14 +
  два minor батча 4).
- Спарринг: Coder всех 5 батчей — `opencode-go/deepseek-v4.1-flash` → `DONE`
  (по 1 итерации); Reviewer батчей 1–4 — `opencode-go/minimax-m3.1-flash` →
  `ACCEPT` (5, 2, 1 и 2 minor соответственно); для батча 5 платный запуск
  Reviewer упёрся в недельный лимит OpenCode Go — по команде пользователя
  включён бесплатный режим, Reviewer `opencode/muse-ember-1.1-free` →
  `ACCEPT` (0 findings). Два minor батча 4 (пустая строка в `habr.py`,
  `typing.TypeVar` → PEP 695 в `_run_bfs_articles`) закрыты в батче 5.
- Тесты: `uv run --locked pytest -q` → `270 passed, 1 skipped` (Windows;
  skip — POSIX file mode check в `test_fb_skill_scripts.py`); +13 тестов
  (батч 1 — 4, батч 2 — 7, батч 4 — 2); список nodeid в батче 5 совпал 1-в-1
  (271). CI-job `posix` с батча 2 запускает полный `uv run --locked pytest -q`
  на Ubuntu и зелёный в PR #24.
- Побайтовые гейты: 11 офлайн-сценариев (SHA-256 XML, warnings и журнал URL
  запросов) — батч 3: 8/8; батч 4: 10/11 идентичны, единственное отличие —
  ожидаемое успешное скачивание цепочки редиректов после `.strip()` у
  `Location`; батч 5 и финальный слепок перед PR — 11/11 совпадение.
- `validate_against_xsd` с кэшированной XSD-схемой: после двух валидаций
  `misses=1`; отрицательный контроль отвергает невалидный XML.
- Wheel (`uv build --out-dir` вне репо) содержит `html2fb2/habr.py`,
  `mermaid_assets.py`, все 12 Mermaid PNG и схему 4; `uv lock --check` и
  `git diff --check` чистые.
- Пересобранная книга
  `Out/Harness Engenerring - полный курс на русском -Github-justxor.fb2`
  (README-only режим, как в планах 0019–0021) — `validate_fb2.py` → `VALID`:
  59 `<section id>`, 13 `<image>`/13 `<binary>` побайтово равны ассетам,
  55 внутренних ссылок на секции + 13 на изображения, 0 dangling,
  `flowchart`/`stateDiagram` в `<body>` нет; от прежней книги отличается
  только `<date>`. Живая сборка с `--crawl --images` (2 909 421 байт,
  62 `<section id>`) побайтово совпала со сборкой `origin/main` до плана 0022.
- Осознанно оставшиеся пункты: `srcset` (Standards 5), `USER_AGENT`/версия
  (Standards 16), вложенные `<ul>` (0006) и прежние follow-up
  (`compare_text` vs `U+00B7`, настройка `ruff`).
