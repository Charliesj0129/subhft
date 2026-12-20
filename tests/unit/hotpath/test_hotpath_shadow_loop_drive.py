"""Shadow loop drive: the kernel runs in event-loop order at the loop's clock.

In shadow the kernel decision is only compared. Driving it from the quote tap made it decide on the
SDK thread before the loop had applied the order feedback that Python R47 had already seen, and at a
different time than Python's quote cooldown read, so the lockstep logged mismatches that were timing,
not logic. With shadow_drive: loop the kernel is fed through OrderedIngress and drained when the
LOBStatsEvent reaches R47.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from hft_platform.contracts.strategy import RiskFeedback, Side
from hft_platform.events import LOBStatsEvent
from hft_platform.hotpath import assembly as A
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
