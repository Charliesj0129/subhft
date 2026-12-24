"""WAL replay stores rows twice when the loader dies between the insert and the dedup marker.

A WAL file is replayed once, the process dies after the sink accepted the rows and before
the _wal_dedup marker is written, and a restarted loader replays the same file against the
same sink. The sink is a durable in-memory double of ClickHouse that keeps accepted rows,
markers and insert-block tokens across restarts and applies the measured dedup semantics.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

import _rig

SRC = _rig.pin_tree()

from hft_platform.recorder.loader import WALLoaderService


class ProcessCrash(BaseException):
    """Bypasses operational exception handlers like an abrupt exit."""


class DurableSink:
    def __init__(self, window):
        self.window = window
        self.rows = []
        self.markers = set()
        self.remembered_tokens = []
        self.crash_after_next_insert = False
        self.tokens_seen = []

    def command(self, statement, parameters=None):
        return int((parameters["table_name"], parameters["hash"]) in self.markers)

    def insert(self, table, data, column_names, settings=None):
        if table == "hft._wal_dedup":
            self.markers.add(tuple(data[0][:2]))
            return
        token = (settings or {}).get("insert_deduplication_token")
        self.tokens_seen.append(token)
        dropped = token is not None and self.window > 0 and token in self.remembered_tokens
        if token is not None and self.window > 0 and not dropped:
            self.remembered_tokens.append(token)
            del self.remembered_tokens[: -self.window]
        if not dropped:
            self.rows.extend(dict(zip(column_names, row, strict=True)) for row in data)
        if self.crash_after_next_insert:
            self.crash_after_next_insert = False
            raise ProcessCrash()


def make_loader(directory, sink):
    wal, archive = directory / "wal", directory / "archive"
    wal.mkdir(parents=True, exist_ok=True)
    archive.mkdir(exist_ok=True)
    loader = WALLoaderService(wal_dir=str(wal), archive_dir=str(archive))
    loader.ch_client = sink
    loader.metrics = None
    loader._dedup_enabled = True
    loader._strict_order = False
    loader._insert_max_retries = 1
    return loader


def main(fixture_dir):
    inputs = _rig.load_json(fixture_dir, "inputs.json")
    chain = _rig.Chain()
    sink = DurableSink(inputs["sink"]["non_replicated_deduplication_window"])
    with tempfile.TemporaryDirectory() as temp:
        os.chdir(temp)
        first = make_loader(Path(temp), sink)
        path = Path(first.wal_dir) / inputs["wal_file"]
        path.write_text("".join(json.dumps(row) + "\n" for row in inputs["rows"]), encoding="utf-8")
        sink.crash_after_next_insert = True
        crashed = False
        try:
            first._process_single_file(str(path), force=True)
        except ProcessCrash:
            crashed = True
        rows_after_crash = len(sink.rows)
        marker_written = bool(sink.markers)
        restarted = make_loader(Path(temp), sink)
        replayed = restarted._process_single_file(str(path), force=True) if path.exists() else False
        archived = not path.exists()
    ids = sorted(row["order_id"] for row in sink.rows)
    chain.mark("rows_accepted_before_crash", crashed and rows_after_crash == len(inputs["rows"]))
    chain.mark("crash_before_dedup_marker", crashed and not marker_written)
    chain.mark("restart_replays_same_file", bool(replayed))
    chain.mark("rows_stored_twice", len(ids) > len(set(ids)))
    _rig.emit(
        SRC,
        chain,
        {
            "rows_stored": len(ids),
            "distinct_orders": len(set(ids)),
            "duplicated_order_ids": sorted({name for name in ids if ids.count(name) > 1}),
            "wal_file_archived": archived,
        },
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
