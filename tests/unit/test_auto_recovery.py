"""Automatic restart recovery: HALT is kept or released exactly when it is safe.

Crash-state matrix for ``execution/auto_recovery.py``: working orders present,
partial fills during recovery, snapshot churn, broker query failures, mock data
under live, positions that differ from the restored checkpoint, and a broker
with no open-order listing. Time is simulated: the coordinator's sleep advances
a fake monotonic clock, so no test sleeps for real.
"""

from __future__ import annotations

import inspect
from types import SimpleNamespace
from typing import Any

import pytest
from prometheus_client import REGISTRY

from hft_platform.contracts.execution import FillEvent
from hft_platform.contracts.strategy import IntentType, OrderIntent, Side, StormGuardState
from hft_platform.execution.auto_recovery import (
    RESULT_ARMED,
    RESULT_BROKER_QUERY_FAILED,
    RESULT_EXEC_BACKLOG,
    RESULT_MOCK_IN_LIVE,
    RESULT_NOT_QUIESCENT,
    RESULT_OPEN_ORDERS_UNSUPPORTED,
    RESULT_POSITION_CONFLICT,
    RESULT_VERIFY_MISMATCH,
    RESULTS,
    STATE_ARMED,
    STATE_RETRYING,
    AutoRecoveryConfig,
    AutoRecoveryCoordinator,
    BrokerSnapshot,
    auto_recovery_enabled,
    broker_session_is_mock,
)
from hft_platform.execution.positions import PositionStore
from hft_platform.feed_adapter.shioaji.order_gateway import OrderGateway
from hft_platform.risk import manual_latches
from hft_platform.risk.storm_guard import StormGuard

CFG = AutoRecoveryConfig(quiescence_window_ms=2000, poll_interval_ms=1000, max_wait_ms=10000, backoff_max_ms=8000)


class FakeTime:
    """Monotonic clock advanced only by the coordinator's own sleeps."""

    def __init__(self) -> None:
        self.ns = 0
        self.sleeps: list[float] = []

    def clock(self) -> int:
        return self.ns

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.ns += int(seconds * 1_000_000_000)


async def _direct(fn: Any, *args: Any) -> Any:
    return fn(*args)


class Trade:
    """A broker working order with a Shioaji-shaped identity."""

    def __init__(self, oid: str) -> None:
        self.order = type("O", (), {"id": oid})()


class FakeBroker:
    """Broker facade with ``list_open_orders``, ``cancel_order`` and ``get_positions``."""

    def __init__(self, open_orders: list[Trade] | None = None, positions: dict[str, int] | None = None) -> None:
        self.api = object()
        self.open = list(open_orders or [])
        self.positions = dict(positions or {})
        self.cancelled: list[str] = []
        self.list_calls = 0
        self.position_calls = 0
        self.refuse_cancel = False
        self.list_error: Exception | None = None
        self.positions_none = False
        self.on_cancel: Any = None
        self.on_positions: Any = None

    def list_open_orders(self) -> list[Trade]:
        self.list_calls += 1
        if self.list_error is not None:
            raise self.list_error
        return list(self.open)

    def cancel_order(self, trade: Trade) -> None:
        self.cancelled.append(trade.order.id)
        if self.on_cancel is not None:
            self.on_cancel(trade)
        if not self.refuse_cancel:
            self.open.remove(trade)

    def get_positions(self) -> list[dict[str, Any]] | None:
        self.position_calls += 1
        if self.on_positions is not None:
            self.on_positions(self.position_calls)
        if self.positions_none:
            return None
        return [{"code": sym, "quantity": qty} for sym, qty in self.positions.items()]


class FubonLikeBroker:
    """A facade whose class defines no ``list_open_orders``."""

    def __init__(self) -> None:
        self.cancel_calls = 0

    def cancel_order(self, trade: Any) -> None:
        self.cancel_calls += 1

    def get_positions(self) -> list[Any]:
        return []


class Strategy:
    """Records the positions the platform seeds into it."""

    def __init__(self, strategy_id: str) -> None:
        self.strategy_id = strategy_id
        self.seeded: list[dict[str, int]] = []

    def seed_local_pos(self, positions: dict[str, int]) -> None:
        self.seeded.append(dict(positions))


@pytest.fixture()
def guard(monkeypatch: pytest.MonkeyPatch) -> StormGuard:
    monkeypatch.setenv("HFT_STORMGUARD_HALT_COOLDOWN_S", "0")
    monkeypatch.setenv("HFT_STORMGUARD_DE_ESCALATE_N", "1")
    return StormGuard()


def _coordinator(
    broker: Any,
    store: PositionStore,
    guard: StormGuard,
    fake: FakeTime,
    *,
    order_mode: str = "live",
    **kwargs: Any,
) -> AutoRecoveryCoordinator:
    coordinator = AutoRecoveryCoordinator(
        broker,
        store,
        guard,
        order_mode=order_mode,
        account_id="ACC",
        config=CFG,
        sleep=fake.sleep,
        clock_ns=fake.clock,
        run_blocking=_direct,
        **kwargs,
    )
    coordinator.engage()
    return coordinator


