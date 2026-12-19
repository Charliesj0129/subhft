"""Broker ``custom_field`` order tokens that stay unique across process restarts.

The broker echoes the token it was sent on order and fill reports, and the platform
resolves an echoed token back to an order key through ``order_id_map``. A counter that
restarts at zero in every process can issue a token a previous process already used, so a
late echo of the old order resolves to the new one. This module issues tokens from a
boot epoch persisted on disk instead.

Layout
------
A token is 24 bits written as 6 uppercase hex digits: Shioaji ``custom_field`` allows 6
characters, and Fubon ``user_def`` allows 1-10 ASCII letters or digits, so 6 uppercase hex
digits satisfy both::

    bit 23 ........ 18 17 .............. 0
        epoch (6 bits)    sequence (18 bits)

The epoch is the persisted boot count modulo ``EPOCH_WINDOW`` (64). The sequence counts the
tokens one boot has issued. The first boot after an empty state directory starts at epoch 0 and
sequence 0, which is the token series the old counter produced.

Capacity
--------
* ``SEQUENCE_CAPACITY`` is 262,144 tokens per boot. The last ``SAFETY_RESERVE`` (256) are
  kept for safety orders (FORCE_FLAT), so NEW orders get 261,888.
* Tokens of the last ``EPOCH_WINDOW`` - 1 (63) boots never repeat: two boots whose counts differ
  by less than 64 have different epoch bits. Boot ``n`` and boot ``n + 64`` share epoch bits.
  The state file therefore keeps the wall-clock time of the last 64 boots, and a boot whose
  predecessor 64 boots earlier is younger than ``ECHO_GUARD_NS`` (24 h, the lifetime of an
  ``order_id_map`` entry) is refused. A token the loaded ``order_id_map`` already holds is
  skipped whatever its epoch.

Exhaustion and failure (fail closed, never wrap)
------------------------------------------------
* The epoch is persisted (temp file, fsync, rename, directory fsync, under an exclusive file
  lock so two processes on one state directory never share an epoch) before the first token is
  issued. If it cannot be persisted, or the 64-boot window is still live, no token is issued:
  NEW and FORCE_FLAT orders are refused for the life of the process, CANCEL and AMEND never ask
  for a token. A restart retries the persist.
* A state file that is unreadable or corrupt does not refuse tokens forever. The boot history is
  lost with it, so no token of the old history can be proven absent from the last 24 h unless every
  bound on the last issuance is older than ``ECHO_GUARD_NS``. The state file's mtime is only the
  last boot START, so it is not enough: a process that ran for days keeps issuing tokens long after
  it. A live allocator therefore touches a heartbeat file (``<state>.alive``) every
  ``HEARTBEAT_INTERVAL_MS`` milliseconds from a background thread, never from the event loop, and once on
  the boot path before the first token is issued; its mtime bounds the last issuance to within
  ``HEARTBEAT_SLACK_NS``. A heartbeat write that fails makes ``next_token`` refuse (``heartbeat_not_written``)
  until a later write succeeds: tokens issued with no bound advancing would void the proof below. When the
  newest bound (state file mtime, or heartbeat mtime, each plus the slack) is older than the guard, the file is
  renamed to ``<name>.corrupt-<now_ns>`` (never deleted, never overwritten), a fresh history starts at boot 0,
  and the event is logged critical and counted on ``startup_warnings_total``. When it is not, the
  file is left in place and tokens are refused until the newest bound plus ``ECHO_GUARD_NS``. The
  allocator retries by itself once that time has passed, on a worker thread: ``next_token`` keeps
  refusing until the retry has finished and never does file IO on the event loop. A restart makes
  the same decision. A restart already cancels every broker order before trading, so the
  attribution of the old history is the only thing lost.
* Two live processes on one state directory never share an epoch: the boot count is read,
  incremented and renamed into place under an exclusive file lock, and a live process's heartbeat
  stops the other from quarantining the file and restarting the history.
* When the sequence reaches the NEW limit, NEW orders are refused and only safety orders draw
  on the reserve. At ``SEQUENCE_CAPACITY`` nothing is issued. The sequence is never reset or
  wrapped inside a boot: only a restart, which takes a new epoch, issues tokens again.
* A candidate already present in ``order_id_map`` is skipped. More than ``max_skips``
  consecutive skipped candidates refuse the order instead of guessing a token.
"""

