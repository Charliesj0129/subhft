"""Broker command consumer: HALT and deadline re-checks before any SDK call, release of the slot, abort once.

The ring, control word and clock are the kernel's own arrays, driven on a manual clock; commands are published with
the same ring_claim/ring_publish pair the kernel writer uses. Builder, dispatcher and abort sink are test doubles
that count their calls, so "no Python object before the checks" is asserted as zero builder calls and zero
OrderIntent/OrderCommand constructions on every abort path.
"""

from __future__ import annotations

import asyncio
import inspect
import threading
import time
from typing import Any, Callable

import numpy as np
import pytest

from hft_platform.contracts.strategy import IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.hotpath import layout as L
from hft_platform.hotpath.ring import SpscRing, ring_claim, ring_publish
from hft_platform.hotpath.risk import K_CLOCK_MODE, K_NOW_MONO, K_SG_STATE, SG_HALT, SG_NORMAL, new_control
from hft_platform.order import command_consumer as cc
from hft_platform.order.command_consumer import (
    ABORT_BUILD_FAILED,
    ABORT_DEADLINE,
    ABORT_HALT,
    ABORT_NOT_SENT,
    ABORT_SHUTDOWN,
    V_ABORT_DEADLINE,
    V_ABORT_HALT,
    V_BAD_RING,
    V_GO,
    V_IDLE,
    AbortRecord,
    AdapterOrderBuilder,
    CommandConsumer,
    ConsumerConfigError,
    DispatchNotSent,
    LoopAbortRelay,
    LoopDispatcher,
    take_checked,
)
from hft_platform.risk.pending_exposure import PendingExposureLedger

NS_PER_S = 1_000_000_000
NOW = 5_000_000_000
T0 = 1_700_000_000_000_000_000
PRICE = 330_000_000
SCOPE = ("a", "s", "X")
POLL_S = 0.001
WAIT_S = 5.0


@pytest.fixture(scope="module", autouse=True)
def _compiled() -> None:
    ring = SpscRing(4, L.CMD_WIDTH)
    ctl, _ = new_control(1)
    take_checked(ring.slots, ring.cursors, ring.mask, np.zeros(L.CMD_WIDTH, dtype=np.int64), ctl, np.zeros(4), 0)


def wait_for(predicate: Callable[[], bool], timeout_s: float = WAIT_S) -> bool:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(POLL_S)
    return predicate()


class Counting:
    def __init__(self, fail: BaseException | None = None) -> None:
        self.calls = 0
        self.seen: list[Any] = []
        self.fail = fail

    def __call__(self, arg: Any) -> Any:
        self.calls += 1
        self.seen.append(arg)
        if self.fail is not None:
            raise self.fail
        return arg


class Rig:
    """Ring, control word, ledger and doubles. Commands are admitted and mark_sent in the ledger before publish."""

    def __init__(self, **kwargs: Any) -> None:
        self.ring = SpscRing(16, L.CMD_WIDTH)
        self.ctl, _ = new_control(1)
        self.ctl[K_CLOCK_MODE] = 1
        self.ctl[K_NOW_MONO] = NOW
        self.clk = np.zeros(4)
        self.book = PendingExposureLedger()
        self.book.set_strategy_position("s", "X", 0)
        self.book.set_position("a", "s", "X", 0)
        self.keys: dict[int, tuple] = {}
        self.journal: list[dict[str, Any]] = []
        self.aborts: list[AbortRecord] = []
        self.feedback: list[tuple] = []
        self.others: list[list[int]] = []
        self.builder = kwargs.pop("builder", None) or Counting()
        self.dispatch = kwargs.pop("dispatch", None) or Counting()
        self.next_cmd = 1
        kwargs.setdefault("push_feedback", self.push_feedback)
        self.consumer = CommandConsumer(
            self.ring,
            self.ctl,
            self.clk,
            builder=self.builder,
            dispatch=self.dispatch,
            on_abort=self.on_abort,
            on_other=self.others.append,
            tsc_hz=NS_PER_S,
            **kwargs,
        )

    def push_feedback(self, *args: int) -> bool:
        self.feedback.append(args)
        return True

    def on_abort(self, record: AbortRecord) -> None:
        self.aborts.append(record)
        released = self.book.abort_uncalled(self.keys[record.cmd_id])
        if released is not None:
            self.journal.append(released)

    def publish(
        self, kind: int = L.OP_NEW, qty: int = 1, deadline: int | None = None, sg: int = 0, side: int = 0
    ) -> int:
        cmd_id = self.next_cmd
        self.next_cmd += 1
        if kind == L.OP_NEW:
            scope = (*SCOPE, "BUY" if side == L.SIDE_BUY else "SELL")
            record = self.book.admit(scope, qty, 10, 10)
            key = (*scope, record["order_id"])
            assert self.book.mark_sent(key) is not None
            self.keys[cmd_id] = key
        head = ring_claim(self.ring.cursors, self.ring.mask)
        assert head >= 0
        row = self.ring.slots[head & self.ring.mask]
        row[:] = 0
        row[L.CMD_KIND] = kind
        row[L.CMD_SYM] = 0
        row[L.CMD_SIDE] = side
        row[L.CMD_PRICE] = PRICE
        row[L.CMD_QTY] = qty
        row[L.CMD_INTENT_ID] = 1000 + cmd_id
        row[L.CMD_CMD_ID] = cmd_id
        row[L.CMD_CREATED_NS] = T0
        row[L.CMD_DEADLINE_MONO] = NOW + 1_000_000 if deadline is None else deadline
        row[L.CMD_SG_STATE] = sg
        row[L.CMD_DECISION_PRICE] = PRICE
        ring_publish(self.ring.cursors, head)
        return cmd_id

    def reserved(self, side: str = "BUY") -> tuple[int, int]:
        return self.book.sums("a", "s", "X", side)

    def drained(self) -> bool:
        return self.ring.head() == self.ring.tail()


