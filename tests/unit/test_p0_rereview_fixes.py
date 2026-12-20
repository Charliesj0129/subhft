"""Re-review fixes: keyless NEW exposure release, token recovery bound by last issuance, off-loop retry, pool refusal."""

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from hft_platform.contracts.strategy import TIF, IntentType, OrderCommand, OrderIntent, Side, StormGuardState
from hft_platform.gateway import exposure
from hft_platform.gateway.channel import IntentEnvelope
from hft_platform.gateway.exposure import ExposureKey
from hft_platform.order import order_token
from hft_platform.order.broker_worker import BrokerPoolSaturated
from hft_platform.order.order_token import (
    CORRUPT_SUFFIX,
    ECHO_GUARD_NS,
    REFUSAL_NOT_PERSISTED,
    OrderTokenAllocator,
    persist_next_boot,
)
from tests.unit.test_admission_review_fixes import PRICE, STRATEGY, SYMBOL, _cmd, _Gateway, _Stack

_NOW = 1_000 * ECHO_GUARD_NS
_HOUR_NS = ECHO_GUARD_NS // 24
_CORRUPT = b"not json"


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Any:
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "fill_dedup.jsonl"))
    monkeypatch.setenv("HFT_GATEWAY_STARTUP_HOLDOFF_S", "0")
    monkeypatch.setenv("HFT_PENDING_LEDGER", "enforce")
    monkeypatch.setattr("hft_platform.observability.metrics.MetricsRegistry.get", staticmethod(lambda: MagicMock()))
    with (
        patch("hft_platform.order.adapter.MetricsRegistry") as mm,
        patch("hft_platform.order.adapter.LatencyRecorder") as ml,
        patch("hft_platform.order.adapter.SymbolMetadata"),
        patch("hft_platform.order.adapter.PriceCodec"),
        patch("hft_platform.order.adapter.SymbolMetadataPriceScaleProvider"),
        patch("hft_platform.order.adapter.get_dlq") as md,
    ):
        mm.get.return_value = MagicMock()
        ml.get.return_value = MagicMock()
        md.return_value = MagicMock()
        yield


@pytest.fixture
def order_config(tmp_path: Path) -> str:
    cfg = tmp_path / "order.yaml"
    cfg.write_text(
        "rate_limits:\n"
        "  shioaji_soft_cap: 180\n"
        "  shioaji_hard_cap: 250\n"
        "  window_seconds: 10\n"
        "circuit_breaker:\n"
        "  threshold: 5\n"
        "  timeout_seconds: 60\n"
    )
    return str(cfg)


def _keyless(intent_id: int, qty: int = 2) -> OrderIntent:
    intent = OrderIntent(intent_id, STRATEGY, SYMBOL, IntentType.NEW, Side.BUY, PRICE, qty, TIF.LIMIT)
    assert intent.idempotency_key == ""
    return intent


async def _submit(gw: _Gateway, intent: OrderIntent) -> None:
    await gw.service._process_envelope(IntentEnvelope(intent, time.monotonic_ns(), str(intent.intent_id)))


async def _sent(gw: _Gateway, cmd: OrderCommand) -> bool:
    gw.shared.mark_sent(cmd.cmd_id)
    return True


async def _not_sent(gw: _Gateway, cmd: OrderCommand) -> bool:
    return False


@pytest.mark.asyncio
async def test_keyless_runner_new_exposure_is_released_when_the_fill_retires_it():
    gw = _Gateway(_sent)
    await _submit(gw, _keyless(1))
    cmd_id = gw.cmds[0].cmd_id
    assert gw.store.has_order(f"{STRATEGY}:1")
    assert gw.store.global_notional == PRICE * 2
    gw.shared.fill_applied(cmd_id, 1)
    assert gw.store.global_notional == PRICE * 2
    gw.shared.fill_applied(cmd_id, 2)
    assert not gw.shared.reserved(cmd_id)
    assert not gw.store.has_order(f"{STRATEGY}:1")
    assert gw.store.global_notional == 0


