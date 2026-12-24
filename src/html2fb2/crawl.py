"""Source adapters, GitHub README and bounded crawling."""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from urllib.parse import parse_qs, quote, unquote, urlsplit

import httpx

from html2fb2 import settings
from html2fb2.errors import (
    CrawlLimitError,
    ExtractionError,
    FetchError,
    _CrossHostRedirectError,
)
from html2fb2.extract import (
    _article_key,
    _iter_inline_links,
    _parse_habr_article_url,
    _parse_habr_bare_article_id,
    extract_article,
)
from html2fb2.fetch import (
    _CrawlSession,
    _display_url,
    _use_client,
)
from html2fb2.images import _process_images
from html2fb2.markdown import (
    _analyze_markdown,
    _markdown_to_html,
    _md_fragment_key,
)
from html2fb2.model import (
    Article,
    Block,
    Book,
    Link,
    ListBlock,
    Paragraph,
    Subtitle,
    TableBlock,
    Text,
)
from html2fb2.render import render_book_fb2, render_fb2


@dataclass(frozen=True, slots=True)
class ConversionResult:
    xml: str
    warnings: list[str]


@dataclass(frozen=True, slots=True)
class _SourceAdapter:
    name: str
    matches: Callable[[str | None], bool]


@dataclass(frozen=True, slots=True)
class _GitHubRepo:
    owner: str
    repo: str

    @property
    def url(self) -> str:
        return f"https://github.com/{self.owner}/{self.repo}"

    @property
    def slug(self) -> str:
        return f"{self.owner}/{self.repo}"


@dataclass(frozen=True, slots=True)
class _GitHubDoc:
    repo: _GitHubRepo
    ref: str
    path: str

    @property
    def blob_url(self) -> str:
        encoded = quote(self.path, safe="/")
        return f"{self.repo.url}/blob/{self.ref}/{encoded}"

    @property
    def raw_url(self) -> str:
        encoded = quote(self.path, safe="/")
        return (
            f"https://raw.githubusercontent.com/{self.repo.owner}/"
            f"{self.repo.repo}/{self.ref}/{encoded}"
        )


def _parse_github_repo_url(url: str) -> _GitHubRepo | None:
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if (parts.hostname or "").lower() not in ("github.com", "www.github.com"):
        return None
    segments = [unquote(segment) for segment in parts.path.split("/") if segment]
    if len(segments) != 2:
        return None
    owner, repo = segments
    if repo.lower().endswith(".git"):
        repo = repo[:-4]
    if not owner or not repo or owner in (".", "..") or repo in (".", ".."):
        return None
    return _GitHubRepo(owner=owner, repo=repo)


def _is_github_source(url: str | None) -> bool:
    return url is not None and _parse_github_repo_url(url) is not None


def _is_habr_source(url: str | None) -> bool:
    if url is None:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (parts.hostname or "").lower() in ("habr.com", "www.habr.com")


_GITHUB_ADAPTER = _SourceAdapter("github", _is_github_source)
_HABR_ADAPTER = _SourceAdapter("habr", _is_habr_source)
_GENERIC_ADAPTER = _SourceAdapter("generic", lambda _url: True)


def _detect_adapter(url: str | None) -> _SourceAdapter:
    if _GITHUB_ADAPTER.matches(url):
        return _GITHUB_ADAPTER
    if _HABR_ADAPTER.matches(url):
        return _HABR_ADAPTER
    return _GENERIC_ADAPTER






def _resolve_repo_relative(path: str) -> str | None:
    if "\\" in path:
        path = path.replace("\\", "/")
    if path.startswith("/"):
        joined = path.lstrip("/")
    else:
        joined = path
    if not joined:
        return ""
    normalized = posixpath.normpath(joined)
    if normalized == ".":
        return ""
    if (
        normalized == ".."
        or normalized.startswith("../")
        or normalized.startswith("/")
    ):
        return None
    return normalized