def test_halt_raised_between_publish_and_take_aborts_without_building_or_dispatching() -> None:
    rig = Rig()
    cmd_id = rig.publish(qty=3)
    assert rig.reserved() == (3, 0)
    rig.ctl[K_SG_STATE] = SG_HALT
    assert rig.consumer.step() == V_ABORT_HALT
    assert rig.builder.calls == 0
    assert rig.dispatch.calls == 0
    assert [(r.reason, r.cmd_id, r.qty) for r in rig.aborts] == [(ABORT_HALT, cmd_id, 3)]
    assert rig.reserved() == (0, 0)
    assert len(rig.journal) == 1
    assert rig.journal[0]["op"] == "abort_uncalled"
    assert rig.drained()
    assert rig.feedback == [(L.FBK_RISK_FEEDBACK, 0, L.SIDE_BUY, 3)]


def test_deadline_expiry_between_publish_and_take_aborts_without_building_or_dispatching() -> None:
    rig = Rig()
    cmd_id = rig.publish(deadline=NOW + 500)
    rig.ctl[K_NOW_MONO] = NOW + 501
    assert rig.consumer.step() == V_ABORT_DEADLINE
    assert rig.builder.calls == 0
    assert rig.dispatch.calls == 0
    assert [(r.reason, r.cmd_id) for r in rig.aborts] == [(ABORT_DEADLINE, cmd_id)]
    assert rig.reserved() == (0, 0)
    assert len(rig.journal) == 1
    assert rig.drained()
    assert len(rig.feedback) == 1


def test_abort_releases_pending_exactly_once_when_the_record_is_delivered_twice() -> None:
    rig = Rig()
    rig.publish(qty=2)
    other = rig.publish(qty=4)
    rig.ctl[K_SG_STATE] = SG_HALT
    rig.consumer.step()
    first = rig.aborts[0]
    rig.on_abort(first)
    rig.on_abort(first)
    assert rig.reserved() == (4, 0)
    assert len(rig.journal) == 1
    assert rig.book.orders[rig.keys[other]].state == "send_uncertain"


def test_new_with_a_live_deadline_and_no_halt_is_built_after_the_slot_is_released_and_dispatched_once() -> None:
    tails: list[int] = []
    rig = Rig()

    def build(fields: Any) -> Any:
        tails.append(rig.ring.tail())
        return tuple(fields)

    rig.builder = Counting()
    rig.consumer._builder = lambda fields: rig.builder(build(fields))
    rig.publish(qty=2)
    assert rig.consumer.step() == V_GO
    assert tails == [1]
    assert rig.builder.calls == 1
    assert rig.dispatch.calls == 1
    assert rig.aborts == []
    assert rig.feedback == []
    assert rig.reserved() == (2, 0)
    assert rig.consumer.stats()["dispatched"] == 1


