"""ClickHouse connection, insert-with-retry, and dedup helpers.

All functions operate on a ``WALLoaderService`` instance passed as the
first argument so that the public API surface stays in ``loader.py``.
"""

from __future__ import annotations

import random
import time
from typing import Any

from hft_platform.infra.ch_client import get_ch_client
from hft_platform.recorder._loader_common import (
    logger,
    timebase,
)
from hft_platform.recorder._loader_replay import dedup_settings, replay_content_hash
from hft_platform.recorder._loader_replay import dedup_token as name_dedup_token
from hft_platform.recorder.schema import apply_schema, ensure_price_scaled_views
from hft_platform.utils import jsonfast

# ---------------------------------------------------------------------------
# Connection helpers
# ---------------------------------------------------------------------------


def connect(svc: Any) -> None:
    """Establish a ClickHouse connection and ensure schema exists."""
    try:
        svc.ch_client = get_ch_client(
            host=svc.ch_host,
            port=svc.ch_port,
        )
        try:
            apply_schema(svc.ch_client)
        except Exception as e:
            logger.error("Schema initialization failed; replay deferred", error=str(e))
            svc.ch_client = None
            return
        try:
            ensure_price_scaled_views(svc.ch_client)
        except Exception as e:
            logger.error("Schema view repair failed", error=str(e))
        logger.info("Connected to ClickHouse and ensured schema.")
    except ConnectionError as e:
        logger.error(
            "Connection refused by ClickHouse",
            error=str(e),
            host=svc.ch_host,
            port=svc.ch_port,
        )
        svc.ch_client = None
    except TimeoutError as e:
        logger.error(
            "Connection timeout to ClickHouse",
            error=str(e),
            host=svc.ch_host,
            port=svc.ch_port,
        )
        svc.ch_client = None
    except FileNotFoundError as e:
        logger.error("Schema file not found", error=str(e))
    except Exception as e:
        logger.error(
            "Failed to connect to ClickHouse",
            error=str(e),
            error_type=type(e).__name__,
        )
        svc.ch_client = None


def compute_connect_backoff(svc: Any, attempt: int) -> float:
    """Compute exponential backoff delay for connection retry."""
    delay = min(svc._connect_base_delay_s * (2**attempt), svc._connect_max_backoff_s)
    jitter = delay * 0.25 * (random.random() * 2 - 1)
    return max(1.0, delay + jitter)


# ---------------------------------------------------------------------------
# Insert helpers
# ---------------------------------------------------------------------------


def compute_insert_backoff(svc: Any, attempt: int) -> float:
    """Compute backoff delay for insert retry."""
    delay = min(svc._insert_base_delay_s * (2**attempt), svc._insert_max_backoff_s)
    jitter = delay * 0.25 * (random.random() * 2 - 1)
    return max(0.1, delay + jitter)


def _send(client: Any, full_table_name: str, cols: list, data: Any, options: dict[str, Any]) -> None:
    """Send row lists through the driver and prebuilt Native blocks as they are."""
    payload = getattr(data, "payload", None)
    if isinstance(payload, memoryview):
        client.raw_insert(full_table_name, cols, payload, fmt="Native", **options)
    else:
        client.insert(full_table_name, data, column_names=cols, **options)


