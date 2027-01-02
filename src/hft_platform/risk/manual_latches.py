"""Durable latches: stops that survive a restart and end on evidence, not on a boot.

The operator kill (``risk/kill_switch.py``) requires an operator to release it,
and so does ``daily_loss_unknown`` here. The other two latches end on a condition
the engine checks:

``daily_loss``
    Released at the first 05:00 trading-day roll after it was written, once
    the daily-loss validator has released its own stop for the new day
    (``HFTSystem._sync_manual_latches``).
``daily_loss_unknown``
    The engine cannot tell how much was lost today: the saved state is unreadable,
    or the clock stepped or names an earlier day than the saved state. Only an
    operator can say that the clock is right and how much was lost.
``reconciliation_mismatch``
    Needs both a person and the engine. An operator confirms this exact latch
    (``confirm``), and consecutive trusted reconciliations find the platform's
    positions and the broker's equal (``ReconciliationService``). Books that agree
    again do not say why they disagreed, and a person cannot vouch for books that
    still differ, so neither half releases it alone.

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
from collections.abc import Callable, Mapping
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
DAILY_LOSS_UNKNOWN = "daily_loss_unknown"
RECONCILIATION_MISMATCH = "reconciliation_mismatch"
LATCH_NAMES: frozenset[str] = frozenset({DAILY_LOSS, DAILY_LOSS_UNKNOWN, RECONCILIATION_MISMATCH})

AUDIT_FILE = "audit.jsonl"
_SUFFIX = ".json"
_CONFIRMED_SUFFIX = ".confirmed.json"


def latch_dir() -> Path:
    """Resolve the latch directory from the environment."""
    return Path(os.getenv(DIR_ENV, DEFAULT_DIR))


def _latch_path(name: str, directory: Path | None) -> Path:
    if name not in LATCH_NAMES:
        raise ValueError(f"unknown manual latch {name!r}; expected one of {sorted(LATCH_NAMES)}")
    return (directory or latch_dir()) / f"{name}{_SUFFIX}"


def activate(
    name: str,
    reason: str,
    *,
    actor: str,
    directory: Path | None = None,
    evidence: Mapping[str, Any] | None = None,
) -> bool:
    """Write the latch durably; return False when it already exists.

    ``evidence`` is what was observed when it was set, kept in the record so that it
    outlives the process that saw it.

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
        if evidence is not None:
            payload["evidence"] = dict(evidence)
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
    if name == RECONCILIATION_MISMATCH:
        raise ValueError(f"{name} is confirmed, not released: the engine releases it once the books agree as well")
    if not reason.strip():
        raise ValueError("a release needs a reason")
    target = _latch_path(name, directory)
    with exclusive_lock(target):
        if not latch_present(target):
            return False
        removed = _checked_record(target, name, token=token, reason=reason)
        _release_locked(target, name, removed, reason=reason, actor=actor)
        return True


def _checked_record(target: Path, name: str, *, token: str, reason: str) -> dict[str, Any]:
    """The latch record an operator's token names; raises ValueError for anything else."""
    record = _record(target)
    if release_audit.token_for(record) == release_audit.UNREADABLE_TOKEN:
        raise ValueError("cannot release an unreadable manual latch record")
    if not _valid_record(record, name):
        raise ValueError("cannot release a damaged manual latch record")
    release_audit.check_release(current_token=release_audit.token_for(record), given_token=token, reason=reason)
    return dict(record)


def _confirmed_path(target: Path) -> Path:
    return target.with_name(target.name.removesuffix(_SUFFIX) + _CONFIRMED_SUFFIX)


def confirm(
    name: str, *, token: str, reason: str, actor: str, adopt_broker: bool = False, directory: Path | None = None
) -> bool:
    """Record that a person reviewed this exact latch. Returns False if it was absent.

    It releases nothing: the engine does, once its own condition holds too. The
    confirmation names the latch by token, so it cannot carry over to a later one.
    ``adopt_broker`` also authorises replacing the platform's positions with the
    broker's, once, as the latch's evidence shows them; without it the books must come
    to agree some other way.
    """
    target = _latch_path(name, directory)
    with exclusive_lock(target):
        if not latch_present(target):
            return False
        record = _checked_record(target, name, token=token, reason=reason)
        fields = {"latch": name, "token": token, "adopt_broker": bool(adopt_broker)}
        release_audit.append(
            target.parent / AUDIT_FILE, event="confirm", actor=actor, reason=reason, removed=None, **fields
        )
        atomic_write_json(
            _confirmed_path(target),
            {**fields, "reason": reason, "actor": actor, "timestamp_ns": timebase.now_ns(), "record": record},
        )
        return True


