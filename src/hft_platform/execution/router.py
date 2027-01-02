import asyncio
import collections
import dataclasses
import hashlib
import inspect
import os
import tempfile
import threading
import time
from collections.abc import Coroutine
from typing import Any, Callable, Dict, NamedTuple, Optional, Union

from structlog import get_logger

from hft_platform.contracts.execution import FillEvent, OrderStatus, is_order_terminal
from hft_platform.core import timebase
from hft_platform.core.pricing import PriceCodec
from hft_platform.engine.event_bus import RingBufferBus
from hft_platform.execution.field_map import BrokerExecFieldMap
from hft_platform.execution.fill_identity import (
    APPLIED_FILLS_MAX,
    FILL_DEDUP_KEY_PREFIX,
    fill_dedup_key,
    key_digest,
)
from hft_platform.execution.normalizer import ExecutionNormalizer, RawExecEvent
from hft_platform.execution.positions import PositionStore
from hft_platform.observability.metric_write import metric_write
from hft_platform.observability.metrics import MetricsRegistry
from hft_platform.recorder.wal import WALWriter
from hft_platform.risk.admission import SharedAdmission
from hft_platform.utils import jsonfast

logger = get_logger("execution.router")

# FILLED, CANCELLED and FAILED are the terminal statuses (IntEnum order).
_FIRST_TERMINAL_STATUS = int(OrderStatus.FILLED)
_CANCELLED_STATUS = int(OrderStatus.CANCELLED)


def _net_pnl_delta(gross_realized_delta: int, fill: Any) -> int:
    """Realized PnL change a fill causes, net of what the fill cost.

    ``Position.realized_pnl_scaled`` is gross: fees accumulate separately in
    ``fees_scaled``. The daily-loss stop judges money, so it is fed the delta
    minus ``fill.fee`` (the all-in charge, x10000 NTD, tax included). An
    opening fill realizes nothing yet still costs its fee.
    """
    fee = getattr(fill, "fee", 0)
    return gross_realized_delta - (fee if isinstance(fee, int) else 0)


_FILL_DEDUP_KEY_PREFIX = FILL_DEDUP_KEY_PREFIX
_PREVIOUS_FILL_DEDUP_KEY_PREFIX = "v3|"
_ACCOUNTLESS_FILL_DEDUP_KEY_PREFIX = "v2|"
PROVEN_FILLS_TOPIC = "_proven_fills"


class ProvenFills(NamedTuple):
    """Fills boot recovery proved missing, for the router to apply in turn with live deals.

    ``done`` receives ``""`` once all of them are applied, else why they were not.
    """

    fills: list[FillEvent]
    generation: int
    done: asyncio.Future[str]


def _fill_log_digest(fill: Any) -> str:
    fields = (fill.symbol, fill.order_id, fill.side, fill.price, fill.qty, fill.match_ts_ns, fill.fill_id)
    return hashlib.sha256(repr(fields).encode()).hexdigest()


def _create_task_with_error_handling(coro: Coroutine[Any, Any, Any], name: Optional[str] = None) -> asyncio.Task[Any]:
    """Create an asyncio task with proper exception handling to prevent silent failures.

    Args:
        coro: The coroutine to run as a task.
        name: Optional name for the task for logging purposes.

    Returns:
        The created task with exception callback attached.
    """
    task: asyncio.Task[Any] = asyncio.create_task(coro, name=name)

    def _on_task_done(t: asyncio.Task) -> None:
        try:
            exc = t.exception()
            if exc is not None:
                logger.error(
                    "Background task failed",
                    task_name=t.get_name(),
                    error=str(exc),
                    error_type=type(exc).__name__,
                )
        except asyncio.CancelledError:
            pass
        except asyncio.InvalidStateError:
            pass

    task.add_done_callback(_on_task_done)
    return task


