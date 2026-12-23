"""The replay command shows whole orders, repeats itself exactly, and refuses reserved data."""

from __future__ import annotations

import datetime as dt
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from scripts import replay_orders

ROOT = Path(__file__).resolve().parents[2]
BUY, SELL = 0xE0000000, 0xD0000000
FIELDS = [("ev", "<u8"), ("exch_ts", "<i8"), ("local_ts", "<i8"), ("px", "<f8"), ("qty", "<f8")]
STRATEGY = """strategies:
  - id: MAKER
    module: hft_platform.strategies.r47_maker
    class: R47MakerStrategy
    enabled: true
    params: {pe_danger_threshold: 0.0, queue_cancel_threshold: 1.0, stale_quote_max_ticks: 0, toxicity_max: 9999}
"""


def _record(folder: Path, day: str, books: list[tuple[int, int]]) -> None:
    start = dt.datetime.fromisoformat(f"{day}T09:00:01").replace(tzinfo=replay_orders.TAIPEI)
    rows = []
    for step, (bid, ask) in enumerate(books):
        now = int(start.timestamp()) * replay_orders.NS + step * replay_orders.NS // 4
        for level in range(5):
            rows.append((BUY | replay_orders.DEPTH, now, now, bid - level, 3))
            rows.append((SELL | replay_orders.DEPTH, now, now, ask + level, 3))
    (folder / "tmfd6").mkdir(parents=True, exist_ok=True)
    np.savez(folder / "tmfd6" / f"TMFD6_{day}_l2.hftbt.npz", data=np.array(rows, dtype=FIELDS))


def _replay(tmp_path: Path, day: str = "2026-04-08", *more: str) -> tuple[int, str, str]:
    (tmp_path / "strategies.yaml").write_text(STRATEGY)
    out = tmp_path / "orders.txt"
    command = [sys.executable, str(ROOT / "scripts/replay_orders.py"), "--day", day, "--data", str(tmp_path)]
    command += ["--strategies", str(tmp_path / "strategies.yaml"), "--out", str(out), "--minutes", "1", *more]
    done = subprocess.run(command, capture_output=True, text=True, timeout=120, check=False)
    return done.returncode, done.stdout + done.stderr, out.read_text() if out.exists() else ""


def test_a_quote_the_market_reaches_is_shown_until_its_fill(tmp_path: Path) -> None:
    _record(tmp_path, "2026-04-08", [(34600, 34610)] * 8 + [(34580, 34590)] * 8)

    code, printed, orders = _replay(tmp_path)

    assert code == 0, printed
    story = next(block for block in orders.split("\n\n") if "BUY 1 TMFD6" in block)
    steps = ["strategy   NEW", "risk       approved", "SUBMITTED", "fill       1 @"]
    assert [story.index(step) for step in steps] == sorted(story.index(step) for step in steps)
    assert "position +1" in story
    assert "-> filled 1 @" in story.splitlines()[0]


def test_the_same_recording_gives_the_same_orders(tmp_path: Path) -> None:
    _record(tmp_path, "2026-04-08", [(34600 + step % 7, 34610 + step % 7) for step in range(60)])

    first, second = _replay(tmp_path), _replay(tmp_path)

    assert first[2] == second[2]
    assert "TMFD6" in first[2]


def test_a_recording_that_reaches_into_reserved_time_is_refused(tmp_path: Path) -> None:
    _record(tmp_path, "2026-11-09", [(34600, 34610)])

    code, printed, _ = _replay(tmp_path, "2026-11-09")

    assert code != 0
    assert "reserved" in printed


def test_reserved_rows_in_an_early_file_are_refused(tmp_path: Path) -> None:
    _record(tmp_path, "2026-11-09", [(34600, 34610)])
    late = tmp_path / "tmfd6" / "TMFD6_2026-11-09_l2.hftbt.npz"
    late.rename(tmp_path / "tmfd6" / "TMFD6_2026-04-08_l2.hftbt.npz")

    code, printed, _ = _replay(tmp_path)

    assert code != 0
    assert "reserved" in printed


def test_a_moment_replaces_the_book(tmp_path: Path) -> None:
    _record(tmp_path, "2026-04-08", [(34600, 34610), (34580, 34590)])
    path = replay_orders.find_day(tmp_path, "2026-04-08")

    moments = list(replay_orders.quotes(path, 0, sys.maxsize))

    assert [(int(bids[0][0]), int(asks[0][0])) for _, bids, asks, _ in moments] == [
        (346_000_000, 346_100_000),
        (345_800_000, 345_900_000),
    ]


def test_sealed_folders_are_refused(tmp_path: Path) -> None:
    with pytest.raises(SystemExit, match="sealed"):
        replay_orders.find_day(tmp_path / "sealed", "2026-04-08")
