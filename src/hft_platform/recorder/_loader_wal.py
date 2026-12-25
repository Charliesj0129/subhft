"""WAL file discovery, manifest tracking, and single-file processing.

Functions operate on a ``WALLoaderService`` instance passed as the first
argument so that the public API stays in ``loader.py``.
"""

from __future__ import annotations

import errno
import fcntl
import glob
import hashlib
import os
import shutil
import tempfile
from typing import Any

from hft_platform.recorder._loader_common import (
    SEGMENT_SUFFIX,
    WAL_SUFFIXES,
    _loads,
    logger,
    timebase,
)
from hft_platform.utils import jsonfast

# ---------------------------------------------------------------------------
# Manifest helpers (P1-1)
# ---------------------------------------------------------------------------


def manifest_sidecar_dir(manifest_path: str) -> str:
    """Directory holding manifest sidecars (``.bak`` copy and temp files).

    Deliberately a *subdirectory* of the manifest's own directory:
    ``DiskPressureMonitor._wal_dir_size_mb`` sums only maxdepth-1 regular files
    in the WAL root, so sidecars parked one level down are never mistaken for
    pending WAL data. On 2026-07-24 a 165 MB ``manifest.txt`` plus its equally
    large ``.bak`` and temp copies pushed that sum past the 500 MB HALT
    threshold, and ``WALFirstWriter`` dropped live ``market_data`` rows while
    125 GB of disk was still free.
    """
    return os.path.join(os.path.dirname(manifest_path) or ".", "manifest.d")


def prune_manifest(svc: Any) -> int:
    """Drop manifest entries whose file is gone from both WAL and archive dirs.

    The manifest's only job is to stop ``get_new_files`` re-processing files
    still sitting in ``wal_dir`` (it computes ``listdir(wal_dir) - manifest``),
    so an entry naming a file present in neither ``wal_dir`` nor ``archive_dir``
    cannot suppress anything and is pure dead weight. Without pruning the
    manifest grows without bound: processed files are archived and then deleted
    after ``HFT_ARCHIVE_RETENTION_DAYS``, but their names used to stay in the
    manifest forever (4,595,589 lines / 165 MB on production).

    ``hft._wal_dedup`` backstops replay idempotency, so pruning cannot cause
    duplicate rows even if a pruned file were somehow to reappear.

    Returns the number of entries removed.
    """
    try:
        live = {f for f in os.listdir(svc.wal_dir) if f.endswith(WAL_SUFFIXES)}
    except OSError:
        return 0  # cannot enumerate WAL dir -> never prune blind
    archive_dir = getattr(svc, "archive_dir", None)
    if archive_dir and os.path.isdir(archive_dir):
        try:
            # Archiving preserves the basename (shutil.move into archive_dir),
            # so archived entries must survive pruning until retention deletes them.
            live |= {f for f in os.listdir(archive_dir) if f.endswith(WAL_SUFFIXES)}
        except OSError:
            return 0
    with svc._manifest_lock:
        before = len(svc._manifest)
        svc._manifest &= live
        removed = before - len(svc._manifest)
    if removed:
        logger.info("Pruned WAL manifest", removed=removed, remaining=before - removed)
    return removed


def load_manifest(svc: Any) -> None:
    """Load processed file manifest from disk.

    EC-5: Validates manifest against actual WAL directory to detect
    stuck files (in manifest but still pending in WAL dir).
    """
    if not os.path.exists(svc._manifest_path):
        svc._manifest = set()
        return
    try:
        with open(svc._manifest_path, "r") as f:
            svc._manifest = {line.strip() for line in f if line.strip()}
        logger.info("Loaded WAL manifest", count=len(svc._manifest))
    except Exception as e:
        logger.warning("Failed to load manifest, starting fresh", error=str(e))
        svc._manifest = set()
        return

    # EC-5: Detect stuck files still in WAL dir but marked as processed
    try:
        pending = {f for f in os.listdir(svc.wal_dir) if f.endswith(WAL_SUFFIXES)}
        stuck = svc._manifest & pending
        if stuck:
            logger.warning(
                "Manifest has entries still pending in WAL dir, allowing re-process",
                count=len(stuck),
            )
            svc._manifest -= stuck
    except OSError:
        pass


