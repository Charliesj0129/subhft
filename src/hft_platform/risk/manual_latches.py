"""Durable latches: stops that survive a restart and end on evidence, not on a boot.

The operator kill (``risk/kill_switch.py``) requires an operator to release it.
The two latches here end on a condition the engine checks itself:

``daily_loss``
    Released at the first 05:00 trading-day roll after it was written, once
    the daily-loss validator has released its own stop for the new day
    (``HFTSystem._sync_manual_latches``).
``reconciliation_mismatch``
    Released after consecutive trusted reconciliations in which the platform's
    positions and the broker's agree (``ReconciliationService``).

Same shape as the kill switch: one file per latch, and presence is the
signal. A restart cannot release a latch, which is the property the in-memory
holds lacked -- on 2026-10-22 a deploy restart cleared a daily-loss HALT in
place. Every release, the engine's (``release_when``) or an operator's
(``hft risk rearm``, quoting the token from ``hft risk latches``), appends an
audit line first.

The default directory is ``.state/manual_latches`` because ``.state`` is the
engine's bind mount on the production host; ``.runtime`` and ``outputs`` are
the container's writable layer there and do not survive a recreate.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hft_platform.core import timebase
from hft_platform.ops import release_audit
from hft_platform.ops.runtime_state_store import atomic_write_json, exclusive_lock
from hft_platform.risk.latch_presence import latch_present
from hft_platform.risk.latch_record import read_record

DEFAULT_DIR = ".state/manual_latches"
DIR_ENV = "HFT_MANUAL_LATCH_DIR"

DAILY_LOSS = "daily_loss"
RECONCILIATION_MISMATCH = "reconciliation_mismatch"
LATCH_NAMES: frozenset[str] = frozenset({DAILY_LOSS, RECONCILIATION_MISMATCH})

AUDIT_FILE = "audit.jsonl"
_SUFFIX = ".json"


def latch_dir() -> Path:
    """Resolve the latch directory from the environment."""
    return Path(os.getenv(DIR_ENV, DEFAULT_DIR))


def _latch_path(name: str, directory: Path | None) -> Path:
    if name not in LATCH_NAMES:
        raise ValueError(f"unknown manual latch {name!r}; expected one of {sorted(LATCH_NAMES)}")
    return (directory or latch_dir()) / f"{name}{_SUFFIX}"


def activate(name: str, reason: str, *, actor: str, directory: Path | None = None) -> bool:
    """Write the latch durably; return False when it already exists.

    Blocking IO; callers on the event loop run it in a thread.
    """
    target = _latch_path(name, directory)
    with exclusive_lock(target):
        if latch_present(target):
            return False
        payload: dict[str, Any] = {
            "latch": name,
            "reason": reason,
            "actor": actor,
            "timestamp_ns": timebase.now_ns(),
            "generation": uuid.uuid4().hex,
        }
        atomic_write_json(target, payload)
        return True


def active(directory: Path | None = None) -> dict[str, str]:
    """Map each present latch to its recorded reason.

    A file that cannot be read still counts: presence is the signal, and an
    unreadable latch resolved as absent would be a release nobody authorized.
    """
    base = directory or latch_dir()
    found: dict[str, str] = {}
    for name in sorted(LATCH_NAMES):
        path = base / f"{name}{_SUFFIX}"
        if not latch_present(path):
            continue
        try:
            data = read_record(path)
            found[name] = str(data.get("reason", "unknown")) if isinstance(data, dict) else "unreadable"
        except (OSError, ValueError):
            found[name] = "unreadable"
    return found


def _record(path: Path) -> Any:
    try:
        return read_record(path)
    except (OSError, ValueError):
        return release_audit.UNREADABLE_TOKEN


def tokens(directory: Path | None = None) -> dict[str, str]:
    """Map each present latch to the token a release of it must quote."""
    base = directory or latch_dir()
    return {
        name: release_audit.token_for(_record(base / f"{name}{_SUFFIX}"))
        for name in sorted(LATCH_NAMES)
        if latch_present(base / f"{name}{_SUFFIX}")
    }


def _valid_record(record: Any, name: str) -> bool:
    return (
        isinstance(record, dict)
        and record.get("latch") == name
        and isinstance(record.get("reason"), str)
        and isinstance(record.get("actor"), str)
        and type(record.get("timestamp_ns")) is int
    )


def snapshot(name: str, directory: Path | None = None) -> dict[str, Any] | None:
    """Capture the exact stop before collecting evidence for conditional release."""
    record = _record(_latch_path(name, directory))
    if isinstance(record, dict) and _valid_record(record, name):
        return record
    return None


def release(name: str, *, token: str, reason: str, actor: str, directory: Path | None = None) -> bool:
    """Remove the latch and append an audit line. Returns False if it was absent.

    Raises ValueError, removing nothing, when ``token`` is not the latch's
    current token or the reason is empty. The audit line is written first, so a
    removal never happens without a record of who asked for it and why.

    The check and the removal share :func:`activate`'s lock: an activation in
    between would otherwise find the old file, decline to write, and then
    lose its latch to this removal.
    """
    if not reason.strip():
        raise ValueError("a release needs a reason")
    target = _latch_path(name, directory)
    with exclusive_lock(target):
        if not latch_present(target):
            return False
        removed = _record(target)

        if release_audit.token_for(removed) == release_audit.UNREADABLE_TOKEN:
            raise ValueError("cannot release an unreadable manual latch record")
        if not _valid_record(removed, name):
            raise ValueError("cannot release a damaged manual latch record")
        release_audit.check_release(current_token=release_audit.token_for(removed), given_token=token, reason=reason)
        _release_locked(target, name, removed, reason=reason, actor=actor)
        return True


def _release_locked(target: Path, name: str, removed: Any, *, reason: str, actor: str) -> None:
    """Audit and remove a latch while holding its exclusive lock."""
    release_audit.append(
        target.parent / AUDIT_FILE, event="release", actor=actor, reason=reason, removed=removed, latch=name
    )
    target.unlink()


def release_when(
    name: str,
    condition: Callable[[Any], bool],
    *,
    reason: str,
    actor: str,
    directory: Path | None = None,
) -> bool:
    """Release the latch when ``condition(record)`` holds; True if it did.

    For the engine's own releases, whose authority is a condition it can check
    (the trading day rolled, the books agree again) rather than a token an
    operator read. A damaged record cannot be auto-released.
    Same audit line as an operator release. Blocking
    IO; callers on the event loop run it in a thread. The condition runs under
    the latch lock and must be quick and must not access the same latch.
    """
    target = _latch_path(name, directory)
    with exclusive_lock(target):
        if not latch_present(target):
            return False
        record = _record(target)
        if not _valid_record(record, name):
            return False
        if condition(record) is not True:
            return False
        if not reason.strip():
            raise ValueError("a release needs a reason")
        _release_locked(target, name, record, reason=reason, actor=actor)
        return True