from __future__ import annotations

import fcntl
import os
import threading
import weakref
from collections.abc import Callable

from structlog import get_logger

from hft_platform.core import timebase
from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.utils import jsonfast

logger = get_logger("order.token")

TOKEN_LENGTH = 6
EPOCH_BITS = 6
SEQUENCE_BITS = 18
EPOCH_WINDOW = 1 << EPOCH_BITS
SEQUENCE_CAPACITY = 1 << SEQUENCE_BITS
SAFETY_RESERVE = 256
ECHO_GUARD_NS = 86_400 * 1_000_000_000
EPOCH_FILE_NAME = "order_token_epoch.json"
CORRUPT_SUFFIX = ".corrupt-"
HEARTBEAT_SUFFIX = ".alive"
HEARTBEAT_INTERVAL_MS = 30_000
HEARTBEAT_RETRY_MS = 1_000
HEARTBEAT_SLACK_NS = 120 * 1_000_000_000
DEFAULT_MAX_SKIPS = 16

REFUSAL_NOT_BOOTED = "epoch_not_booted"
REFUSAL_NOT_PERSISTED = "epoch_not_persisted"
REFUSAL_WINDOW_LIVE = "epoch_window_live"
REFUSAL_EXHAUSTED = "sequence_exhausted"
REFUSAL_BLOCKED = "token_space_blocked"
REFUSAL_HEARTBEAT = "heartbeat_not_written"

COMPONENT_QUARANTINED = "order_token_epoch_quarantined"
COMPONENT_RECOVERY_DEFERRED = "order_token_epoch_recovery_deferred"

_SCHEMA_VERSION = 1


class TokenEpochError(Exception):
    """The boot epoch could not be read or durably written."""

    def __init__(self, reason: str, detail: str, retry_at_ns: int = 0) -> None:
        super().__init__(detail)
        self.reason = reason
        self.retry_at_ns = retry_at_ns


class _CorruptStateError(TokenEpochError):
    """The state file exists but cannot be read or does not hold a valid boot history."""


def epoch_path_for(order_id_map_path: str) -> str:
    """The epoch state file: a sibling of the ``order_id_map`` checkpoint in the same state dir."""
    return os.path.join(os.path.dirname(order_id_map_path) or ".", EPOCH_FILE_NAME)


def heartbeat_path_for(epoch_path: str) -> str:
    """The heartbeat file of a state file: its mtime bounds the last token this state directory issued."""
    return epoch_path + HEARTBEAT_SUFFIX


def touch_heartbeat(epoch_path: str) -> None:
    """Make the heartbeat's mtime durable now; creates the file on first use.

    Raises:
        OSError: the file cannot be written or synced.
    """
    path = heartbeat_path_for(epoch_path)
    created = not os.path.exists(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, b"1")
        os.fsync(fd)
    finally:
        os.close(fd)
    if created:
        dir_fd = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)


def _heartbeat_loop(
    epoch_path: str, stop: threading.Event, interval_ms: int, failed: threading.Event | None = None
) -> None:
    """Touch the heartbeat every interval; ``failed`` is set while the last write failed, which retries sooner."""
    flag = failed if failed is not None else threading.Event()
    wait_ms = min(interval_ms, HEARTBEAT_RETRY_MS) if flag.is_set() else interval_ms
    while not stop.wait(wait_ms / 1000):
        try:
            touch_heartbeat(epoch_path)
        except Exception as exc:
            flag.set()
            wait_ms = min(interval_ms, HEARTBEAT_RETRY_MS)
            logger.error("order_token_heartbeat_failed", path=epoch_path, error=str(exc))
        else:
            flag.clear()
            wait_ms = interval_ms