@pytest.mark.asyncio
async def test_keyless_runner_new_exposure_is_released_when_a_cancel_terminal_retires_it():
    gw = _Gateway(_sent)
    await _submit(gw, _keyless(1))
    cmd_id = gw.cmds[0].cmd_id
    assert gw.store.global_notional == PRICE * 2
    gw.shared.terminal(cmd_id, 0)
    assert not gw.shared.reserved(cmd_id)
    assert not gw.store.has_order(f"{STRATEGY}:1")
    assert gw.store.global_notional == 0
    gw.shared.terminal(cmd_id, 0)
    assert gw.store.global_notional == 0


@pytest.mark.asyncio
async def test_keyless_runner_new_exposure_is_released_when_the_gate_refuses_before_send():
    gw = _Gateway(_not_sent)
    await _submit(gw, _keyless(1))
    assert not gw.shared.reserved(gw.cmds[0].cmd_id)
    assert not gw.store.has_order(f"{STRATEGY}:1")
    assert gw.store.global_notional == 0


@pytest.mark.asyncio
async def test_two_keyless_runner_news_are_released_one_by_one_and_a_live_pair_is_not_reserved_twice():
    gw = _Gateway(_sent)
    await _submit(gw, _keyless(1))
    await _submit(gw, _keyless(2))
    first, second = gw.cmds[0].cmd_id, gw.cmds[1].cmd_id
    assert gw.store.global_notional == PRICE * 4
    await _submit(gw, _keyless(2))
    assert len(gw.cmds) == 2
    assert gw.store.global_notional == PRICE * 4
    gw.shared.fill_applied(first, 2)
    assert gw.store.global_notional == PRICE * 2
    assert gw.store.has_order(f"{STRATEGY}:2")
    gw.shared.terminal(second, 0)
    assert gw.store.global_notional == 0


def test_order_key_for_prefers_the_idempotency_key_and_falls_back_to_the_admission_order_key():
    keyed = OrderIntent(7, STRATEGY, SYMBOL, IntentType.NEW, Side.BUY, PRICE, 1, TIF.LIMIT, idempotency_key="k7")
    assert exposure.order_key_for(keyed) == "k7"
    assert exposure.order_key_for(_keyless(7)) == f"{STRATEGY}:7"


@pytest.mark.asyncio
async def test_adapter_gateway_release_gives_back_the_record_of_a_keyless_new(order_config):
    stack = _Stack(order_config)
    intent = _keyless(1)
    cmd = OrderCommand(cmd_id=1, intent=intent, deadline_ns=2**62, storm_guard_state=StormGuardState.NORMAL)
    key = exposure.order_key_for(intent)
    ok, _ = stack.store.check_and_update(ExposureKey.from_intent(intent, account="default"), intent, order_key=key)
    assert ok
    stack.store.bind_order_command(key, cmd)
    stack.adapter._gateway_exposure = stack.store
    assert stack.store.global_notional == PRICE * 2
    stack.adapter._release_gateway_exposure(cmd)
    assert stack.store.global_notional == 0
    assert not stack.store.has_order(key)


@pytest.mark.asyncio
async def test_adapter_gateway_release_leaves_a_newer_owner_of_the_keyless_order_key_alone(order_config):
    stack = _Stack(order_config)
    owner_intent = _keyless(1)
    owner = OrderCommand(cmd_id=2, intent=owner_intent, deadline_ns=2**62, storm_guard_state=StormGuardState.NORMAL)
    stale = OrderCommand(cmd_id=1, intent=_keyless(1), deadline_ns=2**62, storm_guard_state=StormGuardState.NORMAL)
    key = exposure.order_key_for(owner_intent)
    ok, _ = stack.store.check_and_update(
        ExposureKey.from_intent(owner_intent, account="default"), owner_intent, order_key=key
    )
    assert ok
    stack.store.bind_order_command(key, owner)
    stack.adapter._gateway_exposure = stack.store

    stack.adapter._release_gateway_exposure(stale)

    assert stack.store.has_order(key)
    assert stack.store.global_notional == PRICE * 2
    stack.adapter._release_gateway_exposure(owner)
    assert stack.store.global_notional == 0


