"""Source loading and bounded stream fetching."""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import SplitResult, urljoin, urlsplit, urlunsplit

import httpx

from html2fb2 import settings
from html2fb2.errors import (
    CrawlLimitError,
    FetchError,
    SourceError,
    _CrossHostRedirectError,
)


_URL_USERINFO_RE = re.compile(r"(?i)([a-z][a-z0-9+.-]*://)[^/\s?#]*@")


def _display_url(value: str) -> str:
    """Return a URL without credentials safe for messages and FB2 output."""
    return _URL_USERINFO_RE.sub(r"\1", value)


def _split_http_url(value: str) -> SplitResult | None:
    """Return parsed URL parts for a valid HTTP(S) URL, or None if invalid."""
    value = value.strip()
    if not value or any(
        char.isspace() or ord(char) < 0x20 or ord(char) == 0x7F for char in value
    ):
        return None
    try:
        parts = urlsplit(value)
        hostname = parts.hostname
        port = parts.port
    except ValueError:
        return None
    if parts.scheme.lower() not in ("http", "https") or not parts.netloc:
        return None
    if not hostname:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    try:
        hostname.encode("idna")
        httpx.URL(value).host
    except (UnicodeError, ValueError, httpx.InvalidURL):
        return None
    return parts


def is_http_url(value: str) -> bool:
    """Return True if *value* is a valid absolute HTTP(S) URL."""
    return _split_http_url(value) is not None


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


def _decode_text_bytes(raw: bytes) -> str:
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    try:
        return raw.decode("cp1251")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


def read_url_file(path: str | Path) -> str:
    """Read the target URL from a Windows InternetShortcut (.url) file."""
    file_path = Path(path)
    if not file_path.exists():
        raise SourceError(f"Файл .url не найден: {file_path}")
    if not file_path.is_file():
        raise SourceError(f"Ожидался файл .url, но путь не является файлом: {file_path}")
    try:
        text = _decode_text_bytes(file_path.read_bytes())
    except (OSError, UnicodeDecodeError) as exc:
        raise SourceError(f"Не удалось прочитать файл {file_path}: {exc}") from exc

    section: str | None = None
    has_shortcut_section = False
    url_value: str | None = None

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line[0] in ";#":
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            if section == "internetshortcut":
                has_shortcut_section = True
            continue
        if section == "internetshortcut" and "=" in line:
            key, value = line.split("=", 1)
            if key.strip().lower() == "url":
                url_value = value.strip()

    if not has_shortcut_section:
        raise SourceError(f"В файле {file_path} нет секции [InternetShortcut]")
    if not url_value:
        raise SourceError(f"В файле {file_path} не указан URL в секции [InternetShortcut]")
    if not is_http_url(url_value):
        scheme = ""
        try:
            scheme = urlsplit(url_value).scheme.lower()
        except ValueError:
            pass
        if scheme and scheme not in ("http", "https"):
            raise SourceError(
                f"В файле {file_path} указан неподдерживаемый URL (нужен http или https): "
                f"{_display_url(url_value)}"
            )
        raise SourceError(
            f"В файле {file_path} указан некорректный URL: {_display_url(url_value)}"
        )
    return url_value


def _fetch_html_document(
    url: str,
    *,
    timeout: float | None = None,
    client: httpx.Client | None = None,
) -> tuple[str, str]:
    """Download an HTML page and return (html, final_url)."""
    if timeout is None:
        timeout = settings.DEFAULT_TIMEOUT
    display_url = _display_url(url)
    if not is_http_url(url):
        raise SourceError(
            "Поддерживаются только корректные HTTP(S)-URL с валидным хостом и портом: "
            f"{display_url}"
        )

    headers = {
        "User-Agent": settings.USER_AGENT,
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru,en;q=0.8",
    }

    def request(http_client: httpx.Client) -> tuple[str, str]:
        try:
            response = http_client.get(
                url,
                headers=headers,
                timeout=timeout,
                follow_redirects=True,
            )
        except httpx.TimeoutException as exc:
            raise FetchError(
                f"Не удалось загрузить {display_url}: превышен таймаут ({timeout:g} с)"
            ) from exc
        except httpx.InvalidURL as exc:
            raise FetchError(
                f"Некорректный URL {display_url}: {_display_url(str(exc))}"
            ) from exc
        except (UnicodeError, ValueError) as exc:
            raise FetchError(
                f"Некорректный URL {display_url}: {_display_url(str(exc))}"
            ) from exc
        except httpx.HTTPError as exc:
            raise FetchError(
                f"Не удалось загрузить {display_url}: {_display_url(str(exc))}"
            ) from exc

        if not (200 <= response.status_code < 300):
            reason = f" {response.reason_phrase}" if response.reason_phrase else ""
            raise FetchError(
                f"Не удалось загрузить {display_url}: сервер вернул "
                f"HTTP {response.status_code}{reason}"
            )
        text = response.text
        if not text.strip():
            raise FetchError(f"Не удалось загрузить {display_url}: получен пустой HTML")
        final_url = _display_url(str(response.url)) if response.history else display_url
        return text, final_url

    if client is not None:
        return request(client)
    with httpx.Client(follow_redirects=True, timeout=timeout) as http_client:
        return request(http_client)