def approve_broker_book(*books: tuple[str, int, int]) -> None:
    """An operator's ``hft risk rearm reconciliation_mismatch --adopt-broker`` for (symbol, local, broker) rows."""
    name = manual_latches.RECONCILIATION_MISMATCH
    rows = [{"symbol": symbol, "local": local, "broker": broker} for symbol, local, broker in books]
    manual_latches.activate(name, "books differ", actor="engine", evidence={"positions": rows})
    token = manual_latches.tokens()[name]
    assert manual_latches.confirm(name, token=token, reason="statement checked", actor="cli:op", adopt_broker=True)


def _new_intent() -> OrderIntent:
    return OrderIntent(
        intent_id=1, strategy_id="r47", symbol="TMFL6", intent_type=IntentType.NEW, side=Side.BUY, price=1, qty=1
    )


def _cancel_intent() -> OrderIntent:
    return OrderIntent(
        intent_id=2,
        strategy_id="r47",
        symbol="TMFL6",
        intent_type=IntentType.CANCEL,
        side=Side.BUY,
        price=0,
        qty=0,
        target_order_id="x",
    )


def _fill(strategy_id: str, symbol: str, side: Side, qty: int) -> FillEvent:
    return FillEvent(
        fill_id="f1",
        account_id="ACC",
        order_id="o1",
        strategy_id=strategy_id,
        symbol=symbol,
        side=side,
        qty=qty,
        price=200_000_000,
        fee=0,
        tax=0,
        ingest_ts_ns=1,
        match_ts_ns=1,
    )


def _attempts(result: str) -> float:
    return REGISTRY.get_sample_value("auto_recovery_attempts_total", {"result": result}) or 0.0


def _held(guard: StormGuard) -> bool:
    return guard.state == StormGuardState.HALT and guard.boot_recovery_hold


@pytest.mark.asyncio
async def test_auto_rearm_clean_restart_with_no_orders_or_positions(guard: StormGuard) -> None:
    fake = FakeTime()
    coordinator = _coordinator(FakeBroker(), PositionStore(), guard, fake)

    assert _held(guard)
    assert guard.validate(_new_intent()) == (False, "STORMGUARD_HALT")

    result = await coordinator.run_attempt()

    assert result.armed and result.result == RESULT_ARMED
    assert guard.boot_recovery_hold is False
    guard.update()
    assert guard.state == StormGuardState.NORMAL
    assert guard.validate(_new_intent())[0] is True


def test_release_with_kill_switch_hold_still_halted(guard: StormGuard) -> None:
    guard.engage_boot_recovery_halt("BOOT_RECOVERY: restart")
    guard.set_kill_switch_hold(True)

    guard.release_boot_recovery_hold()
    guard.update()

    assert guard.boot_recovery_hold is False
    assert guard.state == StormGuardState.HALT


def test_boot_hold_blocks_deescalation_until_released(guard: StormGuard) -> None:
    guard.engage_boot_recovery_halt("BOOT_RECOVERY: restart")

    guard.update()
    assert guard.state == StormGuardState.HALT

    guard.release_boot_recovery_hold()
    guard.update()
    assert guard.state == StormGuardState.NORMAL


@pytest.mark.asyncio
async def test_cancel_all_issued_exactly_once_per_working_order(guard: StormGuard) -> None:
    fake = FakeTime()
    broker = FakeBroker(open_orders=[Trade("a"), Trade("b")])
    coordinator = _coordinator(broker, PositionStore(), guard, fake)

    result = await coordinator.run_attempt()

    assert result.armed
    assert result.cancels_issued == 2
    assert sorted(broker.cancelled) == ["a", "b"]


@pytest.mark.asyncio
async def test_cancels_allowed_new_blocked_during_boot_halt(guard: StormGuard) -> None:
    _coordinator(FakeBroker(), PositionStore(), guard, FakeTime())

    assert guard.validate(_cancel_intent()) == (True, "OK")
    assert guard.validate(_new_intent()) == (False, "STORMGUARD_HALT")
    assert "boot_recovery" in guard.state_reason


@pytest.mark.asyncio
async def test_halt_kept_when_working_order_survives_cancel(guard: StormGuard) -> None:
    fake = FakeTime()
    broker = FakeBroker(open_orders=[Trade("stuck")])
    broker.refuse_cancel = True
    coordinator = _coordinator(broker, PositionStore(), guard, fake)
    before = _attempts(RESULT_NOT_QUIESCENT)

    first = await coordinator.run_attempt()
    second = await coordinator.run_attempt()

    assert not first.armed and first.result == RESULT_NOT_QUIESCENT
    assert not second.armed
    assert broker.cancelled == ["stuck", "stuck"]
    assert first.cancels_issued == 1 and second.cancels_issued == 1
    assert _held(guard)
    assert _attempts(RESULT_NOT_QUIESCENT) - before == 2


