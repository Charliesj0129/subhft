"""Load .wal/archive tar.gz fixtures into ordered MarketDataEvent dicts.

Public API:
    load_market_data_events(path, symbols=None) -> Iterator[dict]

Each yielded dict is a single market_data row (BidAsk or Tick) from the
WAL archive, sorted by exch_ts ascending across all shards.
"""

from __future__ import annotations

import gc
import json
import tarfile
from collections.abc import Iterator
from contextlib import contextmanager
from itertools import islice
from pathlib import Path

_BATCH_LINES = 512


class FixtureLoadError(RuntimeError):
    pass


@contextmanager
def _collector_paused() -> Iterator[None]:
    """Hold off cyclic garbage collection: a day of rows is millions of live containers and no cycles."""
    was_enabled = gc.isenabled()
    gc.disable()
    try:
        yield
    finally:
        if was_enabled:
            gc.enable()


def _iter_shard_rows(reader) -> Iterator[dict]:
    """Yield body rows from a single jsonl shard. Skips header (first line)."""
    lines = (line for line in map(str.strip, reader) if line)
    try:
        header = json.loads(next(lines, "null"))
    except ValueError:
        return
    if header is None or header.get("__wal_table__") != "hft.market_data":
        return
    while batch := list(islice(lines, _BATCH_LINES)):
        yield from _parse_batch(batch)


def _parse_batch(lines: list[str]) -> list[dict]:
    """The rows of *lines*, unparseable lines dropped.

    Whole objects are parsed as one array, which shares the key strings between rows. Anything else in the batch,
    such as a line cut short by a crash, sends all of it through the line-by-line parse.
    """
    if all(line[0] == "{" and line[-1] == "}" for line in lines):
        try:
            rows = json.loads(f"[{','.join(lines)}]")
        except (ValueError, RecursionError):
            rows = []
        if len(rows) == len(lines):
            return rows
    out: list[dict] = []
    for line in lines:
        try:
            out.append(json.loads(line))
        except (ValueError, RecursionError):
            continue
    return out


def load_market_data_events(
    path: str | Path,
    *,
    symbols: set[str] | None = None,
) -> Iterator[dict]:
    """Yield market_data rows from a .tar.gz WAL fixture, sorted by exch_ts."""
    p = Path(path)
    if not p.exists():
        raise FixtureLoadError(f"fixture not found: {p}")
    with _collector_paused():
        rows = _sorted_rows(p, symbols)
    rows.reverse()
    while rows:
        yield rows.pop()


def _sorted_rows(p: Path, symbols: set[str] | None) -> list[dict]:
    rows: list[dict] = []
    with tarfile.open(p, "r:gz") as tar:
        for member in tar:
            if not member.isfile():
                continue
            if not member.name.endswith(".jsonl"):
                continue
            f = tar.extractfile(member)
            if f is None:
                continue
            for row in _iter_shard_rows(line.decode("utf-8") for line in f):
                if symbols is not None and row.get("symbol") not in symbols:
                    continue
                rows.append(row)
    rows.sort(key=lambda r: int(r.get("exch_ts", 0)))
    return rows