class _FetchedHtml(str):
    """Downloaded HTML text carrying the final URL after redirects."""

    final_url: str

    def __new__(cls, text: str, final_url: str) -> _FetchedHtml:
        instance = super().__new__(cls, text)
        instance.final_url = final_url
        return instance


def fetch_html(
    url: str,
    *,
    timeout: float | None = None,
    client: httpx.Client | None = None,
) -> str:
    """Download an HTML page with timeout and HTTP status checks."""
    if timeout is None:
        timeout = settings.DEFAULT_TIMEOUT
    text, final_url = _fetch_html_document(url, timeout=timeout, client=client)
    return _FetchedHtml(text, final_url)


def _fetch_html_with_final_url(
    url: str,
    *,
    timeout: float,
    client: httpx.Client | None,
) -> tuple[str, str]:
    """Fetch a URL through fetch_html, preserving redirects and test seams."""
    html = fetch_html(url, timeout=timeout, client=client)
    final_url = getattr(html, "final_url", None)
    if not isinstance(final_url, str):
        final_url = _display_url(url)
    return html, final_url


def _load_source_html(
    source: str,
    *,
    timeout: float,
    client: httpx.Client | None,
) -> tuple[str, str]:
    """Return (html, source_url) for a URL, .url file, or local HTML file."""
    raw_source = source.strip()
    if not raw_source:
        raise SourceError("Не указан источник: ожидается .url-файл или HTTP(S)-URL")

    if "://" in raw_source and not re.match(r"^[A-Za-z]:[\\/]", raw_source):
        if not is_http_url(raw_source):
            raise SourceError(
                "Поддерживаются только корректные HTTP(S)-URL с валидным хостом и портом: "
                f"{_display_url(raw_source)}"
            )
        return _fetch_html_with_final_url(raw_source, timeout=timeout, client=client)

    path = Path(raw_source)
    suffix = path.suffix.lower()
    if path.exists():
        if not path.is_file():
            raise SourceError(f"Источник не является файлом: {path}")
        if suffix == ".url":
            url = read_url_file(path)
            return _fetch_html_with_final_url(url, timeout=timeout, client=client)
        if suffix in (".html", ".htm"):
            try:
                html = path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as exc:
                raise SourceError(f"Не удалось прочитать HTML-файл {path}: {exc}") from exc
            return html, path.resolve().as_uri()
        raise SourceError(
            f"Неподдерживаемый источник {path}: ожидается .url-файл, HTML-файл или HTTP(S)-URL"
        )

    if suffix == ".url" or "/" in raw_source or "\\" in raw_source or re.match(r"^[A-Za-z]:", raw_source):
        raise SourceError(f"Файл не найден: {path}")
    raise SourceError(
        f"Некорректный источник {_display_url(raw_source)!r}: "
        "ожидается путь к .url-файлу или HTTP(S)-URL"
    )


@contextmanager
def _use_client(
    client: httpx.Client | None, timeout: float
) -> Iterator[httpx.Client]:
    if client is not None:
        yield client
        return
    with httpx.Client(follow_redirects=True, timeout=timeout) as http_client:
        yield http_client


def _host_allowed(
    host: str, allowed_hosts: frozenset[str], *, allow_www: bool = False
) -> bool:
    normalized = host.lower()
    if not normalized:
        return False
    if normalized in allowed_hosts:
        return True
    if allow_www:
        if normalized.startswith("www.") and normalized[4:] in allowed_hosts:
            return True
        if f"www.{normalized}" in allowed_hosts:
            return True
    for entry in allowed_hosts:
        if entry.startswith("*."):
            suffix = entry[1:]
            if normalized.endswith(suffix) and len(normalized) > len(suffix):
                return True
    return False


