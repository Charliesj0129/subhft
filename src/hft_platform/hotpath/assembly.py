"""Hot-path assembly: the boot switch and the lifecycle of the compiled R47 path.

The switch is hotpath.mode, read from config/live/hotpath.yaml (key mode, default off when the file or
the key is absent); a non-empty HFT_HOTPATH_MODE overrides it. Any other value raises at boot.

off
    Builds nothing. No engine, consumer, journal, thread or resolver hook is created and the compiled
    modules are not imported, so the service graph is the one the platform had before this switch.

shadow
    Builds HotPathEngine, CommandConsumer.from_engine and HotpathJournal once the R47 strategy has a
    resolved contract. The consumer's dispatcher counts and drops every command: it holds no broker
    client and no adapter, so nothing it does can reach the broker. An R47 configuration the kernel does
    not implement (UnsupportedConfigError) falls back to off at boot: logged as hotpath_shadow_fallback_off
    and counted on startup_warnings_total{component="hotpath"}.

enforce
    Refuses to boot unless HFT_PENDING_LEDGER=enforce, HFT_ORDER_MODE=live and the live registry is
    exactly loop r47_tmf_v1 running the single strategy R47_MAKER_TMF; an unsupported R47 configuration
    also refuses boot. Kernel decisions replace the Python R47 intents. The event-loop dispatcher
    checks the arm generation, reserves SharedAdmission exposure and calls OrderAdapter. Python R47
    remains the per-event comparison reference. A mismatch disarms synchronously and escalates through
    AutoRecoveryCoordinator; cancellation and reconciliation precede a complete stopped-kernel reseed,
    fresh control publication and the configured number of agreeing decisions before rearming.

Lifecycle. The R47 strategy binds its month contract only after broker login (family resolution,
TMFR1 -> month code), so the engine is built lazily. A resolver hook records the R47 symbol set and wakes
the assembly thread; that thread tears the stack down and rebuilds it whenever the set changes (a roll),
so engine construction, numba warm-up and clock calibration never run on the event loop or a broker
callback thread. The thread also re-anchors the kernel clock every REANCHOR_PERIOD_S.
R47 parameters come from the live registry entry R47_MAKER_TMF and are validated by engine.r47_config;
price scales come from the platform's price scale provider and must equal the kernel's x10000 scale.

The default inline drive drains at most 256 quote events and feedback records on the SDK thread and while idle
every millisecond on the sleeping assembly thread. It starts no kernel thread; its consumer polls
without a spin window. The thread drive retains the pinned kernel thread. Both serialize callbacks
with roll and stop.

Shadow drive. In shadow mode the kernel decision is only compared, never sent, so by default (shadow_drive: loop)
the kernel is driven from the event loop instead of the quote tap. Books and ticks reach the kernel ring through
OrderedIngress in loop order, interleaved with the Python feedback that follows them, and the loop drains the kernel
when the matching LOBStatsEvent reaches R47, with the kernel clock set to the loop's clock at that moment. Both sides
therefore decide on the same book, the same feedback and the same time, and the lockstep compares logic only. Fills
and terminal statuses are queued when the runner delivers them to R47, not when the router applies them: the bus may
still hold older stats events that Python decides first. When the runner discards a market event as stale, comparison
pauses and the kernel is reseeded from R47 at the next book that is delivered. The cost is that shadow no longer
measures tap-to-decision latency; shadow_drive: tap restores the tap-time drive. Enforce always drives from the tap.

Start order: journal (once per process) -> optional kernel thread -> consumer. Stop order: kernel disarmed, consumer
stopped (published NEWs aborted as never sent), kernel stopped, rows published in between aborted, and
only in stop() the journal closed. kernel_cpu and consumer_cpu are applied inside their own threads.
"""

from __future__ import annotations

import asyncio
import functools
import os
import stat
import struct
import threading
import time
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import structlog
import yaml

from hft_platform.core import timebase
from hft_platform.ipc import SHM_ROOT

logger = structlog.get_logger(__name__)

MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_ENFORCE = "enforce"
MODES = (MODE_OFF, MODE_SHADOW, MODE_ENFORCE)
ENV_MODE = "HFT_HOTPATH_MODE"
DEFAULT_CONFIG_PATH = "config/live/hotpath.yaml"
DEFAULT_STRATEGIES_PATH = "config/live/strategies.yaml"
DEFAULT_RING_DIR = os.fspath(SHM_ROOT / "hft_hotpath")
DEFAULT_SEGMENT_DIR = ".state/hotpath_journal"
LIVE_LOOP_ID = "r47_tmf_v1"
R47_STRATEGY_ID = "R47_MAKER_TMF"
KERNEL_PRICE_SCALE = 10_000
METRIC_COMPONENT = "hotpath"
REANCHOR_PERIOD_S = 0.01
FEEDBACK_PERIOD_S = 0.001
INLINE_BATCH = 256
STOP_TIMEOUT_S = 5.0
SHADOW_RESEED_WINDOW_S = 5.0
SHADOW_DRIVE_LOOP = "loop"
SHADOW_DRIVE_TAP = "tap"
SHADOW_DRIVES = (SHADOW_DRIVE_LOOP, SHADOW_DRIVE_TAP)
THREAD_NAME = "hotpath-assembly"
_CONFIG_KEYS = frozenset(
    {
        "mode",
        "drive",
        "kernel_cpu",
        "consumer_cpu",
        "journal_ring_dir",
        "journal_segment_dir",
        "engine_name",
        "lockstep_rearm_n",
        "shadow_drive",
    }
)


class HotpathConfigError(ValueError):
    """config/live/hotpath.yaml or HFT_HOTPATH_MODE holds a value the switch does not accept."""


class HotpathBootRefused(RuntimeError):
    """hotpath.mode=enforce and a precondition does not hold: the platform must not start."""


class HotpathShutdownError(RuntimeError):
    """A hot-path thread did not stop, or a component failed to close."""


@dataclass(frozen=True, slots=True)
class HotpathConfig:
    mode: str = MODE_OFF
    drive: str = "inline"
    engine_name: str = LIVE_LOOP_ID
    kernel_cpu: int | None = None
    consumer_cpu: int | None = None
    journal_ring_dir: str = DEFAULT_RING_DIR
    journal_segment_dir: str = DEFAULT_SEGMENT_DIR
    lockstep_rearm_n: int = 100
    shadow_drive: str = SHADOW_DRIVE_LOOP

    def __post_init__(self) -> None:
        _engine_name(self.engine_name)
        if self.drive not in ("inline", "thread"):
            raise HotpathConfigError(f"hotpath drive must be inline or thread, got {self.drive!r}")
        if self.shadow_drive not in SHADOW_DRIVES:
            raise HotpathConfigError(f"hotpath shadow_drive must be one of {SHADOW_DRIVES}, got {self.shadow_drive!r}")


def _engine_name(raw: Any) -> str:
    if (
        not isinstance(raw, str)
        or not raw
        or len(raw) > 64
        or not raw.isascii()
        or not raw[0].isalnum()
        or any(not (char.isalnum() or char in "_-") for char in raw)
    ):
        raise HotpathConfigError(
            "engine_name must be 1-64 ASCII letters, digits, underscores or hyphens, starting alphanumeric"
        )
    return raw


def parse_mode(raw: Any) -> str:
    if not isinstance(raw, str):
        raise HotpathConfigError(f"hotpath mode must be a quoted string in {MODES}, got {raw!r}")
    mode = raw.strip().lower()
    if mode not in MODES:
        raise HotpathConfigError(f"hotpath mode must be one of {MODES}, got {raw!r}")
    return mode


def _cpu(raw: Any, key: str) -> int | None:
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise HotpathConfigError(f"{key} must be a non-negative int or null, got {raw!r}")
    return raw


def _path(raw: Any, key: str, default: str) -> str:
    if raw is None:
        return default
    if not isinstance(raw, str) or not raw.strip():
        raise HotpathConfigError(f"{key} must be a non-empty path, got {raw!r}")
    return raw


