"""Third-review fixes of the P0 order, exposure and admission program.

* A locally dropped NEW releases its gateway exposure once, by identity, keyed or not; the legacy
  notional fallback never subtracts a key the store already released.
* The unknown-terminal requery acts only on holds that are still UNKNOWN after its broker listing, and a
  broker-gone verdict never lowers a known terminal target.
* A CANCELLED status is trusted for its fill count only when it holds the order at the admitted quantity.
* The order token heartbeat exists before the first token, the state-file bound carries the slack, and a
  failed heartbeat write refuses tokens until one succeeds.
* A Fubon record that echoes no user_def keeps a phantom's slot held, and an UNKNOWN hold with no broker
  order id escalates to automatic restart recovery instead of re-listing forever.
"""

from __future__ import annotations

import asyncio
import os
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import hft_platform.order.adapter as adapter_module
from hft_platform.contracts.strategy import (
    TIF,
    IntentType,
    OrderCommand,
    OrderIntent,
    Side,
    StormGuardState,
)
from hft_platform.execution.auto_recovery import RESULT_ARMED
from hft_platform.execution.positions import PositionStore
from hft_platform.feed_adapter.fubon.open_orders import normalize_order_result
from hft_platform.gateway.channel import IntentEnvelope
from hft_platform.gateway.exposure import ExposureKey, ExposureStore, order_key_for
from hft_platform.order import order_token
from hft_platform.order.adapter import _AMBIGUOUS_MATCH, OrderAdapter, _PhantomEntry
from hft_platform.order.order_token import (
    CORRUPT_SUFFIX,
    ECHO_GUARD_NS,
    HEARTBEAT_SLACK_NS,
    REFUSAL_HEARTBEAT,
    OrderTokenAllocator,
    TokenEpochError,
    persist_next_boot,
)
from hft_platform.risk.storm_guard import StormGuard
from tests.unit.test_admission_review_fixes import PRICE, STRATEGY, SYMBOL, _Gateway
from tests.unit.test_auto_recovery import FakeBroker, FakeTime, Trade, _coordinator
from tests.unit.test_cancel_before_deal import (
    BROKER_ID,
    CMD_ID,
    _Book,
    _cancelled,
    _deal,
    _drive,
    _normalizer,
    _router,
)

_NOW = 1_800_000_000 * 1_000_000_000


@pytest.fixture
def gateway_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HFT_PENDING_LEDGER", "enforce")
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", staticmethod(lambda: MagicMock()))


@pytest.fixture(autouse=True)
def _quiet_metrics(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "fill_dedup.jsonl"))
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", staticmethod(lambda: MagicMock()))


def _keyless(intent_id: int) -> OrderIntent:
    return OrderIntent(intent_id, STRATEGY, SYMBOL, IntentType.NEW, Side.BUY, PRICE, 2, TIF.LIMIT)


async def _queued(gw: _Gateway, cmd: OrderCommand) -> bool:
    return True


def _adapter_stub(gw: _Gateway) -> Any:
    stub = SimpleNamespace(_admission=gw.shared, _gateway_exposure=gw.store)
    stub._admission_release = lambda c: OrderAdapter._admission_release(stub, c)
    return stub


@pytest.mark.asyncio
async def test_keyless_local_drop_releases_its_exposure_once_and_keeps_the_others(gateway_env):
    gw = _Gateway(_queued)
    for intent_id in (1, 2):
        await gw.service._process_envelope(IntentEnvelope(_keyless(intent_id), time.monotonic_ns(), str(intent_id)))
    assert gw.store.global_notional == PRICE * 4

    OrderAdapter._release_gateway_exposure(_adapter_stub(gw), gw.cmds[0])

    assert gw.store.global_notional == PRICE * 2
    assert not gw.store.has_order(order_key_for(gw.cmds[0].intent))
    assert gw.store.has_order(order_key_for(gw.cmds[1].intent))


@pytest.mark.asyncio
async def test_keyed_local_drop_releases_only_its_own_exposure(gateway_env):
    gw = _Gateway(_queued)
    await gw.submit(1)
    await gw.submit(2)
    assert gw.store.global_notional == PRICE * 4

    OrderAdapter._release_gateway_exposure(_adapter_stub(gw), gw.cmds[0])
    OrderAdapter._release_gateway_exposure(_adapter_stub(gw), gw.cmds[0])

    assert gw.store.global_notional == PRICE * 2
    assert gw.store.has_order("k2")