def _resolve_markdown_href(
    kind: str,
    href: str,
    *,
    doc: _GitHubDoc,
    warnings: list[str],
    anchors: Mapping[str, str] | None = None,
) -> str | None:
    value = href.strip()
    if not value:
        return None
    if value.startswith("#"):
        if kind != "link" or not anchors:
            return None
        fragment = _md_fragment_key(value)
        anchor = anchors.get(fragment) if fragment is not None else None
        return f"#{anchor}" if anchor else None
    lower = value.lower()
    if lower.startswith(("javascript:", "data:", "vbscript:")):
        return None
    if lower.startswith("mailto:"):
        return value if kind == "link" else None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    if parts.scheme:
        if parts.scheme.lower() in ("http", "https") and parts.netloc:
            return value
        return None
    if parts.netloc:
        return None
    raw_path = unquote(parts.path)
    base = "" if raw_path.startswith("/") else posixpath.dirname(doc.path)
    candidate = raw_path.lstrip("/") if raw_path.startswith("/") else (
        posixpath.join(base, raw_path) if base else raw_path
    )
    normalized = _resolve_repo_relative(candidate)
    if normalized is None:
        warnings.append(
            f"Пропущена ссылка за пределы репозитория: {value}"
        )
        return None
    suffix = ""
    if parts.query:
        suffix += f"?{parts.query}"
    if parts.fragment:
        suffix += f"#{parts.fragment}"
    encoded = quote(normalized, safe="/")
    if kind == "image":
        if not normalized:
            return None
        return (
            f"https://raw.githubusercontent.com/{doc.repo.owner}/{doc.repo.repo}/"
            f"{doc.ref}/{encoded}{suffix}"
        )
    if not normalized and not raw_path:
        return f"{doc.repo.url}{suffix}"
    if raw_path.endswith("/") or not normalized:
        tree = f"{doc.repo.url}/tree/{doc.ref}"
        if encoded:
            tree += f"/{encoded}"
        return f"{tree}{suffix}"
    return f"{doc.repo.url}/blob/{doc.ref}/{encoded}{suffix}"


def _parse_github_doc_link(
    href: str, repo: _GitHubRepo, ref: str
) -> str | None:
    try:
        parts = urlsplit(href)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    segments = [unquote(segment) for segment in parts.path.split("/") if segment]
    ref_parts = ref.split("/")
    path = ""
    if host in ("github.com", "www.github.com"):
        path_start = 3 + len(ref_parts)
        if len(segments) <= path_start or segments[2].lower() != "blob":
            return None
        if (
            segments[0].casefold() != repo.owner.casefold()
            or segments[1].casefold() != repo.repo.casefold()
            or segments[3:path_start] != ref_parts
        ):
            return None
        path = "/".join(segments[path_start:])
    elif host == "raw.githubusercontent.com":
        path_start = 2 + len(ref_parts)
        if len(segments) <= path_start:
            return None
        if (
            segments[0].casefold() != repo.owner.casefold()
            or segments[1].casefold() != repo.repo.casefold()
            or segments[2:path_start] != ref_parts
        ):
            return None
        path = "/".join(segments[path_start:])
    else:
        return None
    normalized = _resolve_repo_relative(path)
    if not normalized:
        return None
    if not normalized.lower().endswith((".md", ".markdown")):
        return None
    return normalized


def _iter_block_links(blocks: Sequence[Block]) -> Iterator[Link]:
    for block in blocks:
        if isinstance(block, Paragraph):
            yield from _iter_inline_links(block.inlines)
        elif isinstance(block, Subtitle):
            yield from _iter_inline_links(block.inlines)
        elif isinstance(block, ListBlock):
            for item in block.items:
                yield from _iter_inline_links(item.inlines)
                for child in item.children:
                    yield from _iter_block_links([child])
        elif isinstance(block, TableBlock):
            for row in block.rows:
                for cell in row.cells:
                    yield from _iter_inline_links(cell.inlines)


def _github_doc_anchor_prefix(path: str) -> str:
    normalized = path.strip("/").replace("\\", "/")
    digest = hashlib.sha1(normalized.encode("utf-8")).hexdigest()[:8]
    slug = re.sub(r"[^0-9A-Za-z]+", "-", normalized.lower()).strip("-")
    slug = slug[:40].rstrip("-") or "doc"
    return f"gh-{slug}-{digest}--"


def _github_article(
    doc: _GitHubDoc,
    markdown: str,
    *,
    source_url: str,
    include_images: bool,
    warnings: list[str],
) -> Article:
    fallback_title = doc.repo.slug if doc.path.lower() == "readme.md" else (
        posixpath.splitext(posixpath.basename(doc.path))[0] or doc.path
    )

    analysis = _analyze_markdown(
        markdown,
        anchor_prefix=_github_doc_anchor_prefix(doc.path),
    )

    def resolver(kind: str, href: str) -> str | None:
        return _resolve_markdown_href(
            kind,
            href,
            doc=doc,
            warnings=warnings,
            anchors=analysis.anchors,
        )

    html, _title = _markdown_to_html(
        markdown,
        fallback_title=fallback_title,
        author=doc.repo.owner,
        resolver=resolver,
        analysis=analysis,
    )
    return extract_article(html, source_url, include_images=include_images)