def insert_with_retry(
    svc: Any,
    full_table_name: str,
    cols: list,
    data: list,
    table_alias: str,
    row_count: int,
    dedup_token: str | None = None,
) -> bool:
    """Insert *data* into ClickHouse with retry logic.

    With a *dedup_token* every attempt carries the same token, so an attempt whose
    response was lost after ClickHouse stored the block cannot store it twice.

    Returns ``True`` on success, ``False`` if all retries failed.
    """
    if not data:
        return True

    if svc.ch_client and data:
        last_error = None
        insert_options = {} if dedup_token is None else {"settings": dedup_settings(dedup_token)}
        for attempt in range(svc._insert_max_retries):
            try:
                with svc._ch_lock:
                    _send(svc.ch_client, full_table_name, cols, data, insert_options)
                logger.info("Inserted batch", table=table_alias, count=row_count)
                if svc.metrics:
                    if hasattr(svc.metrics, "recorder_insert_batches_total"):
                        outcome = "success_no_retry" if attempt == 0 else "success_after_retry"
                        svc.metrics.recorder_insert_batches_total.labels(table=table_alias, result=outcome).inc()
                    if attempt > 0:
                        svc.metrics.recorder_insert_retry_total.labels(table=table_alias, result="success").inc()
                    svc.metrics.wal_replay_throughput_rows_total.inc(row_count)
                return True
            except Exception as e:
                last_error = e
                if attempt < svc._insert_max_retries - 1:
                    if svc.metrics:
                        svc.metrics.recorder_insert_retry_total.labels(table=table_alias, result="retry").inc()
                    delay = compute_insert_backoff(svc, attempt)
                    logger.warning(
                        "Insert failed, retrying with backoff",
                        table=table_alias,
                        attempt=attempt + 1,
                        delay_s=round(delay, 2),
                        error=str(e),
                    )
                    time.sleep(delay)
                else:
                    logger.error(
                        "Insert failed after max retries",
                        table=table_alias,
                        max_retries=svc._insert_max_retries,
                        error=str(last_error),
                    )
                    if svc.metrics:
                        if hasattr(svc.metrics, "recorder_insert_batches_total"):
                            svc.metrics.recorder_insert_batches_total.labels(
                                table=table_alias, result="failed_after_retry"
                            ).inc()
                        svc.metrics.recorder_insert_retry_total.labels(table=table_alias, result="failed").inc()
                        svc.metrics.wal_replay_errors_total.labels(type="insert_failed").inc()
                    return False
    elif data:
        logger.warning(
            "No ClickHouse client available for insert",
            table=table_alias,
            count=len(data),
        )
        if svc.metrics:
            if hasattr(svc.metrics, "recorder_insert_batches_total"):
                svc.metrics.recorder_insert_batches_total.labels(table=table_alias, result="failed_no_client").inc()
            svc.metrics.wal_replay_errors_total.labels(type="no_client").inc()
        return False

    return True


# ---------------------------------------------------------------------------
# Dedup helpers (EC-1)
# ---------------------------------------------------------------------------


def is_duplicate(svc: Any, table: str, content_hash: str) -> bool:
    """Check if WAL content hash was already inserted."""
    try:
        with svc._ch_lock:
            result = svc.ch_client.command(
                "SELECT count() FROM hft._wal_dedup WHERE table_name = %(table_name)s AND hash = %(hash)s",
                parameters={"table_name": table, "hash": content_hash},
            )
        return int(result) > 0
    except Exception as exc:
        raise ConnectionError("WAL dedup lookup failed; replay deferred") from exc


def record_dedup(svc: Any, table: str, content_hash: str, row_count: int) -> bool:
    """Acknowledge the marker before allowing the source to be archived."""
    try:
        with svc._ch_lock:
            svc.ch_client.insert(
                "hft._wal_dedup",
                [[table, content_hash, row_count, timebase.now_ns()]],
                column_names=["table_name", "hash", "row_count", "ts"],
            )
        return True
    except Exception as e:
        logger.warning("Failed to record dedup hash; replay deferred", error=str(e))
        if svc.metrics:
            svc.metrics.wal_replay_errors_total.labels(type="dedup_marker_failed").inc()
        return False


def insert_with_dedup(svc: Any, target_table: str, rows: list, fname: str) -> bool:
    """Insert rows with optional dedup guard (EC-1).

    Returns True on success.
    """
    if not rows:
        return True

    if svc._dedup_enabled and svc.ch_client:
        import hashlib

        try:
            raw = b"".join(jsonfast.dumps_sorted(r) for r in rows)
        except TypeError:
            # Fallback: use json with sorted keys for determinism
            import json

            raw = "".join(json.dumps(r, sort_keys=True, default=str) for r in rows).encode()
        content_hash = hashlib.sha256(raw).hexdigest()
        if svc._is_duplicate(target_table, content_hash):
            logger.info(
                "Skipping duplicate WAL batch",
                file=fname,
                table=target_table,
                hash=content_hash,
            )
            return True
        token = replay_content_hash.set(content_hash)
        try:
            success = svc.insert_batch(target_table, rows)
        finally:
            replay_content_hash.reset(token)
        if success:
            if svc._record_dedup(target_table, content_hash, len(rows)) is False:
                return False
        return success
    else:
        return svc.insert_batch(target_table, rows)


def insert_block_with_dedup(svc: Any, table: str, cols: list, block: Any, content_hash: str, fname: str) -> bool:
    """Insert one prebuilt block under the same guard as JSON rows (EC-1).

    The verified digest of the source file takes the place of the hash of the sorted rows.
    """
    guarded = svc._dedup_enabled and svc.ch_client
    if guarded and svc._is_duplicate(table, content_hash):
        logger.info("Skipping duplicate WAL batch", file=fname, table=table, hash=content_hash)
        return True
    full_table = f"hft.{table}"
    token = {"dedup_token": name_dedup_token(full_table, content_hash)} if guarded else {}
    if not svc._insert_with_retry(full_table, cols, block, table, len(block), **token):
        return False
    return not guarded or svc._record_dedup(table, content_hash, len(block)) is not False
