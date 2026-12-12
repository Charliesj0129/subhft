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
    also refuses boot. The stack is the shadow one except that the dispatcher refuses every NEW with
    DispatchNotSent, so the consumer aborts it as never sent. Broker dispatch, RiskPublisher and
    arm_trading belong to later packets; nothing here arms the kernel.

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

Start order: journal (once per process) -> optional kernel thread -> consumer. Stop order: kernel disarmed, consumer
stopped (published NEWs aborted as never sent), kernel stopped, rows published in between aborted, and
only in stop() the journal closed. kernel_cpu and consumer_cpu are applied inside their own threads.
"""

from __future__ import annotations

import os
import stat
import struct
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import structlog
import yaml

from hft_platform.core import timebase

logger = structlog.get_logger(__name__)

MODE_OFF = "off"
MODE_SHADOW = "shadow"
MODE_ENFORCE = "enforce"
MODES = (MODE_OFF, MODE_SHADOW, MODE_ENFORCE)
ENV_MODE = "HFT_HOTPATH_MODE"
DEFAULT_CONFIG_PATH = "config/live/hotpath.yaml"
DEFAULT_STRATEGIES_PATH = "config/live/strategies.yaml"
DEFAULT_RING_DIR = "/dev/shm/hft_hotpath"
DEFAULT_SEGMENT_DIR = ".state/hotpath_journal"
LIVE_LOOP_ID = "r47_tmf_v1"
R47_STRATEGY_ID = "R47_MAKER_TMF"
KERNEL_PRICE_SCALE = 10_000
METRIC_COMPONENT = "hotpath"
REANCHOR_PERIOD_S = 0.01
FEEDBACK_PERIOD_S = 0.001
INLINE_BATCH = 256
STOP_TIMEOUT_S = 5.0
THREAD_NAME = "hotpath-assembly"
_CONFIG_KEYS = frozenset(
    {"mode", "drive", "kernel_cpu", "consumer_cpu", "journal_ring_dir", "journal_segment_dir", "engine_name"}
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

    def __post_init__(self) -> None:
        _engine_name(self.engine_name)
        if self.drive not in ("inline", "thread"):
            raise HotpathConfigError(f"hotpath drive must be inline or thread, got {self.drive!r}")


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
    return HotpathConfig(
        mode=mode,
        drive=drive,
        engine_name=_engine_name(data.get("engine_name", LIVE_LOOP_ID)),
        kernel_cpu=_cpu(data.get("kernel_cpu"), "kernel_cpu"),
        consumer_cpu=_cpu(data.get("consumer_cpu"), "consumer_cpu"),
        journal_ring_dir=_path(data.get("journal_ring_dir"), "journal_ring_dir", DEFAULT_RING_DIR),
        journal_segment_dir=_path(data.get("journal_segment_dir"), "journal_segment_dir", DEFAULT_SEGMENT_DIR),
    )


def check_enforce_guards(
    settings: Mapping[str, Any] | None, strategy_ids: Sequence[str], env: Mapping[str, str] | None = None
) -> None:
    """Raise HotpathBootRefused unless the ledger enforces, orders are live and the registry is r47_tmf_v1."""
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
    if order_mode != "live":
        problems.append(f"HFT_ORDER_MODE must be live, got {order_mode!r}")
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
    """Shadow: counts and drops every command. It holds no client, so it cannot reach the broker."""

    __slots__ = ("dropped",)

    def __init__(self) -> None:
        self.dropped = 0

    def __call__(self, _cmd: Any) -> None:
        self.dropped += 1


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


def _default_engine(symbols: Sequence[str], scales: Sequence[int], params: Mapping[str, Any]) -> Any:
    from hft_platform.hotpath.engine import HotPathEngine

    return HotPathEngine(symbols, scales, params)


def _default_consumer(engine: Any, **kwargs: Any) -> Any:
    from hft_platform.order.command_consumer import CommandConsumer

    return CommandConsumer.from_engine(engine, **kwargs)


def _default_journal(ring_path: str, segment_dir: str, epoch: int) -> Any:
    from hft_platform.hotpath.journal import HotpathJournal

    return HotpathJournal(ring_path, segment_dir, epoch=epoch)


def _disarm(engine: Any) -> None:
    from hft_platform.hotpath.control import disarm_trading

    disarm_trading(engine.ctl)


class HotpathAssembly:
    """Owns the hot-path stack of one process: lazy build on symbol binding, rebuild on rebind, ordered stop.

    order_client is held for the broker dispatcher of a later packet. No dispatcher built here receives it:
    in shadow and in enforce the consumer's dispatcher has no reference to any broker object.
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

    def ingest_callback(self, args: tuple[Any, ...], kwargs: dict[str, Any], cb_tsc: int) -> bool:
        try:
            payload = self._extract_payload(args, kwargs)
            if payload is None:
                return False
            symbol = self._quote_symbol(payload)
            stack = self.stack
            if stack is None or symbol not in stack.packer.symbol_ids:
                return False
            with self._ingress_lock:
                if self._stop.is_set() or self.stack is not stack:
                    return False
                pushed = stack.packer.push_payload(payload, cb_tsc=cb_tsc)
                if pushed and self.config.drive == "inline":
                    stack.engine.drain(INLINE_BATCH, INLINE_BATCH)
                return bool(pushed)
        except Exception:
            self._latch_current_ingress_fault()
            self.ingress_errors += 1
            logger.exception("hotpath_ingest_failed", errors=self.ingress_errors)
            return False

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
                if stack is not None and not self._stop.is_set():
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
                self._drain_idle()
            now = timebase.monotonic_ns()
            if now < reanchor_at:
                continue
            reanchor_at = now + int(REANCHOR_PERIOD_S * 1_000_000_000)
            with self._ingress_lock:
                stack = self.stack
                if stack is not None:
                    try:
                        stack.engine.reanchor_clock()
                    except Exception:
                        self.reanchor_errors += 1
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

    def _consumer_kwargs(self, symbols: Sequence[str]) -> tuple[dict[str, Any], Any, CountingSink, CountingSink]:
        aborts = CountingSink()
        others = CountingSink()
        dispatcher: Any
        if self.mode == MODE_SHADOW:
            dispatcher = ShadowDispatcher()
            builder: Callable[[Sequence[int]], Any] = _passthrough
        else:
            from hft_platform.order.command_consumer import AdapterOrderBuilder

            dispatcher = RefusingDispatcher()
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
        return kwargs, dispatcher, aborts, others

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

    def _build_stack(self, symbols: tuple[str, ...]) -> None:
        engine: Any = None
        consumer: Any = None
        try:
            scales = self._scales(symbols)
            engine = self._engine_factory(symbols, scales, self.r47_params)
            from hft_platform.hotpath.ingest import QuotePacker, latch_ingress_fault

            packer = QuotePacker(engine.events, engine.symbol_ids, scales, control=engine.ctl)
            latch_ingress_fault(engine.ctl.copy())
            from hft_platform.hotpath.layout import EVENT_WIDTH
            from hft_platform.hotpath.ring import SpscRing, ring_claim, ring_commit

            scratch = SpscRing(1, EVENT_WIDTH)
            head = ring_claim(scratch.cursors, scratch.mask)
            ring_commit(scratch.slots, scratch.cursors, scratch.mask, head)
            kwargs, dispatcher, aborts, others = self._consumer_kwargs(symbols)
            consumer = self._consumer_factory(engine, **kwargs)
            self._ensure_journal()
            if self.config.drive == "thread":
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
                partial = HotpathStack(symbols, engine, consumer, None, CountingSink(), CountingSink())
                for error in self._teardown_parts(partial):
                    logger.critical("hotpath_partial_teardown_failed", error=error)
            return
        with self._ingress_lock:
            self.stack = HotpathStack(symbols, engine, consumer, dispatcher, aborts, others, packer)
        self.builds += 1
        logger.info("hotpath_stack_built", mode=self.mode, symbols=list(symbols), builds=self.builds)

    def _teardown_parts(self, stack: HotpathStack) -> list[str]:
        errors: list[str] = []
        try:
            _disarm(stack.engine)
        except Exception as exc:
            errors.append(f"disarm: {exc!r}")
        consumer_stopped = stack.consumer is None
        if stack.consumer is not None:
            try:
                stack.consumer.stop()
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
        check_enforce_guards(settings, ids, env)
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
