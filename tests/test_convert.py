from html2fb2 import __version__
from html2fb2.cli import build_parser


def test_version() -> None:
    assert __version__


def test_parser_accepts_url() -> None:
    args = build_parser().parse_args(["https://example.com/article"])
    assert args.source == "https://example.com/article"
