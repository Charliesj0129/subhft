"""Regression cases for the integration-branch Tier 3 review."""

import asyncio
import os
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hft_platform.execution.fill_dlq import OrphanedFillDLQ
from hft_platform.execution.normalizer import RawExecEvent
from hft_platform.execution.router import ExecutionRouter, fill_dedup_key
from hft_platform.recorder._loader_dlq import replay_dlq, write_to_dlq
from hft_platform.recorder._loader_wal import _archive_without_overwrite
from hft_platform.risk import manual_latches
from hft_platform.risk.storm_guard import StormGuard, StormGuardState
from tests.unit.test_fill_dedup_reissued_seqno import _r47, _r47_fill
from tests.unit.test_recorder_loader_wal import _make_svc
from tests.unit.test_roadmap_unit04_retry_safety import _fill


@pytest.fixture(autouse=True)
def _isolate_manual_latches(tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_MANUAL_LATCH_DIR", str(tmp_path / "latches"))


def test_duplicate_fill_logs_exclude_account(monkeypatch):
    import hft_platform.strategies.r47_maker as maker_module

    maker_logger = MagicMock()
    monkeypatch.setattr(maker_module, "logger", maker_logger)
    maker = _r47()
    fill = _r47_fill(fill_id="fill", order_id="order", match_ts_ns=1)
    maker.on_fill(fill)
    maker.on_fill(fill)
    records = [call for call in maker_logger.warning.call_args_list if "duplicate_fill_skipped" in str(call)]
    assert records
    assert all(fill.account_id not in str(call) for call in records)


def _raw(account="account-a", timestamp=1_700_000_000_000_000_000):
    return RawExecEvent(
        "deal",
        {
            "ordno": "order",
            "code": "TEST",
            "action": "Buy",
            "price": 100,
            "quantity": 1,
            "account_id": account,
            "custom_field": "strategy",
            "seqno": "fill",
            "ts": timestamp,
        },
        1,
    )


async def _run_batch(router, *raws):
    class StopAfterBatch(asyncio.Queue):
        def task_done(self):
            super().task_done()
            if self.empty():
                router.running = False

    router.raw_queue = StopAfterBatch()
    for raw in raws:
        router.raw_queue.put_nowait(raw)
    await asyncio.wait_for(router.run(), 2)


@pytest.mark.asyncio
async def test_router_fill_logs_exclude_account_during_duplicate_and_shutdown(tmp_path, monkeypatch):
    import hft_platform.execution.router as router_module

    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    log = MagicMock()
    monkeypatch.setattr(router_module, "logger", log)
    store = MagicMock()
    store.on_fill_async = AsyncMock(return_value=MagicMock())
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, store, MagicMock())
    router._maybe_persist_fill_dedup = MagicMock()
    await _run_batch(router, _raw(), _raw())
    duplicate = [call for call in log.warning.call_args_list if "duplicate_fill_skipped" in str(call)]
    assert duplicate and all("account-a" not in str(call) for call in duplicate)

    router.raw_queue.put_nowait(_raw("account-b"))
    await router.stop()
    drained = [call for call in log.info.call_args_list if "shutdown_drain_fill" in str(call)]
    assert drained and all("account-b" not in str(call) for call in drained)


