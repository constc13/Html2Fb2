# AGENTS.md

## Project

HTML → FB2 converter. Python 3.13, uv, src-layout.

## Commands

- `uv sync` — install dependencies
- `uv run pytest -q` — the one check command
- `uv run html2fb2 <url>` — CLI

## Layout

- `src/html2fb2/` — package code (`cli.py`, `convert.py`)
- `tests/` — pytest tests
- `In/` — local URL sources (gitignored)
- `Out/` — local FB2 output (gitignored)
- `docs/raw/`, `docs/wiki/` — project wiki (see below)

## Rules

- UTF-8 everywhere.
- Never commit `In/`, `Out/` or `init.txt`.
- Keep changes small and consistent with the existing style.
- Plans live in `plans/`, named `NNNN-short-name.md` and numbered
  sequentially from `0001` (see `plans/README.md`).

## Docs (karpathy-docs schema)

- `docs/raw/` — immutable raw sources (articles, notes, links). Never edit.
- `docs/wiki/` — LLM-maintained pages: `index.md` (catalog), `log.md`
  (append-only chronology), entity/concept pages.
- Workflow:
  - ingest: new file in `docs/raw/` → summary page + update index, log and
    affected pages.
  - query: answer from the wiki via `index.md`; file useful answers back as
    pages.
  - lint: check contradictions, stale claims, orphan pages, missing pages and
    cross-links.
- Log entries use the prefix `## [YYYY-MM-DD] ingest | Title`.
