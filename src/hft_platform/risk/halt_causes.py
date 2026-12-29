"""Every reason the engine is halted for, on disk, each released on its own terms.

A HALT used to be one state with one cooldown. Any trigger without its own hold
ended on that cooldown whether or not the fault had, two faults ended together,
and a restart ended them all. Here each cause is a record that outlives the
process, and StormGuard cannot leave HALT while one is open.

How a cause may end is decided by this module and never by the file:

``auto``
    Named in ``_CAUSES`` below; adding one there is a decision for the platform's
    owner. The cooldown since it was last triggered has passed and its
    probe then answered healthy on consecutive supervisor ticks. A cause without
    a probe, or whose probe raises, is never healthy. A restart starts over.
``day_roll``
    The daily loss: the trading day rolled and the validator released its stop.
``reconciled``
    Fill data was lost. Positions reconciled *and* an operator confirmed.
``manual``
    An operator confirmed. Every reason this module does not know, and every
    record it cannot read, lands here.

The kill switch, the manual latches and boot recovery keep their own durable
records, so a HALT they cause is not written a second time (``_ELSEWHERE``).

One process writes the records. An operator's ``hft risk rearm`` leaves a
confirmation beside the record, which the engine acts on at its next tick.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from structlog import get_logger

from hft_platform.core import timebase
from hft_platform.ops import release_audit
from hft_platform.ops.runtime_state_store import atomic_write_json, exclusive_lock
from hft_platform.risk.latch_record import read_record

logger = get_logger("risk.halt_causes")

DEFAULT_DIR = ".state/halt_causes"
DIR_ENV = "HFT_HALT_CAUSE_DIR"
HEALTHY_TICKS_ENV = "HFT_HALT_AUTO_RELEASE_HEALTHY_TICKS"
DEFAULT_HEALTHY_TICKS = 10

AUDIT_FILE = "audit.jsonl"
_SUFFIX = ".json"
_CONFIRMED_SUFFIX = ".confirmed"
_PARTIAL_SUFFIX = ".partial"

AUTO = "auto"
DAY_ROLL = "day_roll"
RECONCILED = "reconciled"
MANUAL = "manual"

DAILY_LOSS = "daily_loss"
STORE_UNREADABLE = "store_unreadable"
POSITIONS_RECONCILED = "positions_reconciled"

_CAUSES: tuple[tuple[str, str, str], ...] = (
    ("order_queue_full_persistent", "order_queue_full", AUTO),
    ("risk_queue_full_persistent", "risk_queue_full", AUTO),
    ("EventBus", "event_bus_overflow", AUTO),
    ("raw_queue_sustained_drops", "raw_queue_drops", AUTO),
    ("md_worker_crash", "md_worker_crash", AUTO),
    ("RECONCILIATION_UNAVAILABLE", "reconciliation_unavailable", AUTO),
    ("Critical Component Crash", "component_crash", AUTO),
    ("DAILY_LOSS_LIMIT_EXCEEDED", DAILY_LOSS, DAY_ROLL),
    ("exec_overflow_startup_race", "fills_lost", RECONCILED),
    ("exec_overflow_buf_exhausted", "fills_lost", RECONCILED),
    ("exec_queue_overflow_repeated", "fills_delayed", RECONCILED),
    ("recorder_data_loss", "recorder_data_loss", MANUAL),
)
_ELSEWHERE = (
    "KILL_SWITCH_FILE",
    "MANUAL_LATCH",
    "RECONCILIATION_MISMATCH",
    "STARTUP_POSITION_RECOVERY",
    "HALT_CAUSES_RESTORED",
)
_MAX_UNKNOWN = 16


def cause_dir() -> Path:
    """Resolve the cause directory from the environment."""
    return Path(os.getenv(DIR_ENV, DEFAULT_DIR))


def healthy_ticks_from_env() -> int:
    """``HFT_HALT_AUTO_RELEASE_HEALTHY_TICKS``; anything but a positive integer is the default."""
    raw = os.getenv(HEALTHY_TICKS_ENV, "").strip()
    return int(raw) if raw.isascii() and raw.isdecimal() and int(raw) > 0 else DEFAULT_HEALTHY_TICKS


def policy_of(cause: str) -> str:
    """How a cause may end; ``manual`` for one this module does not name."""
    return next((policy for _, name, policy in _CAUSES if name == cause), MANUAL)


def classify(reason: str) -> str | None:
    """The cause a trigger_halt reason stands for; None when another durable record holds it."""
    text = str(reason)
    if text.startswith(_ELSEWHERE):
        return None
    for prefix, name, _ in _CAUSES:
        if text.startswith(prefix):
            return name
    words = re.sub(r"[^a-z0-9]+", "_", text.split(":", 1)[0].lower()).strip("_")
    return f"other_{words[:48]}" if words else "other"


@dataclass(slots=True)
class _Cause:
    reason: str
    first_ns: int
    last_ns: int
    last_mono_ns: int
    token: str
    generation: str
    synced: bool = False
    healthy: int = 0


def _token(cause: str, generation: str) -> str:
    return release_audit.token_for({"cause": cause, "generation": generation})


def _read(path: Path) -> _Cause:
    """One record from disk. One that cannot be read is still an open cause, named by its bytes."""
    now_ns, mono_ns = timebase.now_ns(), time.monotonic_ns()
    try:
        data = read_record(path)
        generation, reason = data["generation"], data["reason"]
        first_ns, last_ns = data["timestamp_ns"], data["last_ns"]
        if data["cause"] != path.stem or not isinstance(reason, str) or type(last_ns) is not int:
            raise ValueError("inconsistent halt cause record")
        return _Cause(reason, first_ns, last_ns, mono_ns, _token(path.stem, generation), generation, synced=True)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        try:
            digest = hashlib.sha256(path.read_bytes()).hexdigest()[:12]
        except OSError:
            digest = release_audit.UNREADABLE_TOKEN
        reason = f"unreadable record: {type(exc).__name__}"
        return _Cause(reason, now_ns, now_ns, mono_ns, f"damaged-{digest}", "", synced=True)


def stored(directory: Path | None = None) -> dict[str, _Cause]:
    """Every cause on disk. A directory that exists and cannot be listed is itself one."""
    base = directory or cause_dir()
    try:
        names = sorted(entry.name for entry in base.iterdir())
    except FileNotFoundError:
        return {}
    except OSError as exc:
        now_ns = timebase.now_ns()
        lost = _Cause(f"cannot list {base}: {type(exc).__name__}", now_ns, now_ns, time.monotonic_ns(), "", "")
        return {STORE_UNREADABLE: lost}
    return {name.removesuffix(_SUFFIX): _read(base / name) for name in names if name.endswith(_SUFFIX)}


def _is_damaged(cause: _Cause) -> bool:
    return not cause.generation


def effective_policy(name: str, cause: _Cause) -> str:
    """The policy of this record: a damaged one needs a person whatever its name says."""
    return MANUAL if _is_damaged(cause) else policy_of(name)


def confirm(name: str, *, token: str, reason: str, actor: str, directory: Path | None = None) -> bool:
    """Record an operator's review of one cause; False when it is not open. Blocking IO.

    Raises ValueError when the token is not this record's or the reason is empty. The
    engine releases the cause at its next tick, if it was not triggered again since.
    """
    if not name or name != Path(name).name:
        raise ValueError(f"not a halt cause name: {name!r}")
    base = directory or cause_dir()
    path = base / f"{name}{_SUFFIX}"
    with exclusive_lock(path):
        found = stored(base).get(name)
        if found is None:
            return False
        release_audit.check_release(current_token=found.token, given_token=token, reason=reason)
        if policy_of(name) == DAY_ROLL and not _is_damaged(found):
            raise ValueError(f"{name} ends at the trading-day roll, not by confirmation")
        release_audit.append(
            base / AUDIT_FILE, event="confirm", actor=actor, reason=reason, removed=None, cause=name, token=token
        )
        payload = {"token": token, "reason": reason, "actor": actor, "timestamp_ns": timebase.now_ns()}
        atomic_write_json(base / f"{name}{_CONFIRMED_SUFFIX}", payload)
        return True


class HaltCauses:
    """The open causes of this process, mirrored on disk.

    ``note`` is called by StormGuard under its own lock, from any thread, and only touches
    memory. ``write_new`` puts the record in the page cache before ``trigger_halt``
    returns, which a crash of the process cannot undo; ``sync``, on the supervisor's
    thread, makes it durable against losing power and retries a failed write.
    """

    __slots__ = ("_dir", "_open", "_memory", "_io", "_cooldown_ns", "_healthy_ticks")

    def __init__(self, *, cooldown_ns: int, healthy_ticks: int | None = None, directory: Path | None = None) -> None:
        self._dir = directory or cause_dir()
        self._open: dict[str, _Cause] = {}
        self._memory = threading.Lock()
        self._io = threading.Lock()
        self._cooldown_ns = cooldown_ns
        self._healthy_ticks = healthy_ticks if healthy_ticks is not None else healthy_ticks_from_env()

    def restore(self) -> dict[str, str]:
        """Open every cause an earlier process left. Healthy ticks it counted are not carried over."""
        with self._memory:
            for name, cause in stored(self._dir).items():
                self._open.setdefault(name, cause)
        return self.reasons()

    def is_open(self) -> bool:
        return bool(self._open)

    def reasons(self) -> dict[str, str]:
        """Each open cause and why it was triggered."""
        with self._memory:
            return {name: cause.reason for name, cause in sorted(self._open.items())}

    def note(self, reason: str) -> None:
        """Open the cause of a HALT, or restart the clock of one already open. Memory only."""
        name = classify(reason)
        if name is None:
            return
        now_ns, mono_ns = timebase.now_ns(), time.monotonic_ns()
        with self._memory:
            cause = self._open.get(name)
            if cause is None and policy_of(name) == MANUAL and len(self._open) >= _MAX_UNKNOWN + len(_CAUSES):
                name = "other"
                cause = self._open.get(name)
            if cause is None:
                generation = uuid.uuid4().hex
                token = _token(name, generation)
                self._open[name] = _Cause(str(reason), now_ns, now_ns, mono_ns, token, generation)
                return
            cause.last_ns, cause.last_mono_ns, cause.healthy = now_ns, mono_ns, 0
            cause.synced = cause.synced and _is_damaged(cause)

    def _record(self, name: str, cause: _Cause) -> dict[str, Any]:
        return {
            "cause": name,
            "reason": cause.reason,
            "timestamp_ns": cause.first_ns,
            "last_ns": cause.last_ns,
            "generation": cause.generation,
        }

    def write_new(self) -> None:
        """Write records not on disk yet, without fsync. A failure is left for ``sync``.

        Never waits for ``sync`` or ``release``, and never skips because one runs: the
        caller's HALT is on disk when this returns. A confirmation that is already there
        was given before this trigger, so it goes.
        """
        with self._memory:
            new = [(n, c, self._record(n, c)) for n, c in self._open.items() if not c.synced and c.generation]
        try:
            for name, cause, record in new:
                path = self._dir / f"{name}{_SUFFIX}"
                if path.exists():
                    path.with_suffix(_CONFIRMED_SUFFIX).unlink(missing_ok=True)
                    continue
                self._dir.mkdir(parents=True, exist_ok=True)
                partial = path.with_suffix(f".{uuid.uuid4().hex}{_PARTIAL_SUFFIX}")
                partial.write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
                with self._memory:
                    if self._open.get(name) is cause and not path.exists():
                        partial.replace(path)
                partial.unlink(missing_ok=True)
        except OSError as exc:
            logger.error("halt_cause_write_failed", error=repr(exc))

    def sync(self) -> dict[str, dict[str, Any]]:
        """Make every open record durable and return the operator's confirmations. Blocking IO."""
        with self._io:
            with self._memory:
                due = [(n, c.last_ns, self._record(n, c)) for n, c in self._open.items() if not c.synced]
            for name, last_ns, record in due:
                if not record["generation"]:
                    continue
                try:
                    atomic_write_json(self._dir / f"{name}{_SUFFIX}", record)
                except OSError as exc:
                    logger.error("halt_cause_write_failed", cause=name, error=repr(exc))
                    continue
                with self._memory:
                    cause = self._open.get(name)
                    if cause is not None and cause.last_ns == last_ns:
                        cause.synced = True
            return self._confirmations()

    def _confirmations(self) -> dict[str, dict[str, Any]]:
        with self._memory:
            tokens = {name: cause.token for name, cause in self._open.items()}
        found: dict[str, dict[str, Any]] = {}
        for name, token in tokens.items():
            path = self._dir / f"{name}{_CONFIRMED_SUFFIX}"
            try:
                data = read_record(path)
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as exc:
                logger.error("halt_cause_confirmation_unreadable", cause=name, error=repr(exc))
                continue
            if isinstance(data, dict) and token and data.get("token") == token and isinstance(data.get("actor"), str):
                found[name] = data
        return found

    def releasable(
        self,
        probes: Mapping[str, Callable[[], bool]],
        confirmations: Mapping[str, dict[str, Any]],
        day_rolled: Callable[[int], bool],
    ) -> list[tuple[str, int, str, str]]:
        """One supervisor tick: the causes that may end now, as (name, last_ns, reason, actor)."""
        with self._memory:
            causes = [(name, cause, cause.last_ns, cause.last_mono_ns) for name, cause in self._open.items()]
        ready = []
        now_ns = time.monotonic_ns()
        for name, cause, last_ns, last_mono_ns in causes:
            policy = effective_policy(name, cause)
            confirmed = confirmations.get(name)
            reviewed = confirmed is not None and int(confirmed.get("timestamp_ns", 0)) >= last_ns
            if policy == DAY_ROLL:
                if day_rolled(last_ns):
                    ready.append((name, last_ns, "the trading day rolled", "engine:day_roll"))
            elif reviewed and confirmed is not None:
                if policy != RECONCILED or self._healthy(POSITIONS_RECONCILED, probes):
                    why = f"confirmed by {confirmed['actor']}: {confirmed.get('reason', '')}"
                    ready.append((name, last_ns, why, "engine:confirmed"))
            elif policy == AUTO:
                healthy = now_ns - last_mono_ns >= self._cooldown_ns and self._healthy(name, probes)
                with self._memory:
                    cause.healthy = cause.healthy + 1 if healthy and cause.last_ns == last_ns else 0
                    count = cause.healthy
                if count >= self._healthy_ticks:
                    why = f"{count} consecutive healthy checks after the cooldown"
                    ready.append((name, last_ns, why, "engine:auto_release"))
        return ready

    @staticmethod
    def _healthy(name: str, probes: Mapping[str, Callable[[], bool]]) -> bool:
        probe = probes.get(name)
        if probe is None:
            return False
        try:
            return probe() is True
        except (ArithmeticError, AttributeError, LookupError, OSError, RuntimeError, TypeError, ValueError) as exc:
            logger.warning("halt_cause_probe_failed", cause=name, error=repr(exc))
            return False

    def release(self, name: str, last_ns: int, *, reason: str, actor: str) -> bool:
        """Audit and end one cause, unless it was triggered again since it was judged. Blocking IO."""
        with self._io:
            with self._memory:
                cause = self._open.get(name)
                if cause is None or cause.last_ns != last_ns:
                    return False
                record = self._record(name, cause)
            path = self._dir / f"{name}{_SUFFIX}"
            release_audit.append(
                self._dir / AUDIT_FILE, event="release", actor=actor, reason=reason, removed=record, cause=name
            )
            with self._memory:
                current = cause.last_ns == last_ns
                if current:
                    path.unlink(missing_ok=True)
                    path.with_suffix(_CONFIRMED_SUFFIX).unlink(missing_ok=True)
                    del self._open[name]
            if not current:
                why = "triggered again before the release took effect"
                release_audit.append(
                    self._dir / AUDIT_FILE, event="release_void", actor=actor, reason=why, removed=None, cause=name
                )
                return False
        logger.warning("halt_cause_released", cause=name, reason=reason, actor=actor)
        return True