def save_manifest(svc: Any) -> None:
    """Save processed file manifest to disk atomically (P1-1, EC-5).

    Uses temp file + fsync + rename to prevent corruption on crash.
    """
    manifest_dir = os.path.dirname(svc._manifest_path) or "."
    sidecar_dir = manifest_sidecar_dir(svc._manifest_path)
    try:
        os.makedirs(manifest_dir, exist_ok=True)
        os.makedirs(sidecar_dir, exist_ok=True)
        # Reclaim the pre-2026-07-25 sidecar that used to live beside the
        # manifest; left in place it keeps inflating _wal_dir_size_mb after
        # deploy. Nothing reads it -- it is write-only insurance.
        legacy_bak = svc._manifest_path + ".bak"
        if os.path.exists(legacy_bak):
            try:
                os.unlink(legacy_bak)
                logger.info("Removed legacy manifest sidecar from WAL root", path=legacy_bak)
            except OSError as exc:
                logger.warning("Could not remove legacy manifest sidecar", path=legacy_bak, error=str(exc))
        prune_manifest(svc)
        if os.path.exists(svc._manifest_path):
            bak_path = os.path.join(sidecar_dir, os.path.basename(svc._manifest_path) + ".bak")
            try:
                shutil.copy2(svc._manifest_path, bak_path)
            except OSError:
                pass
        # Snapshot under the lock: mark_processed can add entries concurrently,
        # and iterating a mutating set raises RuntimeError.
        with svc._manifest_lock:
            entries = sorted(svc._manifest)
        # Same-filesystem subdirectory, so the rename below stays atomic.
        fd, tmp_path = tempfile.mkstemp(suffix=".tmp", dir=sidecar_dir)
        # M2 (2026-04-25): finally-cleanup. Manifest writer is the most likely
        # source of the 8 orphan tmp*.tmp files seen in production /app/.wal/
        # because it runs on the loader thread which can be killed on
        # SIGTERM during the rare-window between fsync and rename.
        try:
            with os.fdopen(fd, "w") as f:
                for fname in entries:
                    f.write(fname + "\n")
                f.flush()
                os.fsync(f.fileno())
            os.rename(tmp_path, svc._manifest_path)
            # Directory fsync to ensure rename is durable on crash
            try:
                dir_fd = os.open(manifest_dir, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    os.fsync(dir_fd)
                finally:
                    os.close(dir_fd)
            except OSError:
                pass  # Best-effort; rename itself is atomic
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.unlink(tmp_path)
                    try:
                        from hft_platform.observability.metrics import MetricsRegistry

                        m = MetricsRegistry.get()
                        if m is not None:
                            m.wal_orphan_tmp_cleaned_total.labels(location="loader_manifest").inc()
                    except Exception as _exc:  # noqa: BLE001
                        pass
                except OSError:
                    pass
    except Exception as e:
        logger.warning("Failed to save manifest", error=str(e))


# ---------------------------------------------------------------------------
# File discovery helpers
# ---------------------------------------------------------------------------


def extract_file_ts(fname: str) -> int:
    """Extract nanosecond timestamp from WAL filename (EC-2).

    Filename formats:
    - ``{table}_{nanosecond_ts}.jsonl`` (legacy)
    - ``{table}_{nanosecond_ts}_{sequence}.jsonl``
    - ``batch_{nanosecond_ts}_{sequence}.jsonl``

    Returns 0 if parsing fails.
    """
    try:
        base = fname.rsplit(".", 1)[0]
        if base.startswith(("batch_", "emergency_")):
            parts = base.split("_")
            if len(parts) >= 3:
                return int(parts[1])
        parts = base.rsplit("_", 2)

        if len(parts) == 3 and parts[-1].isdecimal() and parts[-2].isdecimal() and int(parts[-2]) >= 10**17:
            return int(parts[-2])
        ts_str = parts[-1]
        return int(ts_str)
    except (ValueError, IndexError):
        return 0


def get_new_files(svc: Any) -> list[str]:
    """Get list of new WAL files not in manifest (P1-1, EC-2).

    Returns full file paths sorted by embedded nanosecond timestamp.
    """
    if not svc._manifest_enabled:
        files = [path for suffix in WAL_SUFFIXES for path in glob.glob(os.path.join(svc.wal_dir, f"*{suffix}"))]
        files.sort(key=lambda p: extract_file_ts(os.path.basename(p)))
        return files

    try:
        current = {f for f in os.listdir(svc.wal_dir) if f.endswith(WAL_SUFFIXES)}
    except OSError:
        return []

    new_files = sorted(current - svc._manifest, key=extract_file_ts)
    return [os.path.join(svc.wal_dir, f) for f in new_files]


def mark_processed(svc: Any, filename: str) -> None:
    """Mark file as processed in manifest (P1-1, CC-3 thread-safe)."""
    if not svc._manifest_enabled:
        return
    fname = os.path.basename(filename)
    with svc._manifest_lock:
        svc._manifest.add(fname)


# ---------------------------------------------------------------------------
# Table name parsing
# ---------------------------------------------------------------------------

_AUDIT_TABLES = frozenset({"audit.orders_log", "audit.risk_log", "audit.guardrail_log"})


def parse_table_from_filename(fname: str) -> str:
    """Extract target table name from WAL filename."""
    base = fname
    # Emergency dump files use batch format with __wal_table__ header;
    # filename-based parsing is not needed and would produce wrong results.
    if base.startswith("emergency"):
        return "unknown"
    stem = os.path.splitext(fname)[0]
    parts = stem.split("_")
    for index, part in enumerate(parts[:-1]):
        if part.isdecimal() and int(part) >= 10**17:
            stem = "_".join(parts[: index + 1])
            break
    for audit_table in _AUDIT_TABLES:
        if stem == audit_table or stem.startswith(f"{audit_table}_"):
            return audit_table
    if "_" in stem:
        base = stem.rsplit("_", 1)[0]
    if base.startswith("hft."):
        base = base.split(".", 1)[1]
    if base.startswith("market_data"):
        return "market_data"
    if base.startswith("orders"):
        return "orders"
    if base.startswith("fills"):
        return "fills"
    if base.startswith("risk_log"):
        return "risk_log"
    if base.startswith("backtest_runs"):
        return "backtest_runs"
    if base.startswith("latency_spans"):
        return "latency_spans"
    if base.startswith("pnl_snapshots"):
        return "pnl_snapshots"
    return base or "unknown"


def parse_batch_table_name(table_name: str) -> str:
    """Map batch writer table names to loader table names."""
    if table_name.startswith("hft."):
        table_name = table_name[4:]
    if table_name in _AUDIT_TABLES:
        return table_name
    mapping = {
        "market_data": "market_data",
        "orders": "orders",
        "trades": "trades",
        "fills": "fills",
        "risk_log": "risk_log",
        "logs": "risk_log",
        "backtest_runs": "backtest_runs",
        "latency_spans": "latency_spans",
        "pnl_snapshots": "pnl_snapshots",
    }
    result = mapping.get(table_name)
    if result is None:
        raise ValueError(f"Unknown table name in WAL batch: {table_name!r}")
    return result


def _batch_integrity_valid(lines: list, raw_lines: list[str]) -> bool:
    """Validate versioned sections before inserting any part of the file.

    Legacy split files advertised remaining rows rather than rows in the
    section, so their counts cannot safely be validated retrospectively.
    """
    expected: int | None = None
    expected_hash = ""
    digest = hashlib.sha256()
    seen = 0
    versioned = "__wal_version__" in lines[0]
    file_integrity = "__wal_file_sections__" in lines[0] or "__wal_file_sha256__" in lines[0]
    expected_sections = lines[0].get("__wal_file_sections__")
    expected_file_hash = lines[0].get("__wal_file_sha256__")
    sections = []
    if file_integrity and (
        not versioned
        or type(expected_sections) is not int
        or expected_sections < 1
        or not isinstance(expected_file_hash, str)
        or len(expected_file_hash) != 64
    ):
        return False
    for obj, raw in zip(lines, raw_lines, strict=True):
        if isinstance(obj, dict) and "__wal_table__" in obj:
            if not isinstance(obj["__wal_table__"], str) or not obj["__wal_table__"]:
                return False
            if ("__wal_version__" in obj) != versioned:
                return False
            has_file_integrity = "__wal_file_sections__" in obj or "__wal_file_sha256__" in obj
            if has_file_integrity != file_integrity:
                return False
            if file_integrity and (
                type(obj.get("__wal_file_sections__")) is not int
                or obj.get("__wal_file_sections__") != expected_sections
                or obj.get("__wal_file_sha256__") != expected_file_hash
            ):
                return False
            if "__sha256__" in obj and "__wal_version__" not in obj:
                return False
            if expected is not None and (seen != expected or digest.hexdigest() != expected_hash):
                return False
            expected = None
            seen = 0
            digest = hashlib.sha256()
            if "__wal_version__" in obj:
                count = obj.get("__row_count__")
                expected_hash = obj.get("__sha256__")
                if (
                    obj["__wal_version__"] != 2
                    or type(count) is not int
                    or count < 0
                    or not isinstance(expected_hash, str)
                    or len(expected_hash) != 64
                ):
                    return False
                expected = count
                digest.update(jsonfast.dumps([obj["__wal_table__"], count]) + b"\n")
                if file_integrity:
                    sections.append([obj["__wal_table__"], count, expected_hash])
        else:
            seen += 1
            if expected is not None:
                digest.update(raw.encode("utf-8") + b"\n")
    if expected is not None and (seen != expected or digest.hexdigest() != expected_hash):
        return False
    if file_integrity:
        return (
            len(sections) == expected_sections
            and hashlib.sha256(jsonfast.dumps(sections)).hexdigest() == expected_file_hash
        )
    return True


# ---------------------------------------------------------------------------
# Single-file processing
# ---------------------------------------------------------------------------


def process_single_file(svc: Any, fpath: str, force: bool = False) -> bool:
    """Process a single WAL file (CC-3: extracted for parallel use).

    Returns True if the file was successfully processed and archived.
    """
    fname = os.path.basename(fpath)

    # CE3-03: Shard claim
    if not svc._claim_registry.try_claim(fname):
        logger.debug("WAL file already claimed, skipping", file=fname)
        return False

    loaded = False
    try:
        loaded = _process_single_file_inner(svc, fpath, fname, force)
        return loaded
    except ConnectionError:
        logger.error("WAL file processing failed due to ClickHouse connection error", file=fname)
        return False
    finally:
        _note_retained(svc, fpath, fname, loaded)
        svc._claim_registry.release_claim(fname)


def _note_retained(svc: Any, fpath: str, fname: str, loaded: bool) -> None:
    """Remember a file that was tried and kept, so its retry is not taken for a late arrival."""
    with svc._loader_stats_lock:
        if not loaded and os.path.exists(fpath):
            svc._retained_files.add(fname)
        else:
            svc._retained_files.discard(fname)


def _process_single_file_inner(svc: Any, fpath: str, fname: str, force: bool) -> bool:
    """Inner processing logic (called after claim acquired)."""
    # Check modification time to ensure writer is done
    if not force:
        try:
            mtime = os.path.getmtime(fpath)
            if timebase.now_s() - mtime < 2.0:
                return False
        except OSError:
            return False

    archive_path = os.path.join(svc.archive_dir, fname)
    if os.path.lexists(archive_path):
        try:
            _archive_without_overwrite(fpath, archive_path)
            mark_processed(svc, fpath)
            return True
        except FileExistsError:
            logger.error("WAL archive destination exists; retaining source", file=fname)
            return False
        except OSError as exc:
            logger.error("WAL archive retry failed; retaining source", file=fname, error=str(exc))
            return False

    if svc._strict_order:
        file_ts = extract_file_ts(fname)
        with svc._loader_stats_lock:
            last_ts_snapshot = svc._last_processed_ts
            retained = fname in svc._retained_files
        if file_ts and file_ts < last_ts_snapshot and not retained:
            logger.warning(
                "WAL file timestamp out of order, quarantining (strict mode)",
                file=fname,
                file_ts=file_ts,
                last_ts=last_ts_snapshot,
            )
            svc._quarantine_corrupt_file(
                fpath,
                fname,
                f"out_of_order: file_ts={file_ts} < last_processed_ts={last_ts_snapshot}",
            )
            return False

    logger.info("Loading file", file=fname)
    replay = _replay_segment_file if fname.endswith(SEGMENT_SUFFIX) else _replay_json_file
    if not replay(svc, fpath, fname):
        return False

    # Move to archive
    try:
        _archive_without_overwrite(fpath, archive_path)
        logger.info("Archived file", file=fname)
        mark_processed(svc, fpath)

        file_ts = extract_file_ts(fname)
        with svc._loader_stats_lock:
            if file_ts > svc._last_processed_ts:
                svc._last_processed_ts = file_ts
            svc._processed_files_total += 1
        return True
    except FileNotFoundError:
        return False
    except FileExistsError:
        logger.error("WAL archive destination exists; retaining source", file=fname)
        return False


def _replay_segment_file(svc: Any, fpath: str, fname: str) -> bool:
    """Insert one binary market data segment; False keeps or quarantines the file."""
    from hft_platform.recorder._loader_ch import insert_block_with_dedup
    from hft_platform.recorder.wal_native import market_data_block
    from hft_platform.recorder.wal_segment import SegmentCorrupt, verify_segment

    try:
        with open(fpath, "rb") as f:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                logger.debug("File locked by writer, skipping", file=fname)
                return False
            blob = f.read()
    except FileNotFoundError:
        return False
    try:
        segment = verify_segment(blob)
        cols, block = market_data_block(segment)
    except SegmentCorrupt as exc:
        svc._quarantine_corrupt_file(fpath, fname, str(exc))
        return False
    if not insert_block_with_dedup(svc, "market_data", cols, block, segment.content_hash, fname):
        logger.error("WAL insert failed; retaining file for retry", file=fname, table="market_data")
        return False
    return True


def _replay_json_file(svc: Any, fpath: str, fname: str) -> bool:
    """Insert every section of one JSON lines file; False keeps or quarantines the file."""
    # Read all lines from file
    all_lines: list = []
    raw_lines: list[str] = []
    corrupt_lines = 0
    try:
        with open(fpath, "r") as f:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                logger.debug("File locked by writer, skipping", file=fname)
                return False
            try:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        all_lines.append(_loads(line))
                        raw_lines.append(line)
                    except Exception as _exc:  # noqa: BLE001
                        corrupt_lines += 1
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

        if corrupt_lines:
            svc._quarantine_corrupt_file(fpath, fname, f"{corrupt_lines} corrupt lines")
            return False

    except UnicodeDecodeError:
        svc._quarantine_corrupt_file(fpath, fname, "invalid UTF-8")
        return False
    except FileNotFoundError:
        return False

    if not all_lines:
        svc._quarantine_corrupt_file(fpath, fname, "empty WAL file; possible truncation")
        return False

    # CC-4: Detect multi-table batch format
    is_batch = isinstance(all_lines[0], dict) and "__wal_table__" in all_lines[0]
    if not is_batch and fname.startswith(("batch_", "emergency_")):
        svc._quarantine_corrupt_file(fpath, fname, "missing WAL batch header")
        return False

    if is_batch:
        if not _batch_integrity_valid(all_lines, raw_lines):
            svc._quarantine_corrupt_file(fpath, fname, "invalid versioned batch integrity")
            return False
        table_batches: list[tuple[str, list]] = []
        current_table = None
        current_rows: list = []

        for obj in all_lines:
            if isinstance(obj, dict) and "__wal_table__" in obj:
                if current_table and current_rows:
                    table_batches.append((current_table, current_rows))
                current_table = obj["__wal_table__"]
                current_rows = []
            else:
                current_rows.append(obj)

        if current_table and current_rows:
            table_batches.append((current_table, current_rows))

        validated_batches = []
        for target_table, rows in table_batches:
            try:
                parsed_table = parse_batch_table_name(target_table)
            except ValueError:
                logger.warning("Unknown batch table name, skipping batch entry", table=target_table, file=fname)
                return False
            validated_batches.append((parsed_table, rows))
        for parsed_table, rows in validated_batches:
            success = svc._insert_with_dedup(parsed_table, rows, fname)
            if not success:
                logger.error("WAL insert failed; retaining file for retry", file=fname, table=parsed_table)
                return False
    else:
        target_table = parse_table_from_filename(fname)
        if target_table == "unknown":
            logger.warning("Unknown table for file", file=fname)
            return False

        success = svc._insert_with_dedup(target_table, all_lines, fname)
        if not success:
            logger.error("WAL insert failed; retaining file for retry", file=fname, table=target_table)
            return False
    return True


def _archive_contents_match(source: str, destination: str) -> bool:
    if os.path.samefile(source, destination):
        return True
    if os.stat(source).st_size != os.stat(destination).st_size:
        return False
    hashes = []
    for path in (source, destination):
        digest = hashlib.sha256()
        with open(path, "rb") as file:
            for chunk in iter(lambda: file.read(1024 * 1024), b""):
                digest.update(chunk)
        hashes.append(digest.digest())
    return hashes[0] == hashes[1]


def _archive_without_overwrite(source: str, destination: str) -> None:
    """Publish an archive exclusively before removing the original WAL."""
    try:
        os.link(source, destination)
    except FileExistsError:
        if not _archive_contents_match(source, destination):
            raise
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise
        if os.path.lexists(destination):
            if not _archive_contents_match(source, destination):
                raise FileExistsError(errno.EEXIST, "archive collision", destination) from exc
        else:
            fd, temporary = tempfile.mkstemp(prefix=".wal-archive-", dir=os.path.dirname(destination))
            try:
                with os.fdopen(fd, "wb") as output, open(source, "rb") as input_file:
                    shutil.copyfileobj(input_file, output)
                    output.flush()
                    os.fsync(output.fileno())
                try:
                    os.link(temporary, destination)
                except FileExistsError:
                    if not _archive_contents_match(source, destination):
                        raise
            finally:
                os.unlink(temporary)
    archive_fd = os.open(os.path.dirname(destination), os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(archive_fd)
    finally:
        os.close(archive_fd)
    os.unlink(source)


def process_files(svc: Any, force: bool = False) -> None:
    """Process pending WAL files and load to ClickHouse.

    CC-3: Supports parallel file processing via ThreadPoolExecutor.
    """
    if not svc.ch_client:
        logger.debug("ClickHouse client not ready, deferring WAL processing")
        return

    files = get_new_files(svc)
    if not files:
        return

    processed = 0

    if svc._loader_concurrency > 1 and len(files) > 1:
        from concurrent.futures import ThreadPoolExecutor, as_completed

        with ThreadPoolExecutor(max_workers=svc._loader_concurrency) as pool:
            futures = {pool.submit(process_single_file, svc, f, force): f for f in files}
            for future in as_completed(futures):
                fpath = futures[future]
                try:
                    if future.result():
                        processed += 1
                except Exception as e:
                    logger.error(
                        "File processing failed",
                        file=fpath,
                        error=str(e),
                    )
    else:
        for fpath in files:
            try:
                if process_single_file(svc, fpath, force):
                    processed += 1
            except Exception as e:
                logger.error("File processing failed", file=fpath, error=str(e))

    if processed and svc._manifest_enabled:
        save_manifest(svc)
