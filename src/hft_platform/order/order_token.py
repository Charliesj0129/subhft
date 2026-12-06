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
  issued. If it cannot be persisted, or the state file is unreadable, or the 64-boot window is
  still live, no token is issued: NEW and FORCE_FLAT orders are refused for the life of the
  process, CANCEL and AMEND never ask for a token. A restart retries the persist.
* When the sequence reaches the NEW limit, NEW orders are refused and only safety orders draw
  on the reserve. At ``SEQUENCE_CAPACITY`` nothing is issued. The sequence is never reset or
  wrapped inside a boot: only a restart, which takes a new epoch, issues tokens again.
* A candidate already present in ``order_id_map`` is skipped. More than ``max_skips``
  consecutive skipped candidates refuse the order instead of guessing a token.
"""

from __future__ import annotations

import fcntl
import os
from collections.abc import Callable

from structlog import get_logger

from hft_platform.core import timebase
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
DEFAULT_MAX_SKIPS = 16

REFUSAL_NOT_BOOTED = "epoch_not_booted"
REFUSAL_NOT_PERSISTED = "epoch_not_persisted"
REFUSAL_WINDOW_LIVE = "epoch_window_live"
REFUSAL_EXHAUSTED = "sequence_exhausted"
REFUSAL_BLOCKED = "token_space_blocked"

_SCHEMA_VERSION = 1


class TokenEpochError(Exception):
    """The boot epoch could not be read or durably written."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(detail)
        self.reason = reason


def epoch_path_for(order_id_map_path: str) -> str:
    """The epoch state file: a sibling of the ``order_id_map`` checkpoint in the same state dir."""
    return os.path.join(os.path.dirname(order_id_map_path) or ".", EPOCH_FILE_NAME)


def _read_state(path: str) -> tuple[int, list[int]]:
    """Return ``(last_boot_count, recent_boot_ns)``; ``(-1, [])`` when no state file exists."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except FileNotFoundError:
        return -1, []
    except OSError as exc:
        raise TokenEpochError(REFUSAL_NOT_PERSISTED, f"epoch state unreadable: {exc}") from exc
    try:
        obj = jsonfast.loads(raw)
    except ValueError as exc:
        raise TokenEpochError(REFUSAL_NOT_PERSISTED, f"epoch state is not valid JSON: {exc}") from exc
    if not isinstance(obj, dict) or obj.get("v") != _SCHEMA_VERSION:
        raise TokenEpochError(REFUSAL_NOT_PERSISTED, "epoch state has an unknown schema")
    boot = obj.get("boot")
    recent = obj.get("recent_ns")
    if not isinstance(boot, int) or isinstance(boot, bool) or boot < 0:
        raise TokenEpochError(REFUSAL_NOT_PERSISTED, "epoch state boot count is invalid")
    if not isinstance(recent, list) or len(recent) > EPOCH_WINDOW or len(recent) > boot + 1:
        raise TokenEpochError(REFUSAL_NOT_PERSISTED, "epoch state boot history is invalid")
    history: list[int] = []
    for item in recent:
        if not isinstance(item, int) or isinstance(item, bool):
            raise TokenEpochError(REFUSAL_NOT_PERSISTED, "epoch state boot history is invalid")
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


def persist_next_boot(path: str, now_ns: int) -> tuple[int, bool]:
    """Durably record one more boot of this state directory.

    Returns ``(boot_count, window_clear)``. ``boot_count`` is 0 for the first boot and grows by
    one per call; the new value is on disk (file and directory fsynced) when this returns.
    ``window_clear`` is False while the boot that shares this epoch's bits is younger than
    ``ECHO_GUARD_NS``.

    Raises:
        TokenEpochError: the state directory or file cannot be created, read, parsed or
            written. Nothing is returned, so no caller can issue a token without a stored epoch.
    """
    directory = os.path.dirname(path) or "."
    try:
        os.makedirs(directory, exist_ok=True)
        lock_fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o600)
    except OSError as exc:
        raise TokenEpochError(REFUSAL_NOT_PERSISTED, f"epoch state directory unusable: {exc}") from exc
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        last, recent = _read_state(path)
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

    Not thread-safe by design: the order adapter calls it from the event loop only. Until
    ``boot`` has succeeded every call to ``next_token`` returns None.
    """

    __slots__ = ("boot_count", "sequence", "last_refusal", "_prefix", "_refusal", "_booted")

    def __init__(self) -> None:
        self.boot_count = -1
        self.sequence = 0
        self.last_refusal = REFUSAL_NOT_BOOTED
        self._prefix = 0
        self._refusal = REFUSAL_NOT_BOOTED
        self._booted = False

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
        try:
            boot_count, window_clear = persist_next_boot(path, now_ns())
        except TokenEpochError as exc:
            self._refusal = exc.reason
            self.last_refusal = exc.reason
            logger.error("order_token_epoch_not_persisted", reason=exc.reason, path=path, error=str(exc))
            return False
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
        logger.info(
            "order_token_epoch_booted",
            boot_count=boot_count,
            epoch=self.epoch,
            new_order_capacity=SEQUENCE_CAPACITY - SAFETY_RESERVE,
            safety_reserve=SAFETY_RESERVE,
        )
        return True

    def next_token(
        self,
        is_taken: Callable[[str], bool],
        max_skips: int = DEFAULT_MAX_SKIPS,
        *,
        safety: bool = False,
    ) -> str | None:
        """The next free token, or None (see ``last_refusal`` for why).

        ``safety`` orders may use the reserve above the NEW limit. A candidate for which
        ``is_taken`` is true is skipped and its sequence number consumed; more than
        ``max_skips`` skips in one call return None.
        """
        if self._refusal:
            self.last_refusal = self._refusal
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