def test_local_drop_of_a_keyless_new_releases_by_identity_and_never_by_notional():
    exposure = MagicMock()
    cmd = OrderCommand(cmd_id=7, intent=_keyless(1), deadline_ns=2**62, storm_guard_state=StormGuardState.NORMAL)
    stub = SimpleNamespace(_admission=None, _gateway_exposure=exposure)
    stub._admission_release = lambda c: None

    OrderAdapter._release_gateway_exposure(stub, cmd)

    exposure.release_by_command.assert_called_once_with(f"{STRATEGY}:1", cmd)
    exposure.release_exposure.assert_not_called()


def _store_with_two_keyless() -> tuple[ExposureStore, ExposureKey, OrderIntent, OrderIntent]:
    store = ExposureStore()
    key = ExposureKey("default", STRATEGY, SYMBOL)
    first, second = _keyless(1), _keyless(2)
    for intent in (first, second):
        assert store.check_and_update(key, intent, order_key=order_key_for(intent)) == (True, "OK")
    return store, key, first, second


def test_legacy_release_never_subtracts_a_key_the_store_already_released():
    store, key, first, second = _store_with_two_keyless()
    assert store.release_by_order(order_key_for(first)) == PRICE * 2

    store.release_exposure(key, first)

    assert store.global_notional == PRICE * 2
    assert store.has_order(order_key_for(second))


def test_legacy_release_still_subtracts_a_notional_no_record_ever_held():
    store = ExposureStore()
    key = ExposureKey("default", STRATEGY, SYMBOL)
    intent = _keyless(1)
    assert store.check_and_update(key, intent) == (True, "OK")
    assert store.global_notional == PRICE * 2

    store.release_exposure(key, intent)

    assert store.global_notional == 0


def test_a_released_key_reserved_again_releases_normally():
    store, key, first, _ = _store_with_two_keyless()
    store.release_by_order(order_key_for(first))
    assert store.check_and_update(key, first, order_key=order_key_for(first)) == (True, "OK")
    assert store.global_notional == PRICE * 4

    store.release_exposure(key, first)

    assert store.global_notional == PRICE * 2
    assert not store.has_order(order_key_for(first))


def test_released_key_memory_is_bounded_by_the_order_record_cap():
    store = ExposureStore()
    store._max_orders = 2
    key = ExposureKey("default", STRATEGY, SYMBOL)
    for intent_id in (1, 2, 3):
        intent = _keyless(intent_id)
        store.check_and_update(key, intent, order_key=order_key_for(intent))
        store.release_by_order(order_key_for(intent))

    assert list(store._released_orders) == [f"{STRATEGY}:2", f"{STRATEGY}:3"]


@pytest.fixture
def adapter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    cfg = tmp_path / "order.yaml"
    cfg.write_text(
        "rate_limits:\n  shioaji_soft_cap: 180\n  shioaji_hard_cap: 250\n  window_seconds: 10\n"
        "circuit_breaker:\n  threshold: 5\n  timeout_seconds: 60\n"
    )
    monkeypatch.setenv("HFT_ORDER_MODE", "sim")
    monkeypatch.setenv("HFT_ORDER_ID_MAP_PERSIST_PATH", str(tmp_path / "oid_map.jsonl"))
    monkeypatch.setattr(adapter_module, "_UNKNOWN_TERMINAL_GRACE_NS", 0)
    with (
        patch("hft_platform.order.adapter.MetricsRegistry") as registry,
        patch("hft_platform.order.adapter.LatencyRecorder") as latency,
        patch("hft_platform.order.adapter.SymbolMetadata"),
        patch("hft_platform.order.adapter.PriceCodec"),
        patch("hft_platform.order.adapter.SymbolMetadataPriceScaleProvider"),
        patch("hft_platform.order.adapter.get_dlq") as get_dlq,
    ):
        registry.get.return_value = MagicMock()
        latency.get.return_value = MagicMock()
        get_dlq.return_value = AsyncMock()
        client = MagicMock()
        client.mode = "simulation"
        client.activate_ca = False
        built = OrderAdapter(config_path=str(cfg), order_queue=asyncio.Queue(maxsize=8), broker_client=client)
        built.price_codec = SimpleNamespace(scale=lambda symbol, price: int(round(price * 10_000)))
        built._broker_codec = None
        yield built


