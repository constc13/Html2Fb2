"""Command-line interface for html2fb2."""

import argparse

from html2fb2 import __version__
from html2fb2.convert import html_to_fb2


def build_parser() -> argparse.ArgumentParser:
    """Create the argument parser."""
    parser = argparse.ArgumentParser(
        prog="html2fb2",
        description="Convert an HTML article into FB2.",
    )
    parser.add_argument("source", help="article URL")
    parser.add_argument("--version", action="version", version=__version__)
    return parser


def main() -> None:
    """Run the CLI."""
    args = build_parser().parse_args()
    print(html_to_fb2(args.source))