class ExecutionRouter:
    hotpath_assembly: Any = None
    """
    Handles inbound execution reports (fills/order updates).
    Updates PositionStore and publishes to Bus.
    """

    def __init__(
        self,
        bus: RingBufferBus,
        raw_queue: asyncio.Queue,
        order_id_map: Dict[str, str],
        position_store: PositionStore,
        terminal_handler: Union[Callable[[str, str], None], object],
        risk_engine: Optional[object] = None,
        overflow_buf: Optional[collections.deque] = None,
        cmd_created_ns_map: Optional[Dict[str, int]] = None,
        cmd_tca_map: Optional[Dict[str, tuple[int, int]]] = None,
        cmd_trace_id_map: Optional[Dict[str, str]] = None,
        recorder_queue: Optional[asyncio.Queue] = None,
        symbol_metadata: Optional[Any] = None,
        price_scale_provider: Optional[Any] = None,
        wal_writer: Optional[WALWriter] = None,
        default_account_id_provider: Optional[Callable[[], str]] = None,
        field_map: Optional[BrokerExecFieldMap] = None,
    ):
        self.bus = bus
        self.raw_queue = raw_queue
        self._order_id_map = order_id_map
        self.normalizer = ExecutionNormalizer(
            raw_queue,
            order_id_map,
            default_account_id_provider=default_account_id_provider,
            # None keeps the normalizer's Shioaji default. A broker whose reports use other keys
            # (Fubon: `symbol`, `order_no`) must be passed its own map, or its reports read as
            # symbol='UNKNOWN'.
            field_map=field_map,
        )
        self.position_store = position_store
        self.terminal_handler = terminal_handler
        self._risk_engine = risk_engine
        self._overflow_buf = overflow_buf
        self._cmd_created_ns_map: Dict[str, int] = cmd_created_ns_map if cmd_created_ns_map is not None else {}
        self._cmd_tca_map: Dict[str, tuple[int, int]] = cmd_tca_map if cmd_tca_map is not None else {}
        # L8 (loop_v1): order_key -> OrderIntent.trace_id, populated by
        # OrderAdapter._dispatch_to_api on NEW intents and consumed below to
        # enrich FillEvent.trace_id so OrderExplanationAssembler can join on
        # (trace_id, client_order_id).
        self._cmd_trace_id_map: Dict[str, str] = cmd_trace_id_map if cmd_trace_id_map is not None else {}
        self._trace_sampler: Any = None
        try:
            from hft_platform.diagnostics.trace import get_trace_sampler

            self._trace_sampler = get_trace_sampler()
        except Exception as exc:
            logger.warning("execution_trace_sampler_unavailable", error_type=type(exc).__name__)
        self.running = False
        self.metrics = MetricsRegistry.get()
        self._dlq_retry_interval = int(os.getenv("HFT_DLQ_RETRY_INTERVAL", "100"))  # Retry DLQ every N events processed
        # Fill deduplication: prevent double-counting on broker reconnect (bounded FIFO dict)
        self._fill_dedup_max_size: int = int(os.environ.get("HFT_FILL_DEDUP_MAX_SIZE", "10000"))
        self._seen_fill_ids: collections.OrderedDict[str, None] = collections.OrderedDict()
        self._loaded_versioned_legacy = False
        self._counted_fills: collections.OrderedDict[str, None] = collections.OrderedDict()
        self._counted_fills_known = True
        # Window entries written before the dedup key became ``fill_dedup_key``:
        # bare broker seqnos (or ``synth_...`` ids). They cannot be matched
        # against a v2 key, so for a bounded time after load a fill whose
        # ``fill_id`` is in this set is still treated as a duplicate -- else the
        # first restart after the deploy double-applies a broker replay of a
        # fill the previous build already booked. Never persisted, and dropped
        # wholesale once the monotonic deadline passes: a seqno reissued at the
        # next day open must not be shadowed by it.
        #
        # Bounded a second way, by a WALL-clock boundary taken at load
        # (``timebase.now_ns()``, the clock the broker's deal ``ts`` is
        # compared against): only a deal stamped BEFORE the restart can be a
        # replay of a fill the old build applied. A restart shortly before a
        # session open would otherwise shadow the day-open deals that reuse
        # night seqnos still in this set -- the bug this window must not
        # re-create. 0 = no legacy entries loaded, nothing matches.
        self._fill_dedup_legacy_ttl_seconds: float = float(  # precision-ok: monotonic seconds, not a price
            os.environ.get("HFT_FILL_DEDUP_LEGACY_TTL_S", "600")
        )
        self._legacy_fill_ids: set[str] = set()
        self._legacy_fill_deadline_seconds: float = float("-inf")  # precision-ok: monotonic seconds, not a price
        self._legacy_fill_boundary_ns: int = 0
        self._fill_dedup_persist_path: str = os.environ.get(
            "HFT_FILL_DEDUP_PERSIST_PATH", ".state/fill_dedup_window.jsonl"
        )
        self._fill_dedup_persist_interval_s: float = float(os.environ.get("HFT_FILL_DEDUP_PERSIST_INTERVAL_S", "1.0"))
        # Monotonic, as the old comment claimed while the code read
        # ``timebase.now_ns()`` -- i.e. ``time.time_ns()``. An NTP step
        # backwards therefore stalled fill-dedup checkpointing for the length of
        # the step, and a restart inside that window re-processes fills that
        # were already applied -- double-counted positions. Named ``_seconds``
        # rather than ``_s`` so the float gate reads the unit off the name
        # instead of off a ``# noqa`` nobody has to keep true.
        #
        # -inf, not 0.0: under the old wall clock, 0.0 meant "1970", i.e. always
        # longer ago than any interval. ``time.monotonic()`` counts from boot,
        # so 0.0 would mean "at boot" -- and on a freshly started host the very
        # first checkpoint would be throttled away for as long as the configured
        # interval exceeds the uptime.
        self._fill_dedup_last_persist_seconds: float = float("-inf")
        # Serialises the checkpoint's snapshot+write, so a slow writer holding
        # an older snapshot cannot win the rename against a newer one.
        self._fill_dedup_io_lock = threading.Lock()
        self._fill_dedup_persist_futures: set[asyncio.Future[None]] = set()
        self._fill_dedup_trailing_handle: asyncio.TimerHandle | None = None
        self._load_fill_dedup()
        self._events_since_dlq_retry = 0
        self._dlq_retry_tick_pending = False
        self._recorder_queue: Optional[asyncio.Queue] = recorder_queue
        self._symbol_metadata = symbol_metadata
        self._price_codec: Optional[PriceCodec] = (
            PriceCodec(price_scale_provider) if price_scale_provider is not None else None
        )
        self._wal_writer: Optional[WALWriter] = wal_writer
        self._wal_fallback_tasks: set[asyncio.Future[Any]] = set()
        # Phantom order resolver: injected from OrderAdapter post-init.
        # Returns strategy_id for fills matching phantom order candidates.
        self._phantom_resolver: Optional[Callable[[Any], Optional[str]]] = None
        # Fill tracker: injected from OrderAdapter post-init. Shioaji's order
        # topic carries no fill quantity, so the router is the only place that
        # sees both the deal (fills) and the order status (cancel/reject).
        self._fill_tracker: Optional[Any] = None
        self._admission: Optional[SharedAdmission] = None
        self._bind_admission()

    def _bind_admission(self) -> None:
        """Adopt the risk engine's SharedAdmission (None when off) and hand it to the fill tracker.

        Every admission hook of the router is a no-op while it is None. Called whenever the
        risk engine or the tracker is bound, whatever the order, so the OrderAdapter (the
        tracker) holds the same object the router settles fills against.
        """
        admission = getattr(self._risk_engine, "admission", None)
        self._admission = admission if isinstance(admission, SharedAdmission) else None
        bind = getattr(self._fill_tracker, "set_admission", None)
        if self._admission is not None and callable(bind):
            bind(self._admission)

    def _admission_fill_applied(self, fill: Any, order_key: Optional[str]) -> None:
        """Settle the fill against the admission reservation; call only after PositionStore applied it."""
        hotpath = getattr(self, "hotpath_assembly", None)
        if hotpath is not None:
            hotpath.on_fill_applied(fill)
        admission = self._admission
        if admission is None:
            return
        key = order_key or self._resolve_order_key_for_fill(fill)
        cmd_id = admission.cmd_id_for(key) if key else None
        if cmd_id is not None:
            admission.fill_applied(cmd_id, admission.applied(cmd_id) + int(fill.qty))

    def _broker_terminal_fill(self, raw: Any, admitted_quantity: Optional[int] = None) -> Optional[int]:
        """The final fill count the broker's own terminal status reports, or None when it reports none.

        Trusted only when the status holds the order at the quantity the admission reserved for it.
        """
        reader = getattr(self.normalizer, "terminal_filled_qty", None)
        if raw is None or not callable(reader):
            return None
        reported = reader(raw, admitted_quantity)
        return reported if type(reported) is int and reported >= 0 else None

    def _broker_cancel_quantities(self, raw: Any) -> tuple[Optional[int], Optional[int]]:
        """The order and cancel quantities the status carries, zero included, for diagnosis only."""
        reader = getattr(self.normalizer, "cancel_quantities", None)
        return reader(raw) if raw is not None and callable(reader) else (None, None)

    def _held_rejection(self, event: Any) -> bool:
        """A late rejection cannot supersede a terminal awaiting deal reconciliation."""
        if event.status != OrderStatus.FAILED or self._admission is None:
            return False
        key = str(getattr(event, "client_order_id", "") or "")
        cmd_id = self._admission.cmd_id_for(key)
        return cmd_id is not None and self._admission.terminal_held(cmd_id)

    def _admission_order_terminal(self, order_event: Any, raw: Any = None) -> None:
        """Retire the reservation on a cancel, reject, expire or filled status.

        The reservation is held until the fills the broker reports for the order have been
        applied, so a status that arrives before its deals (or while a deal sits in the
        orphan DLQ) releases nothing early. The platform's own applied-deal ledger
        (order_event.filled_qty) only counts deals already seen, so a CANCELLED takes its
        target from the status itself (order_quantity - cancel_quantity); a CANCELLED that
        carries no usable quantity holds the reservation UNKNOWN until the deals reach the
        reserved quantity or OrderAdapter re-queries the broker. A reject that follows a
        terminal already holding the reservation changes nothing.
        """
        if not is_order_terminal(order_event) or self._held_rejection(order_event):
            return
        self._note_fills_due(order_event, raw)
        admission = self._admission
        status = int(order_event.status)
        hotpath = getattr(self, "hotpath_assembly", None)
        if hotpath is not None:
            reported = self._broker_terminal_fill(raw, int(order_event.submitted_qty))
            if status != _CANCELLED_STATUS or reported is not None:
                target = max(int(order_event.filled_qty), int(reported or 0))
                if status == _FIRST_TERMINAL_STATUS:
                    target = max(target, int(order_event.submitted_qty))
                hotpath.on_order_terminal(order_event, target)
            else:
                held, cancelled = self._broker_cancel_quantities(raw)
                hotpath.on_terminal_unconfirmed(order_event, order_quantity=held, cancel_quantity=cancelled)
        if admission is None:
            return
        key = str(getattr(order_event, "client_order_id", "") or "")
        cmd_id = admission.cmd_id_for(key) if key else None
        if cmd_id is None:
            return
        target = int(order_event.filled_qty)
        if status == _FIRST_TERMINAL_STATUS:
            target = max(target, int(order_event.submitted_qty), admission.quantity(cmd_id))
        elif status == _CANCELLED_STATUS:
            reported = self._broker_terminal_fill(raw, admission.quantity(cmd_id))
            if reported is None:
                admission.terminal_unknown(cmd_id, str(getattr(order_event, "order_id", "") or ""))
                return
            target = max(target, reported)
        admission.terminal_when_applied(cmd_id, target)

    def _note_fills_due(self, order_event: Any, raw: Any) -> None:
        """Tell the fill tracker when a terminal status reports more fills than have arrived."""
        expect = getattr(self._fill_tracker, "expect_fills", None)
        key = str(getattr(order_event, "client_order_id", "") or "")
        if not callable(expect) or not key:
            return
        status = int(order_event.status)
        submitted = int(order_event.submitted_qty)
        if status == _FIRST_TERMINAL_STATUS:
            expect(key, submitted)
        elif status == _CANCELLED_STATUS:
            expect(key, self._broker_terminal_fill(raw, submitted) or 0)

    def set_fill_tracker(self, tracker: Any) -> None:
        """Inject the object that finishes orders on fills.

        Needs ``async on_order_fill(order_key, qty) -> bool`` and
        ``filled_qty_for(order_key) -> int`` (``OrderAdapter`` provides both).
        """
        self._fill_tracker = tracker
        self._bind_admission()

    def _publish_order(self, order_event: Any) -> None:
        """Apply the same slot ownership rules during normal operation and shutdown."""
        if not getattr(order_event, "rejected_operation", "") and self._held_rejection(order_event):
            order_event.rejected_operation = "UNRESOLVED"
            order_event.remaining_qty = 0
        if not getattr(order_event, "rejected_operation", ""):
            self._apply_fill_ledger(order_event)
            self._release_slot_once(order_event)
        self._publish_nowait(order_event)

    def _apply_fill_ledger(self, order_event: Any) -> None:
        """Give an order status event the filled quantity the broker did not send.

        Without this ``remaining_qty`` equals the order quantity on every cancel
        or reject that follows a fill, and the strategy releases the pending slot
        a second time. Only ever raises ``filled_qty``: a broker that does send
        fills is left alone.
        """
        tracker = self._fill_tracker
        key = getattr(order_event, "client_order_id", "")
        if tracker is None or not key:
            return
        cum = tracker.filled_qty_for(key)
        if cum > order_event.filled_qty:
            order_event.filled_qty = cum
            order_event.remaining_qty = max(0, order_event.submitted_qty - cum)

    def _release_slot_once(self, order_event: Any) -> None:
        """Make a repeat terminal status release nothing.

        The strategy gives its pending slot back by ``remaining_qty`` on every
        CANCELLED / FAILED. An order that already ended -- cancelled, filled,
        given up by the TTL sweep -- and then gets another terminal (the broker
        rejecting a cancel retry) would free the slot a second time, which by then
        may belong to a newer quote. The tracker answers once per event, before
        it records this one, so the first terminal is never touched: a live
        FAILED for insufficient margin still releases. Status is left alone so
        the strategy still clears its cancel-in-flight bookkeeping.
        """
        tracker = self._fill_tracker
        key = getattr(order_event, "client_order_id", "")
        if tracker is None or not key or not is_order_terminal(order_event):
            return
        note = getattr(tracker, "note_terminal", None)
        if not callable(note) or note(key) is not True:
            return
        order_event.remaining_qty = 0
        with metric_write:
            self.metrics.order_repeat_terminal_total.labels(status=OrderStatus(order_event.status).name).inc()

    def set_risk_engine(self, risk_engine: object) -> None:
        """Set or replace the risk engine reference (late-bind from bootstrap)."""
        self._risk_engine = risk_engine
        self._bind_admission()

    def set_phantom_resolver(self, resolver: Callable[[Any], Optional[str]]) -> None:
        """Inject phantom order resolver for orphaned fill auto-reconciliation.

        The resolver takes a FillEvent and returns a strategy_id if the fill
        matches a known phantom order candidate (dispatch failed but order may
        have reached broker). Returns None if no match.
        """
        self._phantom_resolver = resolver

    def set_overflow_buf(self, buf: collections.deque) -> None:
        """Set or replace the overflow buffer (late-bind from system supervisor)."""
        self._overflow_buf = buf

    def _load_fill_dedup(self) -> None:
        """Load fill dedup window from disk on startup (restart-safe dedup).

        A damaged line leaves a hole in the window, so a replayed fill with that
        key would be booked twice. Skips are therefore counted and logged, split
        by where they sit (``tail`` = the last line, ``mid`` = one with good lines
        after it). The writer is temp+fsync+rename, so neither is an expected
        crash artefact: any skip is filesystem-level damage. The last line is the
        newest key, the one most likely to be replayed, so it is not downgraded.
        Dedup behaviour itself is unchanged.
        """
        self._fill_dedup_load_tail_skipped = 0
        self._fill_dedup_load_mid_skipped = 0
        path = self._fill_dedup_persist_path
        if not os.path.exists(path):
            return
        try:
            loaded = 0
            legacy = 0
            # Stream, holding one bad line back until the next line shows whether it was
            # the last: keys read before an I/O error stay in the window (those fills are
            # already booked), and the tail/mid split still needs no second pass.
            pending_bad = False
            try:
                with open(path, "rb") as f:
                    for raw in f:
                        raw = raw.strip()
                        if not raw:
                            continue
                        if pending_bad:
                            self._fill_dedup_load_mid_skipped += 1
                            pending_bad = False
                        try:
                            key = jsonfast.loads(raw)
                        except jsonfast.DecodeError:
                            key = None
                        if isinstance(key, str) and key:
                            if key.startswith(
                                (
                                    _FILL_DEDUP_KEY_PREFIX,
                                    _PREVIOUS_FILL_DEDUP_KEY_PREFIX,
                                    _ACCOUNTLESS_FILL_DEDUP_KEY_PREFIX,
                                )
                            ):
                                self._seen_fill_ids[key] = None
                                if not key.startswith(_FILL_DEDUP_KEY_PREFIX):
                                    self._loaded_versioned_legacy = True
                            else:
                                self._legacy_fill_ids.add(key)
                                legacy += 1
                            loaded += 1
                        else:
                            pending_bad = True
            finally:
                if pending_bad:
                    self._fill_dedup_load_tail_skipped += 1
            # Enforce max size
            while len(self._seen_fill_ids) > self._fill_dedup_max_size:
                self._seen_fill_ids.popitem(last=False)
            if self._fill_dedup_load_mid_skipped or self._fill_dedup_load_tail_skipped:
                logger.error(
                    "fill_dedup_load_corrupt_lines",
                    mid_skipped=self._fill_dedup_load_mid_skipped,
                    tail_skipped=self._fill_dedup_load_tail_skipped,
                    loaded=loaded,
                    path=path,
                )
            if self._legacy_fill_ids:
                self._legacy_fill_deadline_seconds = time.monotonic() + self._fill_dedup_legacy_ttl_seconds
                self._legacy_fill_boundary_ns = timebase.now_ns()
            logger.info(
                "fill_dedup_loaded",
                count=loaded,
                legacy=legacy,
                legacy_ttl_seconds=self._fill_dedup_legacy_ttl_seconds,
                path=path,
            )
        except Exception as exc:
            logger.warning("fill_dedup_load_failed", error=str(exc), path=path)

    def _is_legacy_fill_duplicate(self, fill: Any) -> bool:
        """Treat legacy identity matches conservatively as duplicates."""
        if not self._loaded_versioned_legacy and not self._legacy_fill_ids:
            return False

        old_ts = fill.match_ts_ns
        if 100_000_000_000_000_000 < old_ts <= 9_223_372_036_854_775_807:
            old_ts = int(float(old_ts))
        old_id = fill.fill_id
        if old_ts != fill.match_ts_ns and old_id.startswith("synth_"):
            synth_prefix = f"synth_{fill.symbol}|{fill.order_id}|{fill.side.name}|{fill.price}|{fill.qty}|"
            if old_id == f"{synth_prefix}{fill.match_ts_ns}":
                old_id = f"{synth_prefix}{old_ts}"

        suffix = f"{fill.symbol}|{fill.order_id}|{fill.side}|{fill.price}|{fill.qty}|{fill.match_ts_ns}|{fill.fill_id}"
        previous_key = f"{_PREVIOUS_FILL_DEDUP_KEY_PREFIX}{len(fill.account_id)}:{fill.account_id}|{suffix}"
        accountless_key = f"{_ACCOUNTLESS_FILL_DEDUP_KEY_PREFIX}{suffix}"
        if previous_key in self._seen_fill_ids:
            with metric_write:
                self.metrics.duplicate_fill_total.inc()
            return True
        v2_exact = accountless_key in self._seen_fill_ids
        v3_rounded = v2_rounded = False
        if old_ts != fill.match_ts_ns:
            suffix = f"{fill.symbol}|{fill.order_id}|{fill.side}|{fill.price}|{fill.qty}|{old_ts}|{old_id}"
            previous_key = f"{_PREVIOUS_FILL_DEDUP_KEY_PREFIX}{len(fill.account_id)}:{fill.account_id}|{suffix}"
            accountless_key = f"{_ACCOUNTLESS_FILL_DEDUP_KEY_PREFIX}{suffix}"
            v3_rounded = previous_key in self._seen_fill_ids
            v2_rounded = accountless_key in self._seen_fill_ids
        broker_id = bool(fill.fill_id) and not fill.fill_id.startswith("synth_")
        if v3_rounded and broker_id:
            with metric_write:
                self.metrics.duplicate_fill_total.inc()
            return True
        if v2_exact or v2_rounded or v3_rounded:
            with metric_write:
                self.metrics.duplicate_fill_total.inc()
            logger.warning("fill_dedup_legacy_identity_ambiguous")
            return True
        legacy = self._legacy_fill_ids
        if not legacy:
            return False
        if time.monotonic() >= self._legacy_fill_deadline_seconds:
            legacy.clear()
            logger.info(
                "fill_dedup_legacy_window_expired",
                legacy_ttl_seconds=self._fill_dedup_legacy_ttl_seconds,
            )
            return False
        fill_id = fill.fill_id
        if not fill_id or (fill_id not in legacy and old_id not in legacy):
            return False
        if not 0 < fill.match_ts_ns < self._legacy_fill_boundary_ns:
            return False
        with metric_write:
            self.metrics.duplicate_fill_total.inc()
        logger.warning(
            "duplicate_fill_skipped_legacy",
            fill_id=fill_id,
            symbol=fill.symbol,
            order_id=fill.order_id,
        )
        return True

    def persist_fill_dedup(self) -> None:
        """Persist fill dedup window to disk atomically (temp+fsync+rename).

        Called during graceful shutdown. Safe to call from thread pool.

        Serialised on ``_fill_dedup_io_lock``, which covers the snapshot as well
        as the write: ``_maybe_persist_fill_dedup`` hands this to the default
        executor, whose pool has many workers, so two checkpoints can run at
        once and the rename that lands last wins. Snapshotting inside the lock
        makes the last writer necessarily the one holding the newest window.
        """
        with self._fill_dedup_io_lock:
            self._persist_fill_dedup_locked()

    def _persist_fill_dedup_locked(self) -> None:
        path = self._fill_dedup_persist_path
        # Snapshot under CPython GIL atomicity
        keys_snapshot = list(self._seen_fill_ids.keys())
        try:
            persist_dir = os.path.dirname(path) or "."
            os.makedirs(persist_dir, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(suffix=".tmp", dir=persist_dir)
            # M2 (2026-04-25): finally-cleanup so orphan tmpfiles don't
            # accumulate when the worker dies between fsync and rename.
            try:
                with os.fdopen(fd, "wb") as f:
                    for key in keys_snapshot:
                        f.write(jsonfast.dumps(key) + b"\n")
                    f.flush()
                    os.fsync(f.fileno())
                os.rename(tmp_path, path)
            finally:
                if os.path.exists(tmp_path):
                    try:
                        os.unlink(tmp_path)
                    except OSError:
                        pass
            logger.info("fill_dedup_persisted", count=len(keys_snapshot), path=path)
        except Exception as exc:
            logger.warning("fill_dedup_persist_failed", error=str(exc), path=path)

    def _maybe_persist_fill_dedup(self, *, force: bool = False) -> None:
        """Throttle fill dedup checkpointing to bound crash-recovery loss.

        Offloads the synchronous fsync to the default thread pool executor.
        This ran inline on the event loop, once per second for as long as fills
        kept arriving, which is a blocking write on the loop that also carries
        market data and order dispatch (Constitution Law 3). The order_id_map
        twin was offloaded for exactly this reason; this one was not.
        """
        now_s = time.monotonic()
        if not force and self._fill_dedup_persist_interval_s > 0:
            if (now_s - self._fill_dedup_last_persist_seconds) < self._fill_dedup_persist_interval_s:
                # Leading-edge-only throttling dropped this write and nothing
                # retried it, so the last fill before a crash reached disk only
                # if another fill happened to arrive after it -- and a restart
                # then re-processes a fill already applied to the position.
                # Same defect, and same fix, as the order_id_map checkpoint.
                self._schedule_trailing_fill_dedup_persist(now_s)
                return
        self._cancel_trailing_fill_dedup_persist()
        self._fill_dedup_last_persist_seconds = now_s
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # No running loop (shutdown or a sync caller) — persist inline.
            self.persist_fill_dedup()
            return
        future = loop.run_in_executor(None, self.persist_fill_dedup)
        self._fill_dedup_persist_futures.add(future)
        future.add_done_callback(self._fill_dedup_persist_futures.discard)

    def _schedule_trailing_fill_dedup_persist(self, now_seconds: float) -> None:
        """Arm a one-shot flush for the end of the current throttle window."""
        if self._fill_dedup_trailing_handle is not None:
            return  # already armed; it will capture this write too
        delay = max(0.0, self._fill_dedup_persist_interval_s - (now_seconds - self._fill_dedup_last_persist_seconds))
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # Nothing to defer onto; the next call persists. The router always
            # runs under a loop in production, which is where the dropped
            # trailing write actually cost us.
            return
        self._fill_dedup_trailing_handle = loop.call_later(delay, self._run_trailing_fill_dedup_persist)

    def _run_trailing_fill_dedup_persist(self) -> None:
        self._fill_dedup_trailing_handle = None
        self._maybe_persist_fill_dedup(force=True)

    def _cancel_trailing_fill_dedup_persist(self) -> None:
        handle = self._fill_dedup_trailing_handle
        if handle is not None:
            handle.cancel()
            self._fill_dedup_trailing_handle = None

    async def flush_fill_dedup(self) -> None:
        """Wait for every dedup checkpoint already scheduled to reach disk."""
        pending = [f for f in tuple(self._fill_dedup_persist_futures) if not f.done()]
        if not pending:
            return
        # ``return_exceptions`` because the write logs and swallows its own
        # failures: a shutdown must not be aborted by one.
        await asyncio.gather(*pending, return_exceptions=True)

    def _realized_before(self, fill: Any) -> int:
        """Realized PnL the fill's position carries before it, the baseline of its delta.

        ``PositionStore.realized_before_fill`` includes the recovered lot a
        first fill is seeded from; reading ``positions`` alone booked that
        lot's history as today's PnL (Codex review of B0-B6, 2026-10-24).
        The fallback serves test doubles. Read under ``_fill_lock`` (Wave 3,
        2026-04-25) so a concurrent ``on_fill_async`` cannot tear it.
        """
        store = self.position_store
        if isinstance(store, PositionStore):
            return store.realized_before_fill(fill)
        pos_key = f"{fill.account_id}:{fill.strategy_id}:{fill.symbol}"
        fill_lock = getattr(store, "_fill_lock", None)
        if fill_lock is not None:
            with fill_lock:
                pos = store.positions.get(pos_key)
        else:
            pos = store.positions.get(pos_key)
        return pos.realized_pnl_scaled if pos is not None else 0

    def _register_fill_dedup_key(self, dedup_key: str) -> None:
        self._seen_fill_ids[dedup_key] = None
        if len(self._seen_fill_ids) > self._fill_dedup_max_size:
            self._seen_fill_ids.popitem(last=False)  # evict oldest
        self._maybe_persist_fill_dedup()
        self._counted_fills[key_digest(dedup_key)] = None
        if len(self._counted_fills) > APPLIED_FILLS_MAX:
            self._counted_fills.popitem(last=False)

    def counted_fills(self) -> list[str] | None:
        """Digests of the fills the daily-loss accumulators include; None when that is not known.

        Saved in the same document as the accumulators. They are written every second and
        the position checkpoint every minute, so after a crash a fill can be missing from
        the positions and already be in the day's loss.
        """
        return list(self._counted_fills) if self._counted_fills_known else None

    def restore_counted_fills(self, digests: Any) -> None:
        """Load what ``counted_fills`` returned before the restart; anything else means not known."""
        if not isinstance(digests, list) or not all(isinstance(digest, str) for digest in digests):
            self._counted_fills_known = False
            return
        for digest in digests:
            self._counted_fills[digest] = None

    def normalize_deal(self, record: Any) -> Optional[FillEvent]:
        """A listed broker deal read exactly as the live deal callback would be."""
        return self.normalizer.normalize_fill(RawExecEvent("deal", {"payload": record}, timebase.now_ns()))

    def submit_proven_fills(self, fills: list[FillEvent], generation: int) -> asyncio.Future[str] | None:
        """Queue fills proven missing at ``generation`` behind the live deals; None when the queue is full.

        A live deal between its dedup check and its application would not be seen by anything
        outside this router, so the repair takes its turn in the same queue.
        """
        done: asyncio.Future[str] = asyncio.get_running_loop().create_future()
        request = ProvenFills(fills, generation, done)
        try:
            self.raw_queue.put_nowait(RawExecEvent(PROVEN_FILLS_TOPIC, {"request": request}, timebase.now_ns()))
        except asyncio.QueueFull:
            return None
        return done

    def _apply_proven_fills(self, request: ProvenFills) -> None:
        """Apply the fills in one step of the event loop, or none of them.

        The dedup window is not consulted: it is saved every second, so after a crash it
        names fills whose position change was lost. What the book holds is what the proof
        was made against, and ``generation`` says it has not changed since.
        """
        from hft_platform.execution.fill_dlq import get_orphaned_fill_dlq  # noqa: PLC0415

        if request.done.done():
            return
        if self.position_store.fill_generation != request.generation:
            request.done.set_result("a fill was applied after the proof was made")
            return
        if get_orphaned_fill_dlq().pending_reconciliation_count:
            request.done.set_result("a fill of uncertain application is held for reconciliation")
            return
        outcome = "applying the proven fills failed; the book is no longer known"
        try:
            for fill in request.fills:
                self._apply_proven_fill(fill)
            outcome = ""
        finally:
            request.done.set_result(outcome)

    def _apply_proven_fill(self, fill: FillEvent) -> None:
        """One proven fill through the same store, dedup, admission and daily-loss steps as a live one.

        Not published or recorded: strategies are seeded with the final position when
        recovery arms, and ``StartupReconciler`` writes the missing ``hft.fills`` row.
        """
        dedup_key = fill_dedup_key(fill)
        counted = key_digest(dedup_key) in self._counted_fills
        before = self._realized_before(fill)
        delta = self.position_store.on_fill(fill)
        self._register_fill_dedup_key(dedup_key)
        self._trace_fill("execution_applied", fill)
        self._admission_fill_applied(fill, fill.client_order_id)
        pnl_delta = _net_pnl_delta(delta.realized_pnl - before, fill)
        notify = getattr(self._risk_engine, "notify_fill_pnl", None)
        gain_counts = self._counted_fills_known and self._traded_today(fill)
        if callable(notify) and not counted and (pnl_delta < 0 or (pnl_delta and gain_counts)):
            notify(fill.strategy_id, pnl_delta)

    def _traded_today(self, fill: FillEvent) -> bool:
        """A gain made before the daily-loss boundary must not add room to today's limit."""
        boundary = getattr(self._risk_engine, "daily_loss_boundary_ns", None)
        return not callable(boundary) or int(fill.match_ts_ns) >= boundary()

    def _backfill_order_id_map(self, raw: RawExecEvent) -> bool:
        """Extract broker IDs from order callback and backfill order_id_map.

        Shioaji's place_order() returns a Trade object with empty ordno/seqno.
        These fields are only populated in the subsequent order callback.
        This method extracts ALL broker IDs from the order callback payload,
        finds the order_key via any already-registered ID (e.g. ``order.id``),
        and registers the remaining IDs so deal callbacks can resolve strategy_id.
        """
        d = raw.data
        if isinstance(d, dict) and "payload" in d:
            d = d.get("payload", d)
        if not isinstance(d, dict):
            return False
        order_section = d.get("order", {}) if isinstance(d.get("order"), dict) else {}
        status_section = d.get("status", {}) if isinstance(d.get("status"), dict) else {}
        # Gather every candidate broker ID from the payload. ``ordno`` never repeats;
        # ``seqno`` / ``id`` are recycled by the broker, so they are kept apart.
        _id_fields = ("id", "seqno", "seq_no", "ordno", "ord_no", "order_id")
        strong_names = set(self.normalizer.field_map.order_id_keys())
        strong_ids: list[str] = []
        weak_ids: list[str] = []
        for src in (d, order_section, status_section):
            for key in _id_fields:
                val = src.get(key) if isinstance(src, dict) else getattr(src, key, None)
                if val and str(val) not in strong_ids and str(val) not in weak_ids:
                    (strong_ids if key in strong_names else weak_ids).append(str(val))
        if not strong_ids and not weak_ids:
            return False
        # Find order_key from any already-registered ID. Before 2026-10-06 any id
        # counted: an ack whose recycled seqno matched an order that had ended 11 h
        # earlier was bound to THAT order (``R47_MAKER_TMF:6145``, 09:35), R47 then
        # tracked and tried to cancel a key that no longer existed, and the order
        # filled. A recycled id now claims an order only while it is live.
        order_key = None
        resolver = self.normalizer.order_id_resolver
        for candidate in (*strong_ids, *weak_ids):
            mapped = resolver.order_id_map.get(candidate)
            if mapped:
                resolved = resolver.normalize_order_key(mapped)
                if resolved and (candidate in strong_ids or resolver.key_is_live(resolved)):
                    order_key = resolved
                    break
        if not order_key:
            return False
        # Register all extracted IDs under the same order_key. A recycled id still
        # bound to an order that has ended is repointed; one bound to a live order
        # is left alone.
        # P0-E1: acquire the resolver's lock (injected by bootstrap, shared
        # with OrderAdapter._order_id_map_lock) so this backfill writer is
        # mutually exclusive with broker-thread readers in ``_on_exec``.
        # P1-8: emit a per-write debug log mirroring OrderAdapter's
        # ``_set_order_id_mapping`` so every writer site is greppable under
        # the ``order_id_map_set`` event with a stable ``source=`` tag.
        changed = False
        newly_mapped: list[str] = []
        with resolver.lock:
            for broker_id in (*strong_ids, *weak_ids):
                current = resolver.order_id_map.get(broker_id)
                stale = (
                    current is not None
                    and broker_id in weak_ids
                    and resolver.normalize_order_key(current) != order_key
                    and not resolver.key_is_live(resolver.normalize_order_key(current))
                )
                if current is None or stale:
                    resolver.order_id_map[broker_id] = order_key
                    logger.debug(
                        "order_id_map_set",
                        token=broker_id,
                        order_key=order_key,
                        source="execution_router_backfill",
                    )
                    changed = True
                    newly_mapped.append(broker_id)
        if changed:
            # Collected as the ids are actually written. The old expression
            # recomputed the list AFTER the mutations, from a predicate that
            # every already-correct entry also satisfies
            # (``order_id_map.get(i) == order_key``), so ids that were already
            # mapped were reported as new and the log could not be used to see
            # what a backfill actually did.
            logger.debug(
                "order_id_map_backfilled",
                order_key=order_key,
                new_ids=newly_mapped,
            )
        return changed

    def _resolve_order_key_for_fill(self, fill: Any) -> str | None:
        client_order_id = str(getattr(fill, "client_order_id", "") or "")
        if client_order_id:
            return client_order_id
        order_id = str(getattr(fill, "order_id", "") or "")
        if not order_id:
            return None
        return self.normalizer.order_id_resolver.resolve_order_key_candidate(order_id)

    async def _finish_filled_order(self, fill: Any, order_key: str | None, *, phantom_claimed: bool = False) -> None:
        """Tell the fill tracker which order traded, or keep the fill for it to match later.

        The key is looked up again: the order's Trade may have been registered while
        the fill was being applied. A fill still without one beat its own
        ``place_order`` answer (``OrderAdapter.note_unmatched_fill``). A fill a
        phantom claimed is left out: that claim enters it in the ledger itself.
        """
        tracker = self._fill_tracker
        if tracker is None:
            return
        key = order_key or self._resolve_order_key_for_fill(fill)
        if key is not None:
            await tracker.on_order_fill(key, int(fill.qty))
            return
        note = getattr(tracker, "note_unmatched_fill", None)
        if callable(note) and not phantom_claimed:
            note(str(getattr(fill, "order_id", "") or ""), int(fill.qty))

    def _tracing(self) -> bool:
        return getattr(getattr(self, "_trace_sampler", None), "enabled", False) is True

    def _trace_unread(self, stage: str, raw: RawExecEvent) -> None:
        """Record a broker callback the normalizer refused; its order cannot be named, only its arrival."""
        try:
            self._trace_sampler.emit_always(
                stage=stage,
                trace_id=f"unread-{stage}:{raw.ingest_ts_ns}:{timebase.now_ns()}",
                payload={"normalized": False, "ingest_ts_ns": raw.ingest_ts_ns, "correlation": "unresolved"},
            )
        except Exception as exc:
            logger.warning("execution_trace_emit_failed", stage=stage, error_type=type(exc).__name__)

    def _trace_deal(self, raw: RawExecEvent, fill: Any) -> None:
        """Record every broker deal at the edge, before deduplication and including one that cannot be read."""
        if fill:
            self._trace_fill("fill", fill)
        else:
            self._trace_unread("fill", raw)

    def _trace_order_status(self, raw: RawExecEvent, event: Any) -> None:
        """Join a broker order-status callback to its order before a terminal status retires the mapping."""
        if not event:
            self._trace_unread("order_status", raw)
            return
        try:
            order_key = self._resolve_order_key_for_fill(event) or ""
            trace_id = self._cmd_trace_id_map.get(order_key, "")
            self._trace_sampler.emit_always(
                stage="order_status",
                trace_id=trace_id or f"unresolved-order-status:{timebase.now_ns()}",
                payload={
                    "strategy_id": event.strategy_id,
                    "symbol": event.symbol,
                    "client_order_id": order_key,
                    "status": int(event.status),
                    "filled_qty": event.filled_qty,
                    "remaining_qty": event.remaining_qty,
                    "rejected_operation": event.rejected_operation,
                    "broker_ts_ns": event.broker_ts_ns,
                    "ingest_ts_ns": event.ingest_ts_ns,
                    "correlation": "linked" if trace_id else "unresolved",
                },
            )
        except Exception as exc:
            logger.warning("execution_trace_emit_failed", stage="order_status", error_type=type(exc).__name__)

    def _trace_fill(self, stage: str, fill: Any) -> None:
        """Join every fill path before terminal callbacks can retire metadata."""
        try:
            sampler = getattr(self, "_trace_sampler", None)
            if sampler is None or not sampler.enabled:
                return
            order_key = self._resolve_order_key_for_fill(fill)
            if order_key is not None:
                fill.client_order_id = order_key
                original_trace = self._cmd_trace_id_map.get(order_key, "")
                if original_trace:
                    fill.trace_id = original_trace
            if not fill.trace_id:
                fill.trace_id = f"unresolved-fill:{timebase.now_ns()}"
            sampler.emit_always(
                stage=stage,
                trace_id=fill.trace_id,
                payload={
                    "strategy_id": fill.strategy_id,
                    "symbol": fill.symbol,
                    "client_order_id": fill.client_order_id,
                    "price": fill.price,
                    "qty": fill.qty,
                    "match_ts_ns": fill.match_ts_ns,
                    "ingest_ts_ns": fill.ingest_ts_ns,
                    "correlation": "unresolved" if fill.trace_id.startswith("unresolved-fill:") else "linked",
                },
            )
        except Exception as exc:
            logger.warning("execution_trace_emit_failed", stage=stage, error_type=type(exc).__name__)

    async def run(self) -> None:
        self.running = True
        ticker = asyncio.create_task(self._periodic_dlq_retry_ticks(), name="execution_dlq_retry_ticker")
        try:
            await self._run_router_loop()
        finally:
            ticker.cancel()
            try:
                await ticker
            except asyncio.CancelledError:
                pass

    @staticmethod
    async def _sync_orphaned_fills() -> None:
        from hft_platform.execution.fill_dlq import _dlq

        if _dlq is not None and _dlq.needs_sync:
            await asyncio.to_thread(_dlq.sync)

    async def _periodic_dlq_retry_ticks(self) -> None:
        """Enqueue at most one retry tick to serialize retries with fills."""
        while self.running:
            await asyncio.sleep(1)
            if not self.running:
                break
            await self._sync_orphaned_fills()
            try:
                from hft_platform.execution.fill_dlq import get_orphaned_fill_dlq

                dlq = get_orphaned_fill_dlq()
                with metric_write:
                    self.metrics.orphaned_fills_pending.set(dlq.unresolved_count)
                if not dlq.count or self._dlq_retry_tick_pending:
                    continue
                tick = RawExecEvent(topic="_dlq_retry_tick", data={}, ingest_ts_ns=timebase.now_ns())
                try:
                    self.raw_queue.put_nowait(tick)
                except asyncio.QueueFull:
                    logger.warning("fill_dlq_retry_tick_queue_full")
                else:
                    self._dlq_retry_tick_pending = True
            except Exception as exc:
                with metric_write:
                    self.metrics.execution_router_errors_total.inc()
                logger.error("fill_dlq_retry_ticker_failed", error=str(exc))

    async def _run_router_loop(self) -> None:
        self.running = True
        logger.info("ExecutionRouter started")
        with metric_write:
            self.metrics.execution_router_alive.set(1)
        with metric_write:
            self.metrics.execution_router_heartbeat_ts.set(timebase.now_s())
        while self.running:
            try:
                raw: RawExecEvent = await self.raw_queue.get()
                # D1: Drain overflow buffer back into main queue when space is available
                if self._overflow_buf:
                    while self._overflow_buf and not self.raw_queue.full():
                        self.raw_queue.put_nowait(self._overflow_buf.popleft())
                        with metric_write:
                            self.metrics.exec_overflow_drained_total.inc()
                now_ns = timebase.now_ns()
                if raw.ingest_ts_ns:
                    with metric_write:
                        self.metrics.execution_router_lag_ns.observe(now_ns - raw.ingest_ts_ns)
                with metric_write:
                    self.metrics.execution_router_heartbeat_ts.set(timebase.now_s())

                order_ids_changed = False
                if raw.topic == "_dlq_retry_tick":
                    self._dlq_retry_tick_pending = False
                    self._events_since_dlq_retry = 0
                    await self._retry_orphaned_fills()
                    continue
                if raw.topic == PROVEN_FILLS_TOPIC:
                    self._apply_proven_fills(raw.data["request"])
                    continue
                if raw.topic == "order":
                    order_ids_changed = self._backfill_order_id_map(raw)
                    order_event = self.normalizer.normalize_order(raw)
                    if self._tracing():
                        self._trace_order_status(raw, order_event)
                    if order_event:
                        self._publish_order(order_event)

                        # Direct order recording safety net: bypass RingBufferBus
                        # to prevent order events from being overwritten by tick
                        # flood before _recorder_bridge consumes them.
                        if self._recorder_queue is not None and self._symbol_metadata is not None:
                            from hft_platform.recorder.mapper import map_event_to_record  # noqa: PLC0415

                            _mapped = map_event_to_record(order_event, self._symbol_metadata, self._price_codec)
                            if _mapped:
                                _topic, _payload = _mapped
                                try:
                                    self._recorder_queue.put_nowait({"topic": _topic, "data": _payload})
                                except asyncio.QueueFull:
                                    with metric_write:
                                        self.metrics.recorder_exec_drops_total.labels(topic="orders").inc()
                                    logger.warning("recorder_queue_full", topic="orders", event_type="order")
                                    self._wal_fallback_write(_topic, _payload)

                        # OrderStatus 3=FILLED, 4=CANCELLED, 5=FAILED
                        if is_order_terminal(order_event):
                            self._admission_order_terminal(order_event, raw)
                            handler = self.terminal_handler
                            if callable(handler):
                                result = handler(order_event.strategy_id, order_event.order_id)
                                if inspect.iscoroutine(result):
                                    _create_task_with_error_handling(
                                        result,
                                        name=f"terminal_handler:{order_event.strategy_id}:{order_event.order_id}",
                                    )
                            elif hasattr(handler, "on_terminal_state"):
                                method = handler.on_terminal_state
                                result = method(order_event.strategy_id, order_event.order_id)
                                if inspect.iscoroutine(result):
                                    _create_task_with_error_handling(
                                        result,
                                        name=f"terminal_state:{order_event.strategy_id}:{order_event.order_id}",
                                    )

                elif raw.topic == "deal":
                    fill_event = self.normalizer.normalize_fill(raw)
                    if self._tracing():
                        self._trace_deal(raw, fill_event)
                    if fill_event is None:
                        # M3/M4: normalization failed (missing account, parse error, etc.)
                        # Persist raw event data to exec overflow DLQ for later recovery.
                        with metric_write:
                            self.metrics.fill_normalization_failed_total.inc()
                        self._wal_fallback_write("deal_normalization_failed", raw.data)
                        continue
                    if fill_event:
                        self._trace_fill("execution_fill", fill_event)
                        # Fill deduplication: prevent double-counting on broker reconnect.
                        # The key is the deal's identity (fill_dedup_key), not the
                        # order-scoped broker seqno the paper server reissues.
                        _dedup_key = fill_dedup_key(fill_event)
                        if _dedup_key in self._seen_fill_ids:
                            with metric_write:
                                self.metrics.duplicate_fill_total.inc()
                            logger.warning(
                                "duplicate_fill_skipped",
                                fill_digest=_fill_log_digest(fill_event),
                            )
                            continue
                        if self._is_legacy_fill_duplicate(fill_event):
                            continue
                        # The key is registered only once the fill has reached the
                        # position store (below). Registering here, before the
                        # UNKNOWN branch, left an orphan's own key in the window, so
                        # _retry_orphaned_fills later dropped the resolved fill as a
                        # duplicate; and a fill whose apply raised was marked seen
                        # without ever being applied, so a replay could not fix it.
                        with metric_write:
                            self.metrics.fills_total.inc()
                        _phantom_claimed = fill_event.strategy_id == "UNKNOWN"
                        if _phantom_claimed:
                            # Attempt phantom order reconciliation before DLQ.
                            # Phantom orders are dispatch-failed orders that may have
                            # actually reached the broker (e.g., timeout after send).
                            _phantom_resolved = False
                            if self._phantom_resolver is not None:
                                try:
                                    _phantom_strat = self._phantom_resolver(fill_event)
                                    if _phantom_strat and _phantom_strat != "UNKNOWN":
                                        fill_event = dataclasses.replace(fill_event, strategy_id=_phantom_strat)
                                        _phantom_resolved = True
                                        # ``orphaned_fill_total`` is declared as "Orphaned fills
                                        # routed to DLQ" and is NOT bumped here: this branch is the
                                        # one where the fill was successfully attributed back to
                                        # its strategy, so nothing was orphaned. It used to bump
                                        # both counters, which made a recovery indistinguishable
                                        # from a loss and fired OrphanedFillDetected
                                        # (increase(orphaned_fill_total[5m]) > 0) on a correct
                                        # outcome. Measured on THESHOW 2026-09-10: 4 increments,
                                        # of which 2 were reconciliations -- half the warnings
                                        # that alert sent were reporting the recovery working.
                                        with metric_write:
                                            self.metrics.phantom_fill_reconciled_total.inc()
                                        logger.warning(
                                            "orphaned_fill_phantom_reconciled",
                                            symbol=fill_event.symbol,
                                            order_id=fill_event.order_id,
                                            resolved_strategy=_phantom_strat,
                                        )
                                except Exception as _phantom_exc:  # noqa: BLE001
                                    logger.warning(
                                        "phantom_resolver_error",
                                        error=str(_phantom_exc),
                                        symbol=fill_event.symbol,
                                    )
                            if not _phantom_resolved:
                                from hft_platform.execution.fill_dlq import get_orphaned_fill_dlq

                                dlq = get_orphaned_fill_dlq()
                                dlq.add(fill_event)
                                with metric_write:
                                    self.metrics.orphaned_fill_total.inc()
                                logger.warning(
                                    "Orphaned fill routed to DLQ",
                                    symbol=fill_event.symbol,
                                    order_id=fill_event.order_id,
                                )
                                # Bug #32-B: even orphaned fills must be persisted to
                                # ClickHouse so forensic queries on hft.fills can see
                                # the complete trade record. strategy_id stays "UNKNOWN"
                                # — downstream tools filter on it. Without this write,
                                # the platform's hft.fills row count diverges from the
                                # broker's actual fill count (today: 70 vs 106).
                                if self._recorder_queue is not None and self._symbol_metadata is not None:
                                    from hft_platform.recorder.mapper import map_event_to_record  # noqa: PLC0415

                                    _orphan_mapped = map_event_to_record(
                                        fill_event, self._symbol_metadata, self._price_codec
                                    )
                                    if _orphan_mapped:
                                        _o_topic, _o_payload = _orphan_mapped
                                        try:
                                            self._recorder_queue.put_nowait({"topic": _o_topic, "data": _o_payload})
                                        except asyncio.QueueFull:
                                            with metric_write:
                                                self.metrics.recorder_exec_drops_total.labels(topic="fills").inc()
                                            self._wal_fallback_write(_o_topic, _o_payload)
                                continue

                        # Observe e2e order-to-fill latency (SLO-2)
                        _order_key = self._resolve_order_key_for_fill(fill_event)
                        if _order_key is not None:
                            _cmd_created_ns = self._cmd_created_ns_map.get(_order_key, 0)
                            if _cmd_created_ns > 0:
                                _latency_ns = fill_event.ingest_ts_ns - _cmd_created_ns
                                if _latency_ns > 0:
                                    with metric_write:
                                        self.metrics.e2e_order_latency_ns.observe(_latency_ns)

                        # TCA: enrich FillEvent with decision/arrival prices
                        if _order_key is not None:
                            fill_event.client_order_id = _order_key
                            _tca = self._cmd_tca_map.get(_order_key)
                            if _tca is not None:
                                fill_event.decision_price = _tca[0]
                                fill_event.arrival_price = _tca[1]
                            # L8: enrich trace_id (empty fallback → no explanation row)
                            _trace = self._cmd_trace_id_map.get(_order_key, "")
                            if _trace:
                                fill_event.trace_id = _trace

                        _pre_realized = self._realized_before(fill_event) if self._risk_engine is not None else 0

                        if hasattr(self.position_store, "on_fill_async"):
                            delta = await self.position_store.on_fill_async(fill_event)
                        else:
                            delta = self.position_store.on_fill(fill_event)
                        self._register_fill_dedup_key(_dedup_key)
                        self._trace_fill("execution_applied", fill_event)
                        self._admission_fill_applied(fill_event, _order_key)

                        if self._risk_engine is not None:
                            pnl_delta = _net_pnl_delta(delta.realized_pnl - _pre_realized, fill_event)
                            if pnl_delta != 0:
                                notify = getattr(self._risk_engine, "notify_fill_pnl", None)
                                if callable(notify):
                                    notify(fill_event.strategy_id, pnl_delta)

                        publish_many_nowait = getattr(self.bus, "publish_many_nowait", None)
                        if publish_many_nowait:
                            publish_many_nowait([delta, fill_event])
                        else:
                            self._publish_nowait(delta)
                            self._publish_nowait(fill_event)

                        # Direct fill recording safety net: bypass RingBufferBus to prevent
                        # fills from being overwritten by tick flood before _recorder_bridge
                        # consumes them. Recording must never block the execution path.
                        if self._recorder_queue is not None and self._symbol_metadata is not None:
                            from hft_platform.recorder.mapper import map_event_to_record  # noqa: PLC0415

                            _mapped = map_event_to_record(fill_event, self._symbol_metadata, self._price_codec)
                            if _mapped:
                                _topic, _payload = _mapped
                                try:
                                    self._recorder_queue.put_nowait({"topic": _topic, "data": _payload})
                                except asyncio.QueueFull:
                                    with metric_write:
                                        self.metrics.recorder_exec_drops_total.labels(topic="fills").inc()
                                    logger.warning("recorder_queue_full", topic="fills", event_type="fill")
                                    self._wal_fallback_write(_topic, _payload)

                        # After TCA enrichment and recording, which read the per-order
                        # maps this call clears. Must never break the execution path.
                        try:
                            await self._finish_filled_order(fill_event, _order_key, phantom_claimed=_phantom_claimed)
                        except Exception as _ft_exc:  # noqa: BLE001
                            logger.warning("fill_tracker_error", error=str(_ft_exc), order_key=_order_key)

                # Periodically retry orphaned fills from DLQ
                self._events_since_dlq_retry += 1
                if order_ids_changed:
                    from hft_platform.execution.fill_dlq import _dlq

                    if _dlq is not None and _dlq.count:
                        self._events_since_dlq_retry = 0
                        await self._retry_orphaned_fills()
                if self._events_since_dlq_retry >= self._dlq_retry_interval:
                    self._events_since_dlq_retry = 0
                    await self._retry_orphaned_fills()

            except asyncio.CancelledError:
                break
            except Exception as e:  # noqa: BLE001 — supervisor catch-all
                with metric_write:
                    self.metrics.execution_router_errors_total.inc()
                logger.error("ExecutionRouter Error", error=str(e))
            finally:
                try:
                    self.raw_queue.task_done()
                except ValueError:
                    pass  # task_done called too many times
        with metric_write:
            self.metrics.execution_router_alive.set(0)

    async def stop(self, drain_timeout_s: float = 2.0) -> int:
        """Graceful shutdown: stop accepting new events and drain remaining queue items.

        Returns the number of events drained during shutdown.
        """
        self.running = False
        drained = 0
        import asyncio as _asyncio

        deadline = time.monotonic_ns() + int(drain_timeout_s * 1_000_000_000)
        shutdown_wal_tasks: list[asyncio.Future[Any]] = []

        def _shutdown_wal(topic: str, payload: Any) -> None:
            task = self._wal_fallback_write(topic, payload)
            if isinstance(task, asyncio.Future):
                shutdown_wal_tasks.append(task)

        while time.monotonic_ns() < deadline:
            if self._overflow_buf and not self.raw_queue.full():
                self.raw_queue.put_nowait(self._overflow_buf.popleft())
                with metric_write:
                    self.metrics.exec_overflow_drained_total.inc()
            try:
                raw = self.raw_queue.get_nowait()
            except _asyncio.QueueEmpty:
                break
            try:
                if raw.topic == "_dlq_retry_tick":
                    self._dlq_retry_tick_pending = False
                elif raw.topic == "order":
                    self._backfill_order_id_map(raw)
                    order_event = self.normalizer.normalize_order(raw)
                    if self._tracing():
                        self._trace_order_status(raw, order_event)
                    if order_event:
                        self._publish_order(order_event)
                        if is_order_terminal(order_event):
                            self._admission_order_terminal(order_event, raw)
                            handler = self.terminal_handler
                            if callable(handler):
                                result = handler(order_event.strategy_id, order_event.order_id)
                                if inspect.iscoroutine(result):
                                    await result  # DECISION-004: stop() is async, so await is safe
                            elif hasattr(handler, "on_terminal_state"):
                                method = handler.on_terminal_state
                                result = method(order_event.strategy_id, order_event.order_id)
                                if inspect.iscoroutine(result):
                                    await result
                        drained += 1
                        logger.info(
                            "shutdown_drain_order",
                            order_id=order_event.order_id,
                            status=order_event.status,
                        )
                elif raw.topic == "deal":
                    fill_event = self.normalizer.normalize_fill(raw)
                    if self._tracing():
                        self._trace_deal(raw, fill_event)
                    if fill_event is None:
                        with metric_write:
                            self.metrics.fill_normalization_failed_total.inc()
                        _shutdown_wal("deal_normalization_failed", raw.data)
                        continue
                    if fill_event:
                        self._trace_fill("execution_fill", fill_event)
                        _dedup_key = fill_dedup_key(fill_event)
                        if _dedup_key in self._seen_fill_ids:
                            continue
                        if self._is_legacy_fill_duplicate(fill_event):
                            continue
                        # Same UNKNOWN check as main loop — route to DLQ instead of
                        # creating ghost positions with strategy_id="UNKNOWN".
                        if fill_event.strategy_id == "UNKNOWN":
                            # Attempt phantom resolution before DLQ (same as main loop)
                            _sd_phantom_resolved = False
                            if self._phantom_resolver is not None:
                                try:
                                    _sd_strat = self._phantom_resolver(fill_event)
                                    if _sd_strat and _sd_strat != "UNKNOWN":
                                        fill_event = dataclasses.replace(fill_event, strategy_id=_sd_strat)
                                        _sd_phantom_resolved = True
                                        # Counted for the same reason the main loop counts it:
                                        # a reconciliation that leaves no trace looks identical
                                        # to a fill that never arrived.
                                        with metric_write:
                                            self.metrics.phantom_fill_reconciled_total.inc()
                                        logger.warning(
                                            "shutdown_drain_phantom_reconciled",
                                            symbol=fill_event.symbol,
                                            order_id=fill_event.order_id,
                                            resolved_strategy=_sd_strat,
                                        )
                                except Exception:  # noqa: BLE001
                                    pass
                            if not _sd_phantom_resolved:
                                from hft_platform.execution.fill_dlq import get_orphaned_fill_dlq  # noqa: PLC0415

                                dlq = get_orphaned_fill_dlq()
                                dlq.add(fill_event)
                                with metric_write:
                                    self.metrics.orphaned_fill_total.inc()
                                logger.warning(
                                    "shutdown_drain_orphaned_fill_to_dlq",
                                    symbol=fill_event.symbol,
                                    order_id=fill_event.order_id,
                                )
                                # Bug #32-B: persist to CH before continuing (same as main loop).
                                if self._recorder_queue is not None and self._symbol_metadata is not None:
                                    from hft_platform.recorder.mapper import map_event_to_record  # noqa: PLC0415

                                    _sd_mapped = map_event_to_record(
                                        fill_event, self._symbol_metadata, self._price_codec
                                    )
                                    if _sd_mapped:
                                        _sd_topic, _sd_payload = _sd_mapped
                                        try:
                                            self._recorder_queue.put_nowait({"topic": _sd_topic, "data": _sd_payload})
                                        except asyncio.QueueFull:
                                            _shutdown_wal(_sd_topic, _sd_payload)
                                continue
                        if _dedup_key not in self._seen_fill_ids:
                            # TCA enrichment for shutdown drain fills
                            _drain_order_key = self._resolve_order_key_for_fill(fill_event)
                            if _drain_order_key is not None:
                                _drain_tca = self._cmd_tca_map.get(_drain_order_key)
                                if _drain_tca is not None:
                                    fill_event.decision_price = _drain_tca[0]
                                    fill_event.arrival_price = _drain_tca[1]
                                # L8: enrich trace_id on drain path too
                                _drain_trace = self._cmd_trace_id_map.get(_drain_order_key, "")
                                if _drain_trace:
                                    fill_event.trace_id = _drain_trace
                            if hasattr(self.position_store, "on_fill"):
                                _pre_realized_sd = (
                                    self._realized_before(fill_event) if self._risk_engine is not None else 0
                                )
                                delta = self.position_store.on_fill(fill_event)
                                self._register_fill_dedup_key(_dedup_key)
                                self._trace_fill("execution_applied", fill_event)
                                self._admission_fill_applied(fill_event, _drain_order_key)
                                drained += 1
                                # Persist fill via recorder queue (mapped) or WAL fallback
                                if self._recorder_queue is not None and self._symbol_metadata is not None:
                                    from hft_platform.recorder.mapper import map_event_to_record  # noqa: PLC0415

                                    _mapped = map_event_to_record(fill_event, self._symbol_metadata, self._price_codec)
                                    if _mapped:
                                        _topic, _payload = _mapped
                                        try:
                                            self._recorder_queue.put_nowait({"topic": _topic, "data": _payload})
                                        except asyncio.QueueFull:
                                            _shutdown_wal(_topic, _payload)
                                    else:
                                        logger.warning("shutdown_drain_fill_unmappable", fill_id=fill_event.fill_id)
                                else:
                                    _shutdown_wal("fills", fill_event)
                                # Notify risk engine of PnL delta using PositionDelta
                                if self._risk_engine is not None:
                                    pnl_delta_sd = _net_pnl_delta(delta.realized_pnl - _pre_realized_sd, fill_event)
                                    if pnl_delta_sd != 0:
                                        notify = getattr(self._risk_engine, "notify_fill_pnl", None)
                                        if callable(notify):
                                            notify(fill_event.strategy_id, pnl_delta_sd)
                                publish_many_nowait = getattr(self.bus, "publish_many_nowait", None)
                                if publish_many_nowait:
                                    publish_many_nowait([delta, fill_event])
                                else:
                                    self._publish_nowait(delta)
                                    self._publish_nowait(fill_event)
                                logger.info("shutdown_drain_fill", fill_digest=_fill_log_digest(fill_event))
            except Exception as exc:  # noqa: BLE001
                logger.warning("shutdown_drain_error", error=str(exc))
            finally:
                try:
                    self.raw_queue.task_done()
                except ValueError:
                    pass
        queued = self.raw_queue.qsize()
        overflow = len(self._overflow_buf) if self._overflow_buf is not None else 0
        if queued or overflow:
            logger.critical("shutdown_drain_incomplete", queued=queued, overflow=overflow)
        pending_wal_tasks = self._wal_fallback_tasks.union(shutdown_wal_tasks)
        if pending_wal_tasks:
            remaining = max(0.0, (deadline - time.monotonic_ns()) / 1_000_000_000)
            _, pending = await asyncio.wait(pending_wal_tasks, timeout=remaining)
            if pending:
                logger.critical("shutdown_drain_wal_unconfirmed", count=len(pending))
        if drained > 0:
            logger.info("shutdown_drain_complete", drained=drained)
        return drained

    def _orphan_already_applied(self, fill: Any, dedup_key: str) -> bool:
        """Whether the position has this orphan already.

        The dedup file is written up to a second late. After a crash in that second the checkpoint can
        contain a fill the file does not name, so the book's own list is asked as well.
        """
        contains = getattr(self.position_store, "contains_fill", None)
        if dedup_key in self._seen_fill_ids or (callable(contains) and contains(fill) is True):
            with metric_write:
                self.metrics.duplicate_fill_total.inc()
            logger.warning("duplicate_fill_skipped_dlq", fill_digest=_fill_log_digest(fill))
            return True
        return self._is_legacy_fill_duplicate(fill)

    async def recover_fill_gaps(
        self,
        checkpoint_path: str = ".state/position_checkpoint.json",
    ) -> dict[str, int]:
        """Cold-path fill gap recovery at startup.

        Retry fills only where the order resolver identifies the strategy.
        A position checkpoint does not establish ownership of individual fills.
        A failed on_fill may have mutated positions: the fill gets no dedup key and
        is never replayed automatically. It is held in the DLQ pending
        reconciliation (persisted, loaded back held after a restart, counted as
        unresolved) so it is neither lost nor applied twice. On interruption (for
        example cancellation) the fill whose on_fill was running is held the same way
        before the interruption propagates, and unattempted fills return to the DLQ;
        ordinary apply failures allow the rest of the batch to proceed.

        Returns ``{resolved, unresolved, skipped_dedup}`` counts.
        """
        del checkpoint_path
        from hft_platform.execution.fill_dlq import get_orphaned_fill_dlq  # noqa: PLC0415

        dlq = get_orphaned_fill_dlq()
        if dlq.count == 0:
            logger.info("recover_fill_gaps: DLQ empty, nothing to recover")
            return {"resolved": 0, "unresolved": 0, "skipped_dedup": 0}

        logger.info("recover_fill_gaps: starting", dlq_count=dlq.count)

        def _enhanced_resolve(fill: Any) -> str:
            # Primary: use normalizer resolver chain (order_id_map + custom_field)
            from hft_platform.execution.normalizer import RawExecEvent  # noqa: PLC0415

            raw = RawExecEvent(
                topic="deal",
                data={"ordno": fill.order_id, "code": fill.symbol, "action": fill.side.name},
                ingest_ts_ns=fill.ingest_ts_ns,
            )
            resolved_id = self.normalizer._resolve_strategy_id(raw)
            if resolved_id and resolved_id != "UNKNOWN":
                return resolved_id
            return "UNKNOWN"

        resolved, still_orphaned = dlq.retry(_enhanced_resolve)

        skipped_dedup = 0
        applied = 0
        failed = 0
        next_unattempted = 0
        in_flight: Any = None
        try:
            for index, fill in enumerate(resolved):
                self._trace_fill("execution_fill_recovered", fill)
                _dedup_key = fill_dedup_key(fill)
                if self._orphan_already_applied(fill, _dedup_key):
                    dlq.settle(fill)
                    next_unattempted = index + 1
                    skipped_dedup += 1
                    continue
                on_fill = getattr(self.position_store, "on_fill", None)
                if not callable(on_fill):
                    dlq.add(fill)
                    next_unattempted = index + 1
                    still_orphaned.append(fill)
                    continue
                next_unattempted = index + 1
                in_flight = fill
                try:
                    on_fill(fill)
                except Exception as exc:
                    dlq.hold_for_reconciliation(fill)
                    in_flight = None
                    still_orphaned.append(fill)
                    failed += 1
                    self.metrics.execution_router_errors_total.inc()
                    logger.error(
                        "recover_fill_gaps_on_fill_failed",
                        error=str(exc),
                        fill_digest=_fill_log_digest(fill),
                    )
                    continue
                in_flight = None
                dlq.settle(fill)
                self._register_fill_dedup_key(_dedup_key)
                self._trace_fill("execution_applied", fill)
                self._admission_fill_applied(fill, None)
                applied += 1
        finally:
            try:
                if in_flight is not None:
                    dlq.hold_for_reconciliation(in_flight)
            finally:
                for unapplied in resolved[next_unattempted:]:
                    dlq.add(unapplied)

        logger.info(
            "recover_fill_gaps: complete",
            resolved=len(resolved),
            applied=applied,
            skipped_dedup=skipped_dedup,
            failed=failed,
            unresolved=len(still_orphaned),
        )
        return {
            "resolved": applied,
            "unresolved": len(still_orphaned),
            "skipped_dedup": skipped_dedup,
        }

    async def _retry_orphaned_fills(self) -> None:
        from hft_platform.execution.fill_dlq import get_orphaned_fill_dlq

        dlq = get_orphaned_fill_dlq()
        if dlq.count == 0:
            return

        def _resolve(fill: Any) -> str:
            # Use full resolver chain (order_id_map + custom_field + pending fill index)
            # instead of just order_id_resolver which only checks order_id_map.
            from hft_platform.execution.normalizer import RawExecEvent  # noqa: PLC0415

            raw = RawExecEvent(
                topic="deal",
                data={"ordno": fill.order_id, "code": fill.symbol, "action": fill.side.name},
                ingest_ts_ns=fill.ingest_ts_ns,
            )
            resolved_id = self.normalizer._resolve_strategy_id(raw)
            return resolved_id

        resolved, still_orphaned = dlq.retry(_resolve)
        if resolved:
            logger.info(
                "DLQ retry resolved fills",
                count=len(resolved),
                remaining=len(still_orphaned),
            )
            next_unattempted = 0
            in_flight: Any = None
            try:
                for index, fill in enumerate(resolved):
                    self._trace_fill("execution_fill_recovered", fill)
                    next_unattempted = index
                    # Fill deduplication: skip fills already applied via the main path
                    _dedup_key = fill_dedup_key(fill)
                    if self._orphan_already_applied(fill, _dedup_key):
                        dlq.settle(fill)
                        next_unattempted = index + 1
                        continue
                    # TCA enrichment for DLQ-resolved fills (M4)
                    _order_key = self._resolve_order_key_for_fill(fill)
                    if _order_key is not None:
                        fill.client_order_id = _order_key
                        _tca = self._cmd_tca_map.get(_order_key)
                        if _tca is not None:
                            fill.decision_price = _tca[0]
                            fill.arrival_price = _tca[1]
                        # L8: enrich trace_id on DLQ-resolved fills too
                        _dlq_trace = self._cmd_trace_id_map.get(_order_key, "")
                        if _dlq_trace:
                            fill.trace_id = _dlq_trace

                    # Capture pre-fill realized PnL for incremental delta
                    _pre_realized_dlq = self._realized_before(fill) if self._risk_engine is not None else 0

                    next_unattempted = index + 1
                    in_flight = fill
                    if hasattr(self.position_store, "on_fill_async"):
                        delta = await self.position_store.on_fill_async(fill)
                    elif hasattr(self.position_store, "on_fill"):
                        delta = self.position_store.on_fill(fill)
                    else:
                        dlq.hold_for_reconciliation(fill)
                        in_flight = None
                        logger.error(
                            "retry_orphaned_fill_store_cannot_apply",
                            fill_digest=_fill_log_digest(fill),
                        )
                        continue
                    in_flight = None
                    dlq.settle(fill)
                    self._register_fill_dedup_key(_dedup_key)
                    self._trace_fill("execution_applied", fill)
                    self._admission_fill_applied(fill, _order_key)
                    if self._risk_engine is not None and delta is not None:
                        pnl_delta_dlq = _net_pnl_delta(delta.realized_pnl - _pre_realized_dlq, fill)
                        if pnl_delta_dlq != 0:
                            notify = getattr(self._risk_engine, "notify_fill_pnl", None)
                            if callable(notify):
                                notify(fill.strategy_id, pnl_delta_dlq)
                    publish_many_nowait = getattr(self.bus, "publish_many_nowait", None)
                    if publish_many_nowait:
                        publish_many_nowait([delta, fill])
                    else:
                        self._publish_nowait(delta)
                        self._publish_nowait(fill)
                    if self._recorder_queue is not None and self._symbol_metadata is not None:
                        from hft_platform.recorder.mapper import map_event_to_record  # noqa: PLC0415

                        _mapped = map_event_to_record(fill, self._symbol_metadata, self._price_codec)
                        if _mapped:
                            _topic, _payload = _mapped
                            try:
                                self._recorder_queue.put_nowait({"topic": _topic, "data": _payload})
                            except asyncio.QueueFull:
                                with metric_write:
                                    self.metrics.recorder_exec_drops_total.labels(topic="fills").inc()
                                logger.warning("recorder_queue_full", topic="fills", event_type="fill_dlq_retry")
                                self._wal_fallback_write(_topic, _payload)
            finally:
                try:
                    if in_flight is not None:
                        dlq.hold_for_reconciliation(in_flight)
                finally:
                    for unapplied in resolved[next_unattempted:]:
                        dlq.add(unapplied)
            with metric_write:
                self.metrics.dlq_retry_resolved_total.inc(len(resolved))

    def _wal_fallback_write(self, topic: str, payload: Any) -> asyncio.Future[Any] | None:
        """WAL write when recorder queue is full. Logs failures via done_callback."""
        if self._wal_writer is None:
            _symbol = getattr(payload, "symbol", None) if payload is not None else None
            logger.critical(
                "fill_data_loss",
                event_type=topic,
                symbol=_symbol,
                reason="wal_writer_none_and_recorder_full",
            )
            with metric_write:
                self.metrics.exec_fill_data_loss_total.inc()
            return None
        try:
            with metric_write:
                self.metrics.recorder_exec_wal_fallback_total.labels(topic=topic).inc()
            task = asyncio.ensure_future(self._wal_writer.write(topic, [payload]))
            self._wal_fallback_tasks.add(task)
            task.add_done_callback(self._wal_fallback_tasks.discard)

            def _on_wal_done(fut: asyncio.Future[Any]) -> None:
                if fut.cancelled():
                    logger.error("wal_fallback_async_cancelled", topic=topic)
                    with metric_write:
                        self.metrics.recorder_exec_wal_fallback_failure_total.labels(topic=topic).inc()
                    return
                exc = fut.exception()
                if exc is not None:
                    logger.error("wal_fallback_async_failed", error=str(exc), topic=topic)
                    with metric_write:
                        self.metrics.recorder_exec_wal_fallback_failure_total.labels(topic=topic).inc()
                elif fut.result() is False:
                    logger.error("wal_fallback_async_rejected", topic=topic)
                    with metric_write:
                        self.metrics.recorder_exec_wal_fallback_failure_total.labels(topic=topic).inc()

            task.add_done_callback(_on_wal_done)
            return task
        except Exception as wal_exc:  # noqa: BLE001
            logger.error("wal_fallback_failed", error=str(wal_exc), topic=topic)
            with metric_write:
                self.metrics.recorder_exec_wal_fallback_failure_total.labels(topic=topic).inc()
        return None

    def _publish_nowait(self, event: Any) -> None:
        publish_nowait = getattr(self.bus, "publish_nowait", None)
        if publish_nowait:
            publish_nowait(event)
            return
        _create_task_with_error_handling(
            self.bus.publish(event),
            name=f"bus_publish:{type(event).__name__}",
        )
