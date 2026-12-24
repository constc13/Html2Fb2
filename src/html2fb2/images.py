"""Image downloading and processing pipeline."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx

from html2fb2 import settings
from html2fb2.errors import SourceError
from html2fb2.fetch import (
    _CrawlSession,
    _display_url,
    _host_allowed,
    _use_client,
    is_http_url,
)
from html2fb2.model import (
    Article,
    Block,
    Image,
    Inline,
    ListBlock,
    ListItem,
    Paragraph,
    Subtitle,
    TableBlock,
    _INLINE_WRAPPERS,
)


def _normalize_image_url(url: str) -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower()
    netloc = host
    if parts.port is not None and not (
        (scheme == "http" and parts.port == 80)
        or (scheme == "https" and parts.port == 443)
    ):
        netloc = f"{host}:{parts.port}"
    return urlunsplit((scheme, netloc, parts.path, parts.query, ""))


class _ImageSkip(Exception):
    pass


class _ImageTooLarge(Exception):
    pass




def _sniff_image_type(data: bytes) -> str | None:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    return None




def _normalize_image_hosts(values: Sequence[str] | None) -> frozenset[str]:
    result: set[str] = set()
    for raw in values or ():
        value = str(raw).strip().lower()
        if (
            not value
            or "://" in value
            or any(char in value for char in "*/\\:@?#[]")
            or any(char.isspace() for char in value)
        ):
            raise SourceError(
                f"Некорректный хост для --image-host: {raw!r} "
                "(ожидается точное имя хоста без схемы, порта и масок)"
            )
        with_scheme = f"https://{value}/"
        if not is_http_url(with_scheme):
            raise SourceError(
                f"Некорректный хост для --image-host: {raw!r}"
            )
        parts = urlsplit(with_scheme)
        if (parts.hostname or "").lower() != value or parts.path != "/":
            raise SourceError(
                f"Некорректный хост для --image-host: {raw!r}"
            )
        result.add(value)
    return frozenset(result)


def _fetch_image_bytes(
    client: httpx.Client,
    url: str,
    *,
    allowed_hosts: frozenset[str],
    timeout: float,
    max_bytes: int,
    session: _CrawlSession | None = None,
) -> tuple[bytes, str]:
    current = url
    headers = {
        "User-Agent": settings.USER_AGENT,
        "Accept": "image/jpeg,image/png,image/gif,image/*;q=0.5,*/*;q=0.2",
    }
    for _redirect in range(6):
        if not is_http_url(current):
            raise _ImageSkip("некорректный URL изображения")
        parts = urlsplit(current)
        host = (parts.hostname or "").lower()
        if not _host_allowed(host, allowed_hosts):
            raise _ImageSkip(f"домен {host} не разрешён")
        if session is not None:
            session._wait_for_host(current)
        try:
            with client.stream(
                "GET",
                current,
                headers=headers,
                timeout=timeout,
                follow_redirects=False,
            ) as response:
                status = response.status_code
                if status in (301, 302, 303, 307, 308):
                    location = response.headers.get("location")
                    if not location:
                        raise _ImageSkip("редирект без Location")
                    current = urljoin(current, location)
                    continue
                if not (200 <= status < 300):
                    reason = (
                        f" {response.reason_phrase}"
                        if response.reason_phrase
                        else ""
                    )
                    raise _ImageSkip(
                        f"сервер вернул HTTP {status}{reason}"
                    )
                content_type = (
                    (response.headers.get("content-type") or "")
                    .split(";")[0]
                    .strip()
                    .lower()
                )
                content_type = settings._IMAGE_MIME_ALIASES.get(content_type, content_type)
                is_generic_mime = content_type in settings.IMAGE_GENERIC_MIME_TYPES
                if not is_generic_mime and content_type not in settings.IMAGE_ALLOWED_TYPES:
                    raise _ImageSkip(
                        f"неподдерживаемый тип {content_type or 'не указан'}"
                    )
                chunks: list[bytes] = []
                total = 0
                for chunk in response.iter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise _ImageTooLarge
                    chunks.append(chunk)
                data = b"".join(chunks)
                actual_type = _sniff_image_type(data)
                if actual_type is None:
                    raise _ImageSkip("неподдерживаемая сигнатура изображения")
                if not is_generic_mime and actual_type != content_type:
                    raise _ImageSkip(
                        f"тип {content_type} не совпадает с сигнатурой {actual_type}"
                    )
                return data, actual_type
        except (_ImageSkip, _ImageTooLarge):
            raise
        except httpx.TimeoutException as exc:
            raise _ImageSkip(
                f"превышен таймаут ({timeout:g} с)"
            ) from exc
        except (httpx.HTTPError, httpx.InvalidURL, UnicodeError, ValueError) as exc:
            raise _ImageSkip(f"ошибка загрузки: {exc}") from exc
    raise _ImageSkip("слишком много редиректов")


def _image_hosts_for_article(
    source_url: str, extra_hosts: frozenset[str] = frozenset()
) -> frozenset[str]:
    try:
        host = (urlsplit(source_url).hostname or "").lower()
    except ValueError:
        host = ""
    hosts = set(settings.IMAGE_EXTERNAL_ALLOWLIST)
    hosts.update(extra_hosts)
    if host in ("habr.com", "www.habr.com"):
        hosts.update(settings.IMAGE_HOSTS_BY_SITE["habr"])
    elif host in ("github.com", "www.github.com", "raw.githubusercontent.com"):
        hosts.update(settings.IMAGE_HOSTS_BY_SITE["github"])
    elif host:
        hosts.add(host)
    return frozenset(hosts)


@dataclass(slots=True)
class _ImageBudget:
    count: int = 0
    total_bytes: int = 0
    exhausted: bool = False
    cache: dict[str, tuple[bytes, str] | None] = field(default_factory=dict)


@dataclass(slots=True)
class _ImageProcessingContext:
    client: httpx.Client
    timeout: float
    warnings: list[str]
    budget: _ImageBudget
    allowed_hosts: frozenset[str]
    session: _CrawlSession


def _resolve_image(
    image: Image, ctx: _ImageProcessingContext
) -> Image:
    display = _display_url(image.src)
    if not is_http_url(image.src):
        ctx.warnings.append(
            f"Пропущено изображение {display}: поддерживаются только HTTP(S)-URL"
        )
        return image
    parts = urlsplit(image.src)
    host = (parts.hostname or "").lower()
    if not _host_allowed(host, ctx.allowed_hosts):
        ctx.warnings.append(
            f"Пропущено изображение {display}: домен {host} не разрешён"
        )
        return image
    key = _normalize_image_url(image.src)
    budget = ctx.budget
    if key in budget.cache:
        cached = budget.cache[key]
        if cached is None:
            return image
        data, content_type = cached
        return replace(image, data=data, content_type=content_type)
    if budget.exhausted:
        return image
    if budget.count >= settings.IMAGE_MAX_COUNT:
        budget.exhausted = True
        ctx.warnings.append(
            f"Исчерпан лимит изображений ({settings.IMAGE_MAX_COUNT}), "
            "дальнейшие изображения пропущены"
        )
        return image
    remaining = settings.IMAGE_MAX_TOTAL_BYTES - budget.total_bytes
    if remaining <= 0:
        budget.exhausted = True
        ctx.warnings.append(
            "Исчерпан общий лимит размера изображений "
            f"({settings.IMAGE_MAX_TOTAL_BYTES // (1024 * 1024)} MiB), "
            "дальнейшие изображения пропущены"
        )
        return image
    limit = min(settings.IMAGE_MAX_BYTES, remaining)
    try:
        data, content_type = _fetch_image_bytes(
            ctx.client,
            image.src,
            allowed_hosts=ctx.allowed_hosts,
            timeout=ctx.timeout,
            max_bytes=limit,
            session=ctx.session,
        )
    except _ImageTooLarge:
        if remaining < settings.IMAGE_MAX_BYTES:
            budget.exhausted = True
            budget.cache[key] = None
            ctx.warnings.append(
                "Исчерпан общий лимит размера изображений "
                f"({settings.IMAGE_MAX_TOTAL_BYTES // (1024 * 1024)} MiB), "
                "дальнейшие изображения пропущены"
            )
            return image
        budget.cache[key] = None
        ctx.warnings.append(
            f"Пропущено изображение {display}: превышен лимит "
            f"{settings.IMAGE_MAX_BYTES // (1024 * 1024)} MiB"
        )
        return image
    except _ImageSkip as exc:
        budget.cache[key] = None
        ctx.warnings.append(f"Пропущено изображение {display}: {exc}")
        return image
    if budget.total_bytes + len(data) > settings.IMAGE_MAX_TOTAL_BYTES:
        budget.exhausted = True
        budget.cache[key] = None
        ctx.warnings.append(
            "Исчерпан общий лимит размера изображений "
            f"({settings.IMAGE_MAX_TOTAL_BYTES // (1024 * 1024)} MiB), "
            "дальнейшие изображения пропущены"
        )
        return image
    budget.count += 1
    budget.total_bytes += len(data)
    budget.cache[key] = (data, content_type)
    return replace(image, data=data, content_type=content_type)


def _process_image_inlines(
    inlines: list[Inline], ctx: _ImageProcessingContext
) -> list[Inline]:
    result: list[Inline] = []
    for node in inlines:
        if isinstance(node, Image):
            result.append(_resolve_image(node, ctx))
        elif isinstance(node, _INLINE_WRAPPERS):
            result.append(
                replace(
                    node,
                    children=_process_image_inlines(node.children, ctx),
                )
            )
        else:
            result.append(node)
    return result


def _process_image_blocks(
    blocks: list[Block], ctx: _ImageProcessingContext
) -> list[Block]:
    result: list[Block] = []
    for block in blocks:
        if isinstance(block, Image):
            result.append(_resolve_image(block, ctx))
        elif isinstance(block, Paragraph):
            result.append(
                replace(
                    block,
                    inlines=_process_image_inlines(block.inlines, ctx),
                )
            )
        elif isinstance(block, Subtitle):
            result.append(
                replace(
                    block,
                    inlines=_process_image_inlines(block.inlines, ctx),
                )
            )
        elif isinstance(block, ListBlock):
            items: list[ListItem] = []
            for item in block.items:
                items.append(
                    replace(
                        item,
                        inlines=_process_image_inlines(item.inlines, ctx),
                        children=[
                            _process_image_blocks([child], ctx)[0]
                            for child in item.children
                        ],
                    )
                )
            result.append(replace(block, items=items))
        elif isinstance(block, TableBlock):
            # Tables render as ASCII text; images keep alt/caption text only,
            # so no binary needs to be downloaded for them.
            result.append(block)
        else:
            result.append(block)
    return result


def _process_images(
    articles: list[Article],
    *,
    client: httpx.Client | None,
    timeout: float,
    warnings: list[str],
    extra_image_hosts: frozenset[str] = frozenset(),
    session: _CrawlSession | None = None,
) -> None:
    with _use_client(client, timeout) as http_client:
        active_session = session or _CrawlSession(
            client=http_client, timeout=timeout
        )
        budget = _ImageBudget()
        for article in articles:
            ctx = _ImageProcessingContext(
                client=http_client,
                timeout=timeout,
                warnings=warnings,
                budget=budget,
                allowed_hosts=_image_hosts_for_article(
                    article.source_url, extra_image_hosts
                ),
                session=active_session,
            )
            article.blocks = _process_image_blocks(article.blocks, ctx)