def load_hotpath_config(
    path: str | os.PathLike[str] = DEFAULT_CONFIG_PATH, env: Mapping[str, str] | None = None
) -> HotpathConfig:
    """Read the switch; a missing file means off. HFT_HOTPATH_MODE, when non-empty, overrides mode."""
    env = os.environ if env is None else env
    data: dict[str, Any] = {}
    if os.path.exists(path):
        with open(path, encoding="utf-8") as fh:
            loaded = yaml.safe_load(fh)
        if loaded is not None and not isinstance(loaded, Mapping):
            raise HotpathConfigError(f"{os.fspath(path)} must hold a mapping")
        data = dict(loaded or {})
    unknown = sorted(set(data) - _CONFIG_KEYS)
    if unknown:
        raise HotpathConfigError(f"unknown hotpath config keys: {unknown}")
    mode = parse_mode(data.get("mode", MODE_OFF))
    override = env.get(ENV_MODE)
    if override is not None and override.strip():
        mode = parse_mode(override)
    drive = data.get("drive", "inline")
    if drive not in ("inline", "thread"):
        raise HotpathConfigError(f"hotpath drive must be inline or thread, got {drive!r}")
    rearm_n = data.get("lockstep_rearm_n", 100)
    if type(rearm_n) is not int or rearm_n < 1:
        raise HotpathConfigError("lockstep_rearm_n must be a positive int")
    shadow_drive = data.get("shadow_drive", SHADOW_DRIVE_LOOP)
    if shadow_drive not in SHADOW_DRIVES:
        raise HotpathConfigError(f"hotpath shadow_drive must be one of {SHADOW_DRIVES}, got {shadow_drive!r}")
    return HotpathConfig(
        mode=mode,
        drive=drive,
        engine_name=_engine_name(data.get("engine_name", LIVE_LOOP_ID)),
        kernel_cpu=_cpu(data.get("kernel_cpu"), "kernel_cpu"),
        consumer_cpu=_cpu(data.get("consumer_cpu"), "consumer_cpu"),
        journal_ring_dir=_path(data.get("journal_ring_dir"), "journal_ring_dir", DEFAULT_RING_DIR),
        journal_segment_dir=_path(data.get("journal_segment_dir"), "journal_segment_dir", DEFAULT_SEGMENT_DIR),
        lockstep_rearm_n=rearm_n,
        shadow_drive=shadow_drive,
    )


def check_enforce_guards(
    settings: Mapping[str, Any] | None,
    strategy_ids: Sequence[str],
    env: Mapping[str, str] | None = None,
    order_client: Any = None,
) -> None:
    """Raise HotpathBootRefused unless the ledger enforces, orders may go out and the registry is r47_tmf_v1.

    Orders may go out with HFT_ORDER_MODE=live, or with HFT_ORDER_MODE=sim when HFT_MODE=sim and the order
    client reports the simulation session; a missing or unknown session is refused. Sim enforce exercises
    the kernel's dispatch against Shioaji's simulation server and nothing else.
    """
    from hft_platform.risk.admission import MODE_ENFORCE as LEDGER_ENFORCE
    from hft_platform.risk.admission import PENDING_LEDGER_ENV, pending_ledger_mode

    env = os.environ if env is None else env
    problems: list[str] = []
    try:
        ledger = pending_ledger_mode(env.get(PENDING_LEDGER_ENV, ""))
    except ValueError as exc:
        ledger = f"invalid ({exc})"
    if ledger != LEDGER_ENFORCE:
        problems.append(f"HFT_PENDING_LEDGER must be enforce, got {ledger!r}")
    order_mode = str(env.get("HFT_ORDER_MODE", "")).strip().lower()
    if order_mode == "sim":
        hft_mode = str(env.get("HFT_MODE", "")).strip().lower()
        if hft_mode != "sim":
            problems.append(f"HFT_ORDER_MODE=sim enforce needs HFT_MODE=sim (simulation server), got {hft_mode!r}")
        session = str(getattr(order_client, "mode", "") or "").strip().lower()
        if session != "simulation":
            problems.append(
                f"HFT_ORDER_MODE=sim enforce needs an order client on the simulation session, got {session!r}"
            )
    elif order_mode != "live":
        problems.append(f"HFT_ORDER_MODE must be live or sim, got {order_mode!r}")
    loop_id = (settings or {}).get("loop_id")
    if loop_id != LIVE_LOOP_ID:
        problems.append(f"loop_id must be {LIVE_LOOP_ID}, got {loop_id!r}")
    ids = list(strategy_ids)
    if ids != [R47_STRATEGY_ID]:
        problems.append(f"live registry must be exactly [{R47_STRATEGY_ID}], got {ids}")
    if problems:
        logger.critical("hotpath_enforce_refused", problems=problems)
        raise HotpathBootRefused("hotpath.mode=enforce refused: " + "; ".join(problems))


def r47_registry_params(path: str | os.PathLike[str] = DEFAULT_STRATEGIES_PATH) -> dict[str, Any]:
    """The params of the single enabled live registry entry R47_MAKER_TMF; UnsupportedConfigError otherwise."""
    from hft_platform.hotpath.engine import UnsupportedConfigError
    from hft_platform.strategy.registry import StrategyRegistry

    entries = [c for c in StrategyRegistry(os.fspath(path)).configs if c.strategy_id == R47_STRATEGY_ID and c.enabled]
    if len(entries) != 1:
        raise UnsupportedConfigError(f"expected one enabled {R47_STRATEGY_ID} entry in {os.fspath(path)}")
    return dict(entries[0].params or {})


def count_fallback(reason: str) -> None:
    try:
        from hft_platform.observability.metrics import MetricsRegistry

        MetricsRegistry.get().startup_warnings_total.labels(component=METRIC_COMPONENT).inc()
    except Exception as exc:
        logger.warning("hotpath_fallback_metric_failed", error=repr(exc), reason=reason)


class CountingSink:
    """Counts calls and drops the argument; on_abort and on_other while nothing downstream exists."""

    __slots__ = ("count",)

    def __init__(self) -> None:
        self.count = 0

    def __call__(self, *_args: Any) -> None:
        self.count += 1


class ShadowDispatcher:
    """Lazy broker-free shadow stamp dispatcher; off mode imports no compiled code."""

    __slots__ = ("_delegate",)

    def __init__(self) -> None:
        from hft_platform.order.kernel_dispatch import ShadowStampDispatcher

        self._delegate = ShadowStampDispatcher()

    @property
    def commands(self) -> int:
        return self._delegate.commands

    def dispatch_row(self, cmd: Any, row: Any) -> None:
        self._delegate.dispatch_row(cmd, row)

    def __call__(self, cmd: Any) -> None:
        self._delegate(cmd)


class RefusingDispatcher:
    """Enforce before broker dispatch exists: every NEW is refused as provably not sent."""

    __slots__ = ("refused",)

    def __init__(self) -> None:
        self.refused = 0

    def __call__(self, _cmd: Any) -> None:
        from hft_platform.order.command_consumer import DispatchNotSent

        self.refused += 1
        raise DispatchNotSent("hotpath enforce dispatch is not wired yet")


def _passthrough(fields: Sequence[int]) -> Sequence[int]:
    return fields


@dataclass(slots=True)
class HotpathStack:
    symbols: tuple[str, ...]
    engine: Any
    consumer: Any
    dispatcher: Any
    aborts: CountingSink
    others: CountingSink
    publisher: Any = None
    ingress: Any = None
    comparator: Any = None
    packer: Any = None


def cleanup_stale_journal_rings(directory: str, name: str, epoch: int) -> int:
    """Remove owned, validated older journal rings of this engine; never follow symlinks."""
    from hft_platform.hotpath.journal import HEADER_WORDS, REC_BYTES, RING_MAGIC, VERSION

    _engine_name(name)
    if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 1:
        raise HotpathConfigError("journal epoch must be a positive integer")
    removed = 0
    prefix = f"hft-hotpath-journal-{name}-e"
    directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        with os.scandir(directory_fd) as entries:
            for entry in entries:
                filename = entry.name
                if not filename.startswith(prefix) or not filename.endswith(".ring"):
                    continue
                digits = filename[len(prefix) : -5]
                if not digits or not digits.isascii() or not digits.isdecimal():
                    continue
                old_epoch = int(digits)
                if old_epoch < 1 or digits != f"{old_epoch:06d}" or old_epoch >= epoch:
                    continue
                info = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
                    continue
                try:
                    fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=directory_fd)
                except OSError as exc:
                    logger.warning("hotpath_journal_cleanup_open_refused", name=filename, error=repr(exc))
                    continue
                try:
                    opened = os.fstat(fd)
                    header = os.read(fd, 32)
                    if len(header) != 32:
                        continue
                    magic, version, capacity, stored_epoch = struct.unpack("<4q", header)
                    if (
                        magic != RING_MAGIC
                        or version != VERSION
                        or stored_epoch != old_epoch
                        or capacity <= 0
                        or capacity & (capacity - 1)
                        or opened.st_size != HEADER_WORDS * 8 + capacity * REC_BYTES
                        or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)
                    ):
                        continue
                    current = os.stat(filename, dir_fd=directory_fd, follow_symlinks=False)
                    if (current.st_dev, current.st_ino) != (opened.st_dev, opened.st_ino):
                        continue
                    os.unlink(filename, dir_fd=directory_fd)
                    removed += 1
                finally:
                    os.close(fd)
    finally:
        os.close(directory_fd)
    return removed


