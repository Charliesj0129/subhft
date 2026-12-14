"""CE2-05: IdempotencyStore — LRU sliding window dedup for OrderIntents.

Guarantees:
- check_or_reserve(): O(1) — returns cached decision on duplicate keys.
- commit(): records approved/rejected decision.
- Committed decisions may be evicted; protected in-flight entries cannot.
- Explicit snapshots can be loaded at startup, but are not crash-safe.
"""

from __future__ import annotations

import os
import tempfile
from collections import OrderedDict
from dataclasses import dataclass
from typing import Optional

from structlog import get_logger

from hft_platform.utils.jsonfast import dumps as _dumps
from hft_platform.utils.jsonfast import loads as _loads

logger = get_logger("gateway.dedup")


@dataclass(slots=True)
class IdempotencyRecord:
    """Stored decision for a given idempotency_key."""

    key: str
    approved: Optional[bool] = None  # None = reserved (in-flight)
    reason_code: str = ""
    cmd_id: int = 0


_CAPACITY_REFUSAL = IdempotencyRecord(key="", approved=False, reason_code="DEDUP_CAPACITY")


class RefusalReleaseLedger:
    """Bounded memory of the intents whose pending slot a refusal already released.

    A NEW refused because the dedup window is full reserved nothing, so the only
    thing that gives the strategy its pending slot back is the refusal feedback.
    The same intent processed again must not send it a second time: the strategy
    decrements on the feedback alone, and the second decrement would free a slot
    that belongs to another live order.

    The intent identity is (strategy_id, intent_id, idempotency_key). Memory is
    bounded twice: at most ``max_entries`` exact identities, by default the dedup
    window (``HFT_DEDUP_WINDOW_SIZE``), and at most ``max_strategies`` horizons.

    Forgetting fails closed. Refusals pile up without limit while the window stays
    full, so no finite set can remember every refused intent for as long as an
    order it could free is live. When the oldest identity is dropped, its
    intent_id becomes that strategy's horizon, and a later claim at or below the
    horizon is denied. Intent ids come from one increasing counter (the strategy
    runner's ``_intent_seq``), so a replay of a forgotten intent can never claim
    again. The price is a first refusal that reaches the ledger out of order,
    below the horizon: it releases nothing and the strategy keeps its slot (a
    liveness loss) instead of freeing another order's slot. Beyond
    ``max_strategies`` strategies the horizon of the oldest one is dropped.
    """

    __slots__ = ("_horizon", "_max_entries", "_max_strategies", "_released")

    def __init__(self, max_entries: int | None = None, max_strategies: int = 1024) -> None:
        if max_entries is None:
            max_entries = int(os.getenv("HFT_DEDUP_WINDOW_SIZE", "10000"))
        self._max_entries = max(1, int(max_entries))
        self._max_strategies = max(1, int(max_strategies))
        self._released: OrderedDict[tuple[str, int, str], None] = OrderedDict()
        self._horizon: OrderedDict[str, int] = OrderedDict()

    def claim(self, strategy_id: str, intent_id: int, key: str) -> bool:
        """True the first time an intent is claimed, False on every replay."""
        identity = (strategy_id, intent_id, key)
        if identity in self._released:
            return False
        horizon = self._horizon.get(strategy_id)
        if horizon is not None and intent_id <= horizon:
            return False
        self._released[identity] = None
        if len(self._released) > self._max_entries:
            (dropped_strategy, dropped_id, _dropped_key), _ = self._released.popitem(last=False)
            self._advance_horizon(dropped_strategy, dropped_id)
        return True

    def _advance_horizon(self, strategy_id: str, intent_id: int) -> None:
        current = self._horizon.get(strategy_id)
        if current is None:
            if len(self._horizon) >= self._max_strategies:
                self._horizon.popitem(last=False)
            self._horizon[strategy_id] = intent_id
        elif intent_id > current:
            self._horizon[strategy_id] = intent_id

    def __len__(self) -> int:
        return len(self._released)


