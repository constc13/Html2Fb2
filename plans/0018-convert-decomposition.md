# 0018. Декомпозиция convert.py и дедуп fetch-циклов

- **Проект:** Html2Fb2
- **Дата:** 2026-12-24
- **Статус:** done
- **Remote:** `constc13/Html2Fb2`
- **Основание:** раздел «Остаточные замечания / follow-up» в `HANDOFF.md`
  после планов 0016–0017
- **База на момент планирования:** `main` (`a843582`)
- **Ветка:** `refactor/0018-convert-decomposition`

## Наблюдения

- `src/html2fb2/convert.py` — 5553 строки и ≥6 ответственностей, разделённых
  секционными комментариями: загрузка источников (123–522), модель
  данных (377–608), HTML-extraction (609–2778), FB2-рендеринг
  (2779–3384), markdown-конвертер (3385–3971), адаптеры/обход
  (3972–4798), изображения (4802–5175), пайплайн/CLI-фасад (5176–5553).
- Швы тестов, которые обязана сохранить декомпозиция:
  - `monkeypatch.setattr("html2fb2.convert.fetch_html", …)` (test_cli.py ×5);
  - `monkeypatch.setattr(convert, "IMAGE_MAX_TOTAL_BYTES"|"IMAGE_MAX_COUNT", …)`
    (test_images.py), `convert, "CRAWL_MAX_PAGE_BYTES"|"CRAWL_MAX_TOTAL_BYTES"`
    (test_habr_crawl.py ×4) — патч атрибута модуля `convert`, код обязан
    читать значения динамически;
  - `time.sleep`/`time.monotonic` патчатся в модуле `time` (test_images,
    test_habr_crawl, test_github_adapter) — submodule-и используют `time.`
    через импорт модуля, совместимо;
  - прямые импорты `from html2fb2.convert import …` во всех 9 тест-файлах.
- `fetch_text` (~90 строк) и `fetch_bytes` (~50) дублируют заголовки,
  redirect-политику через общий `_stream_with_redirects` и цепочку
  `except httpx.*`; расхождение обработки ошибок при правках легко
  разъезжается (замечание Reviewer 0017).
- Публичный API: `cli.py` импортирует из `convert` только
  `ConversionError, save_fb2`; остальное используется тестами и является
  внутренним.

## Цель

Разнести `convert.py` по модулям пакета `html2fb2` **строго без изменения
поведения** (вывод побайтно идентичен на всех fixtures и живых сценариях),
устранить дублирование `fetch_text`/`fetch_bytes` и сузить каждый модуль
одной ответственностью. Изменение механическое: никакого рефакторинга
логики, переименований функций или смены сигнатур внутри шага.

## Границы и решения

- **Целевая структура:**
  - `html2fb2/model.py` — dataclass'ы модели (Text…Article, Book, ChapterLink),
    без зависимостей кроме stdlib;
  - `html2fb2/settings.py` — константы лимитов/хостов/UA
    (`CRAWL_*`, `IMAGE_*`, `*_PAGE_HOSTS`, `HABR_PAGE_HOSTS`,
    `IMAGE_HOSTS_BY_SITE`, `USER_AGENT`, `DEFAULT_*`, `FB2_NS`, `XLINK_NS`,
    `TABLE_MAX_*`). Весь код читает их как атрибуты модуля
    (`settings.CRAWL_MAX_PAGE_BYTES`) — иначе монкейпатчи тестов перестанут
    влиять;
  - `html2fb2/errors.py` — `ConversionError` и семейство (или `settings`/`errors`
    одним `base.py` — на усмотрение реализации, фиксируется в PR);
  - `html2fb2/fetch.py` — загрузка источников (`fetch_html`,
    `_fetch_html_with_final_url`, `read_url_file`, `_load_source_html`),
    `_CrawlSession` с объединённым внутренним хелпером стриминга для
    `fetch_text`/`fetch_bytes` (параметр `max_bytes`, `count_in_budget: bool`,
    `optional`, `accept`), `_stream_with_redirects`;
  - `html2fb2/markdown.py` — `_markdown_to_html` и всё `# Markdown to HTML`;
  - `html2fb2/extract.py` — BeautifulSoup-extraction (Habr/generic/Tilda) и
    `_SKIP_*`/узлы;
  - `html2fb2/render.py` — FB2-рендеринг: `render_fb2`, `render_book_fb2`,
    таблицы, `_append_binaries`, `_image_binary_id`;
  - `html2fb2/images.py` — image-пайплайн: `_process_images`,
    `_fetch_image_bytes`, бюджеты/хосты/сигнатуры;
  - `html2fb2/crawl.py` — адаптеры источников, Habr-обход, GitHub-обход,
    `_discover_github_readme`;
  - `html2fb2/convert.py` — фасад: `save_fb2`, `convert_source`,
    `html_to_fb2`, `_build_book` (Habr-серии) + реэкспорт имён, импортируемых
    тестами/CLI.
  Имена модулей могут быть уточнены по факту циклических зависимостей,
  но фасад `convert.py` с реэкспортом — обязательное условие.
- **Порядок шагов (каждый — отдельный коммит, полный suite зелёный):**
  1. `settings.py`/`errors.py` + динамическое чтение констант; тесты
     переключаются на патч `html2fb2.settings` (или остаются на реэкспорте
     `convert`, если он проброшен через `sys.modules`-трюк — запрещён;
     честный вариант: патчи в тестах указывают на `settings`, asserts не
     ослабляются);
  2. `model.py`;
  3. `markdown.py` (лист с 3385, внешних зависимостей почти нет);
  4. `fetch.py` + **дедуп `fetch_text`/`fetch_bytes` в один стрим-хелпер**;
  5. `render.py`;
  6. `extract.py`;
  7. `images.py`;
  8. `crawl.py`;
  9. `convert.py` сужается до фасада/пайплайна; обновляются импорты в
     `cli.py` (можно оставить через фасад).
  Допускается объединять шаги 2+3 и аналогичные соседние, если это уменьшает
  diff.