@pytest.mark.asyncio
async def test_requery_skips_a_hold_a_terminal_status_fixed_during_the_broker_listing(adapter):
    book = _Book(qty=3)
    adapter.set_admission(book.shared)
    assert book.shared.terminal_unknown(CMD_ID, BROKER_ID) is True
    gate = asyncio.Event()

    async def listing() -> list[Any]:
        await gate.wait()
        return []

    adapter._list_open_orders_once = listing
    real = type(book.shared).terminal_when_applied
    with patch.object(type(book.shared), "terminal_when_applied", autospec=True, side_effect=real) as spy:
        task = asyncio.create_task(adapter.requery_unknown_terminals())
        await asyncio.sleep(0)
        assert book.shared.terminal_when_applied(CMD_ID, 1) is False
        assert book.shared.reserved(CMD_ID)
        gate.set()
        retired = await task

    assert retired == 0
    assert [c for c in spy.call_args_list if c.kwargs.get("broker_gone")] == []
    assert book.shared.reserved(CMD_ID)
    assert book.shared.terminal_held(CMD_ID)
    book.shared.fill_applied(CMD_ID, 1)
    assert not book.shared.reserved(CMD_ID)


def test_broker_gone_never_lowers_a_known_terminal_target():
    book = _Book(qty=3)
    assert book.shared.terminal_when_applied(CMD_ID, 2) is False

    assert book.shared.terminal_when_applied(CMD_ID, 0, broker_gone=True) is False

    assert book.shared.reserved(CMD_ID)
    book.shared.fill_applied(CMD_ID, 2)
    assert not book.shared.reserved(CMD_ID)
    assert book.count("terminal") == 1


def test_broker_gone_still_replaces_an_unknown_hold_with_its_own_target():
    book = _Book(qty=3)
    assert book.shared.terminal_unknown(CMD_ID, BROKER_ID) is True
    assert book.shared.unknown_held(CMD_ID) is True

    assert book.shared.terminal_when_applied(CMD_ID, 0, broker_gone=True) is True

    assert not book.shared.reserved(CMD_ID)
    assert book.shared.unknown_held(CMD_ID) is False


@pytest.mark.parametrize(
    ("admitted_quantity", "expected"),
    [(None, 2), (3, 2), (2, None), (4, None), (0, None)],
)
def test_terminal_filled_qty_is_trusted_only_at_the_admitted_quantity(admitted_quantity, expected):
    raw = _cancelled(order_quantity=3, cancel_quantity=1)

    assert _normalizer().terminal_filled_qty(raw, admitted_quantity) == expected


@pytest.mark.asyncio
async def test_cancel_holding_the_order_at_another_quantity_stays_unknown_until_the_deals_fill_it():
    book = _Book(qty=3)
    router, _ = _router(book)

    await _drive(router, _cancelled(order_quantity=2, cancel_quantity=1))

    assert book.shared.reserved(CMD_ID)
    assert book.shared.unknown_terminals() == [(CMD_ID, BROKER_ID)]
    await _drive(router, _deal("D1", 1), _deal("D2", 1))
    assert book.shared.reserved(CMD_ID)
    await _drive(router, _deal("D3", 1))
    assert not book.shared.reserved(CMD_ID)
    assert book.count("terminal") == 1


@pytest.mark.asyncio
async def test_cancel_at_the_admitted_quantity_keeps_its_reported_fill_target():
    book = _Book(qty=3)
    router, _ = _router(book)

    await _drive(router, _cancelled(order_quantity=3, cancel_quantity=2))

    assert book.shared.reserved(CMD_ID)
    assert book.shared.unknown_terminals() == []
    assert book.shared.terminal_held(CMD_ID)


_CORRUPT = b"{not json"


@pytest.fixture
def state_path(tmp_path: Path) -> Path:
    return tmp_path / "state" / "order_token_epoch.json"


def _free(token: str) -> bool:
    return False


def _write_corrupt(path: Path, mtime_ns: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_CORRUPT)
    os.utime(path, ns=(mtime_ns, mtime_ns))


def _wait_until(predicate: Callable[[], bool], timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.002)
    return predicate()


def test_boot_writes_the_heartbeat_before_the_first_token_is_issued(state_path, monkeypatch):
    monkeypatch.setattr(order_token, "HEARTBEAT_INTERVAL_MS", 3_600_000)
    alloc = OrderTokenAllocator()

    assert alloc.boot(str(state_path), lambda: _NOW) is True

    assert os.path.exists(order_token.heartbeat_path_for(str(state_path)))
    assert alloc.next_token(_free) == "000000"
    alloc.close()


