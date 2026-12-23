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
        description="Convert an HTML article into FB2.",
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
    parser.add_argument("--version", action="version", version=__version__)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Run the CLI and return a process exit code."""
    args = build_parser().parse_args(argv)
    try:
        output_path = save_fb2(args.source, output=args.output)
    except ConversionError as exc:
        print(f"html2fb2: ошибка: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"html2fb2: ошибка ввода-вывода: {exc}", file=sys.stderr)
        return 1
    print(output_path)
    return 0