def _parse_github_readme_download_url(
    download_url: str, repo: _GitHubRepo
) -> tuple[str, str] | None:
    try:
        parts = urlsplit(download_url)
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https"):
        return None
    if (parts.hostname or "").lower() != "raw.githubusercontent.com":
        return None
    segments = [
        unquote(segment) for segment in parts.path.split("/") if segment
    ]
    if len(segments) < 4:
        return None
    owner, repo_name, ref = segments[0], segments[1], segments[2]
    if (
        owner.casefold() != repo.owner.casefold()
        or repo_name.casefold() != repo.repo.casefold()
        or not ref
    ):
        return None
    path = _resolve_repo_relative("/".join(segments[3:]))
    if not path:
        return None
    return ref, path


def _github_api_ref(metadata: dict[str, object]) -> str | None:
    candidates: list[object] = [metadata.get("url")]
    links = metadata.get("_links")
    if isinstance(links, dict):
        self_link = links.get("self")
        if isinstance(self_link, dict):
            candidates.append(self_link.get("href"))
        else:
            candidates.append(self_link)
    for candidate in candidates:
        if not isinstance(candidate, str) or not candidate:
            continue
        try:
            parts = urlsplit(candidate)
        except ValueError:
            continue
        values = parse_qs(parts.query).get("ref")
        if values and values[0]:
            return values[0]
    return None


def _validate_github_api_path(value: object) -> str | None:
    if not isinstance(value, str) or not value or value.startswith("/"):
        return None
    if "\\" in value:
        return None
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    if posixpath.normpath(value) != value:
        return None
    return value


