"""Tests for the canonical pending-exposure ledger checksum (risk/ledger_checksum.py)."""

from __future__ import annotations

import ctypes
import os
import subprocess
import sys
from pathlib import Path

import pytest

from hft_platform.risk import ledger_checksum
from hft_platform.risk.ledger_checksum import (
    CHECKSUM_VERSION,
    ROW_WORDS,
    canonical_rows,
    mix64,
    rows_checksum,
    state_checksum,
    to_signed64,
    to_unsigned64,
    words_checksum,
)

EMPTY_CHECKSUM = 5616593178511064727
SAMPLE_POSITIONS = {(0, 1): -3, (1, 0): 2}
SAMPLE_BUCKETS = {(0, 1, 0): (5, 2), (0, 1, 1): (0, 1), (2, 2, 1): (7, 0)}
SAMPLE_CHECKSUM = 3063281284804317549


def _reference_checksum(rows: list[tuple[int, ...]]) -> int:
    """Independent restatement of the documented algorithm using ctypes wraparound."""

    def u64(value: int) -> int:
        return ctypes.c_uint64(value).value

    def mix(state: int, word: int) -> int:
        x = u64((state ^ u64(word)) + 0x9E3779B97F4A7C15)
        x = u64((x ^ (x >> 30)) * 0xBF58476D1CE4E5B9)
        x = u64((x ^ (x >> 27)) * 0x94D049BB133111EB)
        return x ^ (x >> 31)

    state = 0x4C45444745523031
    state = mix(state, 1)
    state = mix(state, len(rows))
    for row in rows:
        for word in row:
            state = mix(state, word)
    return ctypes.c_int64(state).value


def test_empty_state_checksum_is_pinned() -> None:
    assert state_checksum({}, {}) == EMPTY_CHECKSUM
    assert CHECKSUM_VERSION == 1
    assert ROW_WORDS == 7


def test_sample_state_checksum_is_pinned_and_matches_reference() -> None:
    rows = canonical_rows(SAMPLE_POSITIONS, SAMPLE_BUCKETS)
    assert rows == [
        (0, 1, -3, 5, 2, 0, 1),
        (1, 0, 2, 0, 0, 0, 0),
        (2, 2, 0, 0, 0, 7, 0),
    ]
    assert state_checksum(SAMPLE_POSITIONS, SAMPLE_BUCKETS) == SAMPLE_CHECKSUM
    assert _reference_checksum(rows) == SAMPLE_CHECKSUM


def test_checksum_ignores_dictionary_insertion_order() -> None:
    forward = state_checksum(SAMPLE_POSITIONS, SAMPLE_BUCKETS)
    reverse = state_checksum(
        dict(reversed(list(SAMPLE_POSITIONS.items()))), dict(reversed(list(SAMPLE_BUCKETS.items())))
    )
    assert forward == reverse


def test_checksum_omits_all_zero_rows() -> None:
    padded_positions = {**SAMPLE_POSITIONS, (5, 5): 0}
    padded_buckets = {**SAMPLE_BUCKETS, (6, 6, 0): (0, 0), (6, 6, 1): (0, 0)}
    assert canonical_rows(padded_positions, padded_buckets) == canonical_rows(SAMPLE_POSITIONS, SAMPLE_BUCKETS)
    assert state_checksum(padded_positions, padded_buckets) == SAMPLE_CHECKSUM


@pytest.mark.parametrize(
    ("positions", "buckets"),
    [
        ({(0, 1): -2, (1, 0): 2}, SAMPLE_BUCKETS),
        (SAMPLE_POSITIONS, {**SAMPLE_BUCKETS, (0, 1, 0): (6, 2)}),
        (SAMPLE_POSITIONS, {**SAMPLE_BUCKETS, (0, 1, 0): (5, 3)}),
        (SAMPLE_POSITIONS, {**SAMPLE_BUCKETS, (0, 1, 1): (1, 1)}),
        (SAMPLE_POSITIONS, {**SAMPLE_BUCKETS, (0, 1, 1): (0, 2)}),
        ({(0, 2): -3, (1, 0): 2}, SAMPLE_BUCKETS),
        ({(1, 1): -3, (1, 0): 2}, SAMPLE_BUCKETS),
    ],
)
def test_checksum_changes_when_any_field_changes(
    positions: dict[tuple[int, int], int], buckets: dict[tuple[int, int, int], tuple[int, int]]
) -> None:
    assert state_checksum(positions, buckets) != SAMPLE_CHECKSUM


def test_buy_and_sell_buckets_do_not_collide() -> None:
    buy = state_checksum({}, {(0, 0, 0): (4, 0)})
    sell = state_checksum({}, {(0, 0, 1): (4, 0)})
    assert buy != sell


def test_words_checksum_matches_rows_checksum() -> None:
    rows = canonical_rows(SAMPLE_POSITIONS, SAMPLE_BUCKETS)
    flat = [word for row in rows for word in row]
    assert words_checksum(flat) == rows_checksum(rows) == SAMPLE_CHECKSUM


def test_words_checksum_rejects_partial_row() -> None:
    with pytest.raises(ValueError, match="multiple"):
        words_checksum([1, 2, 3])


def test_rows_checksum_rejects_out_of_range_word() -> None:
    with pytest.raises(ValueError, match="signed 64-bit"):
        rows_checksum([(0, 0, 1 << 63, 0, 0, 0, 0)])


def test_rows_checksum_rejects_wrong_row_width() -> None:
    with pytest.raises(ValueError, match="words"):
        rows_checksum([(0, 0, 1)])


def test_canonical_rows_rejects_unknown_side() -> None:
    with pytest.raises(ValueError, match="side"):
        canonical_rows({}, {(0, 0, 2): (1, 0)})


def test_signed_conversion_round_trips_int64_extremes() -> None:
    for value in (0, 1, -1, (1 << 63) - 1, -(1 << 63)):
        assert to_signed64(to_unsigned64(value)) == value
    assert to_signed64(1 << 63) == -(1 << 63)
    assert to_unsigned64(-1) == (1 << 64) - 1


def test_mix64_stays_within_64_bits_and_is_word_sensitive() -> None:
    first = mix64(7, 1)
    assert 0 <= first < (1 << 64)
    assert mix64(7, 2) != first
    assert mix64(8, 1) != first
    assert mix64(7, -1) == mix64(7, (1 << 64) - 1)


def test_checksum_is_identical_across_processes_and_hash_seeds() -> None:
    module_path = Path(ledger_checksum.__file__)
    code = (
        "import importlib.util, sys\n"
        "spec = importlib.util.spec_from_file_location('ledger_checksum_probe', sys.argv[1])\n"
        "module = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(module)\n"
        "positions = {(0, 1): -3, (1, 0): 2}\n"
        "buckets = {(2, 2, 1): (7, 0), (0, 1, 1): (0, 1), (0, 1, 0): (5, 2)}\n"
        "print(module.state_checksum(positions, buckets))\n"
    )
    seen = set()
    for seed in ("0", "1", "4242", "random"):
        env = {**os.environ, "PYTHONHASHSEED": seed}
        result = subprocess.run(
            [sys.executable, "-I", "-c", code, str(module_path)],
            capture_output=True,
            text=True,
            env=env,
            check=True,
            timeout=20,
        )
        seen.add(int(result.stdout.strip()))
    assert seen == {SAMPLE_CHECKSUM}
