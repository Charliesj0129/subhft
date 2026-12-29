"""Shadow loop drive: the kernel runs in event-loop order at the loop's clock.

In shadow the kernel decision is only compared. Driving it from the quote tap made it decide on the
SDK thread before the loop had applied the order feedback that Python R47 had already seen, and at a
different time than Python's quote cooldown read, so the lockstep logged mismatches that were timing,
not logic. With shadow_drive: loop the kernel is fed through OrderedIngress and drained when the
LOBStatsEvent reaches R47.
"""

from __future__ import annotations

import asyncio
import dataclasses
from types import SimpleNamespace
from typing import Any

import pytest

from hft_platform.contracts.execution import FillEvent, OrderEvent, OrderStatus
from hft_platform.contracts.strategy import RiskFeedback, Side
from hft_platform.events import LOBStatsEvent
from hft_platform.execution.normalizer import RawExecEvent
from hft_platform.execution.router import ExecutionRouter
from hft_platform.hotpath import assembly as A
from hft_platform.hotpath import lockstep
from hft_platform.hotpath import risk as R
from tests.unit.hotpath.test_hotpath_assembly import DEC, Calls, _bind, _fake_assembly
from tests.unit.hotpath.test_hotpath_p3_control import pipeline  # noqa: F401  (fixture)

pytestmark = pytest.mark.timeout(func_only=True)

SYMBOL = "TMFL6"


def _stats(symbol: str = SYMBOL, normalizer_seq: int = 1) -> LOBStatsEvent:
    return LOBStatsEvent(
        symbol=symbol,
        ts=1000,
        imbalance=0.0,
        best_bid=1_001_500,
        best_ask=1_002_500,
        bid_depth=1,
        ask_depth=1,
        normalizer_seq=normalizer_seq,
    )


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_shadow_drive_defaults_to_loop(tmp_path: Any) -> None:
    path = tmp_path / "hotpath.yaml"
    path.write_text("mode: shadow\n")
    assert A.load_hotpath_config(path, env={}).shadow_drive == A.SHADOW_DRIVE_LOOP
    assert A.HotpathConfig().shadow_drive == A.SHADOW_DRIVE_LOOP


def test_shadow_drive_tap_is_read_from_config(tmp_path: Any) -> None:
    path = tmp_path / "hotpath.yaml"
    path.write_text("mode: shadow\nshadow_drive: tap\n")
    assert A.load_hotpath_config(path, env={}).shadow_drive == A.SHADOW_DRIVE_TAP


@pytest.mark.parametrize("raw", ["inline", "LOOP", 1, None])
def test_shadow_drive_rejects_unknown_values(tmp_path: Any, raw: Any) -> None:
    path = tmp_path / "hotpath.yaml"
    path.write_text(f"mode: shadow\nshadow_drive: {raw!r}\n" if isinstance(raw, str) else f"shadow_drive: {raw}\n")
    with pytest.raises(A.HotpathConfigError):
        A.load_hotpath_config(path, env={})
    with pytest.raises(A.HotpathConfigError):
        A.HotpathConfig(shadow_drive=raw)


# ---------------------------------------------------------------------------
# Wiring with the fake engine
# ---------------------------------------------------------------------------


def _bound_assembly(tmp_path: Any, mode: str = A.MODE_SHADOW, shadow_drive: str = A.SHADOW_DRIVE_LOOP):
    calls = Calls()
    assembly, resolver = _fake_assembly(tmp_path, calls, mode, shadow_drive=shadow_drive)
    _bind(resolver, DEC, 1)
    assembly.reconcile()
    assert assembly.stack is not None
    return assembly, calls


def test_loop_drive_builds_without_packer_or_kernel_thread_and_with_a_manual_clock(tmp_path: Any) -> None:
    assembly, calls = _bound_assembly(tmp_path)
    try:
        stack = assembly.stack
        assert assembly.loop_driven
        assert stack.packer is None
        assert int(stack.engine.ctl[R.K_CLOCK_MODE]) == 1
        assert not stack.engine.running
        assert ("engine.start", (SYMBOL,)) not in calls.log
    finally:
        assembly.stop()