def _write_corrupt(path: Path, mtime_ns: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(_CORRUPT)
    os.utime(path, ns=(mtime_ns, mtime_ns))


def _set_mtime(path: Path, mtime_ns: int) -> None:
    os.utime(path, ns=(mtime_ns, mtime_ns))


def _free(token: str) -> bool:
    return False


@pytest.fixture
def state_path(tmp_path: Path) -> Path:
    return tmp_path / "state" / "order_token_epoch.json"


def _asides(path: Path) -> list[Path]:
    return sorted(path.parent.glob(path.name + CORRUPT_SUFFIX + "*"))


def test_long_running_process_then_corrupt_state_refuses_until_a_day_after_the_last_heartbeat(state_path):
    boot_ns = _NOW - 30 * _HOUR_NS
    alive_ns = _NOW - _HOUR_NS
    first = OrderTokenAllocator()
    assert first.boot(str(state_path), lambda: boot_ns) is True
    recent_token = first.next_token(_free)
    assert recent_token == "000000"
    _set_mtime(state_path, boot_ns)
    order_token.touch_heartbeat(str(state_path))
    _set_mtime(Path(order_token.heartbeat_path_for(str(state_path))), alive_ns)
    state_path.write_bytes(_CORRUPT)
    _set_mtime(state_path, boot_ns)
    first.close()

    second = OrderTokenAllocator()
    assert second.boot(str(state_path), lambda: _NOW) is False

    assert second.next_token(_free) is None
    assert second.last_refusal == REFUSAL_NOT_PERSISTED
    assert state_path.read_bytes() == _CORRUPT
    assert _asides(state_path) == []
    with pytest.raises(order_token.TokenEpochError) as raised:
        persist_next_boot(str(state_path), _NOW)
    assert raised.value.retry_at_ns == alive_ns + order_token.HEARTBEAT_SLACK_NS + ECHO_GUARD_NS

    clear_ns = alive_ns + order_token.HEARTBEAT_SLACK_NS + ECHO_GUARD_NS
    third = OrderTokenAllocator()
    assert third.boot(str(state_path), lambda: clear_ns - 1) is False
    fourth = OrderTokenAllocator()
    assert fourth.boot(str(state_path), lambda: clear_ns) is True
    assert len(_asides(state_path)) == 1
    fourth.close()


def test_corrupt_state_with_no_heartbeat_still_recovers_from_the_state_file_age(state_path):
    _write_corrupt(state_path, _NOW - ECHO_GUARD_NS - _HOUR_NS)

    alloc = OrderTokenAllocator()

    assert alloc.boot(str(state_path), lambda: _NOW) is True
    assert alloc.next_token(_free) == "000000"
    assert len(_asides(state_path)) == 1
    alloc.close()


def test_a_live_process_heartbeat_stops_another_from_restarting_the_token_history(state_path):
    live = OrderTokenAllocator()
    assert live.boot(str(state_path), lambda: _NOW - 40 * _HOUR_NS) is True
    order_token.touch_heartbeat(str(state_path))
    state_path.write_bytes(_CORRUPT)
    _set_mtime(state_path, _NOW - 40 * _HOUR_NS)
    _set_mtime(Path(order_token.heartbeat_path_for(str(state_path))), _NOW - 5_000_000_000)

    other = OrderTokenAllocator()

    assert other.boot(str(state_path), lambda: _NOW) is False
    assert other.next_token(_free) is None
    assert _asides(state_path) == []
    live.close()


def test_the_allocator_writes_its_heartbeat_from_a_background_thread(state_path, monkeypatch):
    monkeypatch.setattr(order_token, "HEARTBEAT_INTERVAL_MS", 1)
    written = threading.Event()
    writers: list[int] = []
    real = order_token.touch_heartbeat

    def spy(epoch_path: str) -> None:
        real(epoch_path)
        writers.append(threading.get_ident())
        if len(writers) >= 2:
            written.set()

    monkeypatch.setattr(order_token, "touch_heartbeat", spy)
    alloc = OrderTokenAllocator()

    assert alloc.boot(str(state_path), lambda: _NOW) is True
    assert written.wait(5.0)
    alloc.close()

    assert writers[0] == threading.get_ident()
    assert threading.get_ident() not in writers[1:]
    assert os.path.exists(order_token.heartbeat_path_for(str(state_path)))


def test_two_processes_booting_together_on_one_state_dir_never_share_an_epoch(state_path):
    def boot_one(_: int) -> OrderTokenAllocator:
        alloc = OrderTokenAllocator()
        alloc.boot(str(state_path), lambda: _NOW)
        return alloc

    with ThreadPoolExecutor(max_workers=8) as pool:
        allocs = list(pool.map(boot_one, range(8)))

    counts = sorted(a.boot_count for a in allocs)
    assert counts == list(range(8))
    assert len({a.next_token(_free) for a in allocs}) == 8
    for alloc in allocs:
        alloc.close()


def test_deferred_boot_retry_runs_off_the_calling_thread_and_refuses_until_it_finishes(state_path, monkeypatch):
    mtime_ns = _NOW - _HOUR_NS
    clear_at_ns = mtime_ns + order_token.HEARTBEAT_SLACK_NS + ECHO_GUARD_NS
    _write_corrupt(state_path, mtime_ns)
    clock = [_NOW]
    alloc = OrderTokenAllocator()
    assert alloc.boot(str(state_path), lambda: clock[0]) is False
    started = threading.Event()
    release = threading.Event()
    callers: list[int] = []
    real = order_token.persist_next_boot

    def gated(path: str, now_ns: int) -> tuple[int, bool]:
        callers.append(threading.get_ident())
        started.set()
        release.wait(0.2)
        return real(path, now_ns)

    monkeypatch.setattr(order_token, "persist_next_boot", gated)
    clock[0] = clear_at_ns

    assert alloc.next_token(_free) is None
    assert started.wait(5.0)
    assert alloc.next_token(_free) is None
    assert alloc.next_token(_free, safety=True) is None
    assert alloc.ready is False
    assert callers == [callers[0]]
    assert callers[0] != threading.get_ident()

    release.set()
    alloc.join_retry()

    assert alloc.next_token(_free) == "000000"
    assert alloc.ready is True
    assert alloc.boot_count == 0
    assert len(callers) == 1
    alloc.close()


def test_deferred_boot_retry_that_fails_keeps_refusing_and_does_not_spin(state_path, monkeypatch):
    mtime_ns = _NOW - _HOUR_NS
    _write_corrupt(state_path, mtime_ns)
    clock = [_NOW]
    alloc = OrderTokenAllocator()
    assert alloc.boot(str(state_path), lambda: clock[0]) is False
    calls: list[int] = []

    def broken(path: str, now_ns: int) -> tuple[int, bool]:
        calls.append(now_ns)
        raise PermissionError("denied")

    monkeypatch.setattr(order_token, "persist_next_boot", broken)
    clock[0] = mtime_ns + order_token.HEARTBEAT_SLACK_NS + ECHO_GUARD_NS

    assert alloc.next_token(_free) is None
    alloc.join_retry()
    assert alloc.next_token(_free) is None
    assert alloc.next_token(_free) is None
    assert alloc.last_refusal == REFUSAL_NOT_PERSISTED
    assert len(calls) == 1


@pytest.mark.asyncio
async def test_pool_refusal_retires_the_reservation_when_a_stale_fill_ledger_entry_holds_the_key(order_config):
    stack = _Stack(order_config)
    cmd = _cmd(1, intent_id=7, qty=2)
    order_key = f"{STRATEGY}:7"
    assert stack.shared.admit(cmd) == (True, "OK")
    stack.shared.mark_sent(cmd.cmd_id)
    stack.adapter._record_fill_ledger(order_key, 2)
    assert stack.adapter.filled_qty_for(order_key) == 2

    result = stack.adapter._refuse_broker_call("place_order", cmd.intent, BrokerPoolSaturated("lane full"))

    assert result is not None
    assert not stack.shared.reserved(cmd.cmd_id)
    assert stack.shared.pending_quantities(SYMBOL, STRATEGY) == (0, 0)
    assert len(stack.shared) == 0


@pytest.mark.asyncio
async def test_pool_refusal_keeps_fills_already_applied_when_it_retires_the_reservation(order_config):
    stack = _Stack(order_config)
    cmd = _cmd(1, intent_id=7, qty=2)
    assert stack.shared.admit(cmd) == (True, "OK")
    stack.shared.mark_sent(cmd.cmd_id)
    stack.shared.fill_applied(cmd.cmd_id, 1)
    assert stack.shared.reserved(cmd.cmd_id)

    stack.adapter._refuse_broker_call("place_order", cmd.intent, BrokerPoolSaturated("lane full"))

    assert not stack.shared.reserved(cmd.cmd_id)
    assert stack.shared.pending_quantities(SYMBOL, STRATEGY) == (0, 0)
