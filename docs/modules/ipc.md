# ipc — Shared-Memory Snapshot Table

> **Package**: `src/hft_platform/ipc/`
> **Runtime Plane**: Infrastructure
> **Performance**: NOT VERIFIED in this pass. The old "~50ns writer" figure came from the removed Rust backend and is not re-measured.

## Overview

Shared-memory snapshot table for cross-process LOB data: one writer (engine), readers (monitor).

`shm_snapshot.py` is pure Python (`mmap`, `struct`, `fcntl`). The table is a regular file `/dev/shm/<name>.hft-py-v1` (`_segment_path`, line 73). Without `fcntl` or a `/dev/shm` directory, `_segment_path` raises `OSError`.

## Files

2 Python files: `__init__.py` and `shm_snapshot.py` (`ls src/hft_platform/ipc`).

| File | Key Exports | Purpose |
|------|-------------|---------|
| `shm_snapshot.py` | `ShmSnapshotWriter` (line 110), `ShmSnapshotReader` (line 208), `SnapshotSlot` (line 36) | mmap-backed shared-memory snapshot table |

## Architecture

```
Engine process (writer) -> [SHM segment] -> Monitor process (reader)
```

## Key APIs

```python
writer = ShmSnapshotWriter("hft_monitor_snapshot", max_symbols=64)
writer.publish(slot_idx=0, ts_ns=..., symbol_hash=..., lob_fields=[...], features=[...])

reader = ShmSnapshotReader("hft_monitor_snapshot", max_symbols=64)
slot = reader.read_slot(0)      # SnapshotSlot | None
version = reader.global_version()
```

Methods (shm_snapshot.py): `publish` (line 151), `read_slot` (line 276), `global_version` (line 297), `close` (lines 181, 312), context-manager `__enter__` / `__exit__`. `publish` raises `ValueError` unless `lob_fields` has 9 values and `features` has 16 (lines 162, 164). `max_symbols` must be between 1 and 10,000 (`_MAX_SYMBOLS`, line 32).

Defaults: segment name `"hft_monitor_snapshot"` and `max_symbols=64` (shm_snapshot.py:115, 213).

## SnapshotSlot

Fields: `version` (line 39), `ts_ns`, `symbol_hash`, `lob_fields` (tuple of 9 ints), `features` (tuple of 16 ints). The slot layout is `<QqQ25q` (`_SLOT`, line 30): version, `ts_ns`, `symbol_hash`, then 9 + 16 int64 values.

`_symbol_hash` (line 46) is FNV-1a 64-bit over the UTF-8 bytes of the symbol (`replace` on encode errors, so it does not raise); the offset basis constant is at line 66.

## Protocol

- Header `<8sQQ` (`_HEADER`, line 27): magic `HFTSHM01`, `max_symbols`, and a global version counter at byte offset 16 (`_GLOBAL_VERSION_OFFSET`, line 29).
- Slot version is odd while a write is in progress and even when complete. `publish` stores `2n - 1`, writes the payload, stores `2n`, then stores `n` as the global version (lines 173-176). `read_slot` returns `None` when the slot version is 0 or odd (line 291).
- `publish` takes `flock(LOCK_EX | LOCK_NB)` on the segment and returns without writing when the lock is busy (line 168). `read_slot` and `global_version` take `LOCK_SH | LOCK_NB` and return `None` / `0` on contention (lines 285, 305). A skipped snapshot is retried on the next call.
- Single writer: the writer holds `LOCK_EX | LOCK_NB` on the lease file `<name>.hft-py-v1.writer` (line 125), so a second writer on the same name fails in its constructor. The reader treats the segment as unavailable when it can take `LOCK_SH` on that lease (line 234).
- Restart: the writer builds the segment in a temp file under `/dev/shm`, preallocates it (`posix_fallocate`, line 133), and replaces the segment path with `os.replace` (line 139). `ShmSnapshotReader._refresh` re-maps when the inode changes and adds `(generation - 1) << 64` to the reported slot version (line 294). `ShmSnapshotWriter.close` unlinks the segment path (line 188).
- Permissions: the writer refuses a lease file not owned by its effective uid (line 123). Both sides refuse a lease or segment that is group- or world-writable (`0o022`), the reader also requires the segment owner to match the lease owner (line 250), and files are opened with `O_NOFOLLOW` (line 85).
- The writer is the engine (`services/market_data.py`, `ShmSnapshotWriter(shm_name, max_symbols=max_symbols)`); the reader is the monitor (`monitor/_data_source.py`, `ShmSnapshotReader`).