class IdempotencyStore:
    """Idempotency window with protected identities and optional snapshots.

    Env vars:
        HFT_DEDUP_WINDOW_SIZE:     max keys kept (default 10000)
        HFT_DEDUP_PERSIST_ENABLED: enable explicit snapshots (default 1)
        HFT_DEDUP_PERSIST_PATH:    JSONL file path (default .state/dedup_window.jsonl)
    """

    def __init__(
        self,
        window_size: int | None = None,
        persist_enabled: bool | None = None,
        persist_path: str | None = None,
    ) -> None:
        self._window_size = window_size or int(os.getenv("HFT_DEDUP_WINDOW_SIZE", "10000"))
        _pe = (
            persist_enabled
            if persist_enabled is not None
            else (os.getenv("HFT_DEDUP_PERSIST_ENABLED", "1").lower() not in {"0", "false", "no", "off"})
        )
        self._persist_enabled = _pe
        self._persist_path: str = (
            persist_path
            if persist_path is not None
            else os.getenv("HFT_DEDUP_PERSIST_PATH", ".state/dedup_window.jsonl")
        )
        self._records: OrderedDict[str, IdempotencyRecord] = OrderedDict()

        self._recovery_incomplete = False

        self._evictable: OrderedDict[str, None] = OrderedDict()
        self._committed: OrderedDict[str, None] = OrderedDict()

    @property
    def window_size(self) -> int:
        """Maximum number of keys the window holds."""
        return self._window_size

    # ── Public API ────────────────────────────────────────────────────────

    def check_or_reserve(self, key: str) -> Optional[IdempotencyRecord]:
        """Check for existing record; reserve slot if new.

        Returns:
            Existing IdempotencyRecord if key was seen before (hit).
            None if key is new (miss) — slot is now reserved. At capacity,
            DEDUP_CAPACITY is returned if no legacy entry can be evicted.
        """
        if not key:
            return None

        if key in self._records:
            # LRU: move to end
            self._records.move_to_end(key)
            if key in self._evictable:
                self._evictable.move_to_end(key)
            if key in self._committed:
                self._committed.move_to_end(key)
            return self._records[key]

        if self._recovery_incomplete:
            return _CAPACITY_REFUSAL

        if len(self._records) >= self._window_size:
            if len(self._records) > self._window_size or not self._evictable:
                return _CAPACITY_REFUSAL
            old_key, _ = self._evictable.popitem(last=False)
            self._records.pop(old_key)
            self._committed.pop(old_key, None)

        rec = IdempotencyRecord(key=key)
        self._records[key] = rec
        self._evictable[key] = None

        return None

    def check_or_reserve_typed(self, key: str) -> Optional[IdempotencyRecord]:
        """Reserve and read decisions from the persisted idempotency window."""
        return self.check_or_reserve(key)

    def check_or_reserve_protected(self, key: str) -> Optional[IdempotencyRecord]:
        """Protect in-flight keys and evict the oldest committed decision at capacity."""
        if not key:
            return None
        if key in self._records:
            self._records.move_to_end(key)
            if self._records[key].approved is None:
                self._evictable.pop(key, None)
            else:
                self._committed.move_to_end(key)
                if key in self._evictable:
                    self._evictable.move_to_end(key)
            return self._records[key]
        if self._recovery_incomplete:
            return _CAPACITY_REFUSAL
        if len(self._records) >= self._window_size:
            needed = len(self._records) - self._window_size + 1
            if len(self._committed) < needed:
                return _CAPACITY_REFUSAL
            for _ in range(needed):
                old_key, _ = self._committed.popitem(last=False)
                self._records.pop(old_key)
                self._evictable.pop(old_key, None)
        self._records[key] = IdempotencyRecord(key=key)
        return None

    def commit(
        self,
        key: str,
        approved: bool,
        reason_code: str,
        cmd_id: int,
    ) -> None:
        """Record final decision for a reserved key.

        First-commit-wins: if the record is already committed (approved is not
        None), the call is a no-op with a warning log.  This prevents race
        conditions where two in-flight envelopes both try to commit for the
        same key (Bug #7).
        """
        if not key:
            return
        if key in self._records:
            rec = self._records[key]
            if rec.approved is not None:
                logger.warning(
                    "dedup_commit_overwrite_blocked",
                    key=key,
                    existing_approved=rec.approved,
                    existing_reason=rec.reason_code,
                    new_approved=approved,
                    new_reason=reason_code,
                )
                return
            rec.approved = approved
            rec.reason_code = reason_code
            rec.cmd_id = cmd_id
            self._committed[key] = None
            self._evictable[key] = None
        elif not self._recovery_incomplete and len(self._records) < self._window_size:
            self._records[key] = IdempotencyRecord(key=key, approved=approved, reason_code=reason_code, cmd_id=cmd_id)
            self._evictable[key] = None
            self._committed[key] = None

    def commit_typed(
        self,
        key: str,
        approved: bool,
        reason_code: str,
        cmd_id: int,
    ) -> None:
        """Commit to the same window used by object-based gateway callers."""
        self.commit(key, approved, reason_code, cmd_id)

    def release(self, key: str) -> None:
        """Remove a reserved/committed key so the same key can be resubmitted.

        Used when dispatch fails after enqueue — allows strategy retry.
        """
        if not key:
            return
        self._records.pop(key, None)
        self._evictable.pop(key, None)
        self._committed.pop(key, None)

    def persist(self) -> None:
        """Write current window to disk atomically (temp+fsync+rename).

        Called from asyncio.to_thread() — runs in a thread pool while the
        event loop continues mutating _records. We snapshot _records.values()
        into a list first; list() is atomic under CPython's GIL so the
        snapshot is consistent without needing a lock on the hot-path methods.
        """
        if not self._persist_enabled or self._recovery_incomplete:
            return
        # Snapshot to avoid RuntimeError if event loop mutates _records
        # during thread-pool execution. list() is atomic under CPython GIL.
        records_snapshot = list(self._records.values())

        committed_order = {key: i for i, key in enumerate(list(self._committed))}
        records_snapshot.sort(key=lambda rec: committed_order.get(rec.key, len(committed_order)))
        try:
            persist_dir = os.path.dirname(self._persist_path) or "."
            os.makedirs(persist_dir, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(suffix=".tmp", dir=persist_dir)
            # M2 (2026-04-25): finally-cleanup so SIGKILL between fsync and
            # rename does not leak orphan ``.tmp`` files.
            try:
                with os.fdopen(fd, "wb") as f:
                    for rec in records_snapshot:
                        row = {
                            "key": rec.key,
                            "approved": rec.approved,
                            "reason_code": rec.reason_code,
                            "cmd_id": rec.cmd_id,
                        }
                        f.write(_dumps(row) + b"\n")
                    f.flush()
                    os.fsync(f.fileno())
                os.rename(tmp_path, self._persist_path)
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError as exc:
                        logger.debug("operation_fallback", error=str(exc))
        except Exception as exc:
            logger.warning("IdempotencyStore persist failed", error=str(exc))

    def load(self) -> None:
        """Load window from disk on startup."""
        if not self._persist_enabled:
            return
        opened = False
        try:
            loaded = 0
            with open(self._persist_path, "rb") as f:
                opened = True
                for raw in f:
                    if raw and not raw.endswith(b"\n"):
                        self._recovery_incomplete = True
                    raw = raw.strip()
                    if not raw:
                        self._recovery_incomplete = True
                        continue
                    try:
                        obj = _loads(raw)
                        if not isinstance(obj, dict):
                            self._recovery_incomplete = True
                            continue
                        key = obj.get("key")
                        approved = obj.get("approved")
                        reason = obj.get("reason_code")
                        cmd_id = obj.get("cmd_id")
                        if (
                            not isinstance(key, str)
                            or not key
                            or (approved is not None and type(approved) is not bool)
                            or "approved" not in obj
                            or not isinstance(reason, str)
                            or type(cmd_id) is not int
                            or key in self._records
                        ):
                            self._recovery_incomplete = True
                            continue
                        rec = IdempotencyRecord(
                            key=key,
                            approved=approved,
                            reason_code=reason,
                            cmd_id=cmd_id,
                        )
                        if rec.key:
                            self._records[rec.key] = rec
                            self._evictable.pop(rec.key, None)
                            if rec.approved is not None:
                                self._committed[rec.key] = None
                                self._evictable[rec.key] = None
                            loaded += 1
                    except Exception as exc:
                        self._recovery_incomplete = True
                        logger.debug("operation_fallback", error=str(exc))
                        continue

            if len(self._records) > self._window_size:
                logger.warning(
                    "dedup_loaded_over_capacity",
                    records=len(self._records),
                    capacity=self._window_size,
                )
            if self._recovery_incomplete:
                logger.error("dedup_recovery_incomplete", count=loaded, new_keys_blocked=True)
            else:
                logger.info("IdempotencyStore loaded", count=loaded)
        except FileNotFoundError:
            if opened:
                self._recovery_incomplete = True
                logger.error("dedup_recovery_incomplete", new_keys_blocked=True)
            return
        except Exception as exc:
            self._recovery_incomplete = True
            logger.error("dedup_recovery_incomplete", error=str(exc), new_keys_blocked=True)

    def size(self) -> int:
        return len(self._records)
