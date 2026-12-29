"""Compare the binary and JSON replay paths inside a real ClickHouse engine.

Uses ``clickhouse-local`` on throwaway directories with every repository migration
applied, one process per insert. It never contacts a running server. The same recorder
rows are written by the real WAL writer in both formats, replayed by the real loader
code, and inserted: the binary path as the Native block it sends, the JSON path as the
row lists it sends. Stored rows must be identical, a repeated token must store nothing,
and the time ClickHouse needs for the Native block is reported.
"""

import argparse
import json
import subprocess
import tempfile
import time
from pathlib import Path

from t3_wal_data import emit, market_columns, quiet_logs

from hft_platform.recorder._loader_batch import format_market_data
from hft_platform.recorder._loader_replay import dedup_settings, replay_content_hash
from hft_platform.recorder.schema import MIGRATIONS_DIR, _extract_up_statements
from hft_platform.recorder.wal_native import market_data_block
from hft_platform.recorder.wal_segment import encode_segment, rows_from_columns, verify_segment


def run(binary: str, path: Path, sql: str, data: bytes | memoryview | None = None) -> str:
    command = [binary, "--path", str(path), "--multiquery", "--query", sql]
    result = subprocess.run(command, input=data, stdin=None if data else subprocess.DEVNULL, capture_output=True)
    if result.returncode:
        raise RuntimeError(result.stderr.decode()[-2000:])
    return result.stdout.decode().strip()


def insert(binary: str, path: Path, names: list[str], fmt: str, data, token: str) -> float:
    settings = ", ".join(f"{key}={value!r}" for key, value in dedup_settings(token).items())
    start = time.perf_counter()
    run(binary, path, f"INSERT INTO hft.market_data ({', '.join(names)}) SETTINGS {settings} FORMAT {fmt}", data)
    return time.perf_counter() - start


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--binary", default="clickhouse-local")
    parser.add_argument("--directory", default=None)
    parser.add_argument("--rows", type=int, default=50_000)
    args = parser.parse_args()
    quiet_logs()
    columns = market_columns(args.rows, 11, "redrawn")
    segment = verify_segment(b"".join(encode_segment(columns, "parity")))
    names, block = market_data_block(segment)
    guard = replay_content_hash.set(segment.content_hash)
    json_names, rows = format_market_data(json.loads(json.dumps(rows_from_columns(columns))))
    replay_content_hash.reset(guard)
    lines = b"".join(json.dumps(row, default=str).encode() + b"\n" for row in rows)
    every = "SELECT count(), sum(cityHash64(*)), groupBitXor(cityHash64(*)) FROM hft.market_data"
    with tempfile.TemporaryDirectory(dir=args.directory, prefix="t3-parity-") as directory:
        stores = {name: Path(directory) / name for name in ("binary", "json")}
        statements = []
        for migration in sorted(Path(MIGRATIONS_DIR).glob("*.sql")):
            statements.extend(f"{statement};" for statement in _extract_up_statements(migration.read_text()))
        for path in stores.values():
            path.mkdir()
            run(args.binary, path, "\n".join(statements))
            run(args.binary, path, "ALTER TABLE hft.market_data REMOVE TTL")
        idle = min(insert(args.binary, stores["binary"], names, "Native", b"\0\0", "empty") for _ in range(3))
        seconds = insert(args.binary, stores["binary"], names, "Native", block.payload, segment.content_hash)
        insert(args.binary, stores["json"], json_names, "JSONCompactEachRow", lines, segment.content_hash)
        stored = {name: run(args.binary, path, every) for name, path in stores.items()}
        insert(args.binary, stores["binary"], names, "Native", block.payload, segment.content_hash)
        repeated = run(args.binary, stores["binary"], every)
    same = stored["binary"] == stored["json"] and stored["binary"].split("\t")[0] == str(args.rows)
    emit(
        rows=args.rows,
        identical_to_json_path=same,
        repeated_token_stored_nothing=repeated == stored["binary"],
        stored=stored,
        engine_insert_seconds=round(seconds - idle, 3),
        engine_insert_rows_s=round(args.rows / max(seconds - idle, 1e-3)),
    )
    if not same or repeated != stored["binary"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
