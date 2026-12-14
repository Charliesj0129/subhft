"""One decoder for operator status, engine decisions and locked releases."""

from __future__ import annotations

import json
import os
import re
import stat
from pathlib import Path
from typing import Any


def _unique_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("duplicate latch field")
    return fields


def _open_stop(path: str, flags: int) -> int:
    # A FIFO must never strand the supervisor waiting for a writer.
    return os.open(path, flags | os.O_NONBLOCK | os.O_NOFOLLOW)


def read_record(path: Path) -> Any:
    """Preserve legacy records without generation IDs, reject ambiguous identities."""
    try:
        with open(path, encoding="utf-8", opener=_open_stop) as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise ValueError("expected a regular latch file")
            data = json.load(handle, object_pairs_hook=_unique_fields)
    except RecursionError as exc:
        raise ValueError("excessive latch nesting") from exc
    if isinstance(data, dict):
        if "timestamp_ns" in data:
            timestamp = data["timestamp_ns"]
            if type(timestamp) is not int or timestamp <= 0:
                raise ValueError("invalid latch timestamp")
        if "generation" in data:
            generation = data["generation"]
            if not isinstance(generation, str) or not re.fullmatch("[0-9a-f]{32}", generation):
                raise ValueError("invalid latch generation")
    return data