def _old_key(fill, version, rounded=False):
    timestamp = int(float(fill.match_ts_ns)) if rounded else fill.match_ts_ns
    fill_id = fill.fill_id
    if rounded and fill_id.startswith("synth_"):
        fill_id = f"synth_{fill.symbol}|{fill.order_id}|{fill.side.name}|{fill.price}|{fill.qty}|{timestamp}"
    account = f"{len(fill.account_id)}:{fill.account_id}|" if version == "v3" else ""
    return f"{version}|{account}{fill.symbol}|{fill.order_id}|{fill.side}|{fill.price}|{fill.qty}|{timestamp}|{fill_id}"


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_state", ["missing", "empty", "raising"])
@pytest.mark.parametrize("rounded", [False, True])
async def test_v2_broker_resend_with_unknown_default_account_skips_without_halt(
    provider_state, rounded, tmp_path, monkeypatch
):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))

    def provider():
        if provider_state == "raising":
            raise RuntimeError("not ready")
        return ""

    store = MagicMock(on_fill_async=AsyncMock())
    risk = MagicMock(storm_guard=StormGuard())
    router = ExecutionRouter(
        MagicMock(),
        asyncio.Queue(),
        {},
        store,
        MagicMock(),
        risk_engine=risk,
        default_account_id_provider=None if provider_state == "missing" else provider,
    )
    raw = _raw(timestamp=1_700_000_000_000_000_001)
    fill = router.normalizer.normalize_fill(raw)
    router._seen_fill_ids[_old_key(fill, "v2", rounded=rounded)] = None
    router._loaded_versioned_legacy = True
    router._wal_fallback_write = MagicMock()
    await _run_batch(router, raw)
    store.on_fill_async.assert_not_awaited()
    router._wal_fallback_write.assert_not_called()
    assert risk.storm_guard.state == StormGuardState.NORMAL
    assert manual_latches.active() == {}


@pytest.mark.parametrize(
    "version,rounded,broker_id,default_account,expected",
    [
        ("v2", False, False, "account-a", True),
        ("v2", False, True, "account-b", True),
        ("v2", True, True, "account-b", True),
        ("v2", True, False, "account-a", True),
        ("v3", False, False, "account-b", True),
        ("v3", True, False, "account-a", True),
        ("v3", True, True, "account-b", True),
    ],
)
def test_legacy_match_requires_identity_evidence(
    version, rounded, broker_id, default_account, expected, tmp_path, monkeypatch
):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    router = ExecutionRouter(
        MagicMock(), asyncio.Queue(), {}, MagicMock(), MagicMock(), default_account_id_provider=lambda: default_account
    )
    raw = _raw(timestamp=1_700_000_000_000_000_001)
    if not broker_id:
        raw.data["seqno"] = ""
    fill = router.normalizer.normalize_fill(raw)
    router._seen_fill_ids[_old_key(fill, version, rounded)] = None
    router._loaded_versioned_legacy = True
    assert router._is_legacy_fill_duplicate(fill) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("version", ["v2", "v3"])
async def test_rounded_broker_id_replay_skips_without_halt(version, tmp_path, monkeypatch):
    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    store = MagicMock(on_fill_async=AsyncMock())
    risk = MagicMock(storm_guard=StormGuard())
    router = ExecutionRouter(
        MagicMock(),
        asyncio.Queue(),
        {},
        store,
        MagicMock(),
        risk_engine=risk,
        default_account_id_provider=lambda: "account-a",
    )
    raw = _raw(timestamp=1_700_000_000_000_000_001)
    fill = router.normalizer.normalize_fill(raw)
    router._seen_fill_ids[_old_key(fill, version, rounded=True)] = None
    router._loaded_versioned_legacy = True
    router._wal_fallback_write = MagicMock()
    await _run_batch(router, raw)
    store.on_fill_async.assert_not_awaited()
    router._wal_fallback_write.assert_not_called()
    assert risk.storm_guard.state == StormGuardState.NORMAL
    assert manual_latches.active() == {}


