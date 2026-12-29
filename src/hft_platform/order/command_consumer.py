"""Broker command consumer: takes compiled-kernel commands on its own thread and hands NEW orders to the adapter.

The hot-path kernel publishes command rows (int64, scaled-int prices) to a single-producer ring. This module is
the ring's only consumer. It runs on a dedicated thread, so it never blocks the event loop, and it keeps the
time between the published row and the SDK boundary free of Python objects until the order is cleared to go:

  publish -> take_cmd (copy, stamp CMD_TAKE_TSC, release the slot) -> HALT re-check -> deadline re-check
          -> only then build the order from the ints -> hand it to the adapter on the event loop

Everything up to and including the two re-checks runs inside one compiled nogil function, take_checked, which
spins with cpu_relax while the ring is empty and returns an int verdict. The Python side sees the row only after
the verdict, and builds an OrderCommand only for V_GO. A NEW that the checks refuse (HALT raised, or the
deadline passed, between publish and take) never reaches the builder or the dispatcher: the consumer emits an
AbortRecord to the ledger owner (the owner applies PendingExposureLedger.abort_uncalled, send_uncertain ->
terminal) and one FBK_RISK_FEEDBACK record on the kernel feedback ring, which releases R47's pending count.

Idle policy: spin with cpu_relax for spin_ns after the last activity, then poll once per idle_sleep_ns with
time.sleep. The first command after a quiet period can therefore wait up to one sleep plus the wake-up.

Failure policy (fail closed in the money direction):
  - take_cmd releases the slot in the same compiled call that copies the row, so a Python exception after the take
    cannot leave a slot held or hand a row out twice. The row is then settled on every path: dispatched, aborted
    (provably never sent), or counted as outcome unknown.
  - an exception in the builder is provably before the SDK: abort. DispatchNotSent from the dispatcher is the
    same proof: abort. Any other exception from the dispatcher may have followed a send: no abort, the ledger
    keeps send_uncertain and the exposure stays reserved until broker reconciliation.
  - a failed abort sink or a full feedback ring never kills the thread; the feedback is retried and counted.

HALT predicate: ctl[K_SG_STATE] is SG_HALT or outside the known states (fail closed, as check_storm_guard), or
the row's stamped CMD_SG_STATE is SG_HALT. It applies to OP_NEW only: cancels and other kinds are never blocked
by HALT or by the deadline. A position conflict (p5_conflict_raised) aborts a NEW in the same way.
The adapter re-checks HALT and the deadline again before its own SDK call.

Order-window stamps (layout.py): take_checked writes CMD_VERDICT_TSC into out_row after the checks (nogil);
step() writes CMD_GIL_TSC once take_checked has returned and the GIL is held again; _send writes CMD_SDK_TSC
just before the dispatcher call, where the SDK place_order call is (or will be) made. All three go into the
consumer's private row, never into the ring slot. An optional WindowRecorder copies the stamps of every settled
command into its preallocated ring (off the order path: after the dispatch).

INTRINSIC_ACQUIRE, INTRINSIC_TSC and INTRINSIC_RELAX alias the numba intrinsics as Any, so mypy does not type-check the
compiled bodies (numba resolves the same objects at compile time).

Not done here: expanding OP_CANCEL_SIDE into live order ids, the slow-path and reject kinds (they go to
on_other, or are counted), and routing an adapter NOT_SENT outcome to the ledger.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from typing import Any, Callable, NamedTuple, Sequence

import numpy as np
import structlog
from numba import njit

from hft_platform.contracts.constants import KERNEL_IDEMPOTENCY_KEY_PREFIX
from hft_platform.contracts.strategy import TIF, IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.hotpath._intrinsics import cpu_relax, load_acquire, rdtsc, read_tsc
from hft_platform.hotpath.dispatch_control import DC_WIDTH, dispatch_control_allows
from hft_platform.hotpath.kernel import clock_now, take_cmd
from hft_platform.hotpath.layout import (
    CMD_CMD_ID,
    CMD_CREATED_NS,
    CMD_DEADLINE_MONO,
    CMD_DECISION_PRICE,
    CMD_DISPATCH_EPOCH,
    CMD_GIL_TSC,
    CMD_INTENT_ID,
    CMD_KIND,
    CMD_PRICE,
    CMD_QTY,
    CMD_SDK_TSC,
    CMD_SG_STATE,
    CMD_SIDE,
    CMD_SYM,
    CMD_TAKE_TSC,
    CMD_VERDICT_TSC,
    FBK_RISK_FEEDBACK,
    OP_NEW,
    SIDE_BUY,
)
from hft_platform.hotpath.ring import SpscRing
from hft_platform.hotpath.risk import K_POSITION_CONFLICT, K_SG_STATE, SG_HALT, SG_NORMAL, p5_conflict_raised
from hft_platform.hotpath.window_recorder import WindowRecorder

logger = structlog.get_logger(__name__)

INTRINSIC_ACQUIRE: Any = load_acquire
INTRINSIC_TSC: Any = rdtsc
INTRINSIC_RELAX: Any = cpu_relax
CONFLICT_RAISED: Any = p5_conflict_raised

V_IDLE = -1
V_BAD_RING = -2
V_GO = 0
V_ABORT_HALT = 1
V_ABORT_DEADLINE = 2
V_ABORT_GATE = 6
V_ABORT_CONFLICT = 7

ABORT_HALT = 1
ABORT_DEADLINE = 2
ABORT_BUILD_FAILED = 3
ABORT_NOT_SENT = 4
ABORT_SHUTDOWN = 5

DEFAULT_SPIN_NS = 50_000
DEFAULT_IDLE_SLEEP_NS = 100_000
FEEDBACK_BACKLOG_MAX = 4096
CALIBRATION_NS = 2_000_000
NS_PER_S = 1_000_000_000
STOP_TIMEOUT_NS = 5 * NS_PER_S
HP_KEY_PREFIX = KERNEL_IDEMPOTENCY_KEY_PREFIX


@njit(cache=True, nogil=True, inline="always")
def halt_raised(ctl: Any, out_row: Any) -> bool:
    """True when new orders must not leave: HALT, an unknown state word, or a HALT-stamped row."""
    state = INTRINSIC_ACQUIRE(ctl, K_SG_STATE)
    stamped = out_row[CMD_SG_STATE]
    return (
        state == SG_HALT
        or state < SG_NORMAL
        or state > SG_HALT
        or stamped == SG_HALT
        or stamped < SG_NORMAL
        or stamped > SG_HALT
    )


@njit(cache=True, nogil=True)
def take_checked(
    slots: Any, cursors: Any, mask: int, out_row: Any, ctl: Any, clk: Any, spin_ticks: int, dispatch_ctl: Any = None
) -> int:
    """Take one command into out_row and run the HALT and deadline checks; no Python object is created.

    Spins with cpu_relax for up to spin_ticks TSC ticks while the ring is empty (0 polls once). Returns V_IDLE
    when nothing was published, V_BAD_RING when the ring or out_row cannot hold a stamped row (the slot stays
    published), otherwise the verdict for the row now in out_row: V_GO or a V_ABORT_* code. The
    slot is released by take_cmd before the checks run; the checks read only the private copy and the control
    word. Only OP_NEW is checked; every other kind is V_GO. When out_row is wide enough, CMD_VERDICT_TSC is
    stamped into it once the verdict is known.
    """
    start = INTRINSIC_TSC()
    while True:
        idx = take_cmd(slots, cursors, mask, out_row)
        if idx >= 0:
            break
        if idx == -2:
            return V_BAD_RING
        if INTRINSIC_TSC() - start >= spin_ticks:
            return V_IDLE
        INTRINSIC_RELAX()
    verdict = V_GO
    if out_row[CMD_KIND] == OP_NEW:
        if halt_raised(ctl, out_row):
            verdict = V_ABORT_HALT
        elif CONFLICT_RAISED(ctl):
            verdict = V_ABORT_CONFLICT
        else:
            deadline = out_row[CMD_DEADLINE_MONO]
            if deadline != 0 and clock_now(ctl, clk)[1] > deadline:
                verdict = V_ABORT_DEADLINE
        if verdict == V_GO and dispatch_ctl is not None:
            if out_row.size <= CMD_DISPATCH_EPOCH:
                verdict = V_ABORT_GATE
            elif not dispatch_control_allows(dispatch_ctl, out_row[CMD_DISPATCH_EPOCH], clock_now(ctl, clk)[1]):
                verdict = V_ABORT_GATE
    if out_row.shape[0] > CMD_VERDICT_TSC:
        out_row[CMD_VERDICT_TSC] = INTRINSIC_TSC()
    return verdict


class AbortRecord(NamedTuple):
    """A NEW the consumer proved it never sent: the ledger owner applies abort_uncalled for it."""

    reason: int
    sym: int
    side: int
    qty: int
    price: int
    intent_id: int
    cmd_id: int
    created_ns: int
    deadline_mono: int
    take_tsc: int


class DispatchNotSent(Exception):
    """Raised by a dispatcher that can prove the SDK was not reached; the consumer aborts the order."""


class ConsumerConfigError(ValueError):
    pass


class AdapterOrderBuilder:
    """Builds the OrderCommand the existing adapter path takes, from the ints of one command row."""

    __slots__ = ("_strategy_id", "_symbols")

    def __init__(self, strategy_id: str, symbols: Sequence[str]) -> None:
        self._strategy_id = strategy_id
        self._symbols = tuple(symbols)

    def __call__(self, fields: Sequence[int]) -> OrderCommand:
        cmd_id = fields[CMD_CMD_ID]
        created = fields[CMD_CREATED_NS]
        dprice = fields[CMD_DECISION_PRICE]
        intent = OrderIntent(
            intent_id=fields[CMD_INTENT_ID],
            strategy_id=self._strategy_id,
            symbol=self._symbols[fields[CMD_SYM]],
            intent_type=IntentType.NEW,
            side=Side.BUY if fields[CMD_SIDE] == SIDE_BUY else Side.SELL,
            price=fields[CMD_PRICE],
            qty=fields[CMD_QTY],
            tif=TIF.LIMIT,
            timestamp_ns=created,
            reason="hotpath_kernel",
            idempotency_key=f"{HP_KEY_PREFIX}{cmd_id}",
            decision_price=dprice,
        )
        return OrderCommand(
            cmd_id=cmd_id,
            intent=intent,
            deadline_ns=fields[CMD_DEADLINE_MONO],
            storm_guard_state=StormGuardState(fields[CMD_SG_STATE]),
            created_ns=created,
            decision_price=dprice,
        )


class LoopDispatcher:
    """Hands an OrderCommand to OrderAdapter.execute_with_outcome on the event loop, from the consumer thread.

    execute_with_outcome is the adapter's single pre-dispatch gate; it runs on the loop, so the hand-off is
    run_coroutine_threadsafe. A closed loop or a failed schedule is a proof that nothing was sent
    (DispatchNotSent). Once scheduled, the adapter owns the order and its failures are counted here.
    """

    __slots__ = ("_adapter", "_loop", "adapter_errors")

    def __init__(self, adapter: Any, loop: asyncio.AbstractEventLoop) -> None:
        self._adapter = adapter
        self._loop = loop
        self.adapter_errors = 0

    def __call__(self, cmd: OrderCommand) -> None:
        if self._loop.is_closed():
            raise DispatchNotSent("event loop is closed")
        coro = self._adapter.execute_with_outcome(cmd)
        try:
            future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        except BaseException as exc:
            coro.close()
            raise DispatchNotSent(f"hand-off to the event loop failed: {exc!r}") from exc
        future.add_done_callback(self._settled)

    def _settled(self, future: Any) -> None:
        if future.cancelled():
            return
        error = future.exception()
        if error is not None:
            self.adapter_errors += 1
            logger.error("command_consumer_adapter_error", error=repr(error))


class LoopAbortRelay:
    """Delivers an AbortRecord to the ledger owner on the event loop; the ledger is single-owner, loop-only."""

    __slots__ = ("_loop", "_handler")

    def __init__(self, loop: asyncio.AbstractEventLoop, handler: Callable[[AbortRecord], None]) -> None:
        self._loop = loop
        self._handler = handler

    def __call__(self, record: AbortRecord) -> None:
        self._loop.call_soon_threadsafe(self._handler, record)


def calibrate_tsc_hz(window_ns: int = CALIBRATION_NS) -> int:
    """TSC frequency in Hz, measured against perf_counter_ns over a short busy window (integer arithmetic)."""
    t0 = time.perf_counter_ns()
    c0 = int(read_tsc())
    while time.perf_counter_ns() - t0 < window_ns:
        pass
    t1 = time.perf_counter_ns()
    c1 = int(read_tsc())
    return max(1, c1 - c0) * NS_PER_S // max(1, t1 - t0)


class CommandConsumer:
    """Own thread: take, re-check HALT and deadline, release the slot, then build and dispatch the order."""

    def __init__(
        self,
        ring: SpscRing,
        ctl: np.ndarray,
        clk: np.ndarray,
        *,
        builder: Callable[[Sequence[int]], Any],
        dispatch: Callable[[Any], None],
        on_abort: Callable[[AbortRecord], None],
        push_feedback: Callable[..., bool] | None = None,
        on_other: Callable[[Sequence[int]], None] | None = None,
        observer: Callable[[np.ndarray, int], None] | None = None,
        recorder: WindowRecorder | None = None,
        tsc_hz: int | None = None,
        spin_ns: int = DEFAULT_SPIN_NS,
        idle_sleep_ns: int = DEFAULT_IDLE_SLEEP_NS,
        cpu: int | None = None,
        idle_policy: str = "sleep",
        dispatch_ctl: np.ndarray | None = None,
    ) -> None:
        if dispatch_ctl is not None:
            if dispatch_ctl.dtype != np.int64 or dispatch_ctl.ndim != 1 or dispatch_ctl.size < DC_WIDTH:
                raise ConsumerConfigError("dispatch_ctl must be an int64 dispatch control array")
            if ring.slots.shape[1] <= CMD_DISPATCH_EPOCH:
                raise ConsumerConfigError("dispatch control requires command epoch word")
        if idle_policy not in ("sleep", "busy"):
            raise ConsumerConfigError("idle_policy must be sleep or busy")
        if idle_policy == "busy" and cpu is None:
            raise ConsumerConfigError("busy idle requires a pinned consumer CPU")
        if ring.slots.shape[1] <= CMD_TAKE_TSC:
            raise ConsumerConfigError("command ring is too narrow for the take stamp")
        if ctl.dtype != np.int64 or ctl.ndim != 1 or ctl.shape[0] <= K_POSITION_CONFLICT:
            raise ConsumerConfigError("ctl must be the kernel's int64 control word array")
        if clk.shape[0] < 1:
            raise ConsumerConfigError("clk must hold the kernel clock rate")
        if spin_ns < 0 or idle_sleep_ns < 0:
            raise ConsumerConfigError("spin_ns and idle_sleep_ns must not be negative")
        hz = tsc_hz if tsc_hz is not None and tsc_hz > 0 else calibrate_tsc_hz()
        self._ring = ring
        self._slots = ring.slots
        self._cursors = ring.cursors
        self._mask = ring.mask
        self._ctl = ctl
        self._clk = clk
        self._row = np.zeros(ring.slots.shape[1], dtype=np.int64)
        self._builder = builder
        self._dispatch = dispatch
        self._on_abort = on_abort
        self._push_feedback = push_feedback
        self._on_other = on_other
        self._observer = observer
        self._recorder = recorder
        self._stamped = ring.slots.shape[1] > CMD_SDK_TSC
        self._idle_policy = idle_policy
        self._dispatch_ctl = dispatch_ctl
        self._cpu = cpu
        self._spin_ticks = spin_ns * hz // NS_PER_S
        self._idle_sleep_s = idle_sleep_ns / NS_PER_S
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._backlog: list[tuple[int, int, int]] = []
        self.died: BaseException | None = None
        self.taken = 0
        self.dispatched = 0
        self.aborted = {
            ABORT_HALT: 0,
            ABORT_DEADLINE: 0,
            ABORT_BUILD_FAILED: 0,
            ABORT_NOT_SENT: 0,
            ABORT_SHUTDOWN: 0,
            V_ABORT_GATE: 0,
            V_ABORT_CONFLICT: 0,
        }
        self.other = 0
        self.outcome_unknown = 0
        self.abort_sink_failed = 0
        self.feedback_pushed = 0
        self.feedback_dropped = 0
        self.loop_errors = 0
        self.idle_sleeps = 0

    @classmethod
    def from_engine(cls, engine: Any, **kwargs: Any) -> "CommandConsumer":
        """Bind to a HotPathEngine: its command ring, control word, clock and feedback push."""
        ns_per_tick = engine.ns_per_tick
        return cls(
            engine.cmds,
            engine.ctl,
            engine.clk,
            push_feedback=engine.push_feedback,
            tsc_hz=int(NS_PER_S / ns_per_tick) if ns_per_tick > 0 else None,
            **kwargs,
        )

    def stats(self) -> dict[str, int]:
        return {
            "taken": self.taken,
            "dispatched": self.dispatched,
            "aborted_gate": self.aborted[V_ABORT_GATE],
            "aborted_conflict": self.aborted[V_ABORT_CONFLICT],
            "aborted_halt": self.aborted[ABORT_HALT],
            "aborted_deadline": self.aborted[ABORT_DEADLINE],
            "aborted_build_failed": self.aborted[ABORT_BUILD_FAILED],
            "aborted_not_sent": self.aborted[ABORT_NOT_SENT],
            "aborted_shutdown": self.aborted[ABORT_SHUTDOWN],
            "other": self.other,
            "outcome_unknown": self.outcome_unknown,
            "abort_sink_failed": self.abort_sink_failed,
            "feedback_pushed": self.feedback_pushed,
            "feedback_dropped": self.feedback_dropped,
            "feedback_backlog": len(self._backlog),
            "loop_errors": self.loop_errors,
            "idle_sleeps": self.idle_sleeps,
        }

    @property
    def alive(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    def start(self) -> None:
        if self._thread is not None:
            raise RuntimeError("command consumer already started")
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="order-command-consumer", daemon=True)
        self._thread.start()

    def stop(self, timeout_ns: int = STOP_TIMEOUT_NS, abort_pending: bool = True) -> None:
        """Stop the thread; then abort every NEW still in the ring (never sent) unless abort_pending is False.

        Stop the kernel producer, or raise HALT, first: a row published after the final drain stays in the ring.
        """
        thread = self._thread
        self._stop.set()
        if thread is not None:
            thread.join(timeout_ns / NS_PER_S)
            if thread.is_alive():
                raise RuntimeError("command consumer thread did not stop")
            self._thread = None
        if abort_pending:
            self.abort_remaining()

    def stop_producing(self) -> None:
        self.stop(abort_pending=False)

    def abort_remaining(self) -> int:
        """Take every published row without the checks: NEW is aborted as never sent, other kinds go to on_other."""
        count = 0
        row = self._row
        while int(take_cmd(self._slots, self._cursors, self._mask, row)) >= 0:
            fields = row.tolist()
            self.taken += 1
            count += 1
            if fields[CMD_KIND] == OP_NEW:
                self._abort(ABORT_SHUTDOWN, fields)
            else:
                self._other(fields)
        return count

    def step(self, spin_ticks: int = 0) -> int:
        """One poll: take and settle at most one command. Returns the verdict (V_IDLE when nothing was taken)."""
        if self._backlog:
            self._flush_feedback()
        verdict = int(
            take_checked(
                self._slots, self._cursors, self._mask, self._row, self._ctl, self._clk, spin_ticks, self._dispatch_ctl
            )
        )
        if verdict < 0:
            return verdict
        if self._stamped:
            self._row[CMD_GIL_TSC] = read_tsc()
        self._settle(verdict)
        return verdict

    def _run(self) -> None:
        try:
            if self._cpu is not None:
                os.sched_setaffinity(0, {self._cpu})
            spin = self._spin_ticks
            while not self._stop.is_set():
                try:
                    verdict = self.step(spin)
                except Exception:
                    self.loop_errors += 1
                    logger.exception("command_consumer_loop_error")
                    continue
                if verdict == V_IDLE:
                    spin = 0
                    if self._idle_policy == "sleep":
                        self.idle_sleeps += 1
                        time.sleep(self._idle_sleep_s)
                elif verdict == V_BAD_RING:
                    logger.critical("command_consumer_bad_ring")
                    return
                else:
                    spin = self._spin_ticks
        except BaseException as exc:
            self.died = exc
            logger.critical("command_consumer_died", error=repr(exc), exc_info=True)

    def _settle(self, verdict: int) -> None:
        self.taken += 1
        row = self._row
        try:
            fields = row.tolist()
            if verdict != V_GO:
                self._abort(verdict, fields)
            elif fields[CMD_KIND] != OP_NEW:
                self._other(fields)
            else:
                self._send(fields)
        finally:
            if self._recorder is not None:
                try:
                    self._recorder.record(row, verdict)
                except Exception:
                    logger.exception("command_consumer_recorder_error")
            if self._observer is not None:
                try:
                    self._observer(row, verdict)
                except Exception:
                    logger.exception("command_consumer_observer_error")

    def _send(self, fields: list[int]) -> None:
        sent_phase = False
        try:
            cmd = self._builder(fields)
            dispatch_row = getattr(self._dispatch, "dispatch_row", None)
            if self._stamped and dispatch_row is None:
                self._row[CMD_SDK_TSC] = read_tsc()
            sent_phase = True
            if dispatch_row is None:
                self._dispatch(cmd)
            else:
                dispatch_row(cmd, self._row)
        except DispatchNotSent as exc:
            logger.warning("command_consumer_not_sent", cmd_id=fields[CMD_CMD_ID], error=str(exc))
            self._abort(ABORT_NOT_SENT, fields)
        except BaseException as exc:
            if sent_phase:
                self.outcome_unknown += 1
                logger.error("command_consumer_outcome_unknown", cmd_id=fields[CMD_CMD_ID], error=repr(exc))
            else:
                logger.error("command_consumer_build_failed", cmd_id=fields[CMD_CMD_ID], error=repr(exc))
                self._abort(ABORT_BUILD_FAILED, fields)
            if not isinstance(exc, Exception):
                raise
        else:
            self.dispatched += 1

    def _other(self, fields: list[int]) -> None:
        self.other += 1
        if self._on_other is None:
            logger.warning("command_consumer_unhandled_kind", kind=fields[CMD_KIND], cmd_id=fields[CMD_CMD_ID])
            return
        try:
            self._on_other(fields)
        except Exception:
            logger.exception("command_consumer_on_other_error", kind=fields[CMD_KIND])

    def _abort(self, reason: int, fields: list[int]) -> None:
        self.aborted[reason] += 1
        record = AbortRecord(
            reason,
            fields[CMD_SYM],
            fields[CMD_SIDE],
            fields[CMD_QTY],
            fields[CMD_PRICE],
            fields[CMD_INTENT_ID],
            fields[CMD_CMD_ID],
            fields[CMD_CREATED_NS],
            fields[CMD_DEADLINE_MONO],
            fields[CMD_TAKE_TSC],
        )
        try:
            self._on_abort(record)
        except Exception:
            self.abort_sink_failed += 1
            logger.critical("command_consumer_abort_sink_failed", cmd_id=record.cmd_id, reason=reason, exc_info=True)
        if self._push_feedback is not None:
            self._feedback(record.sym, record.side, record.qty)

    def _feedback(self, sym: int, side: int, qty: int) -> None:
        push = self._push_feedback
        if push is None:
            return
        try:
            pushed = bool(push(FBK_RISK_FEEDBACK, sym, side, qty))
        except Exception:
            logger.exception("command_consumer_feedback_error")
            pushed = False
        if pushed:
            self.feedback_pushed += 1
        elif len(self._backlog) < FEEDBACK_BACKLOG_MAX:
            self._backlog.append((sym, side, qty))
        else:
            self.feedback_dropped += 1
            logger.critical("command_consumer_feedback_dropped", sym=sym, side=side)

    def _flush_feedback(self) -> None:
        backlog, self._backlog = self._backlog, []
        for sym, side, qty in backlog:
            self._feedback(sym, side, qty)