def test_tap_drive_keeps_the_packer_and_the_kernel_thread(tmp_path: Any) -> None:
    assembly, calls = _bound_assembly(tmp_path, shadow_drive=A.SHADOW_DRIVE_TAP)
    try:
        assert not assembly.loop_driven
        assert assembly.stack.packer is not None
        assert assembly.stack.engine.running
    finally:
        assembly.stop()


def test_enforce_ignores_the_shadow_drive_and_keeps_the_tap(tmp_path: Any) -> None:
    calls = Calls()
    assembly, _ = _fake_assembly(tmp_path, calls, A.MODE_ENFORCE, shadow_drive=A.SHADOW_DRIVE_LOOP)
    assert not assembly.loop_driven


def test_loop_drive_tap_refuses_quotes_without_latching_a_fault(tmp_path: Any) -> None:
    assembly, _ = _bound_assembly(tmp_path)
    try:
        payload = {"code": SYMBOL, "ts": 0, "close": 100.0, "volume": 1}
        assert assembly.ingest_callback((payload,), {}, 0) == 0
        assert assembly.ingress_errors == 0
    finally:
        assembly.stop()


@pytest.mark.asyncio
async def test_loop_drive_drains_on_stats_at_the_loop_clock_and_skips_while_seeding(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hft_platform.core import timebase

    assembly, _ = _bound_assembly(tmp_path)
    try:
        assembly.stack.ingress = SimpleNamespace(close=lambda: None)  # the drain only needs a lockstep stack
        assembly.strategy._inflight_sell_oids = {}
        assembly.strategy._active_sell_oid = {}
        engine = assembly.stack.engine
        drains: list[tuple[int, int]] = []
        monkeypatch.setattr(
            engine, "drain", lambda *a, **k: drains.append((engine.wall, engine.mono)) or 0, raising=False
        )
        monkeypatch.setattr(timebase, "now_ns", lambda: 111)
        monkeypatch.setattr(timebase, "monotonic_ns", lambda: 222)

        assembly.before_event(_stats("OTHER"))
        assert drains == []

        assembly.before_event(_stats())
        assert drains == [(111, 222)]

        assembly._seeding = True
        assembly.before_event(_stats())
        assert drains == [(111, 222)]
        assert assembly.shadow_hook_errors == 0
    finally:
        assembly._seeding = False
        assembly.stop()


# ---------------------------------------------------------------------------
# Real kernel next to the Python R47 pipeline
# ---------------------------------------------------------------------------


def _reject(rig: Any, side: Side) -> None:
    """A risk reject as the runner delivers it: to the strategy, then to the hot path."""
    feedback = RiskFeedback(
        intent_id=0,
        strategy_id=rig.strat.strategy_id,
        symbol=SYMBOL,
        reason_code="REJECTED",
        timestamp_ns=rig.clock.wall,
        side=side,
        was_approved=False,
    )
    rig.strat.on_risk_feedback(feedback)
    rig.assembly.on_risk_feedback(feedback)


def _book(rig: Any, index: int) -> Any:
    from tests.unit.hotpath._r47_lockstep import make_bidask

    payload = make_bidask(rig.clock.wall, [(20000 + index % 2, 5 + index % 3)], [(20010 + index % 2, 7)])
    return rig.norm.normalize_bidask(payload)


async def _python_book(rig: Any, event: Any, gap_ns: int = 0) -> None:
    """The live order: book, then (gap_ns later) its stats, then the feature update."""
    stats = rig.lob.process_event(event)
    update = rig.fe.process_lob_update(event, stats, local_ts_ns=event.meta.local_ts) if stats is not None else None
    await rig.runner.process_event(event)
    rig.advance(gap_ns)
    if stats is not None:
        await rig.runner.process_event(stats)
    if update is not None:
        await rig.runner.process_event(update)


def test_loop_drive_kernel_keeps_lockstep_without_any_external_drain(pipeline: Any) -> None:  # noqa: F811
    rig = pipeline
    for index in range(80):
        rig.advance(10_000_000)
        rig._run(_python_book(rig, _book(rig, index)))
        rig.assembly.stack.comparator.consume(rig.eng.take_decisions())
        assert rig.state_diff() == {}
    comparator = rig.assembly.stack.comparator
    assert comparator.matches == 80
    assert comparator.mismatches == 0


def test_loop_drive_kernel_reads_the_cooldown_at_the_time_python_decides(pipeline: Any) -> None:  # noqa: F811
    """The book lands just before the cooldown ends and its stats just after; both sides must quote."""
    rig = pipeline
    strat = rig.strat
    cooldown = int(strat._QUOTE_COOLDOWN_NS)
    for index in range(5):
        rig.advance(10_000_000)
        rig._run(_python_book(rig, _book(rig, index)))
    last_q = max(strat._last_quote_ns.values())
    assert last_q > 0
    for side in (Side.BUY, Side.SELL):
        _reject(rig, side)
    assert strat._pending_buy.get(SYMBOL, 0) == strat._pending_sell.get(SYMBOL, 0) == 0
    rig.advance(last_q + cooldown - rig.clock.wall - 2_000_000)
    rig._run(_python_book(rig, _book(rig, 5), gap_ns=4_000_000))
    rig.assembly.stack.comparator.consume(rig.eng.take_decisions())
    assert max(strat._last_quote_ns.values()) > last_q
    assert rig.state_diff() == {}
    assert rig.assembly.stack.comparator.mismatches == 0


def _slow_python_handler(rig: Any, monkeypatch: pytest.MonkeyPatch, run_ns: int) -> None:
    """R47's handler takes run_ns between the kernel's drain and the point where Python reaches its quote."""
    strat = rig.strat
    original = strat._generate_quotes

    def slow(symbol: Any, event: Any, pe: Any) -> None:
        rig.advance(run_ns)
        original(symbol, event, pe)

    monkeypatch.setattr(strat, "_generate_quotes", slow)


def _quote_then_release(rig: Any) -> tuple[int, int]:
    strat = rig.strat
    for index in range(5):
        rig.advance(10_000_000)
        rig._run(_python_book(rig, _book(rig, index)))
    last_q = max(strat._last_quote_ns.values())
    assert last_q > 0
    for side in (Side.BUY, Side.SELL):
        _reject(rig, side)
    return last_q, int(strat._QUOTE_COOLDOWN_NS)


@pytest.mark.parametrize("drain_before_end_ns", [100_000, -100_000])
def test_loop_drive_python_quotes_at_the_instant_the_kernel_decided(
    pipeline: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    drain_before_end_ns: int,
) -> None:
    """Stats land within R47's handler run time of the cooldown's end; both sides must make the same call.

    The track gate releases every quote in the minutes before a session close, so R47 re-quotes the moment
    its cooldown ends and every stats event sits on that boundary. Python used to read the clock again
    once its handler reached the quote, a few hundred microseconds after the kernel had decided.
    """
    rig = pipeline
    strat = rig.strat
    last_q, cooldown = _quote_then_release(rig)
    _slow_python_handler(rig, monkeypatch, 300_000)
    quotes_before = strat._quotes_sent
    rig.advance(last_q + cooldown - drain_before_end_ns - rig.clock.wall)
    rig._run(_python_book(rig, _book(rig, 5)))
    rig.assembly.stack.comparator.consume(rig.eng.take_decisions())
    assert (strat._quotes_sent > quotes_before) is (drain_before_end_ns < 0)
    assert rig.state_diff() == {}
    assert rig.assembly.stack.comparator.mismatches == 0


def test_r47_reads_the_handed_clock_only_for_the_event_it_was_handed_with(pipeline: Any) -> None:  # noqa: F811
    rig = pipeline
    strat = rig.strat
    rig.advance(10_000_000)
    rig._run(_python_book(rig, _book(rig, 0)))
    handed = strat._decision_clock
    assert handed is not None
    event, wall_ns = handed
    assert strat._decision_now_ns(event) == wall_ns
    rig.advance(5_000_000)
    assert strat._decision_now_ns(_stats()) == rig.clock.wall


# ---------------------------------------------------------------------------
# Execution feedback: applied by the router first, delivered by the bus later
# ---------------------------------------------------------------------------


def _router(rig: Any, tmp_path: Any, monkeypatch: pytest.MonkeyPatch) -> ExecutionRouter:
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "fills.jsonl"))
    bus = SimpleNamespace(publish_nowait=lambda _e: None, publish_many_nowait=lambda _e: None)
    router = ExecutionRouter(bus, asyncio.Queue(), {}, rig.assembly.position_store, lambda _sid, _oid: None)
    router.hotpath_assembly = rig.assembly
    return router


