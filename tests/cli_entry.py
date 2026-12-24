"""Exercise CLI dispatch with the real parser. Stub the external dependency at the edge."""

from __future__ import annotations

from collections.abc import Sequence

import yaml

from hft_platform.cli._parser import build_parser


def run_cli(argv: Sequence[str]) -> None:
    """Parse ``argv`` with the real parser and call the handler the parser chose."""
    args = build_parser().parse_args(list(argv))
    args.func(args)


def ordered_rows(text: str, key: str) -> list[list[tuple[str, object]]]:
    """Compare both row and column order, which ordinary dictionary equality ignores."""
    return [list(row.items()) for row in yaml.safe_load(text)[key]]