def _discover_github_readme(
    session: _CrawlSession, repo: _GitHubRepo
) -> tuple[str, str, str]:
    accept = "text/markdown,text/plain;q=0.9,*/*;q=0.5"
    # Fast path keeps the common case at one or two raw requests.
    for ref in ("main", "master"):
        doc = _GitHubDoc(repo=repo, ref=ref, path="README.md")
        result = session.fetch_text(
            doc.raw_url,
            accept=accept,
            optional=True,
            allowed_hosts=settings.GITHUB_PAGE_HOSTS,
        )
        if result is not None:
            return ref, "README.md", result[0]
    absence = f"Не удалось найти README.md в репозитории {repo.slug}"
    api_url = f"https://api.github.com/repos/{repo.owner}/{repo.repo}/readme"
    try:
        metadata_raw, _ = session.fetch_bytes(
            api_url,
            accept="application/vnd.github+json",
            allowed_hosts=settings.GITHUB_API_HOSTS,
            max_bytes=settings.GITHUB_API_MAX_METADATA_BYTES,
        )
    except _CrossHostRedirectError:
        raise
    except FetchError as exc:
        raise FetchError(f"{absence}: {exc}") from exc
    try:
        metadata = json.loads(metadata_raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise FetchError(f"{absence}: GitHub API вернул некорректный JSON") from exc
    if not isinstance(metadata, dict):
        raise FetchError(f"{absence}: GitHub API вернул некорректные метаданные")
    download_url = metadata.get("download_url")
    if not isinstance(download_url, str) or not download_url:
        raise FetchError(f"{absence}: GitHub API не вернул download_url")
    parsed = _parse_github_readme_download_url(download_url, repo)
    if parsed is None:
        raise FetchError(
            f"{absence}: GitHub API вернул некорректный download_url "
            f"{_display_url(download_url)}"
        )
    raw_path = metadata.get("path")
    metadata_path: str | None = None
    if raw_path is not None:
        metadata_path = _validate_github_api_path(raw_path)
        if metadata_path is None:
            raise FetchError(
                f"{absence}: GitHub API вернул некорректный path "
                f"{raw_path!r}"
            )
    metadata_ref = _github_api_ref(metadata)
    if metadata_ref is not None and metadata_path is not None:
        ref, path = metadata_ref, metadata_path
    else:
        ref, path = parsed
    doc = _GitHubDoc(repo=repo, ref=ref, path=path)
    result = session.fetch_text(
        doc.raw_url,
        accept=accept,
        allowed_hosts=settings.GITHUB_PAGE_HOSTS,
    )
    assert result is not None
    return ref, path, result[0]


def _unavailable_article(
    url: str, *, reason: str, title: str = "Недоступный материал"
) -> Article:
    display_url = _display_url(url)
    note = "Материал недоступен"
    if reason:
        note += f": {reason}"
    return Article(
        title=title,
        author="",
        published=None,
        published_text="",
        lang=settings.DEFAULT_LANG,
        genre=settings.DEFAULT_GENRE,
        source_url=display_url,
        annotation=None,
        blocks=[
            Paragraph([Text(note)]),
            Paragraph([Link(display_url, [Text(display_url)])]),
        ],
    )


def _collection_book(
    chapters: list[Article],
    *,
    title: str,
    source_url: str,
    lang: str = "",
    genre: str = "",
) -> Book:
    authors: list[str] = []
    for chapter in chapters:
        author = chapter.author.strip()
        if author and author not in authors:
            authors.append(author)
    if not authors:
        authors.append(settings.NEUTRAL_AUTHOR)
    first = chapters[0]
    return Book(
        title=title or first.title,
        authors=authors,
        lang=lang or first.lang or settings.DEFAULT_LANG,
        genre=genre or first.genre or settings.DEFAULT_GENRE,
        source_url=source_url,
        chapters=chapters,
    )


def _convert_github(
    repo: _GitHubRepo,
    *,
    source_url: str,
    crawl: bool,
    images: bool,
    client: httpx.Client | None,
    timeout: float,
    warnings: list[str],
    extra_image_hosts: frozenset[str] = frozenset(),
) -> ConversionResult:
    with _use_client(client, timeout) as http_client:
        session = _CrawlSession(client=http_client, timeout=timeout)
        try:
            ref, readme_path, readme_text = _discover_github_readme(session, repo)
        except _CrossHostRedirectError as exc:
            warnings.append(f"Недоступен документ {repo.url}: {exc}")
            placeholder = _unavailable_article(
                repo.url, reason=str(exc), title=repo.slug
            )
            if crawl:
                book = _collection_book(
                    [placeholder], title=placeholder.title, source_url=repo.url
                )
                return ConversionResult(render_book_fb2(book), warnings)
            return ConversionResult(render_fb2(placeholder), warnings)
        start_doc = _GitHubDoc(repo=repo, ref=ref, path=readme_path)
        if not crawl:
            article = _github_article(
                start_doc,
                readme_text,
                source_url=repo.url,
                include_images=images,
                warnings=warnings,
            )
            articles = [article]
            if images:
                _process_images(
                    articles,
                    client=http_client,
                    timeout=timeout,
                    warnings=warnings,
                    extra_image_hosts=extra_image_hosts,
                    session=session,
                )
            return ConversionResult(render_fb2(article), warnings)

        articles: list[Article] = []
        queue: list[tuple[_GitHubDoc, int, str | None]] = [
            (start_doc, 0, readme_text)
        ]
        scheduled: set[str] = {start_doc.path}
        while queue:
            doc, depth, preloaded = queue.pop(0)
            if preloaded is not None:
                markdown = preloaded
            else:
                try:
                    fetched = session.fetch_text(
                        doc.raw_url,
                        accept="text/markdown,text/plain;q=0.9,*/*;q=0.5",
                        allowed_hosts=settings.GITHUB_PAGE_HOSTS,
                    )
                    assert fetched is not None
                    markdown = fetched[0]
                except CrawlLimitError:
                    raise
                except FetchError as exc:
                    warnings.append(
                        f"Недоступен документ {doc.blob_url}: {exc}"
                    )
                    articles.append(
                        _unavailable_article(
                            doc.blob_url,
                            reason=str(exc),
                            title=posixpath.basename(doc.path),
                        )
                    )
                    continue
            try:
                article = _github_article(
                    doc,
                    markdown,
                    source_url=repo.url if doc is start_doc else doc.blob_url,
                    include_images=images,
                    warnings=warnings,
                )
            except ExtractionError as exc:
                if doc is start_doc:
                    raise
                warnings.append(f"Недоступен документ {doc.blob_url}: {exc}")
                articles.append(
                    _unavailable_article(
                        doc.blob_url,
                        reason=str(exc),
                        title=posixpath.basename(doc.path),
                    )
                )
                continue
            articles.append(article)
            if depth >= settings.CRAWL_MAX_DEPTH:
                continue
            for link in _iter_block_links(article.blocks):
                target_path = _parse_github_doc_link(link.href, repo, ref)
                if target_path is None or target_path in scheduled:
                    continue
                if len(scheduled) >= settings.CRAWL_MAX_DOCUMENTS:
                    raise CrawlLimitError(
                        "Превышен лимит документов обхода "
                        f"({settings.CRAWL_MAX_DOCUMENTS})"
                    )
                scheduled.add(target_path)
                queue.append(
                    (
                        _GitHubDoc(repo=repo, ref=ref, path=target_path),
                        depth + 1,
                        None,
                    )
                )

        if images:
            _process_images(
                articles,
                client=http_client,
                timeout=timeout,
                warnings=warnings,
                extra_image_hosts=extra_image_hosts,
                session=session,
            )
        book = _collection_book(
            articles,
            title=articles[0].title,
            source_url=repo.url,
        )
        return ConversionResult(render_book_fb2(book), warnings)


# ---------------------------------------------------------------------------
# Bounded Habr crawl


def _convert_habr_crawl(
    seed_url: str,
    *,
    images: bool,
    client: httpx.Client | None,
    timeout: float,
    warnings: list[str],
    preloaded_article: Article | None = None,
    extra_image_hosts: frozenset[str] = frozenset(),
) -> ConversionResult:
    with _use_client(client, timeout) as http_client:
        session = _CrawlSession(client=http_client, timeout=timeout)
        if preloaded_article is not None:
            seed_article = preloaded_article
        else:
            try:
                fetched = session.fetch_text(
                    seed_url,
                    accept="text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                    allowed_hosts=settings.HABR_PAGE_HOSTS,
                )
                assert fetched is not None
                html, final_url = fetched
                seed_article = extract_article(
                    html, final_url, include_images=images
                )
            except CrawlLimitError:
                raise
            except _CrossHostRedirectError as exc:
                warnings.append(f"Недоступна страница {seed_url}: {exc}")
                placeholder = _unavailable_article(seed_url, reason=str(exc))
                book = _collection_book(
                    [placeholder], title=placeholder.title, source_url=seed_url
                )
                return ConversionResult(render_book_fb2(book), warnings)
        seed_ref = _parse_habr_article_url(seed_article.source_url)
        if seed_ref is None:
            seed_ref = _parse_habr_article_url(seed_url)
        allowed_blog: str | None
        if seed_ref is not None:
            allowed_blog = seed_ref.blog.casefold()
            seed_key = _article_key(seed_ref.blog, seed_ref.article_id)
        else:
            bare_id = _parse_habr_bare_article_id(
                seed_article.source_url
            ) or _parse_habr_bare_article_id(seed_url)
            if bare_id is None:
                raise ExtractionError(
                    "Стартовая страница обхода не является статьёй Habr: "
                    f"{_display_url(seed_url)}"
                )
            first_ref = next(
                (
                    ref
                    for link in _iter_block_links(seed_article.blocks)
                    if (ref := _parse_habr_article_url(link.href)) is not None
                ),
                None,
            )
            allowed_blog = first_ref.blog.casefold() if first_ref is not None else None
            seed_key = ("", bare_id)
        scheduled: set[tuple[str, str]] = {seed_key}
        queue: list[tuple[str, int, Article | None]] = [
            (seed_article.source_url, 0, seed_article)
        ]
        chapters: list[Article] = []
        while queue:
            url, depth, preloaded = queue.pop(0)
            if preloaded is not None:
                article = preloaded
            else:
                try:
                    fetched = session.fetch_text(
                        url,
                        accept=(
                            "text/html,application/xhtml+xml;"
                            "q=0.9,*/*;q=0.8"
                        ),
                        allowed_hosts=settings.HABR_PAGE_HOSTS,
                    )
                    assert fetched is not None
                    html, final_url = fetched
                    article = extract_article(
                        html, final_url, include_images=images
                    )
                except CrawlLimitError:
                    raise
                except (FetchError, ExtractionError) as exc:
                    warnings.append(
                        f"Недоступна страница {url}: {exc}"
                    )
                    chapters.append(
                        _unavailable_article(url, reason=str(exc))
                    )
                    continue
            chapters.append(article)
            if depth >= settings.CRAWL_MAX_DEPTH:
                continue
            for link in _iter_block_links(article.blocks):
                ref = _parse_habr_article_url(link.href)
                if ref is None:
                    continue
                if allowed_blog is not None and ref.blog.casefold() != allowed_blog:
                    continue
                key = _article_key(ref.blog, ref.article_id)
                if key in scheduled:
                    continue
                if len(scheduled) >= settings.CRAWL_MAX_DOCUMENTS:
                    raise CrawlLimitError(
                        "Превышен лимит документов обхода "
                        f"({settings.CRAWL_MAX_DOCUMENTS})"
                    )
                scheduled.add(key)
                queue.append((ref.canonical_url, depth + 1, None))

        if images:
            _process_images(
                chapters,
                client=http_client,
                timeout=timeout,
                warnings=warnings,
                extra_image_hosts=extra_image_hosts,
                session=session,
            )
        book = _collection_book(
            chapters,
            title=seed_article.title,
            source_url=seed_article.source_url,
            lang=seed_article.lang,
            genre=seed_article.genre,
        )
        return ConversionResult(render_book_fb2(book), warnings)