@pytest.mark.asyncio
async def test_dlq_duplicate_log_excludes_account_and_key(tmp_path, monkeypatch):
    import hft_platform.execution.router as router_module

    monkeypatch.setenv("HFT_FILL_DEDUP_PERSIST_PATH", str(tmp_path / "dedup"))
    log = MagicMock()
    monkeypatch.setattr(router_module, "logger", log)
    dlq = OrphanedFillDLQ(persist_path=str(tmp_path / "dlq"))
    fill = _fill("duplicate")
    dlq.add(fill)
    router = ExecutionRouter(MagicMock(), asyncio.Queue(), {}, MagicMock(), MagicMock())
    key = fill_dedup_key(fill)
    router._seen_fill_ids[key] = None
    with (
        patch("hft_platform.execution.fill_dlq.get_orphaned_fill_dlq", return_value=dlq),
        patch.object(router.normalizer, "_resolve_strategy_id", return_value="strategy"),
    ):
        await router._retry_orphaned_fills()
    records = [call for call in log.warning.call_args_list if "duplicate_fill_skipped_dlq" in str(call)]
    assert records and all(fill.account_id not in str(call) and key not in str(call) for call in records)


def test_archive_retry_completes_existing_hard_link(tmp_path):
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.write_text("data")
    os.link(source, destination)
    _archive_without_overwrite(str(source), str(destination))
    assert not source.exists()
    assert destination.read_text() == "data"


def test_archive_collision_retains_distinct_files(tmp_path):
    source, destination = tmp_path / "source", tmp_path / "destination"
    source.write_text("new")
    destination.write_text("old")
    with pytest.raises(FileExistsError):
        _archive_without_overwrite(str(source), str(destination))
    assert source.read_text() == "new"
    assert destination.read_text() == "old"


def test_dlq_archive_retry_skips_duplicate_insert(tmp_path):
    svc = MagicMock()
    svc.dlq_dir = str(tmp_path / "dlq")
    svc.archive_dir = str(tmp_path / "archive")
    os.mkdir(svc.dlq_dir)
    os.mkdir(svc.archive_dir)
    source = tmp_path / "dlq" / "trades_1700000000000000000_test.jsonl"
    source.write_text("already inserted")
    destination = tmp_path / "archive" / source.name
    os.link(source, destination)
    assert replay_dlq(svc)["replayed"] == 1
    svc.insert_batch.assert_not_called()
    assert not source.exists()
    assert destination.read_text() == "already inserted"


def test_wal_archive_retry_skips_duplicate_insert(tmp_path):
    from hft_platform.recorder._loader_wal import process_single_file

    svc = _make_svc(tmp_path)
    os.mkdir(svc.wal_dir)
    os.mkdir(svc.archive_dir)
    source = tmp_path / "wal" / "market_data_1.jsonl"
    source.write_text('{"value": 1}\n')
    destination = tmp_path / "archive" / source.name
    os.link(source, destination)
    assert process_single_file(svc, str(source), force=True)
    svc._insert_with_dedup.assert_not_called()
    assert not source.exists()
    assert destination.read_text() == '{"value": 1}\n'


@pytest.mark.parametrize(
    "table",
    [
        "market_data",
        "orders",
        "fills",
        "trades",
        "risk_log",
        "backtest_runs",
        "latency_spans",
        "pnl_snapshots",
        "audit.orders_log",
        "audit.risk_log",
        "audit.guardrail_log",
    ],
)
def test_dlq_replay_writer_generated_filename(table, tmp_path, monkeypatch):
    import tempfile

    svc = MagicMock()
    svc.dlq_dir = str(tmp_path / "dlq")
    svc.archive_dir = str(tmp_path / "archive")
    os.mkdir(svc.archive_dir)
    svc.metrics = None
    svc.insert_batch.return_value = True
    svc._is_duplicate.return_value = False
    suffixes = [f"{index:07d}_" for index in range(32)] + ["_axp_6q7", "________"]
    candidates = iter(suffixes)
    monkeypatch.setattr(tempfile, "_get_candidate_names", lambda: candidates)
    for _ in suffixes:
        write_to_dlq(svc, table, [{"value": 1}], "failure")
    result = replay_dlq(svc)
    assert result["replayed"] == len(suffixes)
    assert svc.insert_batch.call_count == len(suffixes)
    assert all(call.args == (table, [{"value": 1}]) for call in svc.insert_batch.call_args_list)
