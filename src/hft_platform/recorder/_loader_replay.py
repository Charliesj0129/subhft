"""Insert deduplication token carried from the replay guard to the ClickHouse insert.

ClickHouse remembers the last non_replicated_deduplication_window insert blocks
of a table and silently drops a block whose insert_deduplication_token it has
already stored. A batch that is sent again after a crash between the insert and
the _wal_dedup marker, after a lost response, or from a DLQ copy therefore
stores its rows once while the token remains in the deduplication window.
The window is bounded and set by migration
20261204_001; the _wal_dedup marker remains the 30-day guard.
Replay requires stable payloads and block boundaries across attempts.
"""

from __future__ import annotations

from contextvars import ContextVar
from typing import Any

from hft_platform.core import timebase

replay_content_hash: ContextVar[str | None] = ContextVar("recorder_replay_content_hash", default=None)


def dedup_token(full_table: str, content_hash: str) -> str:
    """Name the block by destination table and row content, never by file name."""
    return f"{full_table}:{content_hash}"


def dedup_settings(token: str) -> dict[str, Any]:
    """Synchronous insert so the token is honoured, views deduplicated with their source."""
    return {
        "insert_deduplication_token": token,
        "insert_deduplicate": 1,
        "async_insert": 0,
        "deduplicate_blocks_in_dependent_materialized_views": 1,
    }


def fallback_timestamp_ns() -> int:
    """Refuse to invent a replay timestamp that could change its partition.

    Keep timestamp-less legacy WAL for repair rather than silently insert it
    into a new partition on each retry, or use an epoch value subject to TTL.
    Direct formatter callers retain their current-time fallback.
    """
    if replay_content_hash.get() is not None:
        raise ValueError("WAL replay requires a persisted timestamp")
    return timebase.now_ns()