def _heartbeat_mtime_ns(epoch_path: str) -> int | None:
    try:
        return os.stat(heartbeat_path_for(epoch_path)).st_mtime_ns
    except FileNotFoundError:
        return None


def _read_state(path: str) -> tuple[int, list[int]]:
    """Return ``(last_boot_count, recent_boot_ns)``; ``(-1, [])`` when no state file exists."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return -1, []
    except OSError as exc:
        raise _CorruptStateError(REFUSAL_NOT_PERSISTED, f"epoch state unreadable: {exc}") from exc
    try:
        obj = jsonfast.loads(raw)
    except ValueError as exc:
        raise _CorruptStateError(REFUSAL_NOT_PERSISTED, f"epoch state is not valid JSON: {exc}") from exc
    if not isinstance(obj, dict) or obj.get("v") != _SCHEMA_VERSION:
        raise _CorruptStateError(REFUSAL_NOT_PERSISTED, "epoch state has an unknown schema")
    boot = obj.get("boot")
    recent = obj.get("recent_ns")
    if not isinstance(boot, int) or isinstance(boot, bool) or boot < 0:
        raise _CorruptStateError(REFUSAL_NOT_PERSISTED, "epoch state boot count is invalid")
    if not isinstance(recent, list) or len(recent) > EPOCH_WINDOW or len(recent) > boot + 1:
        raise _CorruptStateError(REFUSAL_NOT_PERSISTED, "epoch state boot history is invalid")
    history: list[int] = []
    for item in recent:
        if not isinstance(item, int) or isinstance(item, bool):
            raise _CorruptStateError(REFUSAL_NOT_PERSISTED, "epoch state boot history is invalid")
        history.append(item)
    return boot, history


def _window_is_clear(boot: int, last: int, recent: list[int], now_ns: int) -> bool:
    """True when the boot that shares this epoch's bits is old enough that its tokens are gone."""
    aliased = boot - EPOCH_WINDOW
    if aliased < 0:
        return True
    index = aliased - (last - len(recent) + 1)
    if not 0 <= index < len(recent):
        return False
    return now_ns - recent[index] >= ECHO_GUARD_NS


def _count(component: str) -> None:
    try:
        MetricsRegistry.get().startup_warnings_total.labels(component=component).inc()
    except Exception as exc:
        logger.warning("order_token_epoch_metric_failed", component=component, error=str(exc))


def _quarantine_path(path: str, now_ns: int) -> str:
    candidate = f"{path}{CORRUPT_SUFFIX}{now_ns}"
    attempt = 0
    while os.path.lexists(candidate):
        attempt += 1
        candidate = f"{path}{CORRUPT_SUFFIX}{now_ns}-{attempt}"
    return candidate


