"""One private, append-only pending-exposure stream per engine boot."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Any
from uuid import uuid4

from hft_platform.core.settlement import settle_on_cancel
from hft_platform.risk.ledger_journal import JournalFailedError, LedgerJournal

_KEYED_OPS = frozenset({"admit", "reject_unsent", "mark_sent", "abort_uncalled", "settle_external", "terminal"})


def _private_record(record: dict[str, Any]) -> dict[str, Any]:
    """The owner enforces a single account. Persist only its local slot, never the broker identifier."""
    op, args = record["op"], record["args"]
    if op == "observe_position":
        args = ("single", *args[1:])
    elif op in _KEYED_OPS:
        args = (("single", *args[0][1:]), *args[1:])
    elif op == "_replay_fault" and args[0][0] is None:
        pass
    elif op != "_replay_global_fault":
        raise JournalFailedError("unsupported admission record")
    return {"v": record["v"], "seq": record["seq"], "op": op, "args": args} | (
        {"order_id": record["order_id"]} if op == "admit" else {}
    )


class AdmissionJournal:
    """Bind the journal to the engine loop before order services start. A stopped epoch cannot restart."""

    __slots__ = ("_writer", "_path", "_closed")

    def __init__(self, directory: Path = Path(".state")) -> None:
        self._path = directory / f"pending-ledger-{uuid4().hex}.journal"
        self._writer: LedgerJournal | None = None
        self._closed = False

    def _open(self) -> LedgerJournal:
        directory = self._path.parent
        directory.mkdir(mode=0o700, exist_ok=True)
        parent = os.open(directory.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
        return LedgerJournal(self._path, exclusive=True)

    async def start(self) -> None:
        if self._closed or self._writer is not None:
            raise JournalFailedError("admission journal already used")
        opening = asyncio.create_task(asyncio.to_thread(self._open))
        writer = await settle_on_cancel(opening, lambda opened: opened.close())
        try:
            if self._closed:
                raise JournalFailedError("admission journal closed during startup")
            writer.start()
        except BaseException:
            writer.close()
            raise
        self._writer = writer

    @property
    def ready(self) -> bool:
        return not self._closed and self._writer is not None and self._writer.failed is None

    def __call__(self, record: dict[str, Any]) -> int:
        if not self.ready or self._writer is None:
            raise JournalFailedError("admission journal unavailable")
        return self._writer.append(_private_record(record))

    async def confirm(self) -> None:
        writer = self._writer
        if writer is None or not self.ready:
            raise JournalFailedError("admission journal unavailable")
        await writer.wait_durable(writer.last_seq)
        if not self.ready:
            raise JournalFailedError("admission journal stopped before send")

    def close(self) -> None:
        self._closed = True
        writer = self._writer
        if writer is not None and (not writer.close() or writer.failed is not None):
            raise JournalFailedError("incomplete admission journal shutdown")