def test_take_stamp_is_written_to_the_private_row_and_the_ring_slot_stays_unstamped() -> None:
    rig = Rig()
    rig.publish()
    rig.consumer.step()
    assert int(rig.consumer._row[L.CMD_TAKE_TSC]) > 0
    assert int(rig.ring.slots[0][L.CMD_TAKE_TSC]) == 0
    assert rig.aborts == []


def test_deadline_equal_to_now_is_not_expired_and_zero_means_no_deadline() -> None:
    rig = Rig()
    rig.publish(deadline=NOW)
    rig.publish(deadline=0)
    rig.ctl[K_NOW_MONO] = NOW
    assert rig.consumer.step() == V_GO
    rig.ctl[K_NOW_MONO] = NOW + 10**12
    assert rig.consumer.step() == V_GO
    assert rig.dispatch.calls == 2
    assert rig.aborts == []


def test_halt_stamped_on_the_row_aborts_even_when_the_live_word_is_normal() -> None:
    rig = Rig()
    rig.publish(sg=SG_HALT)
    assert rig.ctl[K_SG_STATE] == SG_NORMAL
    assert rig.consumer.step() == V_ABORT_HALT
    assert rig.dispatch.calls == 0
    assert rig.reserved() == (0, 0)


@pytest.mark.parametrize("word", [-1, 4, 99])
def test_an_unknown_storm_guard_word_is_treated_as_halt(word: int) -> None:
    rig = Rig()
    rig.publish()
    rig.ctl[K_SG_STATE] = word
    assert rig.consumer.step() == V_ABORT_HALT
    assert rig.dispatch.calls == 0
    assert rig.reserved() == (0, 0)


@pytest.mark.parametrize("kind", [L.OP_CANCEL_SIDE, L.OP_CANCEL_SIDE_STALE, L.OP_SLOW_INTENT, L.OP_REJECT])
def test_other_kinds_are_not_blocked_by_halt_or_an_expired_deadline(kind: int) -> None:
    rig = Rig()
    rig.publish(kind=kind, deadline=1)
    rig.ctl[K_SG_STATE] = SG_HALT
    assert rig.consumer.step() == V_GO
    assert [int(f[L.CMD_KIND]) for f in rig.others] == [kind]
    assert rig.builder.calls == 0
    assert rig.dispatch.calls == 0
    assert rig.aborts == []
    assert rig.drained()


def test_other_kinds_without_a_handler_are_counted_not_dropped_silently() -> None:
    rig = Rig()
    rig.consumer._on_other = None
    rig.publish(kind=L.OP_CANCEL_SIDE)
    assert rig.consumer.step() == V_GO
    assert rig.consumer.stats()["other"] == 1
    assert rig.drained()


def test_builder_failure_aborts_the_order_as_never_sent_and_the_next_command_still_flows() -> None:
    rig = Rig(builder=Counting(fail=ValueError("bad row")))
    first = rig.publish(qty=2)
    rig.consumer.step()
    rig.consumer._builder = Counting()
    rig.publish(qty=1)
    rig.consumer.step()
    assert [(r.reason, r.cmd_id) for r in rig.aborts] == [(ABORT_BUILD_FAILED, first)]
    assert rig.reserved() == (1, 0)
    assert rig.dispatch.calls == 1
    assert rig.drained()


def test_dispatch_not_sent_aborts_the_order() -> None:
    rig = Rig(dispatch=Counting(fail=DispatchNotSent("loop closed")))
    cmd_id = rig.publish(qty=2)
    rig.consumer.step()
    assert [(r.reason, r.cmd_id) for r in rig.aborts] == [(ABORT_NOT_SENT, cmd_id)]
    assert rig.reserved() == (0, 0)
    assert rig.consumer.stats()["dispatched"] == 0


def test_an_unknown_dispatch_failure_keeps_the_reservation_and_does_not_abort() -> None:
    rig = Rig(dispatch=Counting(fail=RuntimeError("sdk timeout")))
    key_id = rig.publish(qty=2)
    assert rig.consumer.step() == V_GO
    assert rig.aborts == []
    assert rig.consumer.stats()["outcome_unknown"] == 1
    assert rig.reserved() == (2, 0)
    assert rig.book.orders[rig.keys[key_id]].state == "send_uncertain"
    assert rig.feedback == []
    assert rig.drained()