def test_boot_heartbeat_is_written_by_the_thread_that_boots_not_the_caller_of_next_token(state_path, monkeypatch):
    monkeypatch.setattr(order_token, "HEARTBEAT_INTERVAL_MS", 3_600_000)
    writers: list[int] = []
    real = order_token.touch_heartbeat

    def spy(epoch_path: str) -> None:
        real(epoch_path)
        # Other allocators may still be heartbeating on their own epoch files.
        if epoch_path == str(state_path):
            writers.append(threading.get_ident())

    monkeypatch.setattr(order_token, "touch_heartbeat", spy)
    alloc = OrderTokenAllocator()
    booted: list[int] = []

    def boot_in_worker() -> None:
        booted.append(threading.get_ident())
        alloc.boot(str(state_path), lambda: _NOW)

    worker = threading.Thread(target=boot_in_worker)
    worker.start()
    worker.join(5.0)
    assert not worker.is_alive()
    assert alloc.next_token(_free) == "000000"
    alloc.close()

    assert writers == booted
    assert threading.get_ident() not in writers


def test_corrupt_state_bound_adds_the_heartbeat_slack_to_the_state_file_mtime(state_path):
    mtime_ns = _NOW - 2 * ECHO_GUARD_NS
    _write_corrupt(state_path, mtime_ns)

    with pytest.raises(TokenEpochError) as raised:
        persist_next_boot(str(state_path), mtime_ns + ECHO_GUARD_NS)

    assert raised.value.retry_at_ns == mtime_ns + HEARTBEAT_SLACK_NS + ECHO_GUARD_NS
    assert state_path.read_bytes() == _CORRUPT
    boot_count, window_clear = persist_next_boot(str(state_path), mtime_ns + HEARTBEAT_SLACK_NS + ECHO_GUARD_NS)
    assert (boot_count, window_clear) == (0, True)
    assert len(sorted(state_path.parent.glob(state_path.name + CORRUPT_SUFFIX + "*"))) == 1


def test_a_failed_boot_heartbeat_write_refuses_tokens_until_a_write_succeeds(state_path, monkeypatch):
    monkeypatch.setattr(order_token, "HEARTBEAT_INTERVAL_MS", 2)
    monkeypatch.setattr(order_token, "HEARTBEAT_RETRY_MS", 2)
    healthy = threading.Event()
    real = order_token.touch_heartbeat

    def flaky(epoch_path: str) -> None:
        if not healthy.is_set():
            raise OSError("disk full")
        real(epoch_path)

    monkeypatch.setattr(order_token, "touch_heartbeat", flaky)
    alloc = OrderTokenAllocator()

    assert alloc.boot(str(state_path), lambda: _NOW) is True
    assert alloc.next_token(_free) is None
    assert alloc.last_refusal == REFUSAL_HEARTBEAT
    healthy.set()

    assert _wait_until(lambda: alloc.next_token(_free) is not None)
    assert alloc.last_refusal == ""
    alloc.close()


def test_a_heartbeat_write_that_fails_later_refuses_tokens_until_one_succeeds(state_path, monkeypatch):
    monkeypatch.setattr(order_token, "HEARTBEAT_INTERVAL_MS", 2)
    monkeypatch.setattr(order_token, "HEARTBEAT_RETRY_MS", 2)
    failing = threading.Event()
    attempted = threading.Event()
    real = order_token.touch_heartbeat

    def flaky(epoch_path: str) -> None:
        if failing.is_set():
            attempted.set()
            raise OSError("disk full")
        real(epoch_path)

    monkeypatch.setattr(order_token, "touch_heartbeat", flaky)
    alloc = OrderTokenAllocator()
    assert alloc.boot(str(state_path), lambda: _NOW) is True
    assert alloc.next_token(_free) == "000000"

    failing.set()
    assert attempted.wait(5.0)
    assert _wait_until(lambda: alloc.next_token(_free) is None)
    assert alloc.last_refusal == REFUSAL_HEARTBEAT
    failing.clear()

    assert _wait_until(lambda: alloc.next_token(_free) is not None)
    assert alloc.last_refusal == ""
    alloc.close()