@pytest.mark.asyncio
async def test_partial_fill_during_cancel_adopted_from_broker(guard: StormGuard) -> None:
    fake = FakeTime()
    store = PositionStore()
    broker = FakeBroker(open_orders=[Trade("bid")])

    def _partial_fill(_trade: Trade) -> None:
        broker.positions["TMFL6"] = 1
        store.on_fill(_fill("r47", "TMFL6", Side.BUY, 1))

    broker.on_cancel = _partial_fill
    coordinator = _coordinator(broker, store, guard, fake)

    result = await coordinator.run_attempt()

    assert result.armed
    assert result.corrections == []
    assert store.net_qty_for_symbol("TMFL6") == 1
    assert store.net_qty_for_symbol("TMFL6", "r47") == 1


@pytest.mark.asyncio
async def test_partial_fill_reported_to_broker_only_is_seeded_once_approved(guard: StormGuard) -> None:
    approve_broker_book(("TMFL6", 0, 1))
    fake = FakeTime()
    store = PositionStore()
    broker = FakeBroker(open_orders=[Trade("bid")])
    broker.on_cancel = lambda _t: broker.positions.__setitem__("TMFL6", 1)
    coordinator = _coordinator(broker, store, guard, fake)

    result = await coordinator.run_attempt()

    assert result.armed
    assert store.net_qty_for_symbol("TMFL6") == 1
    assert result.corrections[0]["owner"] == "MANUAL"
    assert result.corrections[0]["avg"] == -1


@pytest.mark.asyncio
async def test_fill_after_seeding_keeps_halt_and_needs_a_new_approval(guard: StormGuard) -> None:
    approve_broker_book(("TMFL6", 0, 1))
    fake = FakeTime()
    store = PositionStore()
    broker = FakeBroker(positions={"TMFL6": 1})
    applied: list[int] = []

    def _late_fill(call: int) -> None:
        if call == 4 and not applied:
            applied.append(call)
            store.on_fill(_fill("r47", "TMFL6", Side.BUY, 1))

    broker.on_positions = _late_fill
    coordinator = _coordinator(broker, store, guard, fake)
    before = _attempts(RESULT_VERIFY_MISMATCH)

    assert not (await coordinator.run_attempt()).armed
    assert applied == [4]
    assert (await coordinator.run_attempt()).result == RESULT_POSITION_CONFLICT
    assert store.net_qty_for_symbol("TMFL6") == 2, "the approved book already contained the late fill"
    approve_broker_book(("TMFL6", 2, 1))
    result = await coordinator.run_attempt()

    assert result.armed
    assert _attempts(RESULT_VERIFY_MISMATCH) - before == 1
    assert store.net_qty_for_symbol("TMFL6") == 1
    assert guard.boot_recovery_hold is False


@pytest.mark.asyncio
async def test_snapshot_churn_keeps_halt_not_quiescent(guard: StormGuard) -> None:
    fake = FakeTime()
    broker = FakeBroker(positions={"TMFL6": 1})
    broker.on_positions = lambda call: broker.positions.__setitem__("TMFL6", 1 + call % 2)
    coordinator = _coordinator(broker, PositionStore(), guard, fake)

    result = await coordinator.run_attempt()

    assert not result.armed and result.result == RESULT_NOT_QUIESCENT
    assert _held(guard)
    assert fake.ns >= CFG.max_wait_ms * 1_000_000


@pytest.mark.asyncio
async def test_open_order_query_failure_keeps_halt(guard: StormGuard) -> None:
    broker = FakeBroker()
    broker.list_error = ConnectionError("broker down")
    coordinator = _coordinator(broker, PositionStore(), guard, FakeTime())

    result = await coordinator.run_attempt()

    assert result.result == RESULT_BROKER_QUERY_FAILED
    assert broker.cancelled == []
    assert _held(guard)


@pytest.mark.asyncio
async def test_position_query_none_keeps_halt(guard: StormGuard) -> None:
    broker = FakeBroker()
    broker.positions_none = True
    coordinator = _coordinator(broker, PositionStore(), guard, FakeTime())

    result = await coordinator.run_attempt()

    assert result.result == RESULT_BROKER_QUERY_FAILED
    assert _held(guard)


@pytest.mark.asyncio
async def test_mock_session_in_live_refuses_to_arm(guard: StormGuard) -> None:
    broker = FakeBroker()
    broker.api = None
    coordinator = _coordinator(broker, PositionStore(), guard, FakeTime(), order_mode="live")
    before = _attempts(RESULT_MOCK_IN_LIVE)

    result = await coordinator.run_attempt()

    assert result.result == RESULT_MOCK_IN_LIVE
    assert broker.list_calls == 0
    assert _held(guard)
    assert _attempts(RESULT_MOCK_IN_LIVE) - before == 1


