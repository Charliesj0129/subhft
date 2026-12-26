"""When the platform's positions and the broker's disagree, only cancels go out.

The broker reports flat and the platform holds +1. If the broker is right, the
"closing" sell HALT allows would open a short. Nothing is sent, the platform's
record is kept, and it ends on evidence plus a person.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.cli import _risk
from hft_platform.contracts.strategy import TIF, IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.execution.auto_recovery import CONFLICT_ATTEMPTS, RESULT_POSITION_CONFLICT
from hft_platform.execution.positions import PositionStore
from hft_platform.execution.reconciliation import ReconciliationService
from hft_platform.order.adapter import DispatchOutcome, OrderAdapter
from hft_platform.risk import manual_latches
from hft_platform.risk.storm_guard import StormGuard
from hft_platform.services.system import HFTSystem
from tests.unit.test_auto_recovery import FakeBroker, FakeTime, Trade, _coordinator, approve_broker_book

SYMBOL = "TMFL6"
NAME = manual_latches.RECONCILIATION_MISMATCH


def _intent(kind: IntentType, side: Side = Side.SELL, number: int = 1) -> OrderIntent:
    return OrderIntent(number, "r47", SYMBOL, kind, side, 1_000_000, 1, TIF.LIMIT)


@pytest.fixture
def guard() -> StormGuard:
    built = StormGuard(position_provider=lambda *_: 1)
    return built


@pytest.mark.parametrize("halted", [False, True])
def test_only_a_cancel_passes_during_a_conflict(guard: StormGuard, halted: bool) -> None:
    if halted:
        guard.trigger_halt("test")
        assert guard.validate(_intent(IntentType.NEW))[0], "an ordinary HALT lets the close through"
    guard.set_position_conflict("sample", True)
    for kind in (IntentType.NEW, IntentType.AMEND, IntentType.FORCE_FLAT):
        assert guard.validate(_intent(kind)) == (False, "POSITION_CONFLICT")
    assert guard.validate(_intent(IntentType.CANCEL))[0]
    assert guard.begin_dispatch(_intent(IntentType.CANCEL))[0]


def test_each_source_of_a_conflict_clears_only_itself(guard: StormGuard) -> None:
    guard.set_position_conflict("sample", True)
    guard.set_position_conflict("latch", True)
    guard.set_position_conflict("sample", False)
    assert guard.position_conflict is True
    guard.set_position_conflict("latch", False)
    assert guard.position_conflict is False
    guard.set_reconciliation_hold(True)
    assert guard.position_conflict is True


@pytest.fixture
def adapter(tmp_path, monkeypatch, guard):
    config = tmp_path / "order.yaml"
    config.write_text("circuit_breaker:\n  threshold: 5\n", encoding="utf-8")
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    monkeypatch.setenv("HFT_ORDER_ID_MAP_PERSIST_PATH", str(tmp_path / "ids.jsonl"))
    with patch("hft_platform.order.adapter.get_dlq", return_value=AsyncMock()):
        client = MagicMock(mode="simulation", activate_ca=False)
        client.get_exchange.return_value = "TAIFEX"
        built = OrderAdapter(str(config), asyncio.Queue(), client)
        built._broker_codec = MagicMock()
        built._metadata = SimpleNamespace(price_scale=lambda _s: 10_000)
        built.price_codec = SimpleNamespace(descale=lambda _s, price: price / 10_000)
        built._call_api = AsyncMock(return_value={"seq_no": "S1"})
        built._reject_before_dispatch = AsyncMock()
        built.running = False
        built._storm_guard = guard
        built.position_store = SimpleNamespace(
            positions={"p": SimpleNamespace(symbol=SYMBOL, strategy_id="r47", net_qty=1)}
        )
        yield built


@pytest.mark.parametrize("entry", ["execute_with_outcome", "_dispatch_to_api"])
@pytest.mark.parametrize("kind", [IntentType.NEW, IntentType.FORCE_FLAT])
def test_no_closing_order_reaches_the_broker(adapter, guard, entry: str, kind: IntentType) -> None:
    guard.trigger_halt("test")
    guard.set_position_conflict("latch", True)
    cmd = OrderCommand(1, _intent(kind), 2**62, StormGuardState.NORMAL)
    assert asyncio.run(getattr(adapter, entry)(cmd)) is not True
    adapter._call_api.assert_not_awaited()

    guard.set_position_conflict("latch", False)
    asyncio.run(getattr(adapter, entry)(cmd))
    adapter._call_api.assert_awaited_once()


def test_a_conflict_found_while_a_force_flat_is_prepared_stops_it(adapter, guard) -> None:
    def token(**_fields: Any) -> str:
        guard.set_position_conflict("sample", True)
        return "000001"

    adapter._next_custom_field_token = token
    asyncio.run(adapter._dispatch_to_api(OrderCommand(1, _intent(IntentType.FORCE_FLAT), 2**62, StormGuardState.HALT)))
    adapter._call_api.assert_not_awaited()
    assert adapter.live_orders == {}


def _service(guard: Any, local: int, broker: list[dict], order_mode: str = "live") -> ReconciliationService:
    store = PositionStore()
    if local:
        store.load_recovery("ACC", SYMBOL, net_qty=local, avg_price_scaled=1, strategy_id="r47")
    client = SimpleNamespace(get_positions=lambda: broker)
    with patch("hft_platform.execution.reconciliation.MetricsRegistry"):
        return ReconciliationService(client, store, {}, guard, order_mode=order_mode)


@pytest.mark.asyncio
async def test_a_flat_broker_blocks_closing_from_the_first_sample_and_keeps_the_local_lot(guard: StormGuard) -> None:
    service = _service(guard, 1, [])
    await service.sync_portfolio()
    assert guard.position_conflict is True
    assert guard.validate(_intent(IntentType.FORCE_FLAT)) == (False, "POSITION_CONFLICT")

    for _ in range(8):
        await service.sync_portfolio()
    assert guard.state == StormGuardState.HALT
    assert service.store.net_qty_for_symbol(SYMBOL, "r47") == 1
    record = manual_latches.snapshot(NAME)
    assert record is not None
    assert record["evidence"]["positions"] == [{"symbol": SYMBOL, "local": 1, "broker": 0}]


@pytest.mark.asyncio
async def test_one_wrong_sample_blocks_only_until_the_next_good_one(guard: StormGuard) -> None:
    service = _service(guard, 1, [])
    await service.sync_portfolio()
    service.client.get_positions = lambda: [{"code": SYMBOL, "quantity": 1}]
    await service.sync_portfolio()
    assert guard.position_conflict is False
    assert manual_latches.active() == {}


@pytest.mark.asyncio
async def test_a_flat_account_says_nothing_about_paper_positions(guard: StormGuard) -> None:
    service = _service(guard, 1, [], order_mode="sim")
    for _ in range(5):
        await service.sync_portfolio()
    assert guard.position_conflict is False


@pytest.mark.asyncio
async def test_a_latch_that_could_not_be_written_keeps_the_hold_and_is_retried(guard, monkeypatch) -> None:
    service = _service(guard, 1, [{"code": SYMBOL, "quantity": -1}])
    with monkeypatch.context() as broken:
        broken.setattr(manual_latches, "activate", MagicMock(side_effect=OSError("disk full")))
        for _ in range(3):
            await service.sync_portfolio()
        service.client.get_positions = lambda: [{"code": SYMBOL, "quantity": 1}]
        await service.sync_portfolio()
        assert guard.reconciliation_hold is True, "books agree again, but nothing on disk remembers the mismatch"
    await service.sync_portfolio()
    assert NAME in manual_latches.active()
    assert guard.position_conflict is True


@pytest.mark.asyncio
async def test_recovery_asks_a_person_instead_of_replacing_the_local_lot(monkeypatch) -> None:
    guard, store = StormGuard(), PositionStore()
    store.load_recovery("ACC", SYMBOL, net_qty=1, avg_price_scaled=5, strategy_id="r47")
    broker = FakeBroker(open_orders=[Trade("bid")])
    coordinator = _coordinator(broker, store, guard, FakeTime())

    for number in range(1, CONFLICT_ATTEMPTS + 1):
        assert (NAME in manual_latches.active()) is False
        result = await coordinator.run_attempt()
        assert (result.armed, result.result) == (False, RESULT_POSITION_CONFLICT), number
    assert broker.cancelled == ["bid"], "cancels still go out"
    assert store.net_qty_for_symbol(SYMBOL, "r47") == 1
    assert guard.position_conflict and guard.boot_recovery_hold
    record = manual_latches.snapshot(NAME)
    assert record is not None
    assert record["evidence"]["local_lots"] == [{"symbol": SYMBOL, "strategy_id": "r47", "net_qty": 1}]


@pytest.mark.asyncio
async def test_a_conflict_that_cannot_be_latched_still_blocks_and_does_not_arm(monkeypatch) -> None:
    guard, store = StormGuard(), PositionStore()
    store.load_recovery("ACC", SYMBOL, net_qty=1, avg_price_scaled=5, strategy_id="r47")
    coordinator = _coordinator(FakeBroker(), store, guard, FakeTime())

    def full(*_args: Any, **_kwargs: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(manual_latches, "activate", full)
    for _ in range(CONFLICT_ATTEMPTS):
        assert (await coordinator.run_attempt()).result == RESULT_POSITION_CONFLICT
    assert guard.position_conflict and guard.boot_recovery_hold


@pytest.mark.asyncio
async def test_a_late_fill_that_settles_the_books_needs_no_person() -> None:
    guard, store = StormGuard(), PositionStore()
    coordinator = _coordinator(FakeBroker(positions={SYMBOL: 1}), store, guard, FakeTime())
    assert (await coordinator.run_attempt()).armed is False
    store.load_recovery("ACC", SYMBOL, net_qty=1, avg_price_scaled=5, strategy_id="r47")
    assert (await coordinator.run_attempt()).armed is True
    assert guard.position_conflict is False
    assert manual_latches.active() == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("adopt", [False, True])
async def test_adopting_the_broker_book_takes_its_own_approval_and_is_audited_first(adopt: bool) -> None:
    guard, store = StormGuard(), PositionStore()
    store.load_recovery("ACC", SYMBOL, net_qty=1, avg_price_scaled=5, strategy_id="r47")
    if adopt:
        approve_broker_book((SYMBOL, 1, 0))
    else:
        manual_latches.activate(NAME, "books differ", actor="engine")
        manual_latches.confirm(NAME, token=manual_latches.tokens()[NAME], reason="seen", actor="cli:op")
    result = await _coordinator(FakeBroker(), store, guard, FakeTime()).run_attempt()

    assert result.armed is adopt
    assert store.net_qty_for_symbol(SYMBOL) == (0 if adopt else 1)
    entry = json.loads((manual_latches.latch_dir() / manual_latches.AUDIT_FILE).read_text().splitlines()[-1])
    if adopt:
        assert entry["event"] == "adopt_broker"
        assert entry["removed"] == {"local": [{"symbol": SYMBOL, "strategy_id": "r47", "net_qty": 1}]}
        assert NAME in manual_latches.active(), "repairing the books does not give trading back"
    else:
        assert entry["event"] == "confirm"


@pytest.mark.asyncio
async def test_an_adoption_that_cannot_be_audited_changes_nothing(monkeypatch) -> None:
    guard, store = StormGuard(), PositionStore()
    store.load_recovery("ACC", SYMBOL, net_qty=1, avg_price_scaled=5, strategy_id="r47")
    approve_broker_book((SYMBOL, 1, 0))
    monkeypatch.setattr(manual_latches.release_audit, "append", MagicMock(side_effect=OSError("disk full")))
    result = await _coordinator(FakeBroker(), store, guard, FakeTime()).run_attempt()
    assert result.armed is False
    assert store.net_qty_for_symbol(SYMBOL) == 1


def test_a_confirmation_does_not_carry_over_to_a_later_latch() -> None:
    approve_broker_book()
    assert manual_latches.confirmation(NAME) is not None
    (manual_latches.latch_dir() / f"{NAME}.json").unlink()
    manual_latches.activate(NAME, "another mismatch", actor="engine")
    assert manual_latches.confirmation(NAME) is None
    assert not manual_latches.release_when(NAME, lambda _r: True, reason="agree", actor="engine")


def test_the_mismatch_latch_cannot_be_removed_by_a_release_alone() -> None:
    manual_latches.activate(NAME, "books differ", actor="engine")
    with pytest.raises(ValueError, match="confirmed, not released"):
        manual_latches.release(NAME, token=manual_latches.tokens()[NAME], reason="seen", actor="cli:op")
    with pytest.raises(ValueError, match="does not match"):
        manual_latches.confirm(NAME, token="stale", reason="seen", actor="cli:op")
    assert NAME in manual_latches.active()


@pytest.mark.parametrize("adopt", [False, True])
def test_rearm_confirms_the_mismatch_latch(capsys, adopt: bool) -> None:
    manual_latches.activate(NAME, "books differ", actor="engine")
    token = manual_latches.tokens()[NAME]
    _risk.cmd_risk_rearm(SimpleNamespace(latch=NAME, token=token, reason="statement checked", adopt_broker=adopt))
    found = manual_latches.confirmation(NAME)
    assert found is not None and found["adopt_broker"] is adopt
    assert NAME in manual_latches.active()
    assert "CONFIRMED" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_a_running_engine_starts_an_approved_adoption_once() -> None:
    system = object.__new__(HFTSystem)
    system.auto_recovery = SimpleNamespace(escalate=MagicMock(return_value=True))
    manual_latches.activate(NAME, "books differ", actor="engine")
    await system._start_approved_adoption()
    system.auto_recovery.escalate.assert_not_called()

    manual_latches.confirm(NAME, token=manual_latches.tokens()[NAME], reason="seen", actor="cli:op", adopt_broker=True)
    await system._start_approved_adoption()
    await system._start_approved_adoption()
    system.auto_recovery.escalate.assert_called_once_with("POSITION_ADOPTION_APPROVED")


@pytest.mark.asyncio
async def test_graceful_reset_keeps_the_record_while_the_books_disagree(guard: StormGuard) -> None:
    system = object.__new__(HFTSystem)
    system.storm_guard = guard
    system.position_store = SimpleNamespace(_recovery_positions={"a": {"net_qty": 1}})
    guard.set_position_conflict("latch", True)
    assert list(await system.graceful_reset()) == ["refused"]
    assert system.position_store._recovery_positions


def test_an_absent_latch_cannot_be_confirmed() -> None:
    name = manual_latches.RECONCILIATION_MISMATCH
    assert manual_latches.confirm(name, token="x", reason="reviewed", actor="cli:op") is False


@pytest.mark.asyncio
async def test_an_approval_is_good_for_one_adoption_of_the_books_that_were_reviewed() -> None:
    def crashed_book() -> PositionStore:
        store = PositionStore()
        store.load_recovery("ACC", SYMBOL, net_qty=1, avg_price_scaled=5, strategy_id="r47")
        return store

    approve_broker_book((SYMBOL, 1, 0))
    assert (await _coordinator(FakeBroker(), crashed_book(), StormGuard(), FakeTime()).run_attempt()).armed
    store = crashed_book()
    again = await _coordinator(FakeBroker(), store, StormGuard(), FakeTime()).run_attempt()
    assert (again.armed, store.net_qty_for_symbol(SYMBOL)) == (False, 1)
    assert manual_latches.confirmation(NAME) is not None, "the latch itself stays reviewed"


@pytest.mark.asyncio
async def test_books_that_changed_after_the_review_need_a_new_one() -> None:
    approve_broker_book((SYMBOL, 1, 0))
    reviewed = manual_latches.tokens()[NAME]
    store = PositionStore()
    store.load_recovery("ACC", SYMBOL, net_qty=1, avg_price_scaled=5, strategy_id="r47")
    broker = FakeBroker(positions={SYMBOL: -7})
    assert not (await _coordinator(broker, store, StormGuard(), FakeTime()).run_attempt()).armed
    assert store.net_qty_for_symbol(SYMBOL) == 1
    assert manual_latches.reviewed_books(NAME) == [{"symbol": SYMBOL, "local": 1, "broker": -7}]
    token = manual_latches.tokens()[NAME]
    assert token != reviewed
    assert manual_latches.confirmation(NAME) is None
    manual_latches.confirm(NAME, token=token, reason="seen", actor="cli:op", adopt_broker=True)
    assert (await _coordinator(broker, store, StormGuard(), FakeTime()).run_attempt()).armed
    assert store.net_qty_for_symbol(SYMBOL) == -7


@pytest.mark.asyncio
async def test_a_second_approval_is_acted_on_while_the_latch_is_the_same() -> None:
    system = object.__new__(HFTSystem)
    system.auto_recovery = SimpleNamespace(escalate=MagicMock(return_value=True))
    for expected in (1, 2):
        approve_broker_book((SYMBOL, 1, 0))
        await system._start_approved_adoption()
        await system._start_approved_adoption()
        assert system.auto_recovery.escalate.call_count == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("samples", [1, 3])
async def test_a_paper_position_does_not_keep_a_conflict_that_is_over(guard: StormGuard, samples: int) -> None:
    service = _service(guard, 1, [{"code": "TXFL6", "quantity": 1}], order_mode="sim")
    for _ in range(samples):
        await service.sync_portfolio()
    assert guard.position_conflict
    if samples == 3:
        manual_latches.confirm(NAME, token=manual_latches.tokens()[NAME], reason="seen", actor="cli:op")
    service.client.get_positions = lambda: []
    for _ in range(3):
        await service.sync_portfolio()
    guard.set_position_conflict("latch", False)
    assert manual_latches.active() == {}
    assert (guard.position_conflict, guard.reconciliation_hold) == (False, False)


@pytest.mark.parametrize("damaged", ['{"actor": "eng', "{}", "[]", '{"latch": "reconciliation_mismatch"}'])
def test_a_damaged_latch_can_be_replaced_then_reviewed_but_not_ended(capsys, damaged: str) -> None:
    manual_latches.activate(NAME, "books differ", actor="engine")
    path = manual_latches.latch_dir() / f"{NAME}.json"
    path.write_text(damaged)
    listed = manual_latches.tokens()[NAME]
    with pytest.raises(SystemExit):
        _risk.cmd_risk_rearm(SimpleNamespace(latch=NAME, token=listed, reason=" ", adopt_broker=False))
    _risk.cmd_risk_rearm(SimpleNamespace(latch=NAME, token=listed, reason="disk was full", adopt_broker=True))
    assert "still holds HALT" in capsys.readouterr().out
    assert manual_latches.confirmation(NAME) is None
    token = manual_latches.tokens()[NAME]
    assert token != listed
    assert manual_latches.replace_damaged(NAME, reason="again", actor="cli:op") is False
    assert manual_latches.confirm(NAME, token=token, reason="reviewed", actor="cli:op")
    entry = json.loads((manual_latches.latch_dir() / manual_latches.AUDIT_FILE).read_text().splitlines()[0])
    assert entry["event"] == "replace_damaged"


def test_the_cli_shows_the_books_an_approval_covers(capsys) -> None:
    approve_broker_book((SYMBOL, 1, -2))
    _risk.cmd_risk_latches(SimpleNamespace())
    assert f"    {SYMBOL}: platform 1, broker -2" in capsys.readouterr().out


@pytest.mark.asyncio
async def test_a_paper_position_the_account_stops_disputing_is_not_proof_that_it_agrees(guard: StormGuard) -> None:
    service = _service(guard, 1, [{"code": SYMBOL, "quantity": 2}], order_mode="sim")
    await service.sync_portfolio()
    assert guard.position_conflict
    service.client.get_positions = lambda: []
    for _ in range(5):
        await service.sync_portfolio()
    assert guard.position_conflict


@pytest.mark.parametrize("entry", ["execute_with_outcome", "_dispatch_to_api"])
def test_an_order_refused_in_a_conflict_is_reported_to_its_strategy(adapter, guard, entry: str) -> None:
    guard.set_position_conflict("latch", True)
    cmd = OrderCommand(1, _intent(IntentType.NEW), 2**62, StormGuardState.NORMAL)
    adapter._trace_sampler = None
    adapter._emit_trace = MagicMock()
    outcome = asyncio.run(getattr(adapter, entry)(cmd))
    assert outcome is (DispatchOutcome.NOT_SENT if entry == "execute_with_outcome" else False)
    assert adapter._reject_before_dispatch.await_args.args[-1] == "dispatch_position_conflict"
    assert "order_command" not in [call.args[0] for call in adapter._emit_trace.call_args_list]
    assert adapter._platform_degrade_allows(cmd.intent) is False


def test_a_repeat_of_a_live_order_in_a_conflict_is_refused_without_feedback(adapter, guard) -> None:
    guard.set_position_conflict("latch", True)
    adapter._refuse_live_duplicate = MagicMock(return_value=True)
    cmd = OrderCommand(1, _intent(IntentType.NEW), 2**62, StormGuardState.NORMAL)
    assert asyncio.run(adapter.execute_with_outcome(cmd)) is False
    adapter._reject_before_dispatch.assert_not_awaited()


def test_a_reconciliation_hold_reaches_the_kernels_control_word_at_once(guard) -> None:
    seen: list[bool] = []
    guard.add_position_conflict_sink(seen.append, seen.append)
    guard.set_reconciliation_hold(True)
    guard.set_reconciliation_hold(False)
    assert seen == [False, True, False]