def test_a_heartbeat_write_that_raises_something_other_than_oserror_still_refuses_tokens(state_path, monkeypatch):
    monkeypatch.setattr(order_token, "HEARTBEAT_INTERVAL_MS", 2)
    monkeypatch.setattr(order_token, "HEARTBEAT_RETRY_MS", 2)
    failing = threading.Event()
    attempted = threading.Event()
    real = order_token.touch_heartbeat

    def flaky(epoch_path: str) -> None:
        if failing.is_set():
            attempted.set()
            raise ValueError("embedded null byte")
        real(epoch_path)

    monkeypatch.setattr(order_token, "touch_heartbeat", flaky)
    alloc = OrderTokenAllocator()
    assert alloc.boot(str(state_path), lambda: _NOW) is True
    assert alloc.next_token(_free) == "000000"

    failing.set()
    assert attempted.wait(5.0)
    assert _wait_until(lambda: alloc.next_token(_free) is None)
    assert alloc.last_refusal == REFUSAL_HEARTBEAT
    assert alloc._hb_thread is not None and alloc._hb_thread.is_alive()
    failing.clear()

    assert _wait_until(lambda: alloc.next_token(_free) is not None)
    assert alloc.last_refusal == ""
    alloc.close()


_FUBON_ROW: dict[str, Any] = {
    "order_no": "A0001",
    "seq_no": "S0001",
    "symbol": "FITX",
    "buy_sell": "Buy",
    "lot": 1,
    "after_lot": 1,
    "filled_lot": 0,
    "status": 10,
    "after_price": 21500.0,
    "date": "2026/12/08",
    "last_time": "09:00:00",
    "market_type": "Future",
}


def _fubon(user_def: str = "", **overrides: Any) -> Any:
    return normalize_order_result({**_FUBON_ROW, "user_def": user_def, **overrides})


def _phantom(symbol: str = "TXFL6") -> _PhantomEntry:
    intent = OrderIntent(
        intent_id=1,
        strategy_id="s1",
        symbol=symbol,
        intent_type=IntentType.NEW,
        side=Side.BUY,
        price=215_000_000,
        qty=1,
    )
    return _PhantomEntry(monotonic_ts=time.monotonic(), symbol=symbol, created_ns=1, intent=intent, side=int(Side.BUY))


def test_phantom_stays_held_when_a_fubon_record_echoes_no_user_def(adapter):
    adapter.order_id_map["ABC123"] = "s1:1"

    match = adapter._match_open_order("s1:1", _phantom(), [_fubon("")], set())

    assert match is _AMBIGUOUS_MATCH


def test_phantom_stays_held_when_a_fubon_record_without_user_def_sits_beside_other_tokens(adapter):
    adapter.order_id_map["ABC123"] = "s1:1"
    listing = [_fubon("ZZZ999", order_no="A0002", seq_no="S0002"), _fubon("")]

    assert adapter._match_open_order("s1:1", _phantom(), listing, set()) is _AMBIGUOUS_MATCH


def test_phantom_is_gone_only_when_its_token_is_absent_from_a_listing_that_echoes_tokens(adapter):
    adapter.order_id_map["ABC123"] = "s1:1"
    listing = [_fubon("ZZZ999", order_no="A0002", seq_no="S0002")]

    assert adapter._match_open_order("s1:1", _phantom(), listing, set()) is None
    assert adapter._match_open_order("s1:1", _phantom(), [], set()) is None


def test_phantom_binds_the_fubon_record_that_echoes_its_token(adapter):
    adapter.order_id_map["ABC123"] = "s1:1"
    mine = _fubon("ABC123")

    assert adapter._match_open_order("s1:1", _phantom(), [_fubon(""), mine], set()) is mine


def test_fubon_record_carries_the_ids_and_token_the_adapter_matcher_reads():
    record = _fubon("ABC123")

    assert OrderAdapter._broker_ids_of(record) == {"A0001", "S0001"}
    assert record.order.custom_field == "ABC123"


async def _unknown_hold_with_no_order_id(adapter: Any) -> tuple[_Book, AsyncMock]:
    book = _Book(qty=3)
    adapter.set_admission(book.shared)
    listing = AsyncMock(return_value=[])
    adapter._list_open_orders_once = listing
    assert book.shared.terminal_unknown(CMD_ID, "") is True
    return book, listing