@pytest.mark.asyncio
async def test_mock_session_in_sim_arms(guard: StormGuard) -> None:
    broker = FakeBroker()
    broker.api = None
    coordinator = _coordinator(broker, PositionStore(), guard, FakeTime(), order_mode="sim")

    result = await coordinator.run_attempt()

    assert result.armed


def test_mock_detection_distinguishes_missing_session_from_real_empty() -> None:
    real = FakeBroker()
    mock = FakeBroker()
    mock.api = None

    assert broker_session_is_mock(real) is False
    assert broker_session_is_mock(mock) is True
    assert broker_session_is_mock(FubonLikeBroker()) is False


@pytest.mark.asyncio
async def test_broker_without_open_order_listing_keeps_halt(guard: StormGuard) -> None:
    broker = FubonLikeBroker()
    coordinator = _coordinator(broker, PositionStore(), guard, FakeTime())

    result = await coordinator.run_attempt()

    assert result.result == RESULT_OPEN_ORDERS_UNSUPPORTED
    assert broker.cancel_calls == 0
    assert _held(guard)


@pytest.mark.asyncio
async def test_an_approved_broker_quantity_wins_same_side(guard: StormGuard) -> None:
    approve_broker_book(("TMFL6", 2, 1))
    store = PositionStore()
    store.load_recovery("ACC", "TMFL6", net_qty=2, avg_price_scaled=200_000_000, strategy_id="r47")
    broker = FakeBroker(positions={"TMFL6": 1})
    coordinator = _coordinator(broker, store, guard, FakeTime())

    result = await coordinator.run_attempt()

    assert result.armed
    assert store.net_qty_for_symbol("TMFL6", "r47") == 1
    assert result.corrections == [
        {"symbol": "TMFL6", "local_qty": 2, "broker_qty": 1, "owner": "r47", "avg": 200_000_000}
    ]


@pytest.mark.asyncio
async def test_an_approved_side_flip_has_unknown_basis(guard: StormGuard) -> None:
    approve_broker_book(("TMFL6", 1, -1), ("TXFL6", 0, 1))
    store = PositionStore()
    store.load_recovery("ACC", "TMFL6", net_qty=1, avg_price_scaled=200_000_000, strategy_id="r47")
    broker = FakeBroker(positions={"TMFL6": -1, "TXFL6": 1})
    coordinator = _coordinator(broker, store, guard, FakeTime())

    result = await coordinator.run_attempt()

    assert result.armed
    assert store.net_qty_for_symbol("TMFL6", "r47") == -1
    assert store.net_qty_for_symbol("TXFL6", "MANUAL") == 1
    by_symbol = {c["symbol"]: c for c in result.corrections}
    assert by_symbol["TMFL6"]["avg"] == -1
    assert by_symbol["TXFL6"]["owner"] == "MANUAL"


@pytest.mark.asyncio
async def test_checkpoint_position_broker_flat_is_cleared_once_approved(guard: StormGuard) -> None:
    approve_broker_book(("TMFL6", 1, 0))
    store = PositionStore()
    store.load_recovery("ACC", "TMFL6", net_qty=1, avg_price_scaled=200_000_000, strategy_id="r47")
    coordinator = _coordinator(FakeBroker(), store, guard, FakeTime())

    result = await coordinator.run_attempt()

    assert result.armed
    assert store.net_qty_for_symbol("TMFL6") == 0


@pytest.mark.asyncio
async def test_sim_order_mode_keeps_store_positions(guard: StormGuard) -> None:
    store = PositionStore()
    store.load_recovery("ACC", "TMFL6", net_qty=1, avg_price_scaled=200_000_000, strategy_id="r47")
    coordinator = _coordinator(FakeBroker(), store, guard, FakeTime(), order_mode="sim")

    result = await coordinator.run_attempt()

    assert result.armed
    assert store.net_qty_for_symbol("TMFL6", "r47") == 1


@pytest.mark.asyncio
async def test_exec_backlog_keeps_halt(guard: StormGuard) -> None:
    coordinator = _coordinator(FakeBroker(), PositionStore(), guard, FakeTime(), exec_backlog=lambda: 3)

    result = await coordinator.run_attempt()

    assert result.result == RESULT_EXEC_BACKLOG
    assert _held(guard)


@pytest.mark.asyncio
async def test_strategy_seeded_with_its_own_position_on_arm(guard: StormGuard) -> None:
    store = PositionStore()
    store.load_recovery("ACC", "TMFL6", net_qty=1, avg_price_scaled=200_000_000, strategy_id="r47")
    r47 = Strategy("r47")
    other = Strategy("other")
    coordinator = _coordinator(
        FakeBroker(positions={"TMFL6": 1}), store, guard, FakeTime(), strategies=lambda: [r47, other]
    )

    result = await coordinator.run_attempt()

    assert result.armed
    assert r47.seeded == [{"TMFL6": 1}]
    assert other.seeded == []