def test_a_base_exception_from_dispatch_is_counted_unknown_propagates_and_the_slot_stays_released() -> None:
    rig = Rig(dispatch=Counting(fail=KeyboardInterrupt()))
    rig.publish(qty=2)
    with pytest.raises(KeyboardInterrupt):
        rig.consumer.step()
    assert rig.consumer.stats()["outcome_unknown"] == 1
    assert rig.aborts == []
    assert rig.drained()


def test_a_failing_abort_sink_is_counted_and_the_feedback_is_still_emitted() -> None:
    rig = Rig()
    rig.consumer._on_abort = Counting(fail=RuntimeError("loop closed"))
    rig.publish()
    rig.ctl[K_SG_STATE] = SG_HALT
    assert rig.consumer.step() == V_ABORT_HALT
    assert rig.consumer.stats()["abort_sink_failed"] == 1
    assert len(rig.feedback) == 1
    assert rig.reserved() == (1, 0)
    assert rig.drained()


def test_a_full_feedback_ring_is_retried_until_accepted_and_accepted_once() -> None:
    answers = [False, False, True]
    accepted: list[tuple] = []

    def push(*args: int) -> bool:
        if answers:
            ok = answers.pop(0)
            if ok:
                accepted.append(args)
            return ok
        accepted.append(args)
        return True

    rig = Rig(push_feedback=push)
    rig.publish()
    rig.ctl[K_SG_STATE] = SG_HALT
    rig.consumer.step()
    assert rig.consumer.stats()["feedback_backlog"] == 1
    assert rig.consumer.step() == V_IDLE
    assert rig.consumer.stats()["feedback_backlog"] == 1
    assert rig.consumer.step() == V_IDLE
    assert rig.consumer.stats()["feedback_backlog"] == 0
    assert accepted == [(L.FBK_RISK_FEEDBACK, 0, L.SIDE_BUY, 1)]
    assert rig.consumer.stats()["feedback_pushed"] == 1


def test_a_feedback_backlog_overflow_is_counted_not_silent(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cc, "FEEDBACK_BACKLOG_MAX", 1)
    rig = Rig(push_feedback=lambda *args: False)
    rig.publish()
    rig.publish()
    rig.ctl[K_SG_STATE] = SG_HALT
    rig.consumer.step()
    rig.consumer.step()
    stats = rig.consumer.stats()
    assert (stats["feedback_backlog"], stats["feedback_dropped"]) == (1, 1)
    assert len(rig.aborts) == 2


def test_aborts_never_construct_an_order_object_and_a_go_constructs_exactly_one_of_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built = {"intent": 0, "command": 0}

    def counting(name: str, factory: Callable[..., Any]) -> Callable[..., Any]:
        def make(*args: Any, **kwargs: Any) -> Any:
            built[name] += 1
            return factory(*args, **kwargs)

        return make

    monkeypatch.setattr(cc, "OrderIntent", counting("intent", OrderIntent))
    monkeypatch.setattr(cc, "OrderCommand", counting("command", OrderCommand))
    rig = Rig(builder=AdapterOrderBuilder("R47", ["TMFL6"]))
    rig.publish()
    rig.publish(deadline=NOW - 1)
    rig.ctl[K_SG_STATE] = SG_HALT
    rig.consumer.step()
    rig.ctl[K_SG_STATE] = SG_NORMAL
    rig.consumer.step()
    assert built == {"intent": 0, "command": 0}
    assert len(rig.aborts) == 2
    rig.publish()
    assert rig.consumer.step() == V_GO
    assert built == {"intent": 1, "command": 1}
    assert rig.dispatch.calls == 1


def test_adapter_order_builder_maps_the_ints_to_a_scaled_int_order_command() -> None:
    rig = Rig(builder=AdapterOrderBuilder("R47", ["TMFL6"]))
    rig.publish(qty=3, side=L.SIDE_SELL, deadline=NOW + 77, sg=SG_NORMAL)
    rig.consumer.step()
    (cmd,) = rig.dispatch.seen
    assert isinstance(cmd, OrderCommand)
    assert (cmd.cmd_id, cmd.deadline_ns, cmd.created_ns) == (1, NOW + 77, T0)
    assert cmd.storm_guard_state == StormGuardState.NORMAL
    intent = cmd.intent
    assert (intent.symbol, intent.strategy_id, intent.intent_type, intent.side) == (
        "TMFL6",
        "R47",
        IntentType.NEW,
        Side.SELL,
    )
    assert (intent.price, intent.qty, intent.intent_id) == (PRICE, 3, 1001)
    assert type(intent.price) is int
    assert intent.idempotency_key == "hp-1"
    assert intent.decision_price == PRICE


