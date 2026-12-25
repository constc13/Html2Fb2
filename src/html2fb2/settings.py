"""Conversion limits, namespaces, hosts and defaults."""

from __future__ import annotations

from html2fb2 import __version__

FB2_NS = "http://www.gribuser.ru/xml/fictionbook/2.0"
XLINK_NS = "http://www.w3.org/1999/xlink"

NEUTRAL_AUTHOR = "Аноним"
DEFAULT_GENRE = "comp_programming"
DEFAULT_LANG = "ru"
DEFAULT_TIMEOUT = 30.0
CRAWL_MAX_DEPTH = 2
CRAWL_MAX_DOCUMENTS = 30
CRAWL_MIN_DELAY = 1.0
CRAWL_MAX_PAGE_BYTES = 5 * 1024 * 1024
CRAWL_MAX_TOTAL_BYTES = 50 * 1024 * 1024
CRAWL_MAX_REDIRECTS = 5
GITHUB_API_MAX_METADATA_BYTES = 1024 * 1024
IMAGE_MAX_COUNT = 50
IMAGE_MAX_BYTES = 3 * 1024 * 1024
IMAGE_MAX_TOTAL_BYTES = 30 * 1024 * 1024
# External CDN hosts are skipped unless explicitly listed here or passed
# with --image-host.
IMAGE_EXTERNAL_ALLOWLIST: frozenset[str] = frozenset()
IMAGE_ALLOWED_TYPES = frozenset({"image/jpeg", "image/png", "image/gif"})
IMAGE_GENERIC_MIME_TYPES = frozenset(
    {
        "",
        "application/octet-stream",
        "binary/octet-stream",
        "application/binary",
        "application/x-octet-stream",
    }
)
IMAGE_HOSTS_BY_SITE = {
    "habr": frozenset(
        {
            "habr.com",
            "www.habr.com",
            "habrastorage.org",
            "*.habrastorage.org",
            "i.habr.com",
        }
    ),
    "github": frozenset({"raw.githubusercontent.com", "github.com", "www.github.com"}),
}
HABR_PAGE_HOSTS = frozenset({"habr.com", "www.habr.com"})
GITHUB_PAGE_HOSTS = IMAGE_HOSTS_BY_SITE["github"]
GITHUB_WEB_HOSTS = frozenset({"github.com", "www.github.com"})
GITHUB_API_HOSTS = frozenset({"api.github.com"})
MD_ANCHOR_ATTR = "data-html2fb2-anchor"
MD_INTERNAL_LINK_ATTR = "data-html2fb2-internal"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    f"(KHTML, like Gecko) Chrome/131.0 Safari/537.36 html2fb2/{__version__}"
)

RU_MONTHS = {
    "января": 1,
    "февраля": 2,
    "марта": 3,
    "апреля": 4,
    "мая": 5,
    "июня": 6,
    "июля": 7,
    "августа": 8,
    "сентября": 9,
    "октября": 10,
    "ноября": 11,
    "декабря": 12,
}
RU_MONTH_NAMES = {number: name for name, number in RU_MONTHS.items()}

TABLE_MAX_WIDTH = 92
TABLE_MAX_SPAN = 100

_IMAGE_MIME_ALIASES = {"image/jpg": "image/jpeg", "image/pjpeg": "image/jpeg"}
