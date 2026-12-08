"""Order tokens: a corrupt or unreadable epoch state file recovers instead of refusing forever."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from structlog.testing import capture_logs

from hft_platform.order import order_token
from hft_platform.order.order_token import (
    COMPONENT_QUARANTINED,
    COMPONENT_RECOVERY_DEFERRED,
    CORRUPT_SUFFIX,
    ECHO_GUARD_NS,
    HEARTBEAT_SLACK_NS,
    REFUSAL_NOT_PERSISTED,
    SEQUENCE_BITS,
    OrderTokenAllocator,
    TokenEpochError,
    persist_next_boot,
)

_NOW = 1_000 * ECHO_GUARD_NS
_HOUR_NS = ECHO_GUARD_NS // 24
_CORRUPT = b"not json"


def _free(token: str) -> bool:
    return False


@pytest.fixture
def state_path(tmp_path: Path) -> Path:
    return tmp_path / "state" / "order_token_epoch.json"


def _write_corrupt(path: Path, mtime_ns: int, content: bytes = _CORRUPT) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    os.utime(path, ns=(mtime_ns, mtime_ns))


def _asides(path: Path) -> list[Path]:
    return sorted(path.parent.glob(path.name + CORRUPT_SUFFIX + "*"))


def _boot(path: Path, now_ns: int) -> OrderTokenAllocator:
    alloc = OrderTokenAllocator()
    alloc.boot(str(path), lambda: now_ns)
    return alloc


@pytest.mark.parametrize(
    "content",
    [
        b"not json",
        b"",
        b"[]",
        b'{"v":2,"boot":1,"recent_ns":[]}',
        b'{"v":1,"boot":-1,"recent_ns":[]}',
        b'{"v":1,"boot":3,"recent_ns":["x"]}',
    ],
)
def test_corrupt_state_older_than_the_echo_guard_is_moved_aside_and_tokens_resume(state_path, content):
    _write_corrupt(state_path, _NOW - ECHO_GUARD_NS - _HOUR_NS, content)

    alloc = _boot(state_path, _NOW)

    assert alloc.ready is True
    assert alloc.boot_count == 0
    assert alloc.last_refusal == ""
    assert alloc.next_token(_free) == "000000"
    asides = _asides(state_path)
    assert [a.name for a in asides] == [f"{state_path.name}{CORRUPT_SUFFIX}{_NOW}"]
    assert asides[0].read_bytes() == content
    assert json.loads(state_path.read_bytes()) == {"v": 1, "boot": 0, "recent_ns": [_NOW]}


def test_corrupt_state_exactly_one_echo_guard_plus_the_slack_old_is_recovered(state_path):
    _write_corrupt(state_path, _NOW - ECHO_GUARD_NS - HEARTBEAT_SLACK_NS)

    alloc = _boot(state_path, _NOW)

    assert alloc.ready is True
    assert len(_asides(state_path)) == 1


def test_corrupt_state_younger_than_the_echo_guard_refuses_tokens_and_is_left_in_place(state_path):
    _write_corrupt(state_path, _NOW - ECHO_GUARD_NS + 1)

    alloc = _boot(state_path, _NOW)

    assert alloc.ready is False
    assert alloc.next_token(_free) is None
    assert alloc.next_token(_free, safety=True) is None
    assert alloc.last_refusal == REFUSAL_NOT_PERSISTED
    assert state_path.read_bytes() == _CORRUPT
    assert _asides(state_path) == []


def test_deferred_recovery_reports_the_time_the_echo_guard_is_met(state_path):
    mtime_ns = _NOW - _HOUR_NS
    _write_corrupt(state_path, mtime_ns)

    with pytest.raises(TokenEpochError) as raised:
        persist_next_boot(str(state_path), _NOW)

    assert raised.value.reason == REFUSAL_NOT_PERSISTED
    assert raised.value.retry_at_ns == mtime_ns + HEARTBEAT_SLACK_NS + ECHO_GUARD_NS


def test_refusal_inside_the_echo_guard_repeats_on_every_restart_until_the_guard_is_met(state_path):
    mtime_ns = _NOW - _HOUR_NS
    _write_corrupt(state_path, mtime_ns)

    first = _boot(state_path, _NOW)
    second = _boot(state_path, _NOW + 10 * _HOUR_NS)
    third = _boot(state_path, mtime_ns + HEARTBEAT_SLACK_NS + ECHO_GUARD_NS)

    assert (first.ready, second.ready) == (False, False)
    assert third.ready is True
    assert third.next_token(_free) == "000000"
    assert len(_asides(state_path)) == 1


def test_refused_allocator_recovers_in_process_once_the_echo_guard_has_elapsed(state_path):
    mtime_ns = _NOW - _HOUR_NS
    clear_at_ns = mtime_ns + HEARTBEAT_SLACK_NS + ECHO_GUARD_NS
    _write_corrupt(state_path, mtime_ns)
    clock = [_NOW]
    alloc = OrderTokenAllocator()
    alloc.boot(str(state_path), lambda: clock[0])
    assert alloc.ready is False

    clock[0] = clear_at_ns - 1
    assert alloc.next_token(_free) is None
    assert state_path.read_bytes() == _CORRUPT

    clock[0] = clear_at_ns
    assert alloc.next_token(_free) is None
    alloc.join_retry()
    token = alloc.next_token(_free)

    assert token == "000000"
    assert alloc.ready is True
    assert alloc.last_refusal == ""
    assert alloc.boot_count == 0
    assert len(_asides(state_path)) == 1


def test_unpersistable_directory_is_not_retried_in_process(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory")
    clock = [_NOW]
    alloc = OrderTokenAllocator()
    alloc.boot(str(blocker / "order_token_epoch.json"), lambda: clock[0])

    clock[0] = _NOW + 10 * ECHO_GUARD_NS

    assert alloc.next_token(_free) is None
    assert alloc.ready is False


def test_unreadable_state_file_is_recovered_like_a_corrupt_one(state_path):
    state_path.mkdir(parents=True)
    old_ns = _NOW - 2 * ECHO_GUARD_NS
    os.utime(state_path, ns=(old_ns, old_ns))

    alloc = _boot(state_path, _NOW)

    assert alloc.ready is True
    assert alloc.next_token(_free) == "000000"
    asides = _asides(state_path)
    assert len(asides) == 1
    assert asides[0].is_dir()
    assert state_path.is_file()


def test_recovery_never_overwrites_an_earlier_quarantined_file(state_path):
    _write_corrupt(state_path, _NOW - 2 * ECHO_GUARD_NS)
    earlier = state_path.parent / f"{state_path.name}{CORRUPT_SUFFIX}{_NOW}"
    earlier.write_bytes(b"earlier evidence")

    alloc = _boot(state_path, _NOW)

    assert alloc.ready is True
    assert earlier.read_bytes() == b"earlier evidence"
    others = [a for a in _asides(state_path) if a != earlier]
    assert len(others) == 1
    assert others[0].read_bytes() == _CORRUPT


def test_quarantine_rename_failure_refuses_tokens_and_keeps_the_corrupt_file(state_path, monkeypatch):
    _write_corrupt(state_path, _NOW - 2 * ECHO_GUARD_NS)

    def denied(src: str, dst: str) -> None:
        raise OSError("rename denied")

    monkeypatch.setattr(order_token.os, "rename", denied)

    alloc = _boot(state_path, _NOW)

    assert alloc.ready is False
    assert alloc.next_token(_free) is None
    assert alloc.last_refusal == REFUSAL_NOT_PERSISTED
    assert state_path.read_bytes() == _CORRUPT
    assert _asides(state_path) == []


def test_valid_state_is_never_moved_aside_whatever_its_age(state_path):
    persist_next_boot(str(state_path), _NOW - 5 * ECHO_GUARD_NS)
    old_ns = _NOW - 5 * ECHO_GUARD_NS
    os.utime(state_path, ns=(old_ns, old_ns))

    alloc = _boot(state_path, _NOW)

    assert alloc.boot_count == 1
    assert alloc.next_token(_free) == f"{1 << SEQUENCE_BITS:06X}"
    assert _asides(state_path) == []


def test_recovered_history_starts_fresh_and_the_next_boot_takes_the_next_epoch(state_path):
    _write_corrupt(state_path, _NOW - 2 * ECHO_GUARD_NS, b'{"v":1,"boot":40,"recent_ns":[1,"x"]}')
    assert _boot(state_path, _NOW).boot_count == 0

    second = _boot(state_path, _NOW + _HOUR_NS)

    assert second.boot_count == 1
    assert second.next_token(_free) == f"{1 << SEQUENCE_BITS:06X}"
    assert json.loads(state_path.read_bytes()) == {"v": 1, "boot": 1, "recent_ns": [_NOW, _NOW + _HOUR_NS]}


@pytest.fixture
def stub_registry(monkeypatch):
    registry = MagicMock()
    monkeypatch.setattr(order_token, "MetricsRegistry", registry)
    return registry


def test_quarantine_logs_critical_and_counts_a_metric(state_path, stub_registry):
    _write_corrupt(state_path, _NOW - 2 * ECHO_GUARD_NS)

    with capture_logs() as logs:
        alloc = _boot(state_path, _NOW)

    assert alloc.ready is True
    quarantined = [e for e in logs if e["event"] == "order_token_epoch_state_quarantined"]
    assert len(quarantined) == 1
    assert quarantined[0]["log_level"] == "critical"
    assert quarantined[0]["quarantined_to"].endswith(f"{CORRUPT_SUFFIX}{_NOW}")
    counter = stub_registry.get.return_value.startup_warnings_total
    counter.labels.assert_called_once_with(component=COMPONENT_QUARANTINED)
    counter.labels.return_value.inc.assert_called_once_with()


def test_deferred_recovery_logs_critical_and_counts_a_metric(state_path, stub_registry):
    _write_corrupt(state_path, _NOW - _HOUR_NS)

    with capture_logs() as logs:
        alloc = _boot(state_path, _NOW)

    assert alloc.ready is False
    deferred = [e for e in logs if e["event"] == "order_token_epoch_state_corrupt_recovery_deferred"]
    assert len(deferred) == 1
    assert deferred[0]["log_level"] == "critical"
    assert deferred[0]["retry_at_ns"] == _NOW - _HOUR_NS + HEARTBEAT_SLACK_NS + ECHO_GUARD_NS
    counter = stub_registry.get.return_value.startup_warnings_total
    counter.labels.assert_called_once_with(component=COMPONENT_RECOVERY_DEFERRED)
    counter.labels.return_value.inc.assert_called_once_with()


def test_metric_failure_never_blocks_the_recovery(state_path, stub_registry):
    stub_registry.get.side_effect = RuntimeError("registry down")
    _write_corrupt(state_path, _NOW - 2 * ECHO_GUARD_NS)

    alloc = _boot(state_path, _NOW)

    assert alloc.ready is True
    assert alloc.next_token(_free) == "000000"
    assert len(_asides(state_path)) == 1


def _load_latency_bench():
    script = Path(__file__).resolve().parents[2] / "scripts" / "roadmap" / "ledger_journal_latency.py"
    spec = importlib.util.spec_from_file_location("ledger_journal_latency_under_test", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_latency_bench_adapter_never_consumes_the_production_epoch_state(tmp_path, monkeypatch):
    production = tmp_path / "production_state"
    production.mkdir()
    monkeypatch.setenv("HFT_ORDER_ID_MAP_PERSIST_PATH", str(production / "order_id_map.jsonl"))
    work = tmp_path / "bench"
    work.mkdir()
    bench = _load_latency_bench()

    _, adapter, _ = bench._build(work)
    booted = adapter.boot_order_token_epoch()

    assert booted is True
    assert list(production.iterdir()) == []
    assert (work / "order_token_epoch.json").is_file()