def test_take_checked_leaves_the_slot_published_when_the_row_buffer_is_too_small() -> None:
    rig = Rig()
    rig.publish()
    short = np.zeros(L.CMD_WIDTH - 1, dtype=np.int64)
    verdict = take_checked(rig.ring.slots, rig.ring.cursors, rig.ring.mask, short, rig.ctl, rig.clk, 0)
    assert verdict == V_BAD_RING
    assert (rig.ring.head(), rig.ring.tail()) == (1, 0)


def test_take_checked_on_an_empty_ring_is_idle_and_spins_for_the_budget() -> None:
    rig = Rig()
    out = np.zeros(L.CMD_WIDTH, dtype=np.int64)
    assert take_checked(rig.ring.slots, rig.ring.cursors, rig.ring.mask, out, rig.ctl, rig.clk, 0) == V_IDLE
    started = time.perf_counter_ns()
    verdict = take_checked(rig.ring.slots, rig.ring.cursors, rig.ring.mask, out, rig.ctl, rig.clk, 3_000_000)
    assert verdict == V_IDLE
    assert time.perf_counter_ns() - started > 100_000
    assert not out.any()


@pytest.mark.parametrize(
    "build",
    [
        lambda: CommandConsumer(
            SpscRing(4, L.CMD_TAKE_TSC),
            new_control(1)[0],
            np.zeros(4),
            builder=Counting(),
            dispatch=Counting(),
            on_abort=Counting(),
            tsc_hz=NS_PER_S,
        ),
        lambda: CommandConsumer(
            SpscRing(4, L.CMD_WIDTH),
            np.zeros(32, dtype=np.int32),
            np.zeros(4),
            builder=Counting(),
            dispatch=Counting(),
            on_abort=Counting(),
            tsc_hz=NS_PER_S,
        ),
        lambda: CommandConsumer(
            SpscRing(4, L.CMD_WIDTH),
            new_control(1)[0],
            np.zeros(4),
            builder=Counting(),
            dispatch=Counting(),
            on_abort=Counting(),
            tsc_hz=NS_PER_S,
            spin_ns=-1,
        ),
    ],
)
def test_construction_refuses_a_ring_or_control_array_the_kernel_would_not_use(build: Callable[[], Any]) -> None:
    with pytest.raises(ConsumerConfigError):
        build()


def test_thread_consumes_every_published_command_and_stops_cleanly() -> None:
    rig = Rig(idle_sleep_ns=50_000)
    rig.consumer.start()
    ids = [rig.publish(qty=1) for _ in range(5)]
    assert wait_for(lambda: rig.dispatch.calls == 5)
    rig.consumer.stop()
    assert not rig.consumer.alive
    assert rig.consumer.died is None
    assert rig.consumer.stats()["taken"] == len(ids)
    assert rig.drained()
    assert rig.aborts == []


def test_an_idle_consumer_backs_off_to_sleeping_polls_and_still_takes_the_next_command() -> None:
    rig = Rig(idle_sleep_ns=50_000)
    rig.consumer.start()
    assert wait_for(lambda: rig.consumer.stats()["idle_sleeps"] >= 3)
    sleeps = rig.consumer.stats()["idle_sleeps"]
    rig.publish()
    assert wait_for(lambda: rig.dispatch.calls == 1)
    rig.consumer.stop()
    assert sleeps >= 3
    assert rig.consumer.stats()["dispatched"] == 1
    assert rig.aborts == []


def test_thread_aborts_a_halted_command_it_takes_and_releases_the_pending_once() -> None:
    rig = Rig(idle_sleep_ns=50_000)
    rig.ctl[K_SG_STATE] = SG_HALT
    rig.consumer.start()
    rig.publish(qty=2)
    assert wait_for(lambda: len(rig.aborts) == 1)
    rig.consumer.stop()
    assert rig.dispatch.calls == 0
    assert rig.builder.calls == 0
    assert rig.reserved() == (0, 0)
    assert len(rig.journal) == 1
    assert len(rig.feedback) == 1