@pytest.mark.asyncio
async def test_unknown_hold_without_an_order_id_escalates_to_restart_recovery_at_the_listing_cap(adapter):
    book, listing = await _unknown_hold_with_no_order_id(adapter)

    def escalate(reason: str) -> bool:
        recovery.armed = False
        return True

    recovery = SimpleNamespace(armed=True, escalate=MagicMock(side_effect=escalate))
    adapter.set_restart_recovery(recovery)
    cap = adapter_module._UNKNOWN_EMPTY_ID_MAX_LISTINGS
    for _ in range(cap - 1):
        assert await adapter.requery_unknown_terminals() == 0
    recovery.escalate.assert_not_called()

    assert await adapter.requery_unknown_terminals() == 0

    recovery.escalate.assert_called_once()
    assert listing.await_count == cap
    assert await adapter.requery_unknown_terminals() == 0
    adapter._start_unknown_terminal_requery()
    assert listing.await_count == cap
    assert adapter._unknown_requery_task is None
    assert book.shared.reserved(CMD_ID)


@pytest.mark.asyncio
async def test_escalated_unknown_hold_retires_once_restart_recovery_has_rearmed(adapter):
    book, _ = await _unknown_hold_with_no_order_id(adapter)
    recovery = SimpleNamespace(armed=True, escalate=MagicMock(return_value=True))
    adapter.set_restart_recovery(recovery)
    for _ in range(adapter_module._UNKNOWN_EMPTY_ID_MAX_LISTINGS):
        await adapter.requery_unknown_terminals()
    recovery.armed = False
    adapter._start_unknown_terminal_requery()
    assert book.shared.reserved(CMD_ID)

    recovery.armed = True
    adapter._start_unknown_terminal_requery()

    assert not book.shared.reserved(CMD_ID)
    assert book.count("terminal") == 1


@pytest.mark.asyncio
async def test_unknown_hold_without_an_order_id_halts_stormguard_when_no_recovery_is_bound(adapter):
    book, listing = await _unknown_hold_with_no_order_id(adapter)
    guard = MagicMock()
    adapter.set_storm_guard(guard)
    for _ in range(adapter_module._UNKNOWN_EMPTY_ID_MAX_LISTINGS):
        await adapter.requery_unknown_terminals()

    guard.trigger_halt.assert_called_once()
    assert book.shared.reserved(CMD_ID)
    assert listing.await_count == adapter_module._UNKNOWN_EMPTY_ID_MAX_LISTINGS


@pytest.mark.asyncio
async def test_unknown_hold_that_names_its_broker_order_is_never_counted_toward_escalation(adapter):
    book = _Book(qty=3)
    adapter.set_admission(book.shared)
    adapter._list_open_orders_once = AsyncMock(return_value=[SimpleNamespace(order=SimpleNamespace(ordno=BROKER_ID))])
    recovery = SimpleNamespace(armed=True, escalate=MagicMock(return_value=True))
    adapter.set_restart_recovery(recovery)
    assert book.shared.terminal_unknown(CMD_ID, BROKER_ID) is True

    for _ in range(adapter_module._UNKNOWN_EMPTY_ID_MAX_LISTINGS + 1):
        assert await adapter.requery_unknown_terminals() == 0

    recovery.escalate.assert_not_called()
    assert book.shared.reserved(CMD_ID)


@pytest.fixture
def guard(monkeypatch: pytest.MonkeyPatch) -> StormGuard:
    monkeypatch.setenv("HFT_STORMGUARD_HALT_COOLDOWN_S", "0")
    monkeypatch.setenv("HFT_STORMGUARD_DE_ESCALATE_N", "1")
    return StormGuard()


@pytest.mark.asyncio
async def test_escalate_halts_cancels_every_working_order_and_rearms(guard):
    broker = FakeBroker()
    coordinator = _coordinator(broker, PositionStore(), guard, FakeTime())
    assert (await coordinator.run_attempt()).result == RESULT_ARMED
    assert coordinator.armed is True
    assert guard.boot_recovery_hold is False
    broker.open.append(Trade("W1"))

    assert coordinator.escalate("UNKNOWN_TERMINAL_HOLD") is True

    assert coordinator.armed is False
    assert guard.boot_recovery_hold is True
    assert guard.state == StormGuardState.HALT
    assert coordinator.escalate("again") is True
    result = await coordinator._escalation_task
    assert result.armed is True
    assert broker.cancelled == ["W1"]
    assert coordinator.armed is True
    assert guard.boot_recovery_hold is False


def test_escalate_without_a_running_loop_changes_nothing(guard):
    coordinator = _coordinator(FakeBroker(), PositionStore(), guard, FakeTime())
    coordinator.armed = True
    guard.release_boot_recovery_hold()

    assert coordinator.escalate("no loop") is False

    assert coordinator.armed is True
    assert guard.boot_recovery_hold is False
