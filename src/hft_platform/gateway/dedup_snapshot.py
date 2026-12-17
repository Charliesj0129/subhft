"""Crash detection for a single gateway writer. All I/O is off the order path."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import uuid
from collections.abc import Iterable, Iterator
from pathlib import Path

from hft_platform.ops.runtime_state_store import atomic_write_json, exclusive_lock, fsync_directory


def _regular(path: Path) -> bool:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(mode):
        raise ValueError("expected regular dedup file")
    return True


class DedupSnapshot:
    """An active session replaces the previous checksum before dispatch can begin.

    The exact JSONL bytes remain compatible with older readers. A separate
    manifest binds the complete stream, including order and trailing newlines.
    Only the writer that claimed a session may publish its clean shutdown.
    """

    def __init__(self, path: str) -> None:
        self.path = Path(path)
        self.manifest = self.path.with_name(self.path.name + ".manifest")
        self._expected: bytes | None = None
        self.active = False

    def _current(self) -> bytes | None:
        return self.manifest.read_bytes() if _regular(self.manifest) else None

    def _publish(self, field: str, value: str) -> None:
        atomic_write_json(self.manifest, {field: value})
        expected = _manifest_bytes(field, value)
        if self.manifest.read_bytes() != expected:
            raise ValueError("dedup manifest publication failed")
        self._expected = expected

    def read(self, *, require_manifest: bool) -> Iterator[bytes]:
        self._expected = self._current()
        digest = hashlib.sha256()
        seen = False
        exists = _regular(self.path)
        try:
            stream = open(self.path, "rb")
        except FileNotFoundError:
            if exists or self._expected is not None:
                raise ValueError("missing dedup snapshot") from None
            return
        with stream:
            for raw in stream:
                seen = True
                digest.update(raw)
                yield raw
        if self._expected is None:
            if require_manifest or not seen:
                raise ValueError("unsealed dedup snapshot")
        elif self._expected != _manifest_bytes("sha256", digest.hexdigest()):
            raise ValueError("dedup snapshot changed or session not closed")

    def begin(self) -> None:
        with exclusive_lock(self.path):
            if self._current() != self._expected:
                raise ValueError("dedup session changed during recovery")
            fsync_directory(self.path.parent.parent)
            self._publish("active", uuid.uuid4().hex)
            self.active = True

    def save(self, rows: Iterable[bytes]) -> None:
        with exclusive_lock(self.path):
            if self._current() != self._expected:
                raise ValueError("stale dedup writer")
            digest = hashlib.sha256()
            fd, temporary = tempfile.mkstemp(suffix=".tmp", dir=self.path.parent)
            try:
                with os.fdopen(fd, "wb") as stream:
                    for row in rows:
                        if stream.write(row) != len(row):
                            raise OSError("short dedup snapshot write")
                        digest.update(row)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.rename(temporary, self.path)
                fsync_directory(self.path.parent)
                self._publish("sha256", digest.hexdigest())
                self.active = False
            finally:
                Path(temporary).unlink(missing_ok=True)


def _manifest_bytes(field: str, value: str) -> bytes:
    return json.dumps({field: value}, indent=2, sort_keys=True).encode()