@pytest.mark.asyncio
async def test_on_armed_called_once_only_on_success(guard: StormGuard) -> None:
    calls: list[str] = []
    broker = FakeBroker()
    broker.list_error = ConnectionError("down")
    coordinator = _coordinator(broker, PositionStore(), guard, FakeTime(), on_armed=lambda: calls.append("armed"))

    await coordinator.run_attempt()
    assert calls == []
    broker.list_error = None
    await coordinator.run_attempt()

    assert calls == ["armed"]


@pytest.mark.asyncio
async def test_run_retries_with_exponential_backoff_until_armed(guard: StormGuard) -> None:
    fake = FakeTime()
    broker = FakeBroker()
    failures = {"left": 3}
    original = broker.list_open_orders

    def _flaky() -> list[Trade]:
        if failures["left"] > 0:
            failures["left"] -= 1
            raise ConnectionError("down")
        return original()

    broker.list_open_orders = _flaky
    coordinator = _coordinator(broker, PositionStore(), guard, fake)

    result = await coordinator.run()

    assert result.armed
    assert coordinator.attempts == 4
    assert fake.sleeps[:3] == [1.0, 2.0, 4.0]
    assert coordinator.consecutive_failures == 0


def test_backoff_is_capped() -> None:
    coordinator = AutoRecoveryCoordinator(
        FakeBroker(), PositionStore(), StormGuard(), order_mode="live", account_id="ACC", config=CFG
    )

    assert [coordinator.backoff_ms(n) for n in (1, 2, 3, 4, 5, 30)] == [1000, 2000, 4000, 8000, 8000, 8000]


@pytest.mark.asyncio
async def test_metrics_report_retrying_then_armed(guard: StormGuard) -> None:
    broker = FakeBroker()
    broker.list_error = ConnectionError("down")
    coordinator = _coordinator(broker, PositionStore(), guard, FakeTime())

    await coordinator.run_attempt()

    assert REGISTRY.get_sample_value("auto_recovery_state") == STATE_RETRYING
    assert REGISTRY.get_sample_value("auto_recovery_boot_hold") == 1
    assert REGISTRY.get_sample_value("auto_recovery_consecutive_failures") == 1
    for result in RESULTS:
        assert REGISTRY.get_sample_value("auto_recovery_attempts_total", {"result": result}) is not None

    broker.list_error = None
    await coordinator.run_attempt()

    assert REGISTRY.get_sample_value("auto_recovery_state") == STATE_ARMED
    assert REGISTRY.get_sample_value("auto_recovery_boot_hold") == 0
    assert REGISTRY.get_sample_value("auto_recovery_consecutive_failures") == 0
    assert REGISTRY.get_sample_value("auto_recovery_cancels_total") is not None


def test_snapshot_equality_ignores_read_time() -> None:
    first = BrokerSnapshot(open_orders=(), positions=(("TMFL6", 1),), taken_ns=1)
    later = BrokerSnapshot(open_orders=(), positions=(("TMFL6", 1),), taken_ns=9)
    moved = BrokerSnapshot(open_orders=(), positions=(("TMFL6", 2),), taken_ns=9)

    assert first.same_book(later)
    assert not first.same_book(moved)