def _cancelled(rig: Any, side: Side) -> OrderEvent:
    return OrderEvent(
        order_id=f"order-{int(side)}",
        strategy_id=rig.strat.strategy_id,
        symbol=SYMBOL,
        status=OrderStatus.CANCELLED,
        submitted_qty=1,
        filled_qty=0,
        remaining_qty=1,
        price=200_000_000,
        side=side,
        ingest_ts_ns=rig.clock.wall,
        broker_ts_ns=rig.clock.wall,
        client_order_id=f"{rig.strat.strategy_id}:{int(side)}",
    )


def _filled(rig: Any, side: Side) -> FillEvent:
    return FillEvent(
        fill_id=f"deal-{int(side)}",
        account_id="test-account",
        order_id=f"order-{int(side)}",
        strategy_id=rig.strat.strategy_id,
        symbol=SYMBOL,
        side=side,
        qty=1,
        price=200_000_000,
        fee=0,
        tax=0,
        ingest_ts_ns=rig.clock.wall,
        match_ts_ns=rig.clock.wall,
        client_order_id=f"{rig.strat.strategy_id}:{int(side)}",
    )


def _quoted_past_cooldown(rig: Any) -> None:
    for index in range(5):
        rig.advance(10_000_000)
        rig._run(_python_book(rig, _book(rig, index)))
    assert (rig.pstate()["pend_b"], rig.pstate()["pend_s"]) == (1, 1)
    rig.advance(int(rig.strat._QUOTE_COOLDOWN_NS) + 1_000_000)


