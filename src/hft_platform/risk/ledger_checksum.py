"""Canonical checksum of pending-exposure ledger state, defined in one place.

The ledger mirror (risk/ledger_mirror.py) recomputes this value from its replayed
PendingExposureLedger and compares it with the value the journal writer stored in
a CHECKPOINT record (word w3). The kernel ledger must compute the identical
value from its own arrays, so the input is pure integers keyed by dense indexes
and never touches a Python object, a string or the process hash seed.

Canonical state, version 1 (CHECKSUM_VERSION):

    one row per (strategy_idx, symbol_idx) pair with any non-zero value,
    sorted ascending by (strategy_idx, symbol_idx), each row exactly 7 words:

        word 0  strategy_idx
        word 1  symbol_idx
        word 2  position          signed, account position after applied fills
        word 3  buy_working       W of the (strategy, symbol, BUY) bucket
        word 4  buy_unapplied     U of the (strategy, symbol, BUY) bucket
        word 5  sell_working      W of the (strategy, symbol, SELL) bucket
        word 6  sell_unapplied    U of the (strategy, symbol, SELL) bucket

A row whose five values are all zero is omitted, so a dense kernel array and a
sparse mirror dictionary give the same row set. Every word is a signed 64-bit
integer. Single account only: the account is not part of the state.

Byte-free hash over the word stream. All arithmetic is modulo 2**64 on the
two's-complement unsigned image of each word:

    mix(h, w): x = (h ^ w) + 0x9E3779B97F4A7C15
               x = (x ^ (x >> 30)) * 0xBF58476D1CE4E5B9
               x = (x ^ (x >> 27)) * 0x94D049BB133111EB
               return x ^ (x >> 31)

    h = SEED (0x4C45444745523031)
    h = mix(h, CHECKSUM_VERSION)
    h = mix(h, number_of_rows)
    for each row, for each of its 7 words in order: h = mix(h, word)
    checksum = h reinterpreted as signed int64

This is the SplitMix64 finalizer chained over the words; it is order sensitive,
needs no byte serialization, and maps one-to-one onto uint64 arithmetic in a
compiled kernel. The empty state hashes to the same constant in every process.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Final

CHECKSUM_VERSION: Final = 1
ROW_WORDS: Final = 7
SIDE_BUY: Final = 0
SIDE_SELL: Final = 1

_MASK: Final = (1 << 64) - 1
_SIGN: Final = 1 << 63
_SEED: Final = 0x4C45444745523031
_GAMMA: Final = 0x9E3779B97F4A7C15
_MUL_A: Final = 0xBF58476D1CE4E5B9
_MUL_B: Final = 0x94D049BB133111EB
_MIN_WORD: Final = -(1 << 63)
_MAX_WORD: Final = (1 << 63) - 1


def to_signed64(value: int) -> int:
    """Reinterpret the low 64 bits of value as a signed int64."""
    value &= _MASK
    return value - (1 << 64) if value & _SIGN else value


def to_unsigned64(value: int) -> int:
    """Return the two's-complement unsigned image of value in 64 bits."""
    return value & _MASK


def mix64(state: int, word: int) -> int:
    """Absorb one word into a 64-bit state; see the module docstring."""
    x = ((state ^ (word & _MASK)) + _GAMMA) & _MASK
    x = ((x ^ (x >> 30)) * _MUL_A) & _MASK
    x = ((x ^ (x >> 27)) * _MUL_B) & _MASK
    return x ^ (x >> 31)


def rows_checksum(rows: Sequence[Sequence[int]]) -> int:
    """Return the signed int64 checksum of already canonical rows.

    The caller guarantees the rows are sorted by (strategy_idx, symbol_idx),
    unique and non-zero; canonical_rows builds them from dictionaries. Raises
    ValueError for a row of the wrong width or a word outside int64.
    """
    state = mix64(mix64(_SEED, CHECKSUM_VERSION), len(rows))
    for row in rows:
        if len(row) != ROW_WORDS:
            raise ValueError(f"row must have {ROW_WORDS} words")
        for word in row:
            if type(word) is not int or not _MIN_WORD <= word <= _MAX_WORD:
                raise ValueError("row word must be a signed 64-bit integer")
            state = mix64(state, word)
    return to_signed64(state)


def canonical_rows(
    positions: Mapping[tuple[int, int], int],
    buckets: Mapping[tuple[int, int, int], tuple[int, int]],
) -> list[tuple[int, ...]]:
    """Build the sorted, zero-free row list from sparse state.

    positions maps (strategy_idx, symbol_idx) to the signed position.
    buckets maps (strategy_idx, symbol_idx, side) to (working, unapplied), with
    side SIDE_BUY (0) or SIDE_SELL (1). Missing entries are zero.
    """
    pairs = set(positions)
    for strategy_idx, symbol_idx, side in buckets:
        if side not in (SIDE_BUY, SIDE_SELL):
            raise ValueError("bucket side must be 0 (BUY) or 1 (SELL)")
        pairs.add((strategy_idx, symbol_idx))
    rows: list[tuple[int, ...]] = []
    for strategy_idx, symbol_idx in sorted(pairs):
        buy_w, buy_u = buckets.get((strategy_idx, symbol_idx, SIDE_BUY), (0, 0))
        sell_w, sell_u = buckets.get((strategy_idx, symbol_idx, SIDE_SELL), (0, 0))
        position = positions.get((strategy_idx, symbol_idx), 0)
        if position or buy_w or buy_u or sell_w or sell_u:
            rows.append((strategy_idx, symbol_idx, position, buy_w, buy_u, sell_w, sell_u))
    return rows


def state_checksum(
    positions: Mapping[tuple[int, int], int],
    buckets: Mapping[tuple[int, int, int], tuple[int, int]],
) -> int:
    """Return the signed int64 checksum of sparse ledger state (the CHECKPOINT w3 value)."""
    return rows_checksum(canonical_rows(positions, buckets))


def words_checksum(words: Iterable[int]) -> int:
    """Checksum a flat word stream of consecutive canonical rows, for kernel parity tests."""
    flat = list(words)
    if len(flat) % ROW_WORDS:
        raise ValueError(f"word count must be a multiple of {ROW_WORDS}")
    return rows_checksum([flat[index : index + ROW_WORDS] for index in range(0, len(flat), ROW_WORDS)])