def test_config_from_env_keeps_poll_within_window(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_AUTO_RECOVERY_QUIESCENCE_MS", "1500")
    monkeypatch.setenv("HFT_AUTO_RECOVERY_POLL_MS", "5000")
    monkeypatch.setenv("HFT_AUTO_RECOVERY_MAX_WAIT_MS", "bad")

    cfg = AutoRecoveryConfig.from_env()

    assert cfg.quiescence_window_ms == 1500
    assert cfg.poll_interval_ms == 1500
    assert cfg.max_wait_ms == 30000


def test_config_default_window_exceeds_measured_ack_p99(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HFT_AUTO_RECOVERY_QUIESCENCE_MS", raising=False)

    assert AutoRecoveryConfig.from_env().quiescence_window_ms == 2000
    assert AutoRecoveryConfig.from_env().quiescence_window_ms > 700


@pytest.mark.parametrize(("value", "expected"), [(None, True), ("1", True), ("0", False), ("off", False)])
def test_enabled_flag_defaults_on(monkeypatch: pytest.MonkeyPatch, value: str | None, expected: bool) -> None:
    if value is None:
        monkeypatch.delenv("HFT_AUTO_RECOVERY_ENABLED", raising=False)
    else:
        monkeypatch.setenv("HFT_AUTO_RECOVERY_ENABLED", value)

    assert auto_recovery_enabled() is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed", [{}, "", (), None])
@pytest.mark.parametrize("call_number", [1, 2, 5])
async def test_non_list_open_orders_never_prove_a_flat_book(guard, malformed, call_number):
    class Broker(FakeBroker):
        def list_open_orders(self):
            self.list_calls += 1
            return malformed if self.list_calls == call_number else []

    broker = Broker()
    coordinator = _coordinator(broker, PositionStore(), guard, FakeTime(), order_mode="disabled")
    result = await coordinator.run_attempt()
    assert result.result == RESULT_BROKER_QUERY_FAILED
    assert not result.armed and _held(guard)
    assert broker.cancelled == []


@pytest.mark.asyncio
@pytest.mark.parametrize("backlog", [False, -1, "0", 0.5, None])
async def test_untrusted_backlog_cannot_clear_boot_hold(guard, backlog):
    coordinator = _coordinator(
        FakeBroker(), PositionStore(), guard, FakeTime(), order_mode="disabled", exec_backlog=lambda: backlog
    )
    result = await coordinator.run_attempt()
    assert result.result == RESULT_EXEC_BACKLOG
    assert not result.armed and _held(guard)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["stop", "backlog", "fill", "order", "position", "query", "unchanged"])
async def test_recovery_rechecks_hold_after_async_preparation(guard, change):
    from unittest.mock import MagicMock

    pending = []
    store = PositionStore()
    broker = FakeBroker()
    coordinator = _coordinator(
        broker, store, guard, FakeTime(), order_mode="disabled", exec_backlog=lambda: len(pending)
    )

    async def prepare():
        if change == "stop":
            coordinator.stop()
        elif change == "backlog":
            pending.append("synthetic")
        elif change == "order":
            broker.open.append(Trade("returned"))
        elif change == "position":
            broker.positions["TEST"] = 2
        elif change == "query":
            broker.list_error = RuntimeError("synthetic")
        elif change == "fill":
            store.on_fill(_fill("s", "TEST", Side.BUY, 1))
        return True

    hotpath = MagicMock()
    hotpath.prepare_recovery = prepare
    hotpath.arm_generation = 1
    hotpath._mismatch_pending = False
    hotpath.mode = "shadow"
    hotpath.arm_state.return_value = (None, True, True, 1)
    coordinator._hotpath = hotpath
    result = await coordinator.run_attempt()
    if change == "unchanged":
        assert result.armed and not _held(guard)
        hotpath.arm_state.assert_called_once()
    else:
        assert not result.armed and _held(guard)
        hotpath.arm_state.assert_not_called()


@pytest.mark.asyncio
async def test_invalid_position_snapshot_reports_query_failure_without_correction(guard):
    class Broker(FakeBroker):
        def get_positions(self):
            return [{"code": "TEST", "quantity": 1.5}]

    store = PositionStore()
    store.on_fill(_fill("s", "TEST", Side.BUY, 1))
    coordinator = _coordinator(Broker(), store, guard, FakeTime(), order_mode="disabled")
    result = await coordinator.run_attempt()
    assert result.result == RESULT_BROKER_QUERY_FAILED
    assert not result.armed and _held(guard)
    assert store.net_qty_for_symbol("TEST", "s") == 1


@pytest.mark.asyncio
async def test_stopped_coordinator_never_starts_another_query(guard):
    broker = FakeBroker()
    coordinator = _coordinator(broker, PositionStore(), guard, FakeTime(), order_mode="disabled")
    coordinator.stop()
    assert not (await coordinator.run()).armed
    assert not (await coordinator.run_attempt()).armed
    assert broker.list_calls == 0
    assert _held(guard)


@pytest.mark.asyncio
async def test_fill_during_store_seed_keeps_boot_hold(guard, monkeypatch):
    from hft_platform.execution.auto_recovery import RESULT_FILL_DURING_SEED

    store = PositionStore()
    coordinator = _coordinator(FakeBroker(), store, guard, FakeTime(), order_mode="disabled")

    def concurrent_fill(snapshot):
        store.on_fill(_fill("s", "TEST", Side.BUY, 1))
        return []

    monkeypatch.setattr(coordinator, "seed_store", concurrent_fill)
    result = await coordinator.run_attempt()
    assert result.result == RESULT_FILL_DURING_SEED
    assert not result.armed and _held(guard)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fresh,ready,generation,pending,prepared",
    [
        (True, 1, 1, False, True),
        (True, "false", 1, False, True),
        (1, True, 1, False, True),
        (True, True, True, False, True),
        (True, True, 2, False, True),
        (True, True, 1, True, True),
        (True, True, 1, None, True),
        (True, True, 1, False, False),
        (True, True, 1, False, "false"),
        (True, True, 1, False, True),
    ],
)
async def test_recovery_demands_explicit_hotpath_evidence(
    guard, monkeypatch, fresh, ready, generation, pending, prepared
):
    from unittest.mock import AsyncMock, MagicMock

    from hft_platform.hotpath import control

    coordinator = _coordinator(FakeBroker(), PositionStore(), guard, FakeTime(), order_mode="disabled")
    hotpath = MagicMock()
    hotpath.prepare_recovery = AsyncMock(return_value=prepared)
    hotpath.arm_generation = 1
    hotpath._mismatch_pending = pending
    hotpath.mode = "enforce"
    hotpath.arm_state.return_value = (None, fresh, ready, generation)
    coordinator._hotpath = hotpath
    refused = MagicMock(return_value=False)
    monkeypatch.setattr(control, "arm_trading", refused)
    result = await coordinator.run_attempt()
    assert not result.armed and _held(guard)
    if (
        all(x is True for x in (fresh, ready, prepared))
        and type(generation) is int
        and generation == 1
        and pending is False
    ):
        refused.assert_called_once()
        assert result.detail == "hotpath_arm_refused"
    else:
        refused.assert_not_called()


