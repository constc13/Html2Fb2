"""Command-line interface for html2fb2."""

from __future__ import annotations

import argparse
import sys

from html2fb2 import __version__
from html2fb2.convert import ConversionError, save_fb2


def build_parser() -> argparse.ArgumentParser:
    """Create the argument parser."""
    parser = argparse.ArgumentParser(
        prog="html2fb2",
        description=(
            "Convert an HTML article or GitHub README into FB2. "
            "Use --crawl for a bounded related-material crawl and "
            "--images to embed JPEG/PNG/GIF images."
        ),
    )
    parser.add_argument(
        "source",
        help="path to a Windows .url file with an HTTP(S) URL, or a direct HTTP(S) URL",
    )
    parser.add_argument(
        "-o",
        "--output",
        help="output .fb2 file or directory (default: Out/<name>.fb2)",
    )
    parser.add_argument(
        "--crawl",
        action="store_true",
        help=(
            "follow allowed related materials (depth 2, max 30 documents). "
            "On Habr --crawl replaces series book mode with hierarchy crawl; "
            "on GitHub repository root URLs are always converted through the "
            "README adapter even without --crawl, and --crawl adds reachable "
            "Markdown documents"
        ),
    )
    parser.add_argument(
        "--images",
        action="store_true",
        help=(
            "download and embed allowed JPEG/PNG/GIF images into FB2 "
            "(bounded budget; off by default)"
        ),
    )
    parser.add_argument(
        "--image-host",
        action="append",
        default=None,
        metavar="HOST",
        dest="image_hosts",
        help=(
            "additional exact image host to allow (repeatable, no scheme or "
            "wildcards); built-in Habr CDN hosts are always allowed for Habr "
            "documents"
        ),
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    return parser


def _print_warnings(warnings: list[str]) -> None:
    for warning in warnings:
        print(f"html2fb2: предупреждение: {warning}", file=sys.stderr)


def main(argv: list[str] | None = None) -> int:
    """Run the CLI and return a process exit code."""
    args = build_parser().parse_args(argv)
    warnings: list[str] = []
    try:
        save_kwargs: dict[str, object] = {
            "output": args.output,
            "crawl": args.crawl,
            "images": args.images,
            "warnings": warnings,
        }
        if args.image_hosts is not None:
            save_kwargs["image_hosts"] = args.image_hosts
        output_path = save_fb2(args.source, **save_kwargs)
    except ConversionError as exc:
        _print_warnings(warnings)
        print(f"html2fb2: ошибка: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        _print_warnings(warnings)
        print(f"html2fb2: ошибка ввода-вывода: {exc}", file=sys.stderr)
        return 1
    _print_warnings(warnings)
    print(output_path)
    return 0