class _StreamRedirectError(Exception):
    """Internal signal for redirect failures in the shared stream helper."""

    def __init__(self, kind: str) -> None:
        super().__init__(kind)
        self.kind = kind


@contextmanager
def _stream_get_redirects(
    client: httpx.Client,
    url: str,
    *,
    headers: dict[str, str],
    timeout: float,
    check_hop: Callable[[str, int], None],
    pause_hop: Callable[[str], None] | None,
    max_redirects: int,
) -> Iterator[httpx.Response]:
    """Stream a GET response, following bounded redirects hop by hop."""
    current = url
    redirects = 0
    while True:
        check_hop(current, redirects)
        if pause_hop is not None:
            pause_hop(current)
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
                if not location or not location.strip():
                    raise _StreamRedirectError("location")
                if redirects >= max_redirects:
                    raise _StreamRedirectError("limit")
                redirects += 1
                # Only GET is issued, so 303 needs no method change.
                current = urljoin(current, location.strip())
                continue
            yield response
            return


class _CrawlSession:
    """Sequential bounded page fetcher shared by Habr and GitHub crawls."""

    def __init__(
        self,
        *,
        client: httpx.Client,
        timeout: float,
        sleep: Callable[[float], None] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self.client = client
        self.timeout = timeout
        self._sleep = sleep
        self._monotonic = monotonic
        self._last_request: dict[str, float] = {}
        self.total_bytes = 0

    def _now(self) -> float:
        return (self._monotonic or time.monotonic)()

    def _sleep_for(self, seconds: float) -> None:
        (self._sleep or time.sleep)(seconds)

    def _wait_for_host(self, url: str) -> None:
        host = (urlsplit(url).hostname or "").lower()
        now = self._now()
        last = self._last_request.get(host)
        if last is not None:
            elapsed = now - last
            if elapsed < settings.CRAWL_MIN_DELAY:
                self._sleep_for(settings.CRAWL_MIN_DELAY - elapsed)
                now = self._now()
        self._last_request[host] = now

    @contextmanager
    def _stream_with_redirects(
        self,
        url: str,
        *,
        headers: dict[str, str],
        allowed_hosts: frozenset[str] | None,
        display_url: str,
    ) -> Iterator[httpx.Response]:
        def check_hop(current_url: str, redirects: int) -> None:
            if not is_http_url(current_url):
                raise FetchError(
                    "Поддерживаются только корректные HTTP(S)-URL: "
                    f"{_display_url(current_url)}"
                )
            host = (urlsplit(current_url).hostname or "").lower()
            if allowed_hosts is not None and not _host_allowed(
                host, allowed_hosts, allow_www=True
            ):
                if redirects == 0:
                    raise _CrossHostRedirectError(
                        f"Недопустимый хост {host or 'не указан'} для обхода: "
                        f"{display_url}"
                    )
                raise _CrossHostRedirectError(
                    f"Запрос {display_url} перенаправлен на неразрешённый "
                    f"домен {host or 'не указан'}"
                )

        try:
            with _stream_get_redirects(
                self.client,
                url,
                headers=headers,
                timeout=self.timeout,
                check_hop=check_hop,
                pause_hop=self._wait_for_host,
                max_redirects=settings.CRAWL_MAX_REDIRECTS,
            ) as response:
                yield response
        except _StreamRedirectError as exc:
            if exc.kind == "location":
                raise FetchError(
                    f"Не удалось загрузить {display_url}: "
                    "редирект без заголовка Location"
                ) from exc
            raise FetchError(
                f"Не удалось загрузить {display_url}: "
                "слишком много редиректов"
            ) from exc

    def _fetch_raw(
        self,
        url: str,
        *,
        accept: str,
        allowed_hosts: frozenset[str] | None,
        optional: bool = False,
        max_bytes: int | None = None,
        count_in_budget: bool = False,
    ) -> tuple[bytes, str, str | None] | None:
        if not count_in_budget and (
            max_bytes is None
            or isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or max_bytes <= 0
        ):
            raise RuntimeError(
                "Внутренняя ошибка: при count_in_budget=False требуется "
                "положительный целый max_bytes"
            )
        display_url = _display_url(url)
        headers = {
            "User-Agent": settings.USER_AGENT,
            "Accept": accept,
            "Accept-Language": "ru,en;q=0.8",
        }
        try:
            with self._stream_with_redirects(
                url,
                headers=headers,
                allowed_hosts=allowed_hosts,
                display_url=display_url,
            ) as response:
                status = response.status_code
                if status == 404 and optional:
                    return None
                if not (200 <= status < 300):
                    reason = f" {response.reason_phrase}" if response.reason_phrase else ""
                    raise FetchError(
                        f"Не удалось загрузить {display_url}: сервер вернул "
                        f"HTTP {status}{reason}"
                    )
                chunks: list[bytes] = []
                page_bytes = 0
                total = 0
                for chunk in response.iter_bytes():
                    if count_in_budget:
                        page_bytes += len(chunk)
                        if page_bytes > settings.CRAWL_MAX_PAGE_BYTES:
                            raise CrawlLimitError(
                                "Превышен лимит размера страницы "
                                f"({settings.CRAWL_MAX_PAGE_BYTES // (1024 * 1024)} MiB): "
                                f"{display_url}"
                            )
                        self.total_bytes += len(chunk)
                        if self.total_bytes > settings.CRAWL_MAX_TOTAL_BYTES:
                            raise CrawlLimitError(
                                "Превышен суммарный лимит HTML/Markdown-байтов обхода "
                                f"({settings.CRAWL_MAX_TOTAL_BYTES // (1024 * 1024)} MiB)"
                            )
                    else:
                        total += len(chunk)
                        # API metadata has its own limit and is not counted in the
                        # HTML/Markdown crawl byte budget.
                        if max_bytes is not None and total > max_bytes:
                            raise FetchError(
                                "Превышен лимит метаданных GitHub API "
                                f"({max_bytes // (1024 * 1024)} MiB): {display_url}"
                            )
                    chunks.append(chunk)
                raw = b"".join(chunks)
                encoding = response.encoding
                final_url = _display_url(str(response.url))
                return raw, final_url, encoding
        except (CrawlLimitError, _CrossHostRedirectError):
            raise
        except httpx.TimeoutException as exc:
            raise FetchError(
                f"Не удалось загрузить {display_url}: превышен таймаут "
                f"({self.timeout:g} с)"
            ) from exc
        except httpx.InvalidURL as exc:
            raise FetchError(
                f"Некорректный URL {display_url}: {_display_url(str(exc))}"
            ) from exc
        except (UnicodeError, ValueError) as exc:
            raise FetchError(
                f"Некорректный URL {display_url}: {_display_url(str(exc))}"
            ) from exc
        except httpx.HTTPError as exc:
            raise FetchError(
                f"Не удалось загрузить {display_url}: {_display_url(str(exc))}"
            ) from exc

    def fetch_text(
        self,
        url: str,
        *,
        accept: str = "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        optional: bool = False,
        allowed_hosts: frozenset[str] | None = None,
    ) -> tuple[str, str] | None:
        display_url = _display_url(url)
        result = self._fetch_raw(
            url,
            accept=accept,
            allowed_hosts=allowed_hosts,
            optional=optional,
            count_in_budget=True,
        )
        if result is None:
            return None
        raw, final_url, encoding = result
        try:
            try:
                text = raw.decode(encoding) if encoding else _decode_text_bytes(raw)
            except (LookupError, UnicodeDecodeError):
                text = _decode_text_bytes(raw)
        except (UnicodeError, ValueError) as exc:
            raise FetchError(
                f"Некорректный URL {display_url}: {_display_url(str(exc))}"
            ) from exc
        if not text.strip():
            raise FetchError(
                f"Не удалось загрузить {display_url}: получен пустой документ"
            )
        return text, final_url

    def fetch_bytes(
        self,
        url: str,
        *,
        accept: str,
        allowed_hosts: frozenset[str] | None,
        max_bytes: int,
    ) -> tuple[bytes, str]:
        result = self._fetch_raw(
            url,
            accept=accept,
            allowed_hosts=allowed_hosts,
            max_bytes=max_bytes,
            count_in_budget=False,
        )
        if result is None:
            raise RuntimeError(
                "Внутренняя ошибка: fetch_bytes не получил тело ответа"
            )
        raw, final_url, _encoding = result
        return raw, final_url