def test_recovery_clamps_negative_delays_and_detects_session_uncertainty(monkeypatch):
    from types import SimpleNamespace

    from hft_platform.execution.auto_recovery import _order_identity

    monkeypatch.setenv("HFT_AUTO_RECOVERY_POLL_MS", "-1")
    assert AutoRecoveryConfig.from_env().poll_interval_ms == 10
    assert broker_session_is_mock(SimpleNamespace(is_mock=True, api=object()))

    class Unavailable:
        @property
        def api(self):
            raise RuntimeError("unavailable")

    assert broker_session_is_mock(Unavailable())
    anonymous = object()
    assert _order_identity(anonymous) == _order_identity(anonymous)
    assert _order_identity(anonymous) != _order_identity(object())
    assert _order_identity(SimpleNamespace(order_no="late")) == "order_no:late"


@pytest.mark.asyncio
async def test_attempt_cancellation_propagates_but_crash_holds_and_retries(guard, monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock, Mock

    from hft_platform.execution import auto_recovery as recovery

    coordinator = _coordinator(FakeBroker(), PositionStore(), guard, FakeTime(), order_mode="disabled")
    attempt = AsyncMock(side_effect=[RuntimeError("failure"), asyncio.CancelledError()])
    monkeypatch.setattr(coordinator, "run_attempt", attempt)
    with pytest.raises(asyncio.CancelledError):
        await coordinator.run()
    assert attempt.await_count == 2 and coordinator.consecutive_failures == 1
    assert _held(guard) and not coordinator._running
    logger = Mock()
    monkeypatch.setattr(recovery, "logger", logger)
    task = asyncio.get_running_loop().create_future()
    task.set_exception(RuntimeError("failed escalation"))
    recovery._log_escalation_end(task)
    logger.critical.assert_called_once()


@pytest.mark.asyncio
async def test_observation_and_seed_failures_retain_hold(guard, monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from hft_platform.execution.auto_recovery import RESULT_STRATEGY_SEED_FAILED

    failure = Mock(side_effect=RuntimeError("unavailable"))
    store = PositionStore()
    coordinator = _coordinator(FakeBroker(), store, guard, FakeTime(), order_mode="disabled", exec_backlog=failure)
    assert (await coordinator.run_attempt()).result == RESULT_EXEC_BACKLOG
    assert _held(guard)
    coordinator._exec_backlog = lambda: 0
    coordinator._strategies = lambda: [object(), Strategy("")]
    flat = SimpleNamespace(net_qty=0, symbol="TEST")
    monkeypatch.setattr(store, "snapshot_open_positions", lambda: {"flat": flat})
    empty = BrokerSnapshot((), (), 0)
    assert coordinator.local_position_map() == {}
    assert coordinator.seed_strategies(empty) == 0
    flat.net_qty = 1
    assert coordinator._verify(empty, empty, store.fill_generation) == "store does not match broker after seeding"
    flat.net_qty = 0
    coordinator._strategies = failure
    assert (await coordinator.run_attempt()).result == RESULT_STRATEGY_SEED_FAILED
    assert _held(guard)
    coordinator.stop()
    assert coordinator._verify(empty, empty, store.fill_generation) == "recovery stopped"


@pytest.mark.asyncio
async def test_notification_failure_does_not_repeat_verified_recovery(guard):
    from unittest.mock import Mock

    notify = Mock(side_effect=RuntimeError("notification failed"))
    coordinator = _coordinator(FakeBroker(), PositionStore(), guard, FakeTime(), order_mode="disabled", on_armed=notify)
    assert (await coordinator.run_attempt()).armed
    assert not _held(guard)
    notify.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,ack", [("unknown", True), ("enforce", 1), ("enforce", "false"), ("enforce", True)])
async def test_only_known_mode_and_positive_ack_can_release_hold(guard, monkeypatch, mode, ack):
    from unittest.mock import AsyncMock, MagicMock

    from hft_platform.hotpath import control

    coordinator = _coordinator(FakeBroker(), PositionStore(), guard, FakeTime(), order_mode="disabled")
    hotpath = MagicMock()
    hotpath.prepare_recovery = AsyncMock(return_value=True)
    hotpath.arm_generation = 1
    hotpath._mismatch_pending = False
    hotpath.mode = mode
    hotpath.arm_state.return_value = (None, True, True, 1)
    coordinator._hotpath = hotpath
    acknowledge = MagicMock(return_value=ack)
    monkeypatch.setattr(control, "arm_trading", acknowledge)
    result = await coordinator.run_attempt()
    expected = mode == "enforce" and ack is True
    assert result.armed is expected
    assert _held(guard) is not expected
    assert acknowledge.call_count == int(mode == "enforce")


@pytest.mark.asyncio
async def test_arm_record_and_hold_release_happen_under_the_arming_lock(guard, monkeypatch):
    """A disarm takes the same lock, so it cannot fall between the kernel arm and the ``armed`` record."""
    import threading
    from unittest.mock import AsyncMock, MagicMock

    coordinator = _coordinator(FakeBroker(), PositionStore(), guard, FakeTime(), order_mode="disabled")
    hotpath = MagicMock()
    hotpath.prepare_recovery = AsyncMock(return_value=True)
    hotpath.arming_lock = threading.RLock()
    hotpath.arm_generation = 1
    hotpath._mismatch_pending = False
    hotpath.mode = "shadow"
    hotpath.arm_state.return_value = (None, True, True, 1)
    coordinator._hotpath = hotpath
    seen: list[bool] = []

    def lock_free_elsewhere() -> bool:
        outcome: list[bool] = []

        def probe() -> None:
            got = hotpath.arming_lock.acquire(blocking=False)
            if got:
                hotpath.arming_lock.release()
            outcome.append(got)

        thread = threading.Thread(target=probe)
        thread.start()
        thread.join()
        return outcome[0]

    release = type(guard).release_boot_recovery_hold

    def recording_release(self) -> None:
        seen.append(lock_free_elsewhere())
        release(self)

    monkeypatch.setattr(type(guard), "release_boot_recovery_hold", recording_release)
    result = await coordinator.run_attempt()
    assert result.armed and coordinator.armed
    assert seen == [False]


_ACCOUNTS_REFRESHED = 2


def _listing_worst_case_ms() -> int:
    """Shioaji list_open_orders refreshes the futopt and the stock account one after the other.

    2026-12-21: the simulation server took about 15.5 s per listing while recovery gave up at 15 s,
    so every boot attempt failed and HALT held for hours.
    """
    per_account = inspect.signature(OrderGateway.list_open_orders).parameters["timeout_ms"].default
    return _ACCOUNTS_REFRESHED * int(per_account)


def test_auto_recovery_waits_longer_than_a_full_listing(monkeypatch) -> None:
    monkeypatch.delenv("HFT_AUTO_RECOVERY_QUERY_TIMEOUT_MS", raising=False)
    assert AutoRecoveryConfig().query_timeout_ms > _listing_worst_case_ms()
    assert AutoRecoveryConfig.from_env().query_timeout_ms > _listing_worst_case_ms()


def test_auto_recovery_does_not_give_up_on_a_15_5_second_listing(monkeypatch) -> None:
    monkeypatch.delenv("HFT_AUTO_RECOVERY_QUERY_TIMEOUT_MS", raising=False)
    assert AutoRecoveryConfig.from_env().query_timeout_ms > 15_500


class _ReturningBroker(FakeBroker):
    """Returns the trade from cancel_order, as the Shioaji SDK does."""

    def cancel_order(self, trade: Trade) -> Trade:
        super().cancel_order(trade)
        return trade


@pytest.mark.asyncio
async def test_a_surviving_cancel_logs_which_orders_and_what_each_cancel_returned(guard: StormGuard) -> None:
    """2026-12-21: the same three sim orders survived every cancel round and nothing said which they were."""
    from structlog.testing import capture_logs

    fake = FakeTime()
    stuck = Trade("stuck")
    stuck.status = SimpleNamespace(
        status=SimpleNamespace(value="Submitted"), status_code="4011", msg="cancel rejected", order_datetime="13:39:18"
    )
    stuck.contract = SimpleNamespace(code="TMFA7")
    broker = _ReturningBroker(open_orders=[stuck])
    broker.refuse_cancel = True
    coordinator = _coordinator(broker, PositionStore(), guard, fake)

    with capture_logs() as logs:
        result = await coordinator.run_attempt()

    assert result.result == RESULT_NOT_QUIESCENT
    listed = next(e for e in logs if e["event"] == "auto_recovery_working_orders")
    assert listed["orders"][0]["order"] == "id:stuck"
    assert listed["orders"][0]["code"] == "TMFA7"
    assert listed["orders"][0]["status"] == "Submitted"
    returned = next(e for e in logs if e["event"] == "auto_recovery_cancel_returned")
    assert returned["returned"]["status_code"] == "4011"
    assert returned["returned"]["msg"] == "cancel rejected"
    still = next(e for e in logs if e["event"] == "auto_recovery_still_open_orders")
    assert still["orders"] == ["id:stuck"]


def test_describe_working_order_never_raises_on_an_unknown_shape() -> None:
    from hft_platform.execution.auto_recovery import describe_working_order

    described = describe_working_order(object())
    assert described["status"] is None and described["order"].startswith("obj:")
    assert (
        describe_working_order({"order": {"ordno": "27098F"}, "status": {"status": "Submitted"}})["ordno"] == "27098F"
    )
