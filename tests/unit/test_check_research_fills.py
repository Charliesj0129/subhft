"""Exercise the two historical research fill mistakes and nearby valid uses."""

import subprocess

import pytest

from scripts import check_research_fills as check


@pytest.mark.parametrize(
    ("source", "rule"),
    [
        ("entry_price = float(mid[entry_idx])", "F001"),
        ("exit_px = row['mid_price']", "F001"),
        ("fill_price = (best_bid + best_ask) / 2", "F001"),
        ("fill_price = 0.5 * (best_bid + best_ask)", "F001"),
        ("fill_price = (ask + bid) * 0.5", "F001"),
        ("Trade(entry_price=book.mid)", "F001"),
        ("trade.fill_price = ask if buy else mid", "F001"),
        ("p_fill = volume / depth", "F003"),
        ("expected_fills = sum(trades / max(qd, 1) for qd, trades in lives)", "F003"),
        ("def expected_fills(lives):\n    return sum(trades / max(qd, 1) for qd, trades in lives)", "F003"),
        ("p_fill = min(2, trades / depth)", "F003"),
    ],
)
def test_recurring_fill_mistake_is_reported(source, rule):
    assert check.findings(source) == [(len(source.splitlines()), rule)]


@pytest.mark.parametrize(
    "source",
    [
        "entry_price = ask if buy else bid",
        "trade = Trade(mid_at_fill=book.mid, fill_price=book.ask)",
        "exit_px = ask[i] if mid[i] > 0 else bid[i]",
        "entry_price = mid + half_spread",
        "entry_price = 2 / (bid + ask)",
        "entry_price = 0.5 * (bid + fee)",
        "entry_price = trade.entry_price",
        "p_fill = min(1.0, trades / max(depth, 1))",
        "p_fill = np.minimum(traded / queue, 1)",
        "pressure = volume / depth",
        "expected_fills = sum(min(1, trades / max(qd, 1)) for qd, trades in lives)",
        "def expected_fills():\n    return sum(fills)",
    ],
)
def test_marks_crossing_quotes_and_bounded_fills_are_allowed(source):
    assert check.findings(source) == []


def test_default_scan_checks_research_but_skips_fixtures_and_ignored_files(tmp_path, monkeypatch, capsys):
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    research = tmp_path / "research"
    (research / "tests").mkdir(parents=True)
    (research / "clean.py").write_text("entry_price = ask")
    (research / "tests/test_model.py").write_text("entry_price = mid")
    (tmp_path / ".gitignore").write_text("scratch.py")
    ignored = research / "scratch.py"
    ignored.write_text("entry_price = mid")
    monkeypatch.setattr(check, "ROOT", tmp_path)
    assert check.main([]) == 0
    assert check.main(["--files", str(ignored)]) == 1
    (research / "broken.py").write_text("fill_price = mid")
    assert check.main([]) == 1
    output = capsys.readouterr().out
    assert "research/broken.py:1: F001" in output and "spread" in output
    assert "test_model" not in output


def test_missing_or_invalid_input_cannot_pass(tmp_path):
    target = tmp_path / "missing.py"
    assert check.main(["--files", str(target)]) == 2
    target.write_text("def (")
    assert check.main(["--files", str(target)]) == 2
