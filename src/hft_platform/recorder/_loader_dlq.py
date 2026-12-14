"""Dead-letter-queue write/replay and periodic cleanup helpers.

Functions operate on a ``WALLoaderService`` instance passed as the first
argument so that the public API stays in ``loader.py``.
"""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
from typing import Any

from hft_platform.recorder._loader_common import (
    _dumps,
    _loads,
    logger,
    timebase,
)

# ---------------------------------------------------------------------------
# DLQ write
# ---------------------------------------------------------------------------


def write_to_dlq(
    svc: Any,
    table: str,
    rows: list[dict[str, Any]],
    error: str,
) -> None:
    """Write failed rows to Dead Letter Queue for later analysis."""
    os.makedirs(svc.dlq_dir, exist_ok=True)
    ts = int(timebase.now_ns())
    temp_path: str | None = None
    try:
        fd, temp_path = tempfile.mkstemp(prefix=f"{table}_{ts}_", suffix=".tmp", dir=svc.dlq_dir)
        dlq_file = temp_path[:-4] + ".jsonl"
        with os.fdopen(fd, "w") as f:
            serialized_rows = [_dumps(row) for row in rows]
            digest = hashlib.sha256((_dumps([table, len(rows)]) + "\n").encode("utf-8"))
            for serialized in serialized_rows:
                digest.update((serialized + "\n").encode("utf-8"))
            f.write(
                _dumps(
                    {
                        "_dlq_meta": True,
                        "table": table,
                        "error": error,
                        "timestamp": ts,
                        "row_count": len(rows),
                        "__dlq_version__": 1,
                        "__sha256__": digest.hexdigest(),
                    }
                )
                + "\n"
            )
            for serialized in serialized_rows:
                f.write(serialized + "\n")
            f.flush()
            os.fsync(f.fileno())

        os.link(temp_path, dlq_file)
        dir_fd = os.open(svc.dlq_dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        logger.warning(
            "Wrote failed batch to DLQ",
            table=table,
            count=len(rows),
            file=dlq_file,
        )
        if svc.metrics:
            try:
                svc.metrics.dlq_size_total.labels(source="recorder").inc()
            except Exception as exc:
                logger.debug("operation_failed", error=str(exc))
    except Exception as e:
        logger.error("Failed to write to DLQ", table=table, error=str(e))
    finally:
        if temp_path is not None:
            try:
                os.unlink(temp_path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                logger.warning("Failed to remove temporary DLQ file", error=str(exc))


# ---------------------------------------------------------------------------
# DLQ replay
# ---------------------------------------------------------------------------


def _matching_archive(source: str, destination: str) -> bool:
    from hft_platform.recorder._loader_wal import _archive_contents_match

    try:
        return _archive_contents_match(source, destination)
    except OSError:
        return False


def _read_dlq_rows(fpath: str, expected_table: str | None = None) -> list:
    """Read the complete batch, refusing corrupt or truncated DLQ files."""
    rows: list = []
    raw_rows: list[str] = []
    expected_rows: int | None = None
    expected_hash: str | None = None
    table: str | None = None
    with open(fpath, "r") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                obj = _loads(line)
            except Exception as exc:
                raise ValueError("corrupt JSON in DLQ file") from exc
            if isinstance(obj, dict) and any(key in obj for key in ("_dlq_meta", "__dlq_version__", "__sha256__")):
                if obj.get("_dlq_meta") is not True:
                    raise ValueError("invalid DLQ metadata marker")
                count = obj.get("row_count")
                if expected_rows is not None or type(count) is not int or count < 0:
                    raise ValueError("invalid DLQ metadata")
                expected_rows = count
                if "__dlq_version__" in obj or "__sha256__" in obj:
                    table = obj.get("table")
                    expected_hash = obj.get("__sha256__")
                    if (
                        type(obj.get("__dlq_version__")) is not int
                        or obj["__dlq_version__"] != 1
                        or not isinstance(table, str)
                        or not isinstance(expected_hash, str)
                        or len(expected_hash) != 64
                    ):
                        raise ValueError("invalid DLQ integrity metadata")
                continue
            rows.append(obj)
            raw_rows.append(line)
    if expected_rows is not None and expected_rows != len(rows):
        raise ValueError(f"DLQ row count mismatch: expected {expected_rows}, got {len(rows)}")
    if expected_rows is None and not rows:
        raise ValueError("empty DLQ file; possible truncation")
    if expected_hash is not None:
        from hft_platform.recorder._loader_wal import parse_table_from_filename

        if expected_table is not None and parse_table_from_filename(f"{table}_0.jsonl") != expected_table:
            raise ValueError("DLQ filename and metadata table mismatch")
        digest = hashlib.sha256((_dumps([table, expected_rows]) + "\n").encode("utf-8"))
        for line in raw_rows:
            digest.update((line + "\n").encode("utf-8"))
        if digest.hexdigest() != expected_hash:
            raise ValueError("DLQ content hash mismatch")
    return rows


def replay_dlq(
    svc: Any,
    dry_run: bool = False,
    max_files: int | None = None,
) -> dict:
    """Replay DLQ files back into ClickHouse.

    Returns dict with keys ``replayed``, ``skipped``, ``failed``,
    ``errors``.
    """
    if not os.path.isdir(svc.dlq_dir):
        logger.info(
            "DLQ directory does not exist, nothing to replay",
            dlq_dir=svc.dlq_dir,
        )
        return {"replayed": 0, "skipped": 0, "failed": 0, "errors": []}

    if not svc.ch_client and not dry_run:
        logger.error("Cannot replay DLQ: no ClickHouse client available")
        return {
            "replayed": 0,
            "skipped": 0,
            "failed": 0,
            "errors": ["no_client"],
        }

    replayed = 0
    skipped = 0
    failed = 0
    errors: list[str] = []
    selected = 0

    file_names = sorted([f for f in os.listdir(svc.dlq_dir) if f.endswith(".jsonl")])
    if isinstance(max_files, int) and max_files > 0:
        file_names = file_names[:max_files]

    from hft_platform.recorder._loader_wal import (
        _archive_without_overwrite,
        parse_table_from_filename,
    )

    for fname in file_names:
        selected += 1
        fpath = os.path.join(svc.dlq_dir, fname)
        archive_path = os.path.join(svc.archive_dir, fname)

        if os.path.lexists(archive_path):
            if _matching_archive(fpath, archive_path):
                if not dry_run:
                    try:
                        _archive_without_overwrite(fpath, archive_path)
                    except OSError:
                        failed += 1
                        errors.append(fname)
                        continue
                replayed += 1
                continue
            logger.error("DLQ archive destination exists; retaining source", file=fname)
            failed += 1
            errors.append(fname)
            continue

        table = parse_table_from_filename(fname)
        if table == "unknown":
            logger.warning("DLQ replay: unknown table for file", file=fname)
            skipped += 1
            continue

        try:
            rows = _read_dlq_rows(fpath, table)
            if not rows:
                logger.info("DLQ replay: empty file, archiving", file=fname)
                if not dry_run:
                    _archive_without_overwrite(fpath, archive_path)
                skipped += 1
                continue

            logger.info(
                "DLQ replay: inserting rows",
                file=fname,
                table=table,
                rows=len(rows),
                dry_run=dry_run,
            )

            if dry_run:
                replayed += 1
                continue

            success = svc.insert_batch(table, rows)
            if success:
                _archive_without_overwrite(fpath, archive_path)
                logger.info(
                    "DLQ replay: success, archived",
                    file=fname,
                    rows=len(rows),
                )
                replayed += 1
            else:
                logger.error(
                    "DLQ replay: insert failed, leaving in DLQ",
                    file=fname,
                )
                failed += 1
                errors.append(fname)

        except Exception as e:
            logger.error(
                "DLQ replay: unexpected error",
                file=fname,
                error=str(e),
            )
            failed += 1
            errors.append(f"{fname}: {e}")

    logger.info(
        "DLQ replay complete",
        replayed=replayed,
        skipped=skipped,
        failed=failed,
        dry_run=dry_run,
        selected=selected,
        max_files=max_files,
    )
    return {
        "replayed": replayed,
        "skipped": skipped,
        "failed": failed,
        "errors": errors,
        "selected": selected,
        "max_files": max_files,
    }


# ---------------------------------------------------------------------------
# Cleanup helpers (B3, B5, archive)
# ---------------------------------------------------------------------------


def cleanup_old_dlq_files(svc: Any) -> None:
    """Archive old DLQ files; preserve unreplayed files without an archive."""
    now = timebase.now_s()
    if now - svc._last_dlq_cleanup_ts < svc._dlq_cleanup_interval_s:
        return
    svc._last_dlq_cleanup_ts = now

    if not os.path.isdir(svc.dlq_dir):
        return

    retention_seconds = svc._dlq_retention_days * 86400
    cutoff_ts = now - retention_seconds
    archived = 0
    retained = 0

    try:
        for fname in os.listdir(svc.dlq_dir):
            fpath = os.path.join(svc.dlq_dir, fname)
            if not os.path.isfile(fpath):
                continue
            try:
                mtime = os.path.getmtime(fpath)
                if mtime >= cutoff_ts:
                    continue

                if svc._dlq_archive_path:
                    os.makedirs(svc._dlq_archive_path, exist_ok=True)
                    dest = os.path.join(svc._dlq_archive_path, fname)
                    if os.path.exists(dest):
                        logger.error("DLQ archive destination exists; preserving source", file=fname)
                        retained += 1
                        continue
                    shutil.move(fpath, dest)
                    archived += 1
                else:
                    retained += 1
            except Exception as e:
                logger.warning(
                    "Failed to clean up DLQ file",
                    file=fname,
                    error=str(e),
                )

        if archived or retained:
            logger.info(
                "DLQ cleanup completed",
                archived=archived,
                retained=retained,
                retention_days=svc._dlq_retention_days,
            )
            if archived and svc.metrics:
                try:
                    svc.metrics.dlq_size_total.labels(source="cleanup").inc(archived)
                except Exception as exc:
                    logger.debug("operation_failed", error=str(exc))
        if retained:
            logger.warning("Unreplayed DLQ files retained", retained=retained)
    except Exception as e:
        logger.warning("DLQ cleanup failed", error=str(e))


def cleanup_old_corrupt_files(svc: Any) -> None:
    """Report old corrupt files without deleting evidence or recoverable rows."""
    now = timebase.now_s()
    if now - svc._last_corrupt_cleanup_ts < svc._dlq_cleanup_interval_s:
        return
    svc._last_corrupt_cleanup_ts = now

    if not os.path.isdir(svc.corrupt_dir):
        return

    retention_seconds = svc._corrupt_retention_days * 86400
    cutoff_ts = now - retention_seconds
    retained = 0

    try:
        for fname in os.listdir(svc.corrupt_dir):
            fpath = os.path.join(svc.corrupt_dir, fname)
            if not os.path.isfile(fpath):
                continue
            try:
                mtime = os.path.getmtime(fpath)
                if mtime >= cutoff_ts:
                    continue
                retained += 1
            except Exception as e:
                logger.warning(
                    "Failed to clean up corrupt file",
                    file=fname,
                    error=str(e),
                )

        if retained:
            logger.warning(
                "Corrupt files retained for recovery",
                retained=retained,
                retention_days=svc._corrupt_retention_days,
            )
    except Exception as e:
        logger.warning("Corrupt file cleanup failed", error=str(e))


def cleanup_old_archive_files(svc: Any) -> None:
    """Remove archived WAL files older than retention period."""
    now = timebase.now_s()
    if now - svc._last_archive_cleanup_ts < svc._dlq_cleanup_interval_s:
        return
    svc._last_archive_cleanup_ts = now

    if not os.path.isdir(svc.archive_dir):
        return

    retention_seconds = svc._archive_retention_days * 86400
    cutoff_ts = now - retention_seconds
    deleted = 0

    try:
        for fname in os.listdir(svc.archive_dir):
            if not fname.endswith(".jsonl"):
                continue
            fpath = os.path.join(svc.archive_dir, fname)
            if not os.path.isfile(fpath):
                continue
            try:
                if os.path.getmtime(fpath) >= cutoff_ts:
                    continue
                os.remove(fpath)
                deleted += 1
            except Exception as exc:
                logger.warning(
                    "Failed to clean up archive WAL file",
                    file=fname,
                    error=str(exc),
                )

        if deleted:
            logger.info(
                "Archive file cleanup completed",
                deleted=deleted,
                retention_days=svc._archive_retention_days,
            )
    except Exception as exc:
        logger.warning("Archive file cleanup failed", error=str(exc))


# ---------------------------------------------------------------------------
# WAL accumulation monitoring (C5)
# ---------------------------------------------------------------------------


def check_wal_accumulation(svc: Any) -> None:
    """Check WAL directory size and emit metrics (C5)."""
    now = timebase.now_s()
    if now - svc._last_wal_check_ts < svc._wal_check_interval_s:
        return
    svc._last_wal_check_ts = now

    if not os.path.isdir(svc.wal_dir):
        return

    total_size = 0
    file_count = 0
    oldest_mtime = now

    try:
        for fname in os.listdir(svc.wal_dir):
            if not fname.endswith(".jsonl"):
                continue
            fpath = os.path.join(svc.wal_dir, fname)
            if not os.path.isfile(fpath):
                continue
            try:
                stat = os.stat(fpath)
                total_size += stat.st_size
                file_count += 1
                oldest_mtime = min(oldest_mtime, stat.st_mtime)
            except OSError:
                continue

        if svc.metrics:
            svc.metrics.wal_directory_size_bytes.set(total_size)
            svc.metrics.wal_file_count.set(file_count)
            oldest_age = now - oldest_mtime if file_count else 0
            svc.metrics.wal_oldest_file_age_seconds.set(oldest_age)
            svc.metrics.wal_backlog_files.set(file_count)
            svc.metrics.wal_replay_lag_seconds.set(oldest_age)
            now_ts = now
            dt = max(1e-6, now_ts - svc._eta_sample_last_ts)
            delta_files = max(
                0,
                svc._processed_files_total - svc._eta_sample_last_processed,
            )
            files_per_s = (delta_files / dt) if delta_files > 0 else 0.0
            if file_count <= 0:
                eta_s = 0.0
            elif files_per_s > 0:
                eta_s = file_count / files_per_s
            else:
                eta_s = 0.0
            svc.metrics.wal_drain_eta_seconds.set(float(eta_s))
            svc._eta_sample_last_ts = now_ts
            svc._eta_sample_last_processed = svc._processed_files_total

        size_mb = total_size / (1024 * 1024)
        if size_mb > svc._wal_size_critical_mb:
            logger.critical(
                "WAL directory critically large",
                size_mb=round(size_mb, 2),
                file_count=file_count,
                threshold_mb=svc._wal_size_critical_mb,
            )
        elif size_mb > svc._wal_size_warning_mb:
            logger.warning(
                "WAL directory large",
                size_mb=round(size_mb, 2),
                file_count=file_count,
                threshold_mb=svc._wal_size_warning_mb,
            )
    except Exception as e:
        logger.warning("WAL accumulation check failed", error=str(e))


def quarantine_corrupt_file(svc: Any, fpath: str, fname: str, reason: str) -> None:
    """Move corrupt WAL file to quarantine directory.

    Counts the file in ``wal_corrupt_files_total`` (WALCorruptionDetected) before the move, so a corrupt file
    that cannot be moved is still reported.
    """
    if svc.metrics is not None:
        svc.metrics.wal_corrupt_files_total.inc()
    os.makedirs(svc.corrupt_dir, exist_ok=True)
    try:
        dest_path = os.path.join(svc.corrupt_dir, fname)
        if os.path.exists(dest_path):
            logger.error("Quarantine destination exists; preserving source", file=fname, dest=dest_path)
            return
        shutil.move(fpath, dest_path)
        logger.error(
            "Moved corrupt WAL to quarantine",
            file=fname,
            reason=reason,
            dest=dest_path,
        )
    except Exception as e:
        logger.error(
            "Failed to quarantine corrupt file",
            file=fname,
            error=str(e),
        )
    else:
        if svc.metrics:
            try:
                svc.metrics.wal_corrupt_files_total.inc()
            except Exception as e:
                logger.error("Failed to record corrupt WAL metric", error=str(e))
