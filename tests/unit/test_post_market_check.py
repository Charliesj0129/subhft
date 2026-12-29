"""scripts/post_market_check.py: the turnover it shows can be read and has the right scale."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))

import post_market_check  # type: ignore[import]  # noqa: E402 - needs scripts/ on sys.path
from check_migrations import MIGRATIONS, replay  # type: ignore[import]  # noqa: E402 - needs scripts/ on sys.path


def _run(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answer: str = "0") -> list[str]:
    """Run the program against a ClickHouse that gives one answer; the queries it sent."""
    sent: list[str] = []

    def query(url: str, sql: str, password: str = "") -> tuple[str, None]:
        sent.append(sql)
        return answer, None

    monkeypatch.setattr(post_market_check, "_ch_query", query)
    post_market_check.main(["--wal-dir", str(tmp_path)])
    return sent


def test_queries_name_columns_that_exist(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    schema, _, _ = replay(ROOT / MIGRATIONS)
    queries = _run(monkeypatch, tmp_path)

    assert len(queries) == 2
    for sql in queries:
        table = re.search(r"FROM (\w+\.\w+)", sql)
        assert table is not None
        text = re.sub(r"'[^']*'", " ", sql.replace(table.group(1), " "))
        names = set(re.findall(r"\b[a-z][A-Za-z0-9_]*\b(?!\s*\()", text))
        assert names - set(schema.tables[table.group(1)].columns) == set()


def test_turnover_has_the_right_scale_and_name(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """One lot at 20,000 points is stored as 20,000 x 1,000,000."""
    _run(monkeypatch, tmp_path, answer="20000000000")

    line = next(line for line in capsys.readouterr().out.splitlines() if "turnover" in line)
    assert "20,000.00 points x lots" in line
    assert "PnL" not in line
