"""Dead-letter queue for orphaned fills (WU-03)."""

import os
import tempfile
from collections import deque
from dataclasses import asdict
from itertools import islice
from typing import Any

from structlog import get_logger

from hft_platform.core import timebase
from hft_platform.execution.fill_identity import fill_digest
from hft_platform.execution.fill_validation import validate_fill
from hft_platform.observability.metric_write import metric_write
from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.utils import jsonfast

logger = get_logger("execution.fill_dlq")

_DEFAULT_PERSIST_PATH = ".state/fill_dlq.jsonl"
_MAX_QUARANTINE_TRACKED = 10_000
_RETRY_BATCH_SIZE = 128
_PENDING_RECONCILIATION_KEY = "_pending_reconciliation"
_LEFT_QUEUE_KEY = "_left_queue"


class OrphanedFillDLQ:
    """Fills without an owner, in memory and on disk.

    :meth:`persist` writes them all at a graceful shutdown. A crash skips that, so every arrival and every
    departure is also appended to ``<persist_path>.arrivals`` at once, and :meth:`load` replays that file
    over the main one. A row ``{"_left_queue": <fill digest>}`` cancels the arrival of that fill. An append reaches
    the page cache, which survives the process; :meth:`sync` makes it survive a power cut. A replay keeps one
    copy per ``fill_digest``, the identity the router dedups on, so a crash between the two files cannot double
    a fill.
    """

    __slots__ = (
        "_queue",
        "_max_size",
        "_persist_path",
        "_overflow_evicted",
        "_quarantined_ids",
        "_sidecar_unsynced",
        "_sidecar_append_unsafe",
        "_sidecar_tail_checked",
        "_unparsed_rows",
        "_load_failed",
        "_append_unsafe",
        "_arrivals_unsynced",
        "_pending_reconciliation",
        "_being_applied",
        "last_unrecovered",
    )

    def __init__(self, max_size: int = 1000, persist_path: str | None = None) -> None:
        if max_size <= 0:
            raise ValueError("max_size must be positive")
        self._queue: deque[Any] = deque(maxlen=max_size)
        self._max_size = max_size
        self._persist_path: str = persist_path or os.getenv("HFT_FILL_DLQ_PERSIST_PATH") or _DEFAULT_PERSIST_PATH
        self._overflow_evicted: list[Any] = []
        # Fills already written to the sidecar, keyed by id(): an evicted fill stays in
        # ``_overflow_evicted`` and would otherwise be quarantined again by every persist().
        # The value holds the fill itself so its id() cannot be reused by a later object
        # while the entry exists; bounded FIFO (a re-quarantine after eviction is only a
        # duplicate sidecar line, never a lost fill).
        self._quarantined_ids: dict[int, Any] = {}
        # True once the sidecar took a flush-only write (event-loop path); the next persist() fsyncs it.
        self._sidecar_unsynced = False
        self._sidecar_append_unsafe = False
        self._sidecar_tail_checked = False
        self._unparsed_rows: list[bytes] = []
        self._load_failed = False
        self._append_unsafe = False
        self._arrivals_unsynced = False
        self._pending_reconciliation: dict[int, Any] = {}
        self._being_applied: dict[int, Any] = {}
        # Fills the last persist() could neither write to the main file nor keep durably in the sidecar.
        self.last_unrecovered = 0

    def add(self, fill_event: Any) -> None:
        if len(self._queue) == self._max_size:
            with metric_write:
                MetricsRegistry.get().fill_dlq_overflow_total.inc()
            # Retain evicted fill in memory so persist() includes it.
            evicted = self._queue[0]
            self._overflow_evicted.append(evicted)
            # Also append to disk as immediate safety net in case of crash.
            self._persist_single(evicted)
            logger.error(
                "fill_dlq_overflow — evicted fill retained for persist",
                evicted_symbol=getattr(evicted, "symbol", ""),
                evicted_order_id=getattr(evicted, "order_id", ""),
                new_symbol=getattr(fill_event, "symbol", ""),
                dlq_size=len(self._queue),
                overflow_evicted=len(self._overflow_evicted),
            )
        self._queue.append(fill_event)
        self._being_applied.pop(id(fill_event), None)
        self._record_arrival(fill_event)
        logger.warning(
            "Orphaned fill added to DLQ", symbol=getattr(fill_event, "symbol", ""), dlq_size=len(self._queue)
        )

    def hold_for_reconciliation(self, fill_event: Any) -> None:
        """Keep a fill whose position application failed or is uncertain, pending reconciliation.

        The failed ``on_fill`` may have mutated the position before it raised, so the
        fill is neither resolved by :meth:`retry` nor returned by :meth:`drain`: it stays
        counted in :attr:`count`, is persisted with a marker, and is loaded back as held.
        It leaves only by an explicit operator action on the persisted file. Holding a
        fill that is already held is a no-op. It is marked before ``add``, whose row carries the marker.
        """
        if id(fill_event) in self._pending_reconciliation:
            return
        self._pending_reconciliation[id(fill_event)] = fill_event
        self.add(fill_event)
        logger.error(
            "fill_dlq_fill_held_for_reconciliation",
            fill_id=getattr(fill_event, "fill_id", ""),
            order_id=getattr(fill_event, "order_id", ""),
            symbol=getattr(fill_event, "symbol", ""),
            held=len(self._pending_reconciliation),
        )

    @property
    def pending_reconciliation_count(self) -> int:
        return len(self._pending_reconciliation)

    def _row(self, fill_event: Any) -> dict[str, Any]:
        row = asdict(fill_event)
        if id(fill_event) in self._pending_reconciliation:
            row[_PENDING_RECONCILIATION_KEY] = True
        return row

    @property
    def _arrivals_path(self) -> str:
        return self._persist_path + ".arrivals"

    def _record_arrival(self, fill_event: Any) -> None:
        """A failure loses nothing yet: the fill is in memory, and persist() writes or quarantines it."""
        try:
            self._append_arrivals(jsonfast.dumps(self._row(fill_event)))
        except (OSError, TypeError, ValueError) as exc:
            logger.error("fill_dlq_arrival_not_on_disk", fill_id=getattr(fill_event, "fill_id", ""), error=str(exc))

    def _record_departures(self, fills: list[Any]) -> None:
        """After a failure a crash brings the fill back, and the router's dedup window refuses it."""
        try:
            for fill in fills:
                self._append_arrivals(jsonfast.dumps({_LEFT_QUEUE_KEY: fill_digest(fill)}))
        except (OSError, TypeError, ValueError) as exc:
            logger.error("fill_dlq_departure_not_on_disk", count=len(fills), error=str(exc))

    def _append_arrivals(self, row: bytes) -> None:
        """Append one row without fsync. The leading newline ends whatever a torn earlier append left behind."""
        path = self._arrivals_path
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path, "ab") as f:
            self._write_complete(f, b"\n" + row + b"\n")
        self._arrivals_unsynced = True

    @property
    def needs_sync(self) -> bool:
        return self._arrivals_unsynced

    def sync(self) -> None:
        """Make the arrivals rows survive a power cut. Blocking; run it off the event loop.

        The flag is cleared before the fsync, so that an append during it asks for another one.
        """
        if not self._arrivals_unsynced:
            return
        self._arrivals_unsynced = False
        try:
            with open(self._arrivals_path, "rb") as f:
                os.fsync(f.fileno())
            self._fsync_dir(os.path.dirname(self._arrivals_path))
        except FileNotFoundError:
            return
        except OSError as exc:
            self._arrivals_unsynced = True
            logger.error("fill_dlq_sync_failed", error=str(exc))

    def _clear_arrivals(self, unrecovered: int = 0) -> None:
        """Remove the arrivals once the main file holds every waiting fill."""
        if unrecovered:
            return
        self._arrivals_unsynced = False
        try:
            os.unlink(self._arrivals_path)
        except FileNotFoundError:
            return
        except OSError as exc:
            logger.error("fill_dlq_arrivals_not_removed", error=str(exc))

    def _persist_single(self, fill_event: Any) -> None:
        """Append a single fill to the DLQ file (best-effort, no fsync)."""
        if self._load_failed or self._unparsed_rows or self._append_unsafe:
            self._quarantine([fill_event], durable=False)
            return
        try:
            row = self._row(fill_event)
            path = self._persist_path
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(path, "ab") as f:
                line = jsonfast.dumps(row) + b"\n"
                if f.write(line) != len(line):
                    raise OSError("short DLQ append")
        except Exception as exc:
            self._append_unsafe = True
            logger.error("fill_dlq_persist_single_failed", error=str(exc))
            # add() runs on the event loop: flush only, like the main-file append above.
            self._quarantine([fill_event], durable=False)

    @staticmethod
    def _write_complete(file: Any, data: Any) -> None:
        if file.write(data) != len(data):
            raise OSError("short DLQ write")

    @staticmethod
    def _fsync_dir(directory: str) -> None:
        """fsync a directory so a file created or linked in it survives power loss; raises OSError."""
        fd = os.open(directory or ".", os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _quarantine(self, fills: list[Any], durable: bool = True) -> bool:
        """Keep fills that did not reach the main file in ``<persist_path>.unserializable``.

        A fill is money. Dropping one because a field would not serialise, or
        because the disk refused the write, made it vanish with only a log line;
        the ``repr`` here lets an operator rebuild it by hand. The count is
        exported so an alert can fire on it. Never raises: it runs on the
        ``add()`` path and during shutdown, where a second failure must not
        cost the fill that is still in memory.

        A fill counts as quarantined only after the sidecar write succeeded; a
        failed write (ENOSPC, EIO) leaves it eligible, so the next ``persist()``
        retries it. ``durable=False`` skips the fsync for callers on the event
        loop (``add()``), where a slow disk must not stall fill processing.

        Returns True when every fill in ``fills`` now has a durable copy in the sidecar.
        """
        try:
            fresh = [fill for fill in fills if id(fill) not in self._quarantined_ids]
            if not fresh:
                return not self._sidecar_unsynced
            with metric_write:
                MetricsRegistry.get().fill_dlq_persist_failed_total.inc(len(fresh))
            sidecar = self._persist_path + ".unserializable"
            append_unsafe = self._sidecar_append_unsafe

            self._sidecar_append_unsafe = True
            try:
                os.makedirs(os.path.dirname(sidecar) or ".", exist_ok=True)
                with open(sidecar, "a", encoding="utf-8") as f:
                    if append_unsafe or (not self._sidecar_tail_checked and f.tell()):
                        self._write_complete(f, "\n")
                    for fill in fresh:
                        line = repr(fill) + "\n"
                        self._write_complete(f, line)
                    f.flush()
                    if durable:
                        os.fsync(f.fileno())
                if durable:
                    # a new sidecar's directory entry is not durable until its parent is synced
                    self._fsync_dir(os.path.dirname(sidecar))
                # a durable write fsyncs the whole file, so it also covers earlier flush-only lines
                self._sidecar_unsynced = not durable
                written_durably = durable
            except OSError as exc:
                self._sidecar_append_unsafe = True
                logger.error("fill_dlq_quarantine_failed", error=str(exc), path=sidecar, count=len(fresh))
                written_durably = False
            else:
                self._sidecar_append_unsafe = False
                self._sidecar_tail_checked = True
                for fill in fresh:
                    self._quarantined_ids[id(fill)] = fill
                while len(self._quarantined_ids) > _MAX_QUARANTINE_TRACKED:
                    del self._quarantined_ids[next(iter(self._quarantined_ids))]
            for fill in fresh:
                logger.error(
                    "fill_dlq_fill_not_persisted",
                    fill_id=getattr(fill, "fill_id", ""),
                    order_id=getattr(fill, "order_id", ""),
                    symbol=getattr(fill, "symbol", ""),
                )
            return written_durably
        except Exception as exc:  # noqa: BLE001 -- see docstring: must not raise into add()/shutdown
            logger.error("fill_dlq_quarantine_error", error=str(exc))
            return False

    def _sync_sidecar(self) -> None:
        """fsync a sidecar that only took flush-only writes from ``add()``; keep the flag if it fails."""
        if not self._sidecar_unsynced:
            return
        sidecar = self._persist_path + ".unserializable"
        try:
            with open(sidecar, "ab") as f:
                os.fsync(f.fileno())
            self._fsync_dir(os.path.dirname(sidecar))
            self._sidecar_unsynced = False
        except OSError as exc:
            logger.error("fill_dlq_quarantine_sync_failed", error=str(exc), path=sidecar)
            # Nothing in the sidecar is known durable: make every fill eligible again so the
            # persist() that called us rewrites and fsyncs them before it renames the main file.
            self._quarantined_ids.clear()

    @property
    def count(self) -> int:
        return len(self._queue)

    @property
    def unresolved_count(self) -> int:
        """Every fill still without an owner, evicted and unreadable ones included; never 0 after a failed load."""
        waiting = len(self._queue) + len(self._overflow_evicted) + len(self._unparsed_rows)
        return max(waiting, 1) if self._load_failed else waiting

    def drain(self) -> list[Any]:
        """Remove and return every fill except those held for reconciliation, which stay queued."""
        held = self._pending_reconciliation
        items = [fill for fill in self._queue if id(fill) not in held]
        kept = [fill for fill in self._queue if id(fill) in held]
        self._queue.clear()
        self._queue.extend(kept)
        self._record_departures(items)
        return items

    def retry(self, resolver_fn: Any) -> tuple[list[Any], list[Any]]:
        """Resolve at most 128 fills, rotating unresolved fills behind the backlog.

        A resolved fill leaves the queue but stays on disk: a crash before its position changed must bring it
        back. The caller ends that with :meth:`settle`, :meth:`add` or :meth:`hold_for_reconciliation`.
        """
        initial_count = len(self._queue)
        items = list(islice(self._queue, _RETRY_BATCH_SIZE))
        held = self._pending_reconciliation
        strategies = [None if id(fill) in held else resolver_fn(fill) for fill in items]
        if len(self._queue) != initial_count or any(
            current is not original for current, original in zip(islice(self._queue, len(items)), items, strict=True)
        ):
            raise RuntimeError("fill DLQ changed during resolution")
        resolved = []
        unresolved = []
        for fill, new_strategy_id in zip(items, strategies, strict=True):
            if new_strategy_id and new_strategy_id != "UNKNOWN":
                fill.strategy_id = new_strategy_id
                resolved.append(fill)
            else:
                unresolved.append(fill)
        for _ in items:
            self._queue.popleft()
        self._queue.extend(unresolved)
        self._being_applied.update((id(fill), fill) for fill in resolved)
        return resolved, list(self._queue)

    def settle(self, fill: Any) -> None:
        """Take a resolved fill off the disk: the position contains it.

        Call it before the dedup key is registered. A key saved while the fill still waits here would
        refuse the replay of a fill that the restored position lacks.
        """
        self._being_applied.pop(id(fill), None)
        self._record_departures([fill])

    def _unsettled(self) -> list[Any]:
        return [*self._overflow_evicted, *self._being_applied.values(), *self._queue]

    def _persist_after_failed_load(self) -> tuple[int, int]:
        self._sync_sidecar()
        snapshot = self._unsettled()
        if snapshot:
            self._quarantine(snapshot)
        self.last_unrecovered = max(1, len(snapshot))
        logger.error("fill_dlq_persist_blocked_incomplete_load", path=self._persist_path)
        return (0, self.last_unrecovered)

    def persist(self) -> tuple[int, int]:
        """Persist DLQ to disk atomically (temp+fsync+rename).

        Called during graceful shutdown so orphaned fills survive restart.
        Includes overflow-evicted fills that were too old for the in-memory deque.

        Returns ``(written, failed)``. Unparsed rows are retained verbatim and
        counted as failed until an operator can interpret them. A fill that
        cannot be serialised is quarantined (see :meth:`_quarantine`).
        """
        if self._load_failed:
            return self._persist_after_failed_load()
        path = self._persist_path
        self._sync_sidecar()
        snapshot = self._unsettled()
        if not snapshot and not self._unparsed_rows:
            # Remove stale file if queue is empty
            if os.path.exists(path):
                os.unlink(path)
            self._clear_arrivals()
            self.last_unrecovered = 0
            return (0, 0)
        written = 0
        failed: list[Any] = []
        renamed = False
        keep_tmp = False
        unrecovered = 0
        try:
            persist_dir = os.path.dirname(path) or "."
            os.makedirs(persist_dir, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(suffix=".tmp", dir=persist_dir)
            # M2 (2026-04-25): finally-cleanup so orphan tmpfiles don't
            # accumulate when the worker dies between fsync and rename.
            try:
                with os.fdopen(fd, "wb") as f:
                    for raw in self._unparsed_rows:
                        line = raw if raw.endswith(b"\n") else raw + b"\n"
                        self._write_complete(f, line)
                    for fill in snapshot:
                        try:
                            row = self._row(fill)
                            # Side is IntEnum — the encoder writes it as its int value
                            line = jsonfast.dumps(row) + b"\n"
                        except Exception:
                            failed.append(fill)
                            continue
                        self._write_complete(f, line)
                        written += 1
                    f.flush()
                    os.fsync(f.fileno())
                # Before the rename: the sidecar must exist by the time the main
                # file stops carrying these fills.
                if failed and not self._quarantine(failed):
                    unrecovered = len(failed)
                    # The old main file is the only other place these fills may still be: keep
                    # it beside the new one instead of renaming over it.
                    if not self._keep_previous_main_file(path):
                        # The old main file stays, so this fsynced temp file is the only copy of the
                        # fills that did serialise: leave it on disk for the operator, never delete it.
                        keep_tmp = True
                        logger.critical("fill_dlq_new_file_kept", path=tmp_path, main=path)
                        raise OSError("could not preserve the previous DLQ file; leaving it in place")
                os.rename(tmp_path, path)
                renamed = True
                self._append_unsafe = False
                try:
                    self._fsync_dir(persist_dir)
                except OSError as exc:
                    # The rename may not survive a power cut: report these fills as not durable
                    # so shutdown logs it, instead of a clean (written, 0).
                    logger.error("fill_dlq_dir_sync_failed", error=str(exc), path=persist_dir)
                    unrecovered = max(unrecovered, written + len(self._unparsed_rows))
            finally:
                if not keep_tmp and os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
            logger.info("fill_dlq_persisted", written=written, failed=len(failed) + len(self._unparsed_rows), path=path)
        except Exception as exc:
            logger.warning("fill_dlq_persist_failed", error=str(exc), path=path)
        if not renamed:
            # The disk refused the write (or the rename): nothing new is in the
            # main file, so every fill in memory goes to the sidecar instead.
            if not self._quarantine(snapshot):
                unrecovered = len(snapshot)
            self.last_unrecovered = unrecovered
            return (0, len(snapshot) + len(self._unparsed_rows))
        self.last_unrecovered = unrecovered
        self._clear_arrivals(unrecovered)
        return (written, len(failed) + len(self._unparsed_rows))

    @classmethod
    def _keep_previous_main_file(cls, path: str) -> bool:
        """Hard-link the current main file to a new ``<path>.bak.<ns>`` so a rename cannot be its last copy.

        Never overwrites or deletes an earlier backup: a repeat persist() while a fill is still
        unrecovered must not replace the one file that holds it. Returns False when the link
        could not be made, in which case the caller must not rename over the main file.
        """
        if not os.path.exists(path):
            return True
        stamp = timebase.now_ns()
        for attempt in range(100):
            backup = f"{path}.bak.{stamp}" if attempt == 0 else f"{path}.bak.{stamp}.{attempt}"
            try:
                os.link(path, backup)
                # the new name must be durable before the caller renames over the original
                cls._fsync_dir(os.path.dirname(backup))
                return True
            except FileExistsError:
                continue
            except OSError as exc:
                logger.error("fill_dlq_backup_failed", error=str(exc), path=backup)
                return False
        return False

    @staticmethod
    def _fill_from(obj: dict[str, Any]) -> tuple[Any, bool]:
        """The fill of one row, and whether it is held for reconciliation. Raises on a malformed row."""
        from hft_platform.contracts.execution import FillEvent
        from hft_platform.contracts.strategy import Side

        held = obj.pop(_PENDING_RECONCILIATION_KEY, False)
        if not isinstance(held, bool):
            raise ValueError("pending reconciliation marker is not a boolean")
        if type(obj["side"]) is not int:
            raise ValueError("non-integer fill side")
        obj["side"] = Side(obj["side"])
        fill = FillEvent(**obj)
        validate_fill(fill)
        return fill, held

    def _enqueue_loaded(self, fill: Any, held: bool) -> None:
        if len(self._queue) == self._max_size:
            self._overflow_evicted.append(self._queue[0])
        self._queue.append(fill)
        if held:
            self._pending_reconciliation[id(fill)] = fill

    def _forget_loaded(self, digest: str) -> None:
        for waiting in (self._overflow_evicted, self._queue):
            for fill in [fill for fill in waiting if fill_digest(fill) == digest]:
                waiting.remove(fill)
                self._pending_reconciliation.pop(id(fill), None)

    def _replay_arrivals(self) -> tuple[int, int]:
        """Apply what happened after the main file was written. Returns ``(change in fills, skipped rows)``.

        A row that cannot be read is kept verbatim for the operator, like a bad row of the main file.
        """
        before = len(self._queue) + len(self._overflow_evicted)
        skipped = 0
        try:
            with open(self._arrivals_path, "rb") as f:
                rows = f.read().splitlines()
        except FileNotFoundError:
            return (0, 0)
        for raw in rows:
            if not raw.strip():
                continue
            try:
                obj = jsonfast.loads(raw)
                if not isinstance(obj, dict):
                    raise ValueError("arrivals record is not an object")
                if _LEFT_QUEUE_KEY in obj:
                    self._forget_loaded(obj[_LEFT_QUEUE_KEY])
                    continue
                fill, held = self._fill_from(obj)
                self._forget_loaded(fill_digest(fill))
                self._enqueue_loaded(fill, held)
            except (KeyError, TypeError, ValueError):
                self._unparsed_rows.append(raw)
                skipped += 1
        return (len(self._queue) + len(self._overflow_evicted) - before, skipped)

    def load(self) -> tuple[int, int]:
        """Load DLQ from disk on startup. Returns ``(loaded, skipped)``."""
        loaded, skipped = self._load_main()
        try:
            change, torn = self._replay_arrivals()
        except OSError as exc:
            self._load_failed = True
            logger.error("fill_dlq_arrivals_unreadable", error=str(exc), path=self._arrivals_path)
            return (loaded, skipped)
        if change or torn:
            logger.warning("fill_dlq_recovered_after_crash", change=change, skipped=torn, waiting=len(self._queue))
        return (loaded + change, skipped + torn)

    def _load_main(self) -> tuple[int, int]:
        path = self._persist_path
        loaded = 0
        skipped = 0
        try:
            try:
                source = open(path, "rb")
            except FileNotFoundError:
                return (0, 0)
            with source as f:
                for raw in f:
                    if not raw.endswith(b"\n"):
                        self._append_unsafe = True
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        obj = jsonfast.loads(line)
                        if not isinstance(obj, dict):
                            raise ValueError("fill record is not an object")
                        fill, held = self._fill_from(obj)
                        self._enqueue_loaded(fill, held)
                        loaded += 1
                    except Exception:
                        self._unparsed_rows.append(raw)
                        skipped += 1
                        continue
            if skipped:
                logger.error("fill_dlq_load_skipped_lines", loaded=loaded, skipped=skipped, path=path)
            logger.info("fill_dlq_loaded", count=loaded, skipped=skipped, path=path)
        except Exception as exc:
            self._load_failed = True
            logger.warning("fill_dlq_load_failed", error=str(exc), path=path)
        return (loaded, skipped)


_dlq: OrphanedFillDLQ | None = None


def get_orphaned_fill_dlq() -> OrphanedFillDLQ:
    global _dlq
    if _dlq is None:
        _dlq = OrphanedFillDLQ()
        _dlq.load()
    return _dlq
