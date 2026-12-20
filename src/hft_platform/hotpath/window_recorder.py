"""Order-window recorder: a fixed, preallocated ring of the order-path TSC stamps of each taken command.

The command consumer calls record() once per settled command, after the SDK stamp, on its own thread. One
compiled nogil copy of a few words into a preallocated int64 row; the oldest row is overwritten when the ring
is full, so nothing is allocated per order and the consumer never waits for a reader.

Readers (snapshot, dump) run off the order path, on any other thread. A reader copies the ring and keeps only
rows that cannot have been overwritten or half written during the copy, so a snapshot can miss the newest
rows but never returns a torn one. dump() writes a .npz file (blocking IO): never call it on the event loop
or the consumer thread. scripts/roadmap/theshow_window.py reads the dump.

Columns (WR_*): command kind, consumer verdict, symbol, side, cmd id, then the raw TSC stamps in path order
(callback, ingest, R47 start, R47 end, intent start, publish, take, verdict, GIL reacquired, SDK call). A
stamp of 0 means the stage was not stamped for that command.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
from numba import njit

from hft_platform.hotpath._intrinsics import load_acquire, store_release
from hft_platform.hotpath.layout import (
    CMD_CB_TSC,
    CMD_CMD_ID,
    CMD_DONE_TSC,
    CMD_GIL_TSC,
    CMD_INGEST_TSC,
    CMD_KIND,
    CMD_R47_T0,
    CMD_R47_T1,
    CMD_SDK_TSC,
    CMD_SIDE,
    CMD_SYM,
    CMD_T0_TSC,
    CMD_TAKE_TSC,
    CMD_VERDICT_TSC,
)

WR_KIND = 0
WR_VERDICT = 1
WR_SYM = 2
WR_SIDE = 3
WR_CMD_ID = 4
WR_CB = 5
WR_INGEST = 6
WR_R47_T0 = 7
WR_R47_T1 = 8
WR_T0 = 9
WR_DONE = 10
WR_TAKE = 11
WR_VERDICT_TSC = 12
WR_GIL = 13
WR_SDK = 14
WR_WIDTH = 16

WR_COLUMNS = (
    "kind",
    "verdict",
    "sym",
    "side",
    "cmd_id",
    "cb",
    "ingest",
    "r47_t0",
    "r47_t1",
    "t0",
    "done",
    "take",
    "verdict_tsc",
    "gil",
    "sdk",
)
STAMP_COLUMNS = WR_COLUMNS[WR_CB : WR_SDK + 1]

COUNT = 0
CURSOR_WORDS = 8
DEFAULT_CAPACITY = 1 << 16


@njit(cache=True, nogil=True)
def window_record(buf, cursor, row, verdict):
    """Copy the stamps of one taken command row into the next ring row; returns False for a row too narrow."""
    if row.shape[0] <= CMD_SDK_TSC or buf.shape[1] < WR_WIDTH:
        return False
    n = cursor[COUNT]
    rec = buf[n & (buf.shape[0] - 1)]
    rec[WR_KIND] = row[CMD_KIND]
    rec[WR_VERDICT] = verdict
    rec[WR_SYM] = row[CMD_SYM]
    rec[WR_SIDE] = row[CMD_SIDE]
    rec[WR_CMD_ID] = row[CMD_CMD_ID]
    rec[WR_CB] = row[CMD_CB_TSC]
    rec[WR_INGEST] = row[CMD_INGEST_TSC]
    rec[WR_R47_T0] = row[CMD_R47_T0]
    rec[WR_R47_T1] = row[CMD_R47_T1]
    rec[WR_T0] = row[CMD_T0_TSC]
    rec[WR_DONE] = row[CMD_DONE_TSC]
    rec[WR_TAKE] = row[CMD_TAKE_TSC]
    rec[WR_VERDICT_TSC] = row[CMD_VERDICT_TSC]
    rec[WR_GIL] = row[CMD_GIL_TSC]
    rec[WR_SDK] = row[CMD_SDK_TSC]
    store_release(cursor, COUNT, n + 1)
    return True


@njit(cache=True, nogil=True)
def window_count(cursor):
    return load_acquire(cursor, COUNT)


class WindowRecorder:
    """Single writer (the command consumer thread), any number of off-path readers."""

    __slots__ = ("buf", "cursor", "capacity", "ns_per_tick")

    def __init__(self, capacity: int = DEFAULT_CAPACITY, ns_per_tick: float = 0.0) -> None:
        if capacity <= 0 or capacity & (capacity - 1):
            raise ValueError(f"window recorder capacity must be a power of two, got {capacity}")
        if ns_per_tick < 0:
            raise ValueError("ns_per_tick must not be negative")
        self.capacity = capacity
        self.ns_per_tick = float(ns_per_tick)
        self.buf = np.zeros((capacity, WR_WIDTH), dtype=np.int64)
        self.cursor = np.zeros(CURSOR_WORDS, dtype=np.int64)
        window_record(self.buf, self.cursor, np.zeros(1, dtype=np.int64), 0)
        window_count(self.cursor)

    def record(self, row: np.ndarray, verdict: int) -> bool:
        return bool(window_record(self.buf, self.cursor, row, verdict))

    @property
    def count(self) -> int:
        """Rows recorded since construction, including rows already overwritten."""
        return int(window_count(self.cursor))

    def snapshot(self) -> np.ndarray:
        """Recorded rows, oldest first; only rows that were complete and not overwritten during the copy.

        At most capacity - 1 rows: the slot the writer fills next may be half written at any moment.
        """
        before = int(window_count(self.cursor))
        copy = self.buf.copy()
        after = int(window_count(self.cursor))
        lo = max(0, after + 1 - self.capacity)
        if before <= lo:
            return np.zeros((0, WR_WIDTH), dtype=np.int64)
        index = np.arange(lo, before, dtype=np.int64) & (self.capacity - 1)
        return copy[index]

    def dump(self, path: str | Path, ns_per_tick: float | None = None) -> dict[str, Any]:
        """Write a snapshot to an .npz file (off-path only: blocking IO) and return its summary."""
        rows = self.snapshot()
        rate = self.ns_per_tick if ns_per_tick is None else float(ns_per_tick)
        recorded = self.count
        np.savez(
            Path(path),
            stamps=rows,
            columns=np.array(WR_COLUMNS),
            ns_per_tick=np.float64(rate),
            recorded=np.int64(recorded),
            capacity=np.int64(self.capacity),
        )
        return {"rows": int(rows.shape[0]), "recorded": recorded, "ns_per_tick": rate}


def load_dump(path: str | Path) -> tuple[np.ndarray, float, dict[str, int]]:
    """Read a dump written by WindowRecorder.dump: (stamps, ns_per_tick, {recorded, capacity})."""
    with np.load(Path(path), allow_pickle=False) as data:
        columns = tuple(str(c) for c in data["columns"])
        if columns != WR_COLUMNS:
            raise ValueError(f"window dump columns {columns} do not match this recorder {WR_COLUMNS}")
        stamps = np.asarray(data["stamps"], dtype=np.int64)
        rate = float(data["ns_per_tick"])
        meta = {"recorded": int(data["recorded"]), "capacity": int(data["capacity"])}
    return stamps, rate, meta