- **Реэкспорт в фасаде** — только то, что реально импортируется из `convert`
  снаружи (тесты/CLI), без «на всякий случай».
- **Вне объёма (осознанно):**
  - сид `--crawl` по URL вне Habr/GitHub (generic-одиночный путь с
    `follow_redirects=True`) остаётся как есть: это предсуществующая
    одиночная загрузка пользовательского URL, легальные кросс-домен
    редиректы в ней — фича; формулировка критерия 0017 уже уточнена в
    `HANDOFF.md`;
  - rate limit анонимного GitHub API — оставляем текстовую `FetchError`;
  - правки логики extraction/crawl/markdown/images любые объёмы;
  - поддержка новых сайтов.

## Шаги

1. Зафиксировать базовый слепок вывода: прогон `html_to_fb2` на всех HTML/MD
   fixtures и `.url`-примере в `tests/`-скрипте или временной папке; хеши
   положить в описание PR (не в репозиторий).
2. Выполнить декомпозицию по порядку выше; после каждого коммита —
   `uv run pytest -q -p no:cacheprovider` + сверка хешей Слепка.
3. Дедуп стрим-хелпера: один общий цикл, все текущие коды ошибок и
   сообщения сохраняются 1-в-1 (проверка диффом сообщений).
4. Обновить `HANDOFF.md` (структура файлов, счётчики, след: follow-up о
   декомпозиции закрыт).
5. Проверка PR: полный suite, `uv lock --check`, `git diff --check`,
   live-смоук одиночной статьи (XSD VALID).

## Проверка

- `uv run --no-sync pytest -q -p no:cacheprovider` — зелёный на каждом
  коммите (база 235 passed, 1 skipped; число не меняется — новых
  фич нет; допускается перенос/минимальная правка target'ов монкейпатчей).
- Побайтовая идентичность вывода на всех fixtures против base-слепка.
- `uv lock --check`, `git diff --check`.
- CI `tests` + `posix` зелёные.

## Критерии готовности

- `convert.py` ≤ ~900 строк (фасад + пайплайн + сборка книги);
- каждая ответственность в своём модуле; ни один модуль не > ~1400 строк;
- `fetch_text`/`fetch_bytes` поверх одного стрим-хелпера, без дублирования
  except-цепочек;
- тесты проходят без изменения set'а проверок; патч-швы (`fetch_html` в
  `convert`, лимиты в `settings`) задокументированы в `HANDOFF.md`;
- публичный CLI/API (`html2fb2.convert.save_fb2`, `convert_source`,
  `ConversionError`) без изменений; поведение побайтно прежнее.

## Вне объёма

- Любые поведенческие изменения (в том числе закрытие residual-пунктов
  `HANDOFF.md`, отмеченных выше как принятые).
- Покрытие модульных границ публичными контрактами/`__all__` — по минимуму.

## Результат

- Реализовано в PR #15 (rebase-merge `7e3ce59`): `convert.py` 5553 → 465
  строк; модули `settings.py` (74), `errors.py` (30), `model.py` (148),
  `text.py` (105), `fetch.py` (~530, дедуп `fetch_text`/`fetch_bytes` в
  `_fetch_raw`), `markdown.py` (593), `extract.py` (1143) + `html_blocks.py`
  (979), `render.py` (622), `images.py` (397), `crawl.py` (772); циклов
  импортов нет; константы читаются динамически (`settings.X`).
- Отступления от буквального списка модулей плана (зафиксированы в PR):
  заведены `text.py` и `html_blocks.py` для ацикличности и лимита ≤1400;
  `_normalize_image_url` переехал в `images.py`, `_chapter_anchor` остался
  в `extract.py` — переносы без правок.
- Побайтовая нейтральность подтверждена дважды: хеш-слепок `html_to_fb2` на
  всех `tests/fixtures/*.html` против базы `a843582` — IDENTICAL (включая
  штатные `ExtractionError`/`FetchError`), дифференциальная проба
  база↔HEAD по 21 сетевому сценарию `MockTransport` — совпали все; все 215
  определений перенесены 1-в-1.
- Проверки: `uv run --no-sync pytest -q` → 237 passed, 1 skipped (235 базы
  + 2 регресс-теста декодирования) на HEAD и на промежуточных коммитах;
  CI `tests` + `posix` зелёные; `uv lock --check`, `git diff --check` по
  диапазону чисты; live: одиночная статья — XSD VALID.
- Sparring: Coder `opencode-go/deepseek-v4.1-flash` ×2 итерации; Reviewer
  `opencode-go/minimax-m3.1-flash` — раунд 1 `CHANGES_REQUESTED` (blocker:
  дедуп менял тип ошибки декодирования; закрыт в `0a54ef1`), раунд 2
  `ACCEPT` (4 minor).
- Остаточные minors (приняты, в `HANDOFF.md`): `ruff F401` на реэкспортах
  фасада при будущем lint-гейте (`__all__`); аннотация `list[Inline]` у
  `_iter_inline_links`; тексты внутренних `RuntimeError`; усиление
  `match="Некорректный URL"` в регресс-тесте.
