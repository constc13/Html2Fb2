"""Conversion error hierarchy."""

from __future__ import annotations

class ConversionError(Exception):
    """Base error for all conversion failures."""


class SourceError(ConversionError):
    """The source (.url file, path, or URL) is invalid."""


class FetchError(ConversionError):
    """The remote page could not be downloaded."""


class ExtractionError(ConversionError):
    """The article content could not be extracted from HTML."""


class OutputError(ConversionError):
    """The FB2 file could not be written."""


class CrawlLimitError(ConversionError):
    """A crawl limit (documents or bytes) was exceeded."""


class _CrossHostRedirectError(FetchError):
    """A crawl request was redirected outside the allowed host set."""