_last_id_base = 0


def kernel_id_base(now_ns: int) -> int:
    """First id of one engine build, so ids of an earlier build are never used again.

    An id names an order (``strategy_id:intent_id``) and its idempotency key. A build gets 2**20 ids for every
    second since the build before it, and every id stays below 2**53 and above the platform exits' range. A
    build in the same second as the one before, or after the clock stepped back, takes the next free range.
    """
    global _last_id_base
    _last_id_base = max((1 << 48) + ((now_ns // 1_000_000_000) << 20), _last_id_base + (1 << 20))
    return _last_id_base


def _default_engine(symbols: Sequence[str], scales: Sequence[int], params: Mapping[str, Any]) -> Any:
    from hft_platform.hotpath.engine import HotPathEngine

    base = kernel_id_base(timebase.now_ns())
    return HotPathEngine(symbols, scales, params, intent_id_base=base, cmd_id_base=base)


def _default_consumer(engine: Any, **kwargs: Any) -> Any:
    from hft_platform.order.command_consumer import CommandConsumer

    if getattr(engine, "decisions", None) is not None:
        return CommandConsumer(
            engine.cmds,
            engine.ctl,
            engine.clk,
            push_feedback=None,
            tsc_hz=int(1_000_000_000 / engine.ns_per_tick) if engine.ns_per_tick > 0 else None,
            **kwargs,
        )
    return CommandConsumer.from_engine(engine, **kwargs)


def _default_journal(ring_path: str, segment_dir: str, epoch: int) -> Any:
    from hft_platform.hotpath.journal import HotpathJournal

    return HotpathJournal(ring_path, segment_dir, epoch=epoch)


def _disarm(engine: Any) -> None:
    from hft_platform.hotpath.control import disarm_trading

    disarm_trading(engine.ctl)


def _shadow_guarded(neutral: Any = None) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Make a legacy-facing hook total in shadow: a failure is counted, logged and disarms; enforce propagates."""

    def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(fn)
        def wrapper(self: Any, *args: Any, **kwargs: Any) -> Any:
            if self.mode != MODE_SHADOW:
                return fn(self, *args, **kwargs)
            try:
                return fn(self, *args, **kwargs)
            except Exception:
                self.shadow_hook_errors += 1
                logger.exception("hotpath_shadow_hook_failed", hook=fn.__name__)
                self._mismatch("shadow_hook_error")
                return neutral

        return wrapper

    return decorate


class HotpathAssembly:
    """Owns the hot-path stack of one process: lazy build on symbol binding, rebuild on rebind, ordered stop.

    Runtime bindings give enforce its adapter and shared admission. Shadow always uses a dropping dispatcher.
    """

    def __init__(
        self,
        config: HotpathConfig,
        *,
        strategy: Any,
        r47_params: Mapping[str, Any],
        family_resolver: Any,
        price_scale: Callable[[str], int],
        order_client: Any = None,
        engine_factory: Callable[..., Any] | None = None,
        consumer_factory: Callable[..., Any] | None = None,
        journal_factory: Callable[..., Any] | None = None,
        epoch_source: Callable[[], int] | None = None,
    ) -> None:
        if config.mode not in (MODE_SHADOW, MODE_ENFORCE):
            raise HotpathConfigError(f"HotpathAssembly needs shadow or enforce, got {config.mode!r}")
        self.config = config
        self.mode = config.mode
        self.loop_driven = config.mode == MODE_SHADOW and config.shadow_drive == SHADOW_DRIVE_LOOP
        self.strategy = strategy
        self.strategy_id = str(getattr(strategy, "strategy_id", R47_STRATEGY_ID))
        self.r47_params = dict(r47_params)
        self._resolver = family_resolver
        self._price_scale = price_scale
        self.order_client = order_client
        self._engine_factory = engine_factory or _default_engine
        self._consumer_factory = consumer_factory or _default_consumer
        self._journal_factory = journal_factory or _default_journal
        self._epoch_source = epoch_source or timebase.now_ns
        self._lock = threading.Lock()
        self._reconcile_lock = threading.Lock()
        self._ingress_lock = threading.Lock()
        self.ingress_errors = 0
        self.lockstep_untapped = 0
        self.terminals_unconfirmed = 0
        self._unconfirmed_shapes: set[tuple[Any, Any]] = set()
        from hft_platform.hotpath.ingest import extract_quote_payload, quote_symbol

        self._extract_payload = extract_quote_payload
        self._quote_symbol = quote_symbol
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._desired: tuple[str, ...] = ()
        self._requested = 0
        self._applied = 0
        self.stack: HotpathStack | None = None
        self.journal: Any = None
        self._journal_epoch: int | None = None
        self.builds = 0
        self.teardowns = 0
        self.build_failures = 0
        self.reanchor_errors = 0
        self.risk_engine: Any = None
        self.position_store: Any = None
        self.order_adapter: Any = None
        self._control_lock = threading.RLock()
        self._seeding = False
        self._seeded_generation = -1
        self._dispatch_tasks: set[Any] = set()
        self._dispatch_slots = threading.BoundedSemaphore(10_000)
        self._cancel_targets: dict[tuple[str, int], Any] = {}
        self.recovery: Any = None
        self._loop: Any = None
        self._mismatch_pending = False
        self.arming_lock = threading.RLock()
        self.arm_generation = 0
        self._reseed_scheduled = False
        self._terminal_seen: dict[str, None] = {}
        self._fills_applied: dict[str, int] = {}
        self._terminals_pending: dict[str, tuple[Any, int]] = {}
        self.shadow_reseeds = 0
        self.shadow_reseed_failures = 0
        self.shadow_hook_errors = 0
        self._last_shadow_reseed: float | None = None
        self._shadow_task: Any = None
        self._awaiting_book = False
        self.shadow_stale_resyncs = 0
        self._shadow_clock: Callable[[], float] = time.monotonic
        self._close_feed: Any = None

    def bind_runtime(self, risk_engine: Any, position_store: Any, order_adapter: Any = None) -> None:
        self.risk_engine = risk_engine
        self.position_store = position_store
        self.order_adapter = order_adapter

    def bind_recovery(self, recovery: Any) -> None:
        self.recovery = recovery

    def policy_blocked(self, strategy: Any) -> None:
        if self.mode == MODE_ENFORCE and strategy is self.strategy:
            self._mismatch("python_strategy_policy_blocked")

    def disarm(self) -> None:
        with self.arming_lock:
            self.arm_generation += 1
            stack = self.stack
            if stack is not None:
                _disarm(stack.engine)

    def arm_state(self) -> tuple[Any, bool, bool, int] | None:
        stack = self.stack
        if stack is None or stack.publisher is None:
            return None
        from hft_platform.hotpath.risk import K_PUBLISH_MAX_AGE, K_PUBLISH_MONO

        fresh = (
            0 <= time.monotonic_ns() - int(stack.engine.ctl[K_PUBLISH_MONO]) <= int(stack.engine.ctl[K_PUBLISH_MAX_AGE])
        )
        drained = stack.engine.events.depth() == 0 and stack.engine.feedback.depth() == 0
        return (
            stack.engine.ctl,
            fresh,
            stack.comparator.ready and not self._mismatch_pending and drained,
            self.arm_generation,
        )

    def _mismatch(self, reason: str) -> None:
        with self.arming_lock:
            self.disarm()
            self.arm_generation += 1
            already_pending = self._mismatch_pending
            self._mismatch_pending = True
        loop = self._loop
        if loop is not None and not already_pending:
            loop.call_soon_threadsafe(self._recover_mismatch, reason)

    def _recover_mismatch(self, reason: str) -> None:
        self._reseed_scheduled = False
        if self._stop.is_set():
            return
        if self.mode == MODE_SHADOW:
            self._schedule_shadow_reseed(reason)
            return
        if self.recovery is not None:
            self.recovery.escalate("hotpath_lockstep:" + reason)

    def _schedule_shadow_reseed(self, reason: str) -> None:
        """Reseed the shadow kernel locally, at most once per window; a refused window stays pending for reanchor."""
        if self._shadow_task is not None and not self._shadow_task.done():
            return
        now = self._shadow_clock()
        if self._last_shadow_reseed is not None and now - self._last_shadow_reseed < SHADOW_RESEED_WINDOW_S:
            return
        loop = self._loop
        if loop is None:
            return
        self._last_shadow_reseed = now
        self.shadow_reseeds += 1
        logger.warning("hotpath_shadow_reseed", reason=reason, reseeds=self.shadow_reseeds)
        self._shadow_task = loop.create_task(self._run_shadow_reseed(reason))

    async def _run_shadow_reseed(self, reason: str) -> None:
        try:
            ok = await self.prepare_recovery()
        except Exception:
            logger.exception("hotpath_shadow_reseed_error", reason=reason)
            ok = False
        if not ok:
            self.shadow_reseed_failures += 1
            logger.warning("hotpath_shadow_reseed_failed", reason=reason, failures=self.shadow_reseed_failures)

    async def prepare_recovery(self) -> bool:
        stack = self.stack
        if stack is None or stack.ingress is None or self.position_store is None:
            return False
        if self._seeded_generation == self.arm_generation and not self._mismatch_pending:
            return True
        self._seeding = True
        try:
            await asyncio.to_thread(stack.engine.stop)
            if stack.consumer is not None:
                await asyncio.to_thread(stack.consumer.stop, abort_pending=False)
                stack.consumer.abort_remaining()
            await asyncio.sleep(0)
            if self._dispatch_tasks:
                await asyncio.gather(*tuple(self._dispatch_tasks), return_exceptions=True)
            if self._stop.is_set() or stack is not self.stack:
                return False
            from hft_platform.hotpath.risk import K_LAST_NEW_CMD

            if self._close_feed is not None:
                self._close_feed.settle_through(int(stack.engine.ctl[K_LAST_NEW_CMD]))
            from hft_platform.hotpath.control import reset_fault
            from hft_platform.hotpath.ring import HEAD, TAIL
            from hft_platform.hotpath.snapshot import seed_strategy

            with self._ingress_lock, self._control_lock:
                for ring in (stack.engine.events, stack.engine.feedback, stack.engine.decisions):
                    if ring is not None:
                        ring.cursors[TAIL] = ring.cursors[HEAD]
                stack.comparator.reset()
                seed_strategy(stack.engine, self.strategy, self.position_store, stack.ingress)
                reset_fault(stack.engine.ctl, stack.engine.state["g"])
                stack.publisher.publish()
                if self.config.drive == "thread" and not self.loop_driven:
                    stack.engine.start(cpu=self.config.kernel_cpu)
                if stack.consumer is not None:
                    stack.consumer.start()
                self._seeded_generation = self.arm_generation
                self._mismatch_pending = False
            return True
        finally:
            self._seeding = False

    def _feedback(self, kind: int, symbol: str, **values: int) -> bool:
        stack = self.stack
        if self._seeding or self._awaiting_book:
            return True
        if stack is None or stack.ingress is None:
            return False
        if symbol not in stack.engine.symbol_ids:
            return False
        if not stack.ingress.feedback(kind, symbol, **values):
            self._mismatch("feedback_ring_full")
            return False
        return True

    def reseed(self) -> bool:
        from hft_platform.hotpath import layout as L

        stack = self.stack
        if stack is None:
            return False
        if stack.ingress is None or self.position_store is None:
            return False
        ring = stack.engine.feedback
        if ring.capacity - ring.depth() < len(stack.symbols) * 7:
            return False
        st = self.strategy
        for symbol in stack.symbols:
            net = int(self.position_store.net_qty_for_symbol(symbol, self.strategy_id))
            self._feedback(L.FBK_CTX_POS, symbol, v0=net)
            self._feedback(L.FBK_NET_POS, symbol, v0=net)
            self._feedback(L.FBK_R47_POSITION, symbol, v0=int(st._local_pos.get(symbol, net)))
            self._feedback(
                L.FBK_R47_PENDING,
                symbol,
                v0=int(st._pending_buy.get(symbol, 0)),
                v1=int(st._pending_sell.get(symbol, 0)),
            )
            self._feedback(
                L.FBK_R47_QUOTES,
                symbol,
                v0=int(st._last_bid.get(symbol, 0) or 0),
                v1=int(st._last_ask.get(symbol, 0) or 0),
            )
            self._feedback(L.FBK_R47_CLOCK, symbol, v0=int(st._last_quote_ns.get(symbol, 0)))
            self._tracked(symbol)
        return True

    def _tracked(self, symbol: str) -> None:
        from hft_platform.hotpath.layout import FBK_TRACKED

        st = self.strategy
        buy = bool(st._inflight_buy_oids.get(symbol)) or bool(st._active_buy_oid.get(symbol))
        sell = bool(st._inflight_sell_oids.get(symbol)) or bool(st._active_sell_oid.get(symbol))
        self._feedback(FBK_TRACKED, symbol, v0=int(buy), v1=int(sell))

    @_shadow_guarded()
    def before_event(self, event: Any, eligible: bool = True, track_gate: Any = None) -> Any:
        from hft_platform.events import BidAskEvent, LOBStatsEvent, TickEvent

        self._loop = asyncio.get_running_loop()
        if self._mismatch_pending and not self._seeding:
            self._recover_mismatch("pending_reseed")
        stack = self.stack
        if stack is None or stack.ingress is None:
            return None
        if self.mode == MODE_ENFORCE and not eligible:
            self.policy_blocked(self.strategy)
            return None
        if self.loop_driven and eligible:
            self._execution_delivered(event)
        if isinstance(event, (BidAskEvent, TickEvent)) and event.symbol in stack.engine.symbol_ids:
            if self._awaiting_book and not self._seeding and isinstance(event, BidAskEvent):
                self._resync_at_book(stack)
            if self.mode == MODE_ENFORCE and track_gate is not None:
                phase = track_gate.get_phase(event.symbol)
                if getattr(phase, "name", "") != "OPEN":
                    self.policy_blocked(self.strategy)
            publish = stack.packer is None and not self._seeding and not self._awaiting_book
            if not stack.ingress.market(event, publish=publish):
                self._mismatch("event_ring_full_or_invalid")
        if isinstance(event, LOBStatsEvent):
            symbol = event.symbol
            if stack.packer is None and symbol in stack.engine.symbol_ids:
                self._drain_on_loop(stack, event)
            sells = set(self.strategy._inflight_sell_oids.get(symbol, ()))
            oid = self.strategy._active_sell_oid.get(symbol)
            if oid:
                sells.add(oid)
            return sells
        return None

    def _execution_delivered(self, event: Any) -> None:
        """Queue the fill or terminal the runner is about to hand to R47, with the effect R47 gives it.

        Runs before R47 handles the event, because R47 records the fill's dedup key and consumes the
        TTL-released key while handling it. Like R47, it releases the slot on a cancel whatever fills are
        still due, and does nothing for a FILLED status.
        """
        from hft_platform.contracts.execution import FillEvent, OrderEvent, OrderStatus, is_order_terminal
        from hft_platform.hotpath import layout as L
        from hft_platform.strategies.r47_maker import _fill_dedup_key

        if not isinstance(event, (FillEvent, OrderEvent)) or event.strategy_id != self.strategy_id:
            return
        if isinstance(event, FillEvent):
            if event.fill_id and _fill_dedup_key(event) in self.strategy._seen_fill_ids:
                return
            self._feedback(L.FBK_FILL, event.symbol, side=int(event.side), qty=int(event.qty))
            net = int(self.position_store.net_qty_for_symbol(event.symbol, self.strategy_id))
            self._feedback(L.FBK_NET_POS, event.symbol, v0=net)
        elif is_order_terminal(event) and event.status in (OrderStatus.CANCELLED, OrderStatus.FAILED):
            self._terminal_feedback(event)

    def _terminal_feedback(self, event: Any) -> None:
        from hft_platform.hotpath import layout as L

        coid = str(getattr(event, "client_order_id", "") or "")
        skip = coid in self.strategy._ttl_released_keys
        self._feedback(
            L.FBK_TERMINAL,
            event.symbol,
            side=int(event.side),
            remaining=max(0, int(event.remaining_qty)),
            flags=L.FBF_SKIP_DECREMENT if skip else 0,
        )

    @_shadow_guarded()
    def on_event_skipped(self, event: Any) -> None:
        """The runner discarded an event as stale, so R47 never sees it; pause the loop-driven comparison.

        A kernel decision on that book would have no Python partner and would move kernel state R47 did not
        move. The tap-driven kernel has already decided by now, so enforce and tap shadow are unchanged.
        """
        from hft_platform.events import BidAskEvent, FeatureUpdateEvent, LOBStatsEvent, TickEvent

        stack = self.stack
        if not self.loop_driven or self._awaiting_book or stack is None or stack.ingress is None:
            return
        if not isinstance(event, (BidAskEvent, TickEvent, LOBStatsEvent, FeatureUpdateEvent)):
            return
        if event.symbol in stack.engine.symbol_ids:
            self._awaiting_book = True

    def _resync_at_book(self, stack: Any) -> None:
        """Drop the rows queued before the skip and restart the kernel from R47's state, before this book."""
        from hft_platform.hotpath.ring import HEAD, TAIL
        from hft_platform.hotpath.snapshot import seed_strategy

        with self._ingress_lock, self._control_lock:
            if self._stop.is_set() or stack is not self.stack:
                return
            stack.comparator.consume(stack.engine.take_decisions())
            for ring in (stack.engine.events, stack.engine.feedback):
                ring.cursors[TAIL] = ring.cursors[HEAD]
            seed_strategy(stack.engine, self.strategy, self.position_store, stack.ingress)
            self._awaiting_book = False
        self.shadow_stale_resyncs += 1
        if self.shadow_stale_resyncs % 100 == 1:
            logger.warning("hotpath_shadow_stale_resync", total=self.shadow_stale_resyncs)

    def _drain_on_loop(self, stack: Any, event: Any) -> None:
        """Run the loop-driven kernel over every queued row at the loop's clock, right before R47 decides.

        The kernel's quote cooldown reads the wall time taken here, and R47 is handed that same reading for
        this stats event. Python otherwise reads the clock again once its handler reaches the quote, so a
        stats event arriving within that handler's run time of the cooldown's end would quote on one side
        only. R47 uses the reading only while it decides this very event object, so a missed hand-off can
        never leave it on a stale clock.
        """
        if self._seeding or self._awaiting_book:
            return
        with self._ingress_lock:
            if self._stop.is_set() or stack is not self.stack:
                return
            wall_ns = timebase.now_ns()
            stack.engine.set_clock(wall_ns, timebase.monotonic_ns())
            stack.engine.drain()
            self.strategy._decision_clock = (event, wall_ns)

    @_shadow_guarded()
    def on_strategy_skipped(self, strategy: Any) -> None:
        self.policy_blocked(strategy)

    def _lockstep_key(self, stack: Any, event: Any) -> int | None:
        """Return the sequence the kernel keys this event's R47 decision by, None when the kernel never saw it.

        With a packer the kernel keys by the tap sequence, and 0 means the tap refused the quote. Without a
        packer, the ordered ingress writes the normalizer sequence into the row.
        """
        if stack.packer is None:
            return int(event.normalizer_seq)
        tap_seq = int(event.tap_seq)
        return tap_seq if tap_seq > 0 else None

    def _intent_decisions(
        self, intents: Any, before: Any
    ) -> tuple[list[tuple[int, int, int, int]], dict[int, list[str]]]:
        """Map one strategy's intents to R47 decision tuples and the cancel targets per side."""
        from hft_platform.contracts.strategy import IntentType
        from hft_platform.hotpath import r47

        decisions: list[tuple[int, int, int, int]] = []
        cancel_targets: dict[int, list[str]] = {}
        for intent in intents or ():
            typed = isinstance(intent, tuple)
            kind = int(intent[4] if typed else intent.intent_type)
            side = int(intent[5] if typed else intent.side)
            price = int(intent[6] if typed else intent.price)
            qty = int(intent[7] if typed else intent.qty)
            if kind == int(IntentType.CANCEL):
                target = intent[9] if typed else intent.target_order_id
                side = int(target in (before or ()))
                decisions.append((r47.IBK_CANCEL, side, 0, 0))
                cancel_targets.setdefault(side, []).append(target)
            elif kind == int(IntentType.NEW):
                decisions.append((r47.IBK_NEW, side, price, qty))
        return decisions, cancel_targets

    def _release_untapped_news(self, symbol: str, intents: Any, before: Any) -> None:
        """Release R47 pending for each NEW on a quote the kernel never saw; no kernel outcome will."""
        from hft_platform.hotpath import r47

        decisions, _targets = self._intent_decisions(intents, before)
        for kind, side, _price, _qty in decisions:
            if kind == r47.IBK_NEW:
                self._apply_kernel_release(symbol, side, False)

    @_shadow_guarded(False)
    def after_strategy(self, strategy: Any, event: Any, intents: Any, before: Any) -> bool:
        from hft_platform.events import LOBStatsEvent
        from hft_platform.hotpath import r47

        if strategy is not self.strategy:
            return False
        stack = self.stack
        if stack is not None and stack.comparator is not None and isinstance(event, LOBStatsEvent):
            s = stack.engine.symbol_ids.get(event.symbol)
            if s is not None:
                seq_key = self._lockstep_key(stack, event)
                if seq_key is None:
                    self.lockstep_untapped += 1
                    if self.mode == MODE_ENFORCE:
                        self._release_untapped_news(event.symbol, intents, before)
                    return self.mode == MODE_ENFORCE
                decisions, cancel_targets = self._intent_decisions(intents, before)
                if self.mode == MODE_ENFORCE and not self._seeding:
                    for side, targets in cancel_targets.items():
                        queue = self._cancel_targets.setdefault((event.symbol, side), deque())
                        if len(queue) >= 10_000:
                            self._mismatch("cancel_tracking_capacity")
                        else:
                            queue.append(tuple(targets))
                if not self._seeding and not self._awaiting_book:
                    stack.comparator.expected(seq_key, s, tuple(decisions))
                if self.mode == MODE_ENFORCE:
                    from hft_platform.hotpath.risk import K_TRADING_ENABLED

                    if self._seeding or int(stack.engine.ctl[K_TRADING_ENABLED]) == 0:
                        for kind, side, _price, _qty in decisions:
                            if kind == r47.IBK_NEW:
                                self._apply_kernel_release(event.symbol, side, False)
        return self.mode == MODE_ENFORCE

    @_shadow_guarded()
    def on_risk_feedback(self, feedback: Any) -> None:
        from hft_platform.hotpath import layout as L

        if feedback.strategy_id != self.strategy_id:
            return
        flags = (L.FBF_WAS_APPROVED if feedback.was_approved else 0) | (L.FBF_SIDE_NONE if feedback.side is None else 0)
        self._feedback(L.FBK_RISK_FEEDBACK, feedback.symbol, side=int(feedback.side or 0), flags=flags)

    @_shadow_guarded()
    def after_event(self, event: Any) -> None:
        from hft_platform.contracts.execution import FillEvent, OrderEvent
        from hft_platform.events import GapEvent
        from hft_platform.hotpath.layout import FBK_GAP

        if isinstance(event, GapEvent):
            stack = self.stack
            if stack is not None:
                self._feedback(FBK_GAP, stack.symbols[0])
        elif isinstance(event, (FillEvent, OrderEvent)) and event.strategy_id == self.strategy_id:
            self._tracked(event.symbol)

    @_shadow_guarded()
    def on_fill_applied(self, fill: Any) -> None:
        """Router-time fill; a loop-driven kernel gets it from _execution_delivered instead."""
        from hft_platform.hotpath import layout as L

        if self.loop_driven or fill.strategy_id != self.strategy_id:
            return
        key = str(fill.order_id)
        if key not in self._fills_applied and len(self._fills_applied) >= 10_000:
            completed = next((k for k in self._terminal_seen if k in self._fills_applied), None)
            if completed is None:
                self._mismatch("fill_tracking_capacity")
                return
            self._fills_applied.pop(completed)
        self._fills_applied[key] = self._fills_applied.get(key, 0) + int(fill.qty)
        self._feedback(L.FBK_FILL, fill.symbol, side=int(fill.side), qty=int(fill.qty))
        net = int(self.position_store.net_qty_for_symbol(fill.symbol, self.strategy_id))
        self._feedback(L.FBK_NET_POS, fill.symbol, v0=net)
        pending = self._terminals_pending.get(key)
        if pending is not None and self._fills_applied[key] >= pending[1]:
            self._terminals_pending.pop(key)
            self.on_order_terminal(pending[0], pending[1])

    @_shadow_guarded()
    def on_order_terminal(self, event: Any, target: int) -> None:
        """Router-time terminal; a loop-driven kernel gets it from _execution_delivered instead."""
        from hft_platform.contracts.execution import is_order_terminal

        if self.loop_driven or event.strategy_id != self.strategy_id or not is_order_terminal(event):
            return
        key = str(event.order_id)
        if key in self._terminal_seen:
            return
        prior = self._terminals_pending.get(key)
        if prior is not None:
            target = max(target, prior[1])
        if key not in self._terminals_pending and len(self._terminals_pending) >= 10_000:
            self._mismatch("terminal_tracking_capacity")
            return
        if self._fills_applied.get(key, 0) < target:
            self._terminals_pending[key] = (event, target)
            return
        if len(self._terminal_seen) >= 10_000:
            oldest = next(iter(self._terminal_seen))
            self._terminal_seen.pop(oldest)
            self._fills_applied.pop(oldest, None)
        self._terminal_seen[key] = None
        self._terminal_feedback(event)

    @_shadow_guarded()
    def on_terminal_unconfirmed(self, event: Any, *, order_quantity: Any, cancel_quantity: Any) -> None:
        """Handle a CANCELLED status whose quantities do not say how much was filled.

        Python R47 releases its pending slot on any CANCELLED, so shadow does the same; otherwise the kernel
        stays at max_pos and every later quote is a decision mismatch. Enforce releases nothing: the fill count
        is unknown, and freeing the slot could admit a second order on top of a fill still in flight. Agreement
        in shadow while this count grows is therefore not evidence that enforce would keep quoting.
        """
        if event.strategy_id != self.strategy_id:
            return
        self.terminals_unconfirmed += 1
        shape = (order_quantity, cancel_quantity)
        if shape not in self._unconfirmed_shapes and len(self._unconfirmed_shapes) < 16:
            self._unconfirmed_shapes.add(shape)
            logger.warning(
                "hotpath_terminal_unconfirmed",
                mode=self.mode,
                order_quantity=order_quantity,
                cancel_quantity=cancel_quantity,
                submitted_qty=int(event.submitted_qty),
                total=self.terminals_unconfirmed,
            )
        if self.mode == MODE_SHADOW:
            self.on_order_terminal(event, 0)

    def _families(self) -> tuple[Any, ...]:
        return tuple(getattr(self.strategy, "contract_families", None) or ())

    def resolved_symbols(self) -> tuple[str, ...]:
        """The concrete contracts the resolver binds R47's declared families to, sorted."""
        out: set[str] = set()
        for family in self._families():
            ref = self._resolver.resolve_family(family)
            if ref is not None:
                out.add(ref.display())
        return tuple(sorted(out))

    def attach(self) -> None:
        """Register the rebind hook (after StrategyRunner's) and record the current binding, if any."""
        self._resolver.add_hook(self.on_family_rebind)
        self.request_symbols(self.resolved_symbols())

    def on_family_rebind(self, change: Any) -> None:
        """Resolver hook: record the new R47 symbol set and wake the assembly thread; never builds inline."""
        if getattr(change, "family", None) not in self._families():
            return
        self.request_symbols(self.resolved_symbols())

    def request_symbols(self, symbols: Sequence[str]) -> None:
        with self._lock:
            self._desired = tuple(symbols)
            self._requested += 1
        self._wake.set()

    @property
    def alive_threads(self) -> list[str]:
        names: list[str] = []
        if self._thread is not None and self._thread.is_alive():
            names.append(THREAD_NAME)
        return names

    def start(self) -> None:
        """Start the assembly thread; it builds the stack as soon as a symbol set is known."""
        if self._thread is not None:
            raise RuntimeError("hotpath assembly already started")
        self._stop.clear()
        self._wake.set()
        self._thread = threading.Thread(target=self._run, name=THREAD_NAME, daemon=True)
        self._thread.start()
        logger.info("hotpath_assembly_started", mode=self.mode)

    def ingest_callback(self, args: tuple[Any, ...], kwargs: dict[str, Any], cb_tsc: int) -> int:
        """Tap one broker quote into the kernel ring; return its tap sequence, 0 when refused.

        The tap sequence (EV_SOURCE_SEQ of the packed row) is what the broker thread hands to the
        legacy path for the same callback, so the R47 lockstep can pair the kernel decision with it.
        """
        try:
            payload = self._extract_payload(args, kwargs)
            if payload is None:
                return 0
            symbol = self._quote_symbol(payload)
            stack = self.stack
            if stack is None or stack.packer is None or symbol not in stack.packer.symbol_ids:
                return 0
            with self._ingress_lock:
                if self._stop.is_set() or self.stack is not stack:
                    return 0
                tap_seq = stack.packer.push_payload(payload, cb_tsc=cb_tsc)
                if tap_seq and self.config.drive == "inline":
                    stack.engine.drain(INLINE_BATCH, INLINE_BATCH)
                return int(tap_seq)
        except Exception:
            self._latch_current_ingress_fault()
            self.ingress_errors += 1
            logger.exception("hotpath_ingest_failed", errors=self.ingress_errors)
            return 0

    def _latch_current_ingress_fault(self) -> None:
        from hft_platform.hotpath.ingest import latch_ingress_fault

        with self._ingress_lock:
            stack = self.stack
            if stack is not None:
                latch_ingress_fault(stack.engine.ctl)

    def _drain_idle(self) -> None:
        if self._stop.is_set():
            return
        if self._ingress_lock.acquire(blocking=False):
            try:
                stack = self.stack
                if stack is not None and stack.packer is not None and not self._stop.is_set():
                    stack.engine.drain(INLINE_BATCH, INLINE_BATCH)
            except Exception:
                from hft_platform.hotpath.ingest import latch_ingress_fault

                if stack is not None:
                    latch_ingress_fault(stack.engine.ctl)
                self.ingress_errors += 1
                logger.exception("hotpath_feedback_drain_failed", errors=self.ingress_errors)
            finally:
                self._ingress_lock.release()

    def _run(self) -> None:
        inline = self.config.drive == "inline"
        wait_s = FEEDBACK_PERIOD_S if inline else REANCHOR_PERIOD_S
        reanchor_at = 0
        reanchor_period_ns = int(REANCHOR_PERIOD_S * 1_000_000_000)
        while not self._stop.is_set():
            woken = self._wake.wait(wait_s)
            if self._stop.is_set():
                return
            if woken:
                self._wake.clear()
                try:
                    self.reconcile()
                except Exception:
                    logger.exception("hotpath_reconcile_failed", mode=self.mode)
            if inline:
                try:
                    self._drain_idle()
                except Exception:
                    self.ingress_errors += 1
                    self.disarm()
                    logger.exception("hotpath_idle_drain_escaped", errors=self.ingress_errors)
            now = timebase.monotonic_ns()
            if now < reanchor_at:
                continue
            reanchor_at = now + reanchor_period_ns
            stack = self.stack
            if stack is not None:
                try:
                    with self._ingress_lock, self._control_lock:
                        if self._seeding:
                            continue
                        if stack.publisher is not None:
                            stack.publisher.publish()
                        stack.engine.reanchor_clock()
                        if stack.publisher is not None:
                            stack.comparator.consume(stack.engine.take_decisions())
                    if self._mismatch_pending and self._loop is not None and not self._reseed_scheduled:
                        self._reseed_scheduled = True
                        self._loop.call_soon_threadsafe(self._recover_mismatch, "pending_reseed")
                except Exception:
                    self.reanchor_errors += 1
                    self.disarm()
                    logger.exception("hotpath_reanchor_failed", errors=self.reanchor_errors)

    def reconcile(self) -> bool:
        """Bring the stack in line with the latest symbol request; True when it was torn down or built."""
        with self._reconcile_lock:
            if self._stop.is_set():
                return False
            with self._lock:
                want = self._desired
                requested = self._requested
            if requested == self._applied:
                return False
            self._applied = requested
            current = self.stack.symbols if self.stack is not None else ()
            if self.stack is not None and current == want:
                return False
            changed = False
            if self.stack is not None:
                errors = self._teardown_stack()
                if errors:
                    raise HotpathShutdownError("; ".join(errors))
                changed = True
            if want:
                self._build_stack(want)
                changed = True
            return changed

    def _scales(self, symbols: Sequence[str]) -> list[int]:
        from hft_platform.hotpath.engine import UnsupportedConfigError

        scales = [int(self._price_scale(s)) for s in symbols]
        bad = {s: x for s, x in zip(symbols, scales, strict=True) if x != KERNEL_PRICE_SCALE}
        if bad:
            raise UnsupportedConfigError(f"kernel prices are x{KERNEL_PRICE_SCALE}; symbol scales differ: {bad}")
        return scales

    def _consumer_kwargs(
        self, symbols: Sequence[str], engine: Any = None
    ) -> tuple[dict[str, Any], Any, CountingSink, CountingSink]:
        aborts = CountingSink()
        others = CountingSink()
        dispatcher: Any
        if self.mode == MODE_SHADOW:
            dispatcher = ShadowDispatcher()
            builder: Callable[[Sequence[int]], Any] = _passthrough
        else:
            from hft_platform.order.command_consumer import AdapterOrderBuilder

            dispatcher = self._dispatch if self.order_adapter is not None else RefusingDispatcher()
            builder = AdapterOrderBuilder(self.strategy_id, symbols)
        kwargs = {
            "builder": builder,
            "dispatch": dispatcher,
            "on_abort": aborts,
            "on_other": others,
            "cpu": self.config.consumer_cpu,
        }
        if self.config.drive == "inline":
            kwargs.update(spin_ns=0, idle_sleep_ns=1_000_000)
        if self.risk_engine is not None and self.mode == MODE_ENFORCE:
            feed = self._close_feed

            def on_abort(record: Any) -> None:
                aborts(record)
                loop = self._loop
                if feed is not None and loop is not None:
                    loop.call_soon_threadsafe(feed.settled, int(record.cmd_id))
                self._kernel_release(symbols[record.sym], int(record.side), False)

            def on_other(fields: Any) -> None:
                from hft_platform.hotpath import layout as L

                others(fields)
                if fields[L.CMD_KIND] == L.OP_REJECT:
                    self._kernel_release(symbols[fields[L.CMD_SYM]], int(fields[L.CMD_SIDE]), True)
                elif fields[L.CMD_KIND] in (L.OP_CANCEL_SIDE, L.OP_CANCEL_SIDE_STALE):
                    loop = self._loop
                    if loop is not None:
                        loop.call_soon_threadsafe(
                            self._cancel_side, symbols[fields[L.CMD_SYM]], int(fields[L.CMD_SIDE])
                        )
                elif fields[L.CMD_KIND] == L.OP_SLOW_INTENT:
                    self._mismatch("kernel_slow_intent_unsupported")

            kwargs["on_abort"] = on_abort
            kwargs["on_other"] = on_other
        if self.mode == MODE_SHADOW:
            from hft_platform.hotpath.window_recorder import WindowRecorder

            kwargs["recorder"] = WindowRecorder(ns_per_tick=float(getattr(engine, "ns_per_tick", 0.0)))
        return kwargs, dispatcher, aborts, others

    def _dispatch(self, command: Any) -> None:
        from hft_platform.order.command_consumer import DispatchNotSent

        loop = self._loop
        if loop is None or loop.is_closed() or self._stop.is_set():
            raise DispatchNotSent("hotpath loop unavailable")
        if not self._dispatch_slots.acquire(blocking=False):
            self._mismatch("dispatch_capacity")
            raise DispatchNotSent("hotpath dispatch capacity")
        generation = self.arm_generation
        try:
            loop.call_soon_threadsafe(self._schedule_dispatch, command, generation)
        except RuntimeError as exc:
            self._dispatch_slots.release()
            raise DispatchNotSent("hotpath loop closed") from exc

    def _schedule_dispatch(self, command: Any, generation: int) -> None:
        if self._stop.is_set():
            self._dispatch_slots.release()
            self._apply_kernel_release(command.intent.symbol, int(command.intent.side), False)
            return
        task = asyncio.create_task(self._dispatch_on_loop(command, generation))
        self._dispatch_tasks.add(task)
        task.add_done_callback(self._dispatch_done)
        feed = self._close_feed
        if feed is not None and generation >= feed.generation:
            cmd_id = int(command.cmd_id)
            feed.scheduled(cmd_id)
            task.add_done_callback(lambda _task: feed.settled(cmd_id))

    def _dispatch_done(self, task: Any) -> None:
        self._dispatch_tasks.discard(task)
        self._dispatch_slots.release()
        if not task.cancelled() and task.exception() is not None:
            logger.error("hotpath_dispatch_failed", error=repr(task.exception()))
            self._mismatch("dispatch_error")

    async def _dispatch_on_loop(self, command: Any, generation: int) -> None:
        from hft_platform.hotpath.risk import (
            K_CONFLICT_SYNC_FAULT,
            K_INGRESS_FAULT,
            K_JOURNAL_FULL,
            K_POSITION_CONFLICT,
            K_SG_STATE,
            K_TRADING_ENABLED,
        )

        stack = self.stack
        if (
            self._stop.is_set()
            or self._mismatch_pending
            or stack is None
            or generation != self.arm_generation
            or int(stack.engine.ctl[K_JOURNAL_FULL]) != 0
            or int(stack.engine.ctl[K_INGRESS_FAULT]) != 0
            or int(stack.engine.ctl[K_POSITION_CONFLICT]) != 0
            or int(stack.engine.ctl[K_CONFLICT_SYNC_FAULT]) != 0
            or int(stack.engine.ctl[K_TRADING_ENABLED]) != 1
            or not 0 <= int(stack.engine.ctl[K_SG_STATE]) < 3
        ):
            self._apply_kernel_release(command.intent.symbol, int(command.intent.side), False)
            return
        admission = getattr(self.risk_engine, "admission", None)
        if admission is None:
            self._apply_kernel_release(command.intent.symbol, int(command.intent.side), False)
            self._mismatch("admission_missing")
            return
        approved, _reason = admission.admit(command)
        if not approved:
            self._apply_kernel_release(command.intent.symbol, int(command.intent.side), False)
            return
        await self.order_adapter.execute_with_outcome(command)

    def _cancel_side(self, symbol: str, side: int) -> None:
        if self._stop.is_set() or self.order_adapter is None:
            return
        from hft_platform.contracts.strategy import IntentType, OrderCommand, OrderIntent, Side, StormGuardState

        queue = self._cancel_targets.get((symbol, side))
        if not queue:
            self._mismatch("cancel_targets_missing")
            return
        orders = queue.popleft()
        for oid in orders:
            if not self._dispatch_slots.acquire(blocking=False):
                self._mismatch("dispatch_capacity")
                return
            now = timebase.now_ns()
            intent = OrderIntent(
                intent_id=now,
                strategy_id=self.strategy_id,
                symbol=symbol,
                intent_type=IntentType.CANCEL,
                side=Side(side),
                price=0,
                qty=0,
                target_order_id=oid,
                timestamp_ns=now,
            )
            command = OrderCommand(
                cmd_id=now,
                intent=intent,
                deadline_ns=0,
                storm_guard_state=StormGuardState.HALT,
                created_ns=now,
            )
            task = asyncio.create_task(self.order_adapter.execute_with_outcome(command))
            self._dispatch_tasks.add(task)
            task.add_done_callback(self._dispatch_done)

    def _kernel_release(self, symbol: str, side: int, already_released: bool) -> None:
        loop = self._loop
        if loop is None:
            self._mismatch("kernel_outcome_without_loop")
            return
        loop.call_soon_threadsafe(self._apply_kernel_release, symbol, side, already_released)

    def _apply_kernel_release(self, symbol: str, side: int, already_released: bool) -> None:
        from hft_platform.contracts.strategy import RiskFeedback, Side
        from hft_platform.hotpath.layout import FBK_RISK_FEEDBACK

        feedback = RiskFeedback(
            intent_id=0,
            strategy_id=self.strategy_id,
            symbol=symbol,
            side=Side(side),
            reason_code="HOTPATH_NOT_SENT",
            timestamp_ns=timebase.now_ns(),
        )
        self.strategy.on_risk_feedback(feedback)
        if not already_released:
            self._feedback(FBK_RISK_FEEDBACK, symbol, side=side)

    def _ensure_journal(self) -> None:
        if self.journal is not None:
            return
        epoch = self._epoch_source()
        if isinstance(epoch, bool) or not isinstance(epoch, int) or not 0 < epoch < 1 << 63:
            raise HotpathConfigError("journal epoch must be a positive int64")
        os.makedirs(self.config.journal_ring_dir, exist_ok=True)
        cleanup_stale_journal_rings(self.config.journal_ring_dir, self.config.engine_name, epoch)
        ring_path = os.path.join(
            self.config.journal_ring_dir, f"hft-hotpath-journal-{self.config.engine_name}-e{epoch:06d}.ring"
        )
        journal = self._journal_factory(
            ring_path, os.path.join(self.config.journal_segment_dir, self.config.engine_name), epoch
        )
        try:
            journal.start()
        except BaseException:
            journal.close(drain=False)
            raise
        self.journal = journal
        self._journal_epoch = epoch

    def _new_close_feed(self, symbols: tuple[str, ...]) -> Any:
        """The closing limits of the stack being built; None in shadow, which sends nothing.

        Command ids restart with every engine. The new arm generation keeps a command the old consumer
        still handed over during the teardown out of this feed.
        """
        if self.mode != MODE_ENFORCE or self.order_adapter is None:
            return None
        from hft_platform.hotpath.close_limits import CloseLimitFeed

        with self.arming_lock:
            self.arm_generation += 1
        return CloseLimitFeed(
            symbols,
            self.strategy_id,
            self.order_adapter,
            lambda: getattr(self.risk_engine, "admission", None),
            lambda: self._loop,
            self.arm_generation,
        )

    def _build_stack(self, symbols: tuple[str, ...]) -> None:
        engine: Any = None
        consumer: Any = None
        publisher: Any = None
        try:
            scales = self._scales(symbols)
            engine = self._engine_factory(symbols, scales, self.r47_params)
            from hft_platform.hotpath.ingest import QuotePacker, latch_ingress_fault

            packer: Any = None
            if self.loop_driven:
                engine.use_manual_clock(timebase.now_ns(), timebase.monotonic_ns())
            else:
                packer = QuotePacker(engine.events, engine.symbol_ids, scales, control=engine.ctl)
            latch_ingress_fault(engine.ctl.copy())
            from hft_platform.hotpath.layout import EVENT_WIDTH
            from hft_platform.hotpath.ring import SpscRing, ring_claim, ring_commit

            scratch = SpscRing(1, EVENT_WIDTH)
            head = ring_claim(scratch.cursors, scratch.mask)
            ring_commit(scratch.slots, scratch.cursors, scratch.mask, head)
            publisher = None
            ingress = None
            comparator = None
            if self.risk_engine is not None:
                from hft_platform.hotpath.control import RiskPublisher
                from hft_platform.hotpath.feedback import OrderedIngress
                from hft_platform.hotpath.lockstep import LockstepComparator

                engine.enable_decisions()
                self._close_feed = self._new_close_feed(symbols)
                publisher = RiskPublisher(
                    engine,
                    self.risk_engine,
                    self.strategy_id,
                    positions_from_fills=True,
                    shadow=self.mode == MODE_SHADOW,
                    close_limits=self._close_feed,
                )
                publisher.publish()
                ingress = OrderedIngress(engine)
                comparator = LockstepComparator(self._mismatch, self.config.lockstep_rearm_n)
            kwargs, dispatcher, aborts, others = self._consumer_kwargs(symbols, engine)
            consumer = self._consumer_factory(engine, **kwargs)
            from hft_platform.hotpath.risk import K_JOURNAL_FULL

            self._ensure_journal()
            self.journal.attach_full_flag(engine.ctl, K_JOURNAL_FULL)
            if self.config.drive == "thread" and not self.loop_driven:
                engine.start(cpu=self.config.kernel_cpu)
            consumer.start()
        except Exception as exc:
            self.build_failures += 1
            count_fallback("build_failed")
            logger.critical(
                "hotpath_build_failed",
                mode=self.mode,
                symbols=list(symbols),
                error=repr(exc),
                consequence="no hot-path stack; nothing is sent from the compiled path",
            )
            if engine is not None:
                partial = HotpathStack(symbols, engine, consumer, None, CountingSink(), CountingSink(), publisher)
                for error in self._teardown_parts(partial):
                    logger.critical("hotpath_partial_teardown_failed", error=error)
            return
        with self._ingress_lock:
            self.stack = HotpathStack(
                symbols, engine, consumer, dispatcher, aborts, others, publisher, ingress, comparator, packer
            )
        if ingress is not None:
            from hft_platform.hotpath.layout import FBK_SYMBOL_ENABLE

            for symbol in symbols:
                self._feedback(FBK_SYMBOL_ENABLE, symbol, v0=1)
            self.reseed()
        self.builds += 1
        if self.recovery is not None and self.recovery.armed and self._loop is not None and self.mode == MODE_ENFORCE:
            self._loop.call_soon_threadsafe(self.recovery.escalate, "hotpath_stack_rebuilt")
        logger.info("hotpath_stack_built", mode=self.mode, symbols=list(symbols), builds=self.builds)

    def _teardown_parts(self, stack: HotpathStack) -> list[str]:
        """Disarm under the arming lock with a new generation, then stop producers before the kernel.

        An arm that read this stack's state before the teardown is refused as superseded,
        instead of being recorded for a stack that is going away.
        """
        errors: list[str] = []
        with self.arming_lock:
            self.arm_generation += 1
            try:
                _disarm(stack.engine)
            except Exception as exc:
                errors.append(f"disarm: {exc!r}")
        if stack.ingress is not None:
            stack.ingress.close()
        if stack.publisher is not None:
            try:
                stack.publisher.stop()
            except Exception as exc:
                errors.append(f"publisher: {exc!r}")
        consumer_stopped = stack.consumer is None
        if stack.consumer is not None:
            try:
                stop_consumer = getattr(stack.consumer, "stop_producing", stack.consumer.stop)
                stop_consumer()
                consumer_stopped = True
            except Exception as exc:
                errors.append(f"consumer: {exc!r}")
        try:
            stack.engine.stop()
        except Exception as exc:
            errors.append(f"kernel: {exc!r}")
        if stack.consumer is not None and consumer_stopped:
            try:
                stack.consumer.abort_remaining()
            except Exception as exc:
                errors.append(f"abort_remaining: {exc!r}")
        return errors

    def _teardown_stack(self) -> list[str]:
        with self._ingress_lock:
            stack = self.stack
            if stack is None:
                return []
            self.stack = None
        errors = self._teardown_parts(stack)
        self.teardowns += 1
        logger.info("hotpath_stack_torn_down", symbols=list(stack.symbols), errors=errors)
        return errors

    def stop(self, timeout_s: float = STOP_TIMEOUT_S) -> None:
        """Stop order: assembly thread, consumer, kernel, journal close. Raises HotpathShutdownError on a leak."""
        self.disarm()
        self._stop.set()
        self._wake.set()
        errors: list[str] = []
        thread = self._thread
        if thread is not None:
            thread.join(timeout_s)
            if thread.is_alive():
                errors.append("assembly thread did not stop")
            else:
                self._thread = None
        with self._reconcile_lock:
            errors.extend(self._teardown_stack())
            journal = self.journal
            if journal is not None:
                try:
                    if not journal.close(timeout_s):
                        errors.append("journal drainer did not stop")
                    else:
                        self.journal = None
                except Exception as exc:
                    errors.append(f"journal: {exc!r}")
        if self._journal_epoch is not None and self.journal is None:
            try:
                cleanup_stale_journal_rings(self.config.journal_ring_dir, self.config.engine_name, self._journal_epoch)
            except OSError as exc:
                errors.append(f"journal cleanup: {exc!r}")
        if errors:
            logger.critical("hotpath_stop_incomplete", errors=errors)
            raise HotpathShutdownError("; ".join(errors))
        logger.info("hotpath_stopped", builds=self.builds, teardowns=self.teardowns)


def _find_r47(strategies: Sequence[Any]) -> Any:
    from hft_platform.hotpath.engine import UnsupportedConfigError

    found = [s for s in strategies if getattr(s, "strategy_id", None) == R47_STRATEGY_ID]
    if len(found) != 1:
        raise UnsupportedConfigError(f"expected one registered {R47_STRATEGY_ID} strategy, found {len(found)}")
    if not tuple(getattr(found[0], "contract_families", None) or ()):
        raise UnsupportedConfigError(f"{R47_STRATEGY_ID} declares no contract_families to bind")
    return found[0]


def build_hotpath_assembly(
    *,
    settings: Mapping[str, Any] | None,
    strategies: Sequence[Any],
    family_resolver: Any,
    price_scale: Callable[[str], int],
    order_client: Any = None,
    config: HotpathConfig | None = None,
    strategies_path: str | os.PathLike[str] = DEFAULT_STRATEGIES_PATH,
    env: Mapping[str, str] | None = None,
    **factories: Any,
) -> HotpathAssembly | None:
    """Boot entry: None for off (and for a shadow fallback); raises HotpathBootRefused for a refused enforce."""
    cfg = config if config is not None else load_hotpath_config(env=env)
    if cfg.mode == MODE_OFF:
        return None
    ids = [str(getattr(s, "strategy_id", "")) for s in strategies]
    if cfg.mode == MODE_ENFORCE:
        broker = (os.environ if env is None else env).get("HFT_BROKER") or (settings or {}).get("broker", "shioaji")
        if not isinstance(broker, str) or broker.strip().lower() not in ("shioaji", "fubon"):
            raise HotpathBootRefused("hotpath.mode=enforce requires a recognized broker")
        if broker.strip().lower() == "fubon":
            raise HotpathBootRefused("hotpath.mode=enforce refuses Fubon: compiled order dispatch is not ported")
        check_enforce_guards(settings, ids, env, order_client=order_client)
    from hft_platform.hotpath.engine import UnsupportedConfigError, r47_config

    try:
        strategy = _find_r47(strategies)
        params = r47_registry_params(strategies_path)
        r47_config(params)
    except UnsupportedConfigError as exc:
        if cfg.mode == MODE_ENFORCE:
            logger.critical("hotpath_enforce_unsupported_config", error=str(exc))
            raise HotpathBootRefused(f"hotpath.mode=enforce refused: {exc}") from exc
        count_fallback("unsupported_config")
        logger.warning("hotpath_shadow_fallback_off", error=str(exc), fallback=MODE_OFF)
        return None
    assembly = HotpathAssembly(
        cfg,
        strategy=strategy,
        r47_params=params,
        family_resolver=family_resolver,
        price_scale=price_scale,
        order_client=order_client,
        **factories,
    )
    assembly.attach()
    logger.info(
        "hotpath_assembled",
        mode=cfg.mode,
        kernel_cpu=cfg.kernel_cpu,
        consumer_cpu=cfg.consumer_cpu,
        symbols=list(assembly.resolved_symbols()),
    )
    return assembly