def _recover_corrupt_state(path: str, now_ns: int, cause: TokenEpochError) -> tuple[int, list[int]]:
    """Move an unusable state file aside and start a fresh history, or refuse until that is safe.

    The state file's mtime is only the last boot START, so it does not bound the last token a
    long-running process issued. The heartbeat file's mtime does, to within ``HEARTBEAT_SLACK_NS``.
    When the newest of the two bounds is at least ``ECHO_GUARD_NS`` old, no token of the lost
    history was issued in the last 24 h and any epoch is safe: the fresh history starts at boot 0.
    Both bounds carry the slack: a token is issued up to one heartbeat interval after the write it follows.
    A younger bound proves nothing, so the file is left untouched and
    ``TokenEpochError.retry_at_ns`` says when the same proof will hold.

    Raises:
        TokenEpochError: a bound is younger than the guard (``retry_at_ns`` is set).
        OSError: the file cannot be stat-ed or renamed; the caller refuses tokens.
    """
    mtime_ns = os.stat(path).st_mtime_ns
    clear_at_ns = mtime_ns + HEARTBEAT_SLACK_NS + ECHO_GUARD_NS
    alive_ns = _heartbeat_mtime_ns(path)
    if alive_ns is not None:
        clear_at_ns = max(clear_at_ns, alive_ns + HEARTBEAT_SLACK_NS + ECHO_GUARD_NS)
    if now_ns < clear_at_ns:
        _count(COMPONENT_RECOVERY_DEFERRED)
        logger.critical(
            "order_token_epoch_state_corrupt_recovery_deferred",
            path=path,
            error=str(cause),
            mtime_ns=mtime_ns,
            alive_ns=alive_ns,
            retry_at_ns=clear_at_ns,
        )
        raise TokenEpochError(
            REFUSAL_NOT_PERSISTED,
            f"epoch state is corrupt and younger than the echo guard: {cause}",
            clear_at_ns,
        )
    aside = _quarantine_path(path, now_ns)
    os.rename(path, aside)
    _count(COMPONENT_QUARANTINED)
    logger.critical(
        "order_token_epoch_state_quarantined",
        path=path,
        quarantined_to=aside,
        error=str(cause),
        age_s=(now_ns - max(mtime_ns, alive_ns or 0)) // 1_000_000_000,
    )
    return -1, []


def _boot_epoch(path: str, now_ns: int) -> tuple[int, bool, bool]:
    """``persist_next_boot`` plus the first heartbeat write: ``(boot_count, window_clear, heartbeat_written)``.

    Runs on the boot path (a thread, never the event loop) so the heartbeat bound exists before the
    first token is issued. A failed write is reported, not raised: the allocator refuses tokens until
    its heartbeat thread manages one.
    """
    boot_count, window_clear = persist_next_boot(path, now_ns)
    if not window_clear:
        return boot_count, window_clear, True
    try:
        touch_heartbeat(path)
    except OSError as exc:
        logger.error("order_token_heartbeat_failed", path=path, error=str(exc))
        return boot_count, window_clear, False
    return boot_count, window_clear, True


