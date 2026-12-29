"""hft.fills after the 2026-04-25 table rebuild: does the recorder's fill row fit the table.

Applies the tree's real migration directory with the runner's own apply_schema, against a
clickhouse-local store that stands in for the ClickHouse server, then builds the fill record
with the real recorder mapper and sends it through the real insert_with_retry and write_to_dlq.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import _rig

SRC = _rig.pin_tree()

from hft_platform.contracts.execution import FillEvent, Side
from hft_platform.feed_adapter.normalizer import SymbolMetadata
from hft_platform.recorder import _loader_ch, _loader_dlq
from hft_platform.recorder.mapper import map_event_to_record
from hft_platform.recorder.schema import apply_schema

CLICKHOUSE_LOCAL = "/usr/bin/clickhouse-local"
LEDGER_VERSIONS_FROM_REBUILD_ERA = ("20260325_002", "20260327_002", "20260330_001")


class LocalStore:
    """ClickHouse client surface the runner uses, delegated to clickhouse-local on one data path."""

    def __init__(self, data_path: Path) -> None:
        self.data_path = str(data_path)
        self.last_error = ""

    def _run(self, args: list[str], stdin: str | None = None) -> str:
        proc = subprocess.run(
            [CLICKHOUSE_LOCAL, "--path", self.data_path, *args],
            input=stdin,
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        if proc.returncode != 0:
            self.last_error = (proc.stderr or proc.stdout).strip().splitlines()[-1][:300]
            raise RuntimeError(self.last_error)
        return proc.stdout

    def command(self, sql: str) -> None:
        self._run(["-q", sql])

    def query(self, sql: str) -> Any:
        text = self._run(["--format", "TSV", "-q", sql])
        rows = [line.split("\t") for line in text.splitlines() if line != ""]
        return SimpleNamespace(result_rows=rows)

    def insert(self, table: str, data: list[list[Any]], column_names: list[str]) -> None:
        lines = [json.dumps(dict(zip(column_names, row, strict=True)), ensure_ascii=False) for row in data]
        self._run(
            ["-q", f"INSERT INTO {table} ({', '.join(column_names)}) FORMAT JSONEachRow"], stdin="\n".join(lines) + "\n"
        )


def build_fill_record(fixture: dict[str, Any], metadata_path: Path) -> dict[str, Any]:
    """The fill record exactly as the recorder mapper builds it from a FillEvent."""
    fill = fixture["fill"]
    event = FillEvent(
        fill_id=fill["fill_id"],
        account_id="replay",
        order_id=fill["order_id"],
        strategy_id=fill["strategy_id"],
        symbol=fill["symbol"],
        side=Side[fill["side"]],
        qty=int(fill["qty"]),
        price=int(fill["price"]),
        fee=int(fill["fee"]),
        tax=int(fill["tax"]),
        ingest_ts_ns=int(fill["ingest_ts_ns"]),
        match_ts_ns=int(fill["match_ts_ns"]),
        decision_price=int(fill["decision_price"]),
        arrival_price=int(fill["arrival_price"]),
        client_order_id=fill["client_order_id"],
    )
    result = map_event_to_record(event, SymbolMetadata(str(metadata_path)))
    if result is None or result[0] != "fills":
        raise RuntimeError("mapper did not produce a fills record")
    return result[1]


def main(fixture_dir: Path) -> None:
    fixture = _rig.load_json(fixture_dir, "inputs.json")
    work = Path(tempfile.mkdtemp(prefix="incident_fills_"))
    metadata_path = work / "symbols.yaml"
    metadata_path.write_text(fixture["symbol_metadata_yaml"], encoding="utf-8")
    store = LocalStore(work / "ch")
    chain = _rig.Chain()

    apply_schema(store)
    table_columns = {
        row[0]
        for row in store.query("SELECT name FROM system.columns WHERE database = 'hft' AND table = 'fills'").result_rows
    }
    record = build_fill_record(fixture, metadata_path)
    missing = sorted(set(record) - table_columns)
    ledger = {row[0] for row in store.query("SELECT version FROM hft.schema_migrations").result_rows}
    chain.mark("rebuild_reverted_three_alters", bool(missing))
    chain.mark("schema_migrations_lists_reverted_alters", set(LEDGER_VERSIONS_FROM_REBUILD_ERA) <= ledger)

    svc = SimpleNamespace(
        ch_client=store,
        _ch_lock=threading.Lock(),
        _insert_max_retries=1,
        metrics=None,
        dlq_dir=str(work / "dlq"),
    )
    columns = sorted(record)
    accepted = _loader_ch.insert_with_retry(svc, "hft.fills", columns, [[record[c] for c in columns]], "fills", 1)
    chain.mark("fill_insert_rejected", not accepted)
    if not accepted:
        _loader_dlq.write_to_dlq(svc, "fills", [record], store.last_error or "insert failed")
    row_count = int(store.query("SELECT count() FROM hft.fills").result_rows[0][0])
    dlq_files = sorted(p.name for p in (work / "dlq").glob("fills_*.jsonl")) if (work / "dlq").exists() else []
    _rig.emit(
        SRC,
        chain,
        {
            "fills_row_count": row_count,
            "insert_accepted": bool(accepted),
            "fills_missing_mapper_columns": missing,
            "dlq_batches": len(dlq_files),
        },
    )


if __name__ == "__main__":
    main(Path(sys.argv[1]))
