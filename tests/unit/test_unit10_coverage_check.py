"""The coverage target counts lines and branches together and refuses a report without branches."""

from __future__ import annotations

import pytest

from scripts.roadmap import unit10_coverage_check as check


def _report(tmp_path, lines: tuple[int, int], branches: tuple[int, int]) -> str:
    path = tmp_path / "coverage.xml"
    path.write_text(
        f'<coverage lines-covered="{lines[0]}" lines-valid="{lines[1]}"'
        f' branches-covered="{branches[0]}" branches-valid="{branches[1]}"/>',
        encoding="utf-8",
    )
    return str(path)


@pytest.mark.parametrize(
    ("lines", "branches", "code"),
    [((98, 100), (98, 100), 0), ((100, 100), (96, 100), 0), ((99, 100), (96, 100), 1)],
)
def test_the_target_is_checked_on_the_sum(tmp_path, lines, branches, code) -> None:
    assert check.main(_report(tmp_path, lines, branches)) == code


def test_a_report_without_branches_is_refused(tmp_path) -> None:
    with pytest.raises(ValueError, match="branch coverage"):
        check.main(_report(tmp_path, (100, 100), (0, 0)))