def test_a_blocked_dispatch_runs_on_the_consumer_thread_and_never_stalls_the_event_loop() -> None:
    release = threading.Event()
    where: list[str] = []

    def blocking(cmd: Any) -> None:
        where.append(threading.current_thread().name)
        release.wait(WAIT_S)

    rig = Rig(dispatch=blocking, idle_sleep_ns=50_000)

    async def scenario() -> int:
        rig.consumer.start()
        rig.publish()
        ticks = 0
        while not where:
            await asyncio.sleep(0)
            ticks += 1
            assert ticks < 5_000_000
        before = ticks
        for _ in range(200):
            await asyncio.sleep(0)
            ticks += 1
        release.set()
        return ticks - before

    advanced = asyncio.run(scenario())
    rig.consumer.stop()
    assert advanced == 200
    assert where == ["order-command-consumer"]
    assert threading.current_thread().name != where[0]


def test_a_loop_error_is_counted_and_the_thread_keeps_consuming() -> None:
    rig = Rig(idle_sleep_ns=50_000)
    original = rig.consumer.step
    failures = [1]

    def flaky(spin: int = 0) -> int:
        if failures:
            failures.pop()
            raise RuntimeError("boom")
        return original(spin)

    rig.consumer.step = flaky
    rig.consumer.start()
    rig.publish()
    assert wait_for(lambda: rig.dispatch.calls == 1)
    rig.consumer.stop()
    assert rig.consumer.stats()["loop_errors"] == 1
    assert rig.consumer.died is None


def test_a_fatal_error_in_the_thread_is_recorded_and_stop_still_returns() -> None:
    rig = Rig(dispatch=Counting(fail=KeyboardInterrupt()), idle_sleep_ns=50_000)
    rig.consumer.start()
    rig.publish()
    assert wait_for(lambda: rig.consumer.died is not None)
    rig.consumer.stop()
    assert isinstance(rig.consumer.died, KeyboardInterrupt)
    assert not rig.consumer.alive
    assert rig.consumer.stats()["outcome_unknown"] == 1


def test_stop_aborts_every_new_still_in_the_ring_as_never_sent_and_routes_the_rest() -> None:
    rig = Rig()
    first = rig.publish(qty=2)
    cancel = rig.publish(kind=L.OP_CANCEL_SIDE)
    second = rig.publish(qty=3, side=L.SIDE_SELL)
    rig.consumer.stop()
    assert [(r.reason, r.cmd_id) for r in rig.aborts] == [(ABORT_SHUTDOWN, first), (ABORT_SHUTDOWN, second)]
    assert [int(f[L.CMD_CMD_ID]) for f in rig.others] == [cancel]
    assert rig.reserved() == (0, 0)
    assert rig.reserved("SELL") == (0, 0)
    assert len(rig.journal) == 2
    assert rig.dispatch.calls == 0
    assert rig.drained()


def test_a_second_start_is_refused_and_stop_is_idempotent() -> None:
    rig = Rig(idle_sleep_ns=50_000)
    rig.consumer.start()
    with pytest.raises(RuntimeError):
        rig.consumer.start()
    rig.consumer.stop()
    rig.consumer.stop()
    assert not rig.consumer.alive


class FakeAdapter:
    def __init__(self) -> None:
        self.cmds: list[Any] = []
        self.threads: list[str] = []
        self.coroutines: list[Any] = []

    def execute_with_outcome(self, cmd: Any) -> Any:
        async def run() -> bool:
            self.cmds.append(cmd)
            self.threads.append(threading.current_thread().name)
            return True

        coro = run()
        self.coroutines.append(coro)
        return coro


def test_loop_dispatcher_runs_the_adapter_gate_on_the_event_loop_thread() -> None:
    adapter = FakeAdapter()
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, name="fake-loop")
    thread.start()
    try:
        dispatcher = LoopDispatcher(adapter, loop)
        dispatcher("cmd-1")
        assert wait_for(lambda: adapter.cmds == ["cmd-1"])
    finally:
        loop.call_soon_threadsafe(loop.stop)
        thread.join(WAIT_S)
        loop.close()
    assert adapter.threads == ["fake-loop"]
    assert dispatcher.adapter_errors == 0