def persist_next_boot(path: str, now_ns: int) -> tuple[int, bool]:
    """Durably record one more boot of this state directory.

    Returns ``(boot_count, window_clear)``. ``boot_count`` is 0 for the first boot and grows by
    one per call; the new value is on disk (file and directory fsynced) when this returns.
    ``window_clear`` is False while the boot that shares this epoch's bits is younger than
    ``ECHO_GUARD_NS``.

    An unreadable or corrupt state file is quarantined and replaced by a fresh history when it
    is at least ``ECHO_GUARD_NS`` old (see ``_recover_corrupt_state``).

    Raises:
        TokenEpochError: the state directory or file cannot be created or written, or a corrupt
            file is too young to recover from. Nothing is returned, so no caller can issue a
            token without a stored epoch.
    """
    directory = os.path.dirname(path) or "."
    try:
        os.makedirs(directory, exist_ok=True)
        lock_fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        raise TokenEpochError(REFUSAL_NOT_PERSISTED, f"epoch state directory unusable: {exc}") from exc
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        try:
            last, recent = _read_state(path)
        except _CorruptStateError as exc:
            last, recent = _recover_corrupt_state(path, now_ns, exc)
        boot = last + 1
        window_clear = _window_is_clear(boot, last, recent, now_ns)
        payload = jsonfast.dumps({"v": _SCHEMA_VERSION, "boot": boot, "recent_ns": (recent + [now_ns])[-EPOCH_WINDOW:]})
        tmp_path = path + ".tmp"
        with open(tmp_path, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
        dir_fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
        return boot, window_clear
    except OSError as exc:
        raise TokenEpochError(REFUSAL_NOT_PERSISTED, f"epoch state not written: {exc}") from exc
    finally:
        os.close(lock_fd)


class OrderTokenAllocator:
    """Issues ``custom_field`` tokens from one persisted boot epoch.

    Not thread-safe by design: the order adapter calls it from the event loop only. Two worker
    threads exist and touch nothing the loop reads except one reference each: the heartbeat that
    bounds the last issuance (it sets or clears one Event that ``next_token`` reads), and the retry of a
    boot a corrupt state file deferred. Until ``boot``
    has succeeded every call to ``next_token`` returns None.
    """

    __slots__ = (
        "boot_count",
        "sequence",
        "last_refusal",
        "_prefix",
        "_refusal",
        "_booted",
        "_path",
        "_clock",
        "_retry_at_ns",
        "_retry_thread",
        "_retry_done",
        "_hb_thread",
        "_hb_stop",
        "_hb_failed",
        "__weakref__",
    )

    def __init__(self) -> None:
        self.boot_count = -1
        self.sequence = 0
        self.last_refusal = REFUSAL_NOT_BOOTED
        self._prefix = 0
        self._refusal = REFUSAL_NOT_BOOTED
        self._booted = False
        self._path = ""
        self._clock: Callable[[], int] = timebase.now_ns
        self._retry_at_ns = 0
        self._retry_thread: threading.Thread | None = None
        self._retry_done: tuple[int, bool, bool, TokenEpochError | None] | None = None
        self._hb_thread: threading.Thread | None = None
        self._hb_stop = threading.Event()
        self._hb_failed = threading.Event()

    @property
    def booted(self) -> bool:
        """True once a boot was attempted, whether or not it succeeded."""
        return self._booted

    @property
    def ready(self) -> bool:
        """True when the epoch is persisted and tokens may be issued."""
        return not self._refusal

    @property
    def epoch(self) -> int:
        """The epoch bits in use, or -1 before a successful boot."""
        return self.boot_count % EPOCH_WINDOW if self.boot_count >= 0 else -1

    def boot(self, path: str, now_ns: Callable[[], int] = timebase.now_ns) -> bool:
        """Persist the next boot epoch once; later calls only report the outcome."""
        if self._booted:
            return self.ready
        self._booted = True
        self._path = path
        self._clock = now_ns
        self._retry_at_ns = 0
        try:
            boot_count, window_clear, heartbeat_written = _boot_epoch(path, now_ns())
        except TokenEpochError as exc:
            self._boot_failed(exc)
            return False
        return self._boot_succeeded(boot_count, window_clear, heartbeat_written)

    def close(self) -> None:
        """Stop the heartbeat thread; the heartbeat file then ages like any other bound."""
        self._hb_stop.set()
        self._hb_thread = None

    def join_retry(self, timeout_ms: int = 5_000) -> None:
        """Wait for a pending boot retry to finish; the result is applied by the next ``next_token``."""
        thread = self._retry_thread
        if thread is not None:
            thread.join(timeout_ms / 1000)

    def _boot_failed(self, exc: TokenEpochError) -> None:
        self._refusal = exc.reason
        self.last_refusal = exc.reason
        self._retry_at_ns = exc.retry_at_ns
        logger.error(
            "order_token_epoch_not_persisted",
            reason=exc.reason,
            path=self._path,
            error=str(exc),
            retry_at_ns=exc.retry_at_ns,
        )

    def _boot_succeeded(self, boot_count: int, window_clear: bool, heartbeat_written: bool = True) -> bool:
        self._retry_at_ns = 0
        self.boot_count = boot_count
        self._prefix = (boot_count % EPOCH_WINDOW) << SEQUENCE_BITS
        self.sequence = 0
        if not window_clear:
            self._refusal = REFUSAL_WINDOW_LIVE
            self.last_refusal = REFUSAL_WINDOW_LIVE
            logger.error(
                "order_token_epoch_window_live",
                boot_count=boot_count,
                epoch=self.epoch,
                window=EPOCH_WINDOW,
                guard_s=ECHO_GUARD_NS // 1_000_000_000,
            )
            return False
        self._refusal = ""
        self.last_refusal = ""
        if heartbeat_written:
            self._hb_failed.clear()
        else:
            self._hb_failed.set()
        self._start_heartbeat()
        logger.info(
            "order_token_epoch_booted",
            boot_count=boot_count,
            epoch=self.epoch,
            new_order_capacity=SEQUENCE_CAPACITY - SAFETY_RESERVE,
            safety_reserve=SAFETY_RESERVE,
        )
        return True

    def _start_heartbeat(self) -> None:
        if self._hb_thread is not None and self._hb_thread.is_alive():
            return
        stop = threading.Event()
        thread = threading.Thread(
            target=_heartbeat_loop,
            args=(self._path, stop, HEARTBEAT_INTERVAL_MS, self._hb_failed),
            name="order-token-heartbeat",
            daemon=True,
        )
        self._hb_stop = stop
        self._hb_thread = thread
        weakref.finalize(self, stop.set)
        thread.start()

    def _poll_retry(self) -> None:
        """Apply a finished boot retry, or start one once ``retry_at_ns`` has passed; never blocks on IO."""
        done = self._retry_done
        if done is not None:
            self._retry_done = None
            self._retry_thread = None
            boot_count, window_clear, heartbeat_written, error = done
            if error is not None:
                self._boot_failed(error)
            else:
                self._boot_succeeded(boot_count, window_clear, heartbeat_written)
            return
        if self._retry_thread is None and self._clock() >= self._retry_at_ns:
            thread = threading.Thread(
                target=self._run_retry,
                args=(self._path, self._clock),
                name="order-token-epoch-retry",
                daemon=True,
            )
            self._retry_thread = thread
            thread.start()

    def _run_retry(self, path: str, clock: Callable[[], int]) -> None:
        try:
            boot_count, window_clear, heartbeat_written = _boot_epoch(path, clock())
        except TokenEpochError as exc:
            self._retry_done = (-1, False, True, exc)
        except Exception as exc:
            detail = f"epoch retry failed: {type(exc).__name__}: {exc}"
            self._retry_done = (-1, False, True, TokenEpochError(REFUSAL_NOT_PERSISTED, detail))
        else:
            self._retry_done = (boot_count, window_clear, heartbeat_written, None)

    def next_token(
        self,
        is_taken: Callable[[str], bool],
        max_skips: int = DEFAULT_MAX_SKIPS,
        *,
        safety: bool = False,
    ) -> str | None:
        """The next free token, or None (see ``last_refusal`` for why).

        A boot refused only because a corrupt state file was too young to recover from is
        retried once its ``retry_at_ns`` has passed. The retry runs on a worker thread; until it
        has finished this keeps refusing, and the call that follows its completion applies the result.

        ``safety`` orders may use the reserve above the NEW limit. A candidate for which
        ``is_taken`` is true is skipped and its sequence number consumed; more than
        ``max_skips`` skips in one call return None.
        """
        if self._refusal and self._retry_at_ns:
            self._poll_retry()
        if self._refusal:
            self.last_refusal = self._refusal
            return None
        if self._hb_failed.is_set():
            self.last_refusal = REFUSAL_HEARTBEAT
            return None
        limit = SEQUENCE_CAPACITY if safety else SEQUENCE_CAPACITY - SAFETY_RESERVE
        skips = 0
        while self.sequence < limit:
            token = f"{self._prefix | self.sequence:06X}"
            self.sequence += 1
            if not is_taken(token):
                self.last_refusal = ""
                return token
            skips += 1
            if skips > max_skips:
                self.last_refusal = REFUSAL_BLOCKED
                return None
        self.last_refusal = REFUSAL_EXHAUSTED
        return None