def _assert_lockstep(rig: Any) -> None:
    comparator = rig.assembly.stack.comparator
    comparator.consume(rig.eng.take_decisions())
    assert rig.state_diff() == {}
    assert comparator.mismatches == 0
    assert not comparator._python and not comparator._kernel


@pytest.mark.parametrize("kind", ["fill", "cancelled", "cancelled_without_quantities"])
def test_feedback_reaches_the_kernel_when_the_bus_delivers_it_not_when_the_router_applies_it(
    pipeline: Any,  # noqa: F811
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    """A stats event already waiting in the bus is decided before the feedback on both sides."""
    rig = pipeline
    router = _router(rig, tmp_path, monkeypatch)
    _quoted_past_cooldown(rig)
    quotes = rig.strat._quotes_sent
    make = _filled if kind == "fill" else _cancelled
    events = [make(rig, side) for side in (Side.BUY, Side.SELL)]
    status = {"order_quantity": 1, "cancel_quantity": 1} if kind == "cancelled" else {}
    for event in events:
        if kind == "fill":
            router._admission_fill_applied(event, None)
        else:
            router._admission_order_terminal(event, RawExecEvent("order", {"status": status}, rig.clock.wall))

    rig._run(_python_book(rig, _book(rig, 5)))
    assert rig.strat._quotes_sent == quotes
    _assert_lockstep(rig)

    for event in events:
        rig._run(rig.runner.process_event(event))
    rig.advance(10_000_000)
    rig._run(_python_book(rig, _book(rig, 7)))
    assert rig.strat._quotes_sent > quotes
    _assert_lockstep(rig)


def test_a_cancel_after_a_ttl_release_is_skipped_on_both_sides(
    pipeline: Any,  # noqa: F811
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rig = pipeline
    router = _router(rig, tmp_path, monkeypatch)
    _quoted_past_cooldown(rig)
    event = _cancelled(rig, Side.BUY)
    router._admission_order_terminal(event, RawExecEvent("order", {"status": {}}, rig.clock.wall))
    rig.strat._ttl_released_keys.add(event.client_order_id)
    rig._run(rig.runner.process_event(event))
    assert rig.pstate()["pend_b"] == 1
    rig._run(_python_book(rig, _book(rig, 5)))
    _assert_lockstep(rig)


def test_a_fill_r47_drops_as_a_duplicate_does_not_reach_the_kernel(pipeline: Any) -> None:  # noqa: F811
    rig = pipeline
    _quoted_past_cooldown(rig)
    event = _filled(rig, Side.BUY)
    for _ in range(2):
        rig._run(rig.runner.process_event(event))
    assert rig.pstate()["pos"] == 1
    rig._run(_python_book(rig, _book(rig, 5)))
    _assert_lockstep(rig)


# ---------------------------------------------------------------------------
# Events the runner discards as stale
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("skipped", "compared"), [("book", 20), ("stats", 20), ("feature_update", 21)])
def test_a_stale_skipped_event_leaves_no_kernel_decision_without_a_partner(
    pipeline: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    skipped: str,
    compared: int,
) -> None:
    """Stats carry no local receive time unless HFT_LOB_LOCAL_TS is on, which the kernel refuses, so live it is the
    book that is discarded while its stats still reach R47. The stats case stamps the time by hand."""
    rig = pipeline
    comparator = rig.assembly.stack.comparator
    mono = [0]
    monkeypatch.setattr(lockstep, "time", SimpleNamespace(monotonic_ns=lambda: mono[0]))
    _quoted_past_cooldown(rig)
    comparator.consume(rig.eng.take_decisions())
    matched = comparator.matches
    late_ns = rig.runner._stale_event_threshold_ns + 1_000_000
    event = _book(rig, 5)
    delivered: list[str] = []
    before = rig.assembly.before_event

    def record(received: Any, *args: Any) -> Any:
        delivered.append(type(received).__name__)
        return before(received, *args)

    if skipped == "stats":
        process = rig.lob.process_event
        stamped = SimpleNamespace(
            process_event=lambda e: dataclasses.replace(process(e), local_ts=e.meta.local_ts),
        )
        monkeypatch.setattr(rig, "lob", stamped)
    monkeypatch.setattr(rig.assembly, "before_event", record)
    if skipped == "book":
        rig.advance(late_ns)
    rig._run(_python_book(rig, event, gap_ns=late_ns))
    assert (
        delivered
        == {
            "book": ["LOBStatsEvent"],
            "stats": ["BidAskEvent"],
            "feature_update": ["BidAskEvent", "LOBStatsEvent"],
        }[skipped]
    )

    for index in range(6, 26):
        rig.advance(10_000_000)
        rig._run(_python_book(rig, _book(rig, index)))
        comparator.consume(rig.eng.take_decisions())
        mono[0] += 100_000_000
    _assert_lockstep(rig)
    assert comparator.matches == matched + compared
    assert rig.assembly.shadow_stale_resyncs == 1
    assert rig.assembly.shadow_hook_errors == 0