def confirmation(name: str, directory: Path | None = None) -> dict[str, Any] | None:
    """The operator's confirmation of the latch now present, or None. Blocking IO."""
    target = _latch_path(name, directory)
    return _confirmation_of(target, _record(target))


def _confirmation_of(target: Path, record: Any) -> dict[str, Any] | None:
    if not isinstance(record, dict):
        return None
    found = _record(_confirmed_path(target))
    if (
        isinstance(found, dict)
        and found.get("token") == release_audit.token_for(record)
        and type(found.get("adopt_broker")) is bool
        and isinstance(found.get("actor"), str)
    ):
        return found
    return None


def _books(evidence: Any) -> list[dict[str, Any]] | None:
    """The differing positions in a latch's evidence, in one order; None when it holds none."""
    rows = evidence.get("positions") if isinstance(evidence, dict) else None
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        return None
    return sorted(rows, key=lambda row: str(row.get("symbol", "")))


def reviewed_books(name: str, directory: Path | None = None) -> list[dict[str, Any]]:
    """The differing positions recorded with the latch, for the person who reviews it."""
    return _books((snapshot(name, directory) or {}).get("evidence")) or []


def record_adoption(name: str, *, books: list[dict[str, Any]], local: Any, directory: Path | None = None) -> bool:
    """Use up the operator's approval to load the broker's book, auditing both first. Blocking IO.

    False when nobody approved it for the latch now present. An approval covers the books
    in that latch's evidence and one adoption. When *books* are others, the approval is
    void, used or not, and the latch is rewritten with them, under a new token, for a new review.
    """
    target = _latch_path(name, directory)
    audit = target.parent / AUDIT_FILE
    with exclusive_lock(target):
        record = _record(target)
        approved = _confirmation_of(target, record)
        if approved is None or not (approved["adopt_broker"] or approved.get("adopted")):
            return False
        evidence = {"positions": books, "local_lots": local}
        fields = {"actor": approved["actor"], "latch": name, "books": books}
        if _books(record.get("evidence")) != _books(evidence):
            why = "the books are not the ones that were reviewed"
            release_audit.append(audit, event="adoption_void", reason=why, removed=record, **fields)
            atomic_write_json(target, {**record, "generation": uuid.uuid4().hex, "evidence": evidence})
            _confirmed_path(target).unlink(missing_ok=True)
            return False
        if not approved["adopt_broker"]:
            return False
        why = str(approved.get("reason", ""))
        release_audit.append(audit, event="adopt_broker", reason=why, removed={"local": local}, **fields)
        atomic_write_json(_confirmed_path(target), {**approved, "adopt_broker": False, "adopted": True})
        return True


def replace_damaged(name: str, *, reason: str, actor: str, directory: Path | None = None) -> bool:
    """Audit a record nobody can read and put a readable one in its place; False when it is readable.

    It releases nothing. The new record has its own token, so the latch can be reviewed and
    ended like any other. Blocking IO.
    """
    if not reason.strip():
        raise ValueError("replacing a damaged record needs a reason")
    target = _latch_path(name, directory)
    with exclusive_lock(target):
        if not latch_present(target) or _valid_record(_record(target), name):
            return False
        release_audit.append(
            target.parent / AUDIT_FILE, event="replace_damaged", actor=actor, reason=reason, removed=None, latch=name
        )
        payload = {
            "latch": name,
            "reason": f"replaced a damaged record: {reason}",
            "actor": actor,
            "timestamp_ns": timebase.now_ns(),
            "generation": uuid.uuid4().hex,
        }
        atomic_write_json(target, payload)
        _confirmed_path(target).unlink(missing_ok=True)
        return True


def _release_locked(target: Path, name: str, removed: Any, *, reason: str, actor: str) -> None:
    """Audit and remove a latch while holding its exclusive lock."""
    release_audit.append(
        target.parent / AUDIT_FILE, event="release", actor=actor, reason=reason, removed=removed, latch=name
    )
    target.unlink()
    _confirmed_path(target).unlink(missing_ok=True)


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
    ``reconciliation_mismatch`` also needs the operator's ``confirm`` of this record.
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
        if name == RECONCILIATION_MISMATCH:
            confirmed = _confirmation_of(target, record)
            if confirmed is None:
                return False
            reason = f"{reason}; confirmed by {confirmed['actor']}: {confirmed.get('reason', '')}"
        if not reason.strip():
            raise ValueError("a release needs a reason")
        _release_locked(target, name, record, reason=reason, actor=actor)
        return True