def test_loop_dispatcher_proves_not_sent_when_the_loop_is_closed_or_refuses_the_hand_off() -> None:
    closed = asyncio.new_event_loop()
    closed.close()
    adapter = FakeAdapter()
    with pytest.raises(DispatchNotSent):
        LoopDispatcher(adapter, closed)("cmd")
    assert adapter.coroutines == []

    class RefusingLoop:
        def is_closed(self) -> bool:
            return False

        def call_soon_threadsafe(self, *args: Any) -> None:
            raise RuntimeError("loop is shutting down")

    with pytest.raises(DispatchNotSent):
        LoopDispatcher(adapter, RefusingLoop())("cmd")
    assert adapter.cmds == []
    assert inspect.getcoroutinestate(adapter.coroutines[0]) == inspect.CORO_CLOSED


def test_loop_abort_relay_delivers_the_record_through_call_soon_threadsafe() -> None:
    calls: list[tuple] = []

    class Loop:
        def call_soon_threadsafe(self, handler: Any, record: Any) -> None:
            calls.append((handler, record))

    handled: list[Any] = []
    record = AbortRecord(ABORT_HALT, 0, 0, 1, PRICE, 1, 1, T0, NOW, 7)
    LoopAbortRelay(Loop(), handled.append)(record)
    assert len(calls) == 1
    assert calls[0][0] == handled.append
    assert calls[0][1] is record


@pytest.mark.parametrize(
    "case,expected",
    [
        ("idle", V_IDLE),
        ("short", V_BAD_RING),
        ("halt", V_ABORT_HALT),
        ("expired", V_ABORT_DEADLINE),
        ("legacy", cc.V_ABORT_GATE),
        ("closed", cc.V_ABORT_GATE),
        ("open", V_GO),
        ("other", V_GO),
        ("plain", V_GO),
    ],
)
def test_reference_verdict_matches_compiled_consumer(monkeypatch, case, expected):
    from hft_platform.hotpath.dispatch_control import DC_WIDTH, DG_ALL, publish_dispatch_control

    gate = np.zeros(DC_WIDTH, dtype=np.int64)
    if case == "open":
        publish_dispatch_control(gate, 1, 5, NOW + 100, DG_ALL)
    if case == "plain":
        gate = None

    def run(take):
        rig = Rig()
        if case != "idle":
            rig.publish(
                kind=L.OP_CANCEL_SIDE if case == "other" else L.OP_NEW,
                deadline=NOW - 1 if case == "expired" else NOW + 1,
                sg=SG_HALT if case == "halt" else SG_NORMAL,
            )
        rig.ring.slots[0, L.CMD_DISPATCH_EPOCH] = 5
        width = L.CMD_TAKE_TSC + 1 if case == "legacy" else L.CMD_WIDTH
        out = np.zeros(1 if case == "short" else width, dtype=np.int64)
        result = take(rig.ring.slots[:, :width].copy(), rig.ring.cursors, rig.ring.mask, out, rig.ctl, rig.clk, 1, gate)
        assert rig.drained() == (case != "short")
        return result

    assert run(take_checked) == expected
    ticks = iter([0, 0, 1])
    monkeypatch.setattr(cc, "INTRINSIC_TSC", lambda: next(ticks))
    monkeypatch.setattr(cc, "INTRINSIC_RELAX", lambda: None)
    assert run(take_checked.py_func) == expected


def test_loop_settlement_distinguishes_cancel_and_failure():
    from concurrent.futures import Future

    dispatch = LoopDispatcher(None, None)
    cancelled = Future()
    cancelled.cancel()
    dispatch._settled(cancelled)
    assert dispatch.adapter_errors == 0
    failed = Future()
    failed.set_exception(RuntimeError("adapter failure"))
    dispatch._settled(failed)
    assert dispatch.adapter_errors == 1


def test_legacy_width_observer_and_optional_feedback():
    observed = []
    rig = Rig(observer=lambda row, verdict: observed.append(verdict), push_feedback=None)
    rig.publish(sg=SG_HALT)
    rig.consumer._stamped = False
    assert rig.consumer.step() == V_ABORT_HALT
    rig.consumer._feedback(0, 0, 1)
    assert observed == [V_ABORT_HALT]
    assert not rig.feedback and not rig.reserved()[0]


def test_consumer_bad_ring_and_stop_timeout():
    from unittest.mock import MagicMock

    rig = Rig()
    rig.publish()
    rig.consumer._row = np.zeros(1, dtype=np.int64)
    rig.consumer._run()
    assert not rig.drained() and not rig.dispatch.calls
    rig.consumer._thread = MagicMock()
    rig.consumer._thread.is_alive.return_value = True
    with pytest.raises(RuntimeError, match="did not stop"):
        rig.consumer.stop(timeout_ns=0)
