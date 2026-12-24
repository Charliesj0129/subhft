from __future__ import annotations

import struct
import threading
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from hft_platform.feed_adapter.shioaji.tick_dispatcher import TickDispatcher
from hft_platform.hotpath import assembly as A
from hft_platform.hotpath import layout as L
from hft_platform.hotpath import risk as R
from hft_platform.hotpath._intrinsics import read_tsc
from hft_platform.hotpath.ingest import QuotePacker, extract_quote_payload
from hft_platform.hotpath.kernel import acknowledge_fault
from hft_platform.hotpath.r47 import IBK_NEW
from hft_platform.hotpath.ring import SpscRing
from tests.unit.hotpath.test_hotpath_assembly import Calls, _fake_assembly
from tests.unit.hotpath.test_hotpath_journal_wiring import _Rig

pytestmark = [pytest.mark.usefixtures("compiled_kernels"), pytest.mark.timeout(func_only=True)]


def _tick(code="TMFL6", volume=1):
    return SimpleNamespace(code=code, ts=0, close=100.15, volume=volume)


def _inline(tmp_path):
    calls = Calls()
    assembly, _ = _fake_assembly(tmp_path, calls)
    assembly.config = replace(assembly.config, drive="inline")
    assembly.request_symbols(("TMFL6",))
    assembly.reconcile()
    engine = assembly.stack.engine
    engine.drain = MagicMock(return_value=0)
    return assembly, calls, engine


def test_callback_commits_before_legacy_enqueue_sdk_thread(tmp_path):
    assembly, _, engine = _inline(tmp_path)
    seen = []
    dispatcher = TickDispatcher(
        lambda *a, **kw: seen.append((engine.events.head(), a, kw)), None, quote_dispatch_async=False
    )
    dispatcher.set_hotpath_ingress(assembly.ingest_callback)
    payload = _tick()
    dispatcher.enqueue_tick("FUT", payload, source="sdk")
    row = engine.events.slots[0]
    assert seen == [(1, ("FUT", payload), {"source": "sdk"})]
    assert 0 < row[L.EV_CB_TSC] <= row[L.EV_INGEST_TSC]
    assert row[L.EV_LAST_PX] == 1001500
    engine.drain.assert_called_once_with(A.INLINE_BATCH, A.INLINE_BATCH)
    assembly.stop()


def test_callback_preserves_legacy_arguments_off_mode():
    received = []
    dispatcher = TickDispatcher(lambda *a, **kw: received.append((a, kw)), None, quote_dispatch_async=False)
    payload = _tick()
    dispatcher.enqueue_tick("FUT", payload, token=payload)
    assert received == [(("FUT", payload), {"token": payload})]
    assert dispatcher._hotpath_read_tsc is None and dispatcher.hotpath_errors == 0


@pytest.mark.parametrize("failure", ["stamp", "packer"])
def test_callback_preserves_legacy_when_ingress_raises(failure):
    received = []
    dispatcher = TickDispatcher(lambda *a, **kw: received.append((a, kw)), None, quote_dispatch_async=False)
    dispatcher.set_hotpath_ingress(MagicMock(side_effect=ValueError("synthetic")))
    if failure == "stamp":
        dispatcher._hotpath_read_tsc = MagicMock(side_effect=ValueError("synthetic"))
    payload = _tick()
    dispatcher.enqueue_tick(payload)
    assert received == [((payload,), {})] and dispatcher.hotpath_errors == 1


def test_callback_counts_packer_failure_and_keeps_legacy(tmp_path, monkeypatch):
    assembly, _, engine = _inline(tmp_path)
    monkeypatch.setattr(QuotePacker, "push_payload", MagicMock(side_effect=ValueError("synthetic")))
    legacy = MagicMock()
    dispatcher = TickDispatcher(legacy, None, quote_dispatch_async=False)
    dispatcher.set_hotpath_ingress(assembly.ingest_callback)
    payload = _tick()
    dispatcher.enqueue_tick(payload)
    legacy.assert_called_once_with(payload)
    assert assembly.ingress_errors == 1 and engine.events.head() == 0
    assembly.stop()


def test_callback_skips_foreign_symbols_before_packing(tmp_path, monkeypatch):
    assembly, _, engine = _inline(tmp_path)
    pack = MagicMock(side_effect=AssertionError("foreign quote packed"))
    monkeypatch.setattr(QuotePacker, "push_payload", pack)
    assert not assembly.ingest_callback((_tick("TXFL6"),), {}, read_tsc())
    pack.assert_not_called()
    assert assembly.ingress_errors == 0 and engine.events.head() == 0
    assembly.stop()


def test_ring_full_latches_fault_and_refuses_new_after_acknowledgement():
    rig = _Rig()
    ring = SpscRing(1, L.EVENT_WIDTH)
    packer = QuotePacker(ring, {"TMFL6": 0}, [10000], control=rig.ctl)
    assert rig.emit(IBK_NEW)[L.CMD_KIND] == L.OP_NEW
    assert packer.push_payload(_tick())
    assert not packer.push_payload(_tick())
    acknowledge_fault(rig.ctl, rig.g)
    row = rig.emit(IBK_NEW)
    assert packer.counters.ring_full == 1 and rig.ctl[R.K_INGRESS_FAULT] == 1
    assert row[L.CMD_KIND] == L.OP_REJECT and row[L.CMD_REASON] == R.R_FAULTED


def test_producer_lock_preserves_rows_with_two_sdk_threads():
    ring = SpscRing(256, L.EVENT_WIDTH)
    packers = [QuotePacker(ring, {"TMFL6": 0}, [10000]) for _ in range(2)]
    barrier = threading.Barrier(2)
    failures = []

    def produce(index):
        barrier.wait()
        for value in range(index * 100, (index + 1) * 100):
            if not packers[index].push_payload(_tick(volume=value), cb_tsc=value + 1):
                failures.append(value)

    threads = [threading.Thread(target=produce, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert not any(thread.is_alive() for thread in threads) and not failures
    rows = ring.slots[: ring.head()]
    assert sorted(int(value) for value in rows[:, L.EV_LAST_QTY]) == list(range(200))
    assert all(row[L.EV_CB_TSC] == row[L.EV_LAST_QTY] + 1 for row in rows)


def test_inline_drive_processes_without_kernel_thread(tmp_path):
    assembly, calls, engine = _inline(tmp_path)
    assert not engine.running and calls.consumers[0].running
    assert calls.consumers[0].kwargs["spin_ns"] == 0
    assert calls.consumers[0].kwargs["idle_sleep_ns"] == 1000000
    assert assembly.ingest_callback((_tick(),), {}, read_tsc())
    engine.drain.assert_called_once_with(256, 256)
    assembly.stop()


def test_idle_drain_is_bounded_and_never_waits_on_producer(tmp_path):
    assembly, _, engine = _inline(tmp_path)
    assembly._drain_idle()
    engine.drain.assert_called_once_with(256, 256)
    engine.drain.reset_mock()
    with assembly._ingress_lock:
        assembly._drain_idle()
    engine.drain.assert_not_called()
    assembly.stop()
    assembly._drain_idle()
    engine.drain.assert_not_called()


def test_inline_start_drains_idle_on_assembly_thread_and_stop_joins(tmp_path):
    assembly, _, engine = _inline(tmp_path)
    drained = threading.Event()
    threads = []

    def drain(*args):
        threads.append((threading.current_thread().name, args))
        drained.set()

    engine.drain = drain
    assembly.start()
    assert drained.wait(5)
    assembly.stop()
    assert threads and all(name == A.THREAD_NAME and args == (256, 256) for name, args in threads)
    assert not assembly.alive_threads


def test_idle_drain_that_escapes_disarms_and_keeps_the_assembly_thread_looping(tmp_path):
    assembly, _, _ = _inline(tmp_path)
    calls = []
    recovered = threading.Event()
    generation = assembly.arm_generation

    def drain_idle():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("drain handler failed")
        recovered.set()

    assembly._drain_idle = drain_idle
    assembly.start()
    try:
        assert recovered.wait(5), "the assembly thread ended after an idle drain escaped"
        assert assembly.alive_threads == [A.THREAD_NAME]
        assert assembly.ingress_errors == 1
        assert assembly.arm_generation > generation
    finally:
        assembly.stop()


def test_roll_rejects_callback_holding_obsolete_stack(tmp_path):
    assembly, calls, old = _inline(tmp_path)
    entered = threading.Event()
    released = threading.Event()

    class PausedSymbols(dict):
        def __contains__(self, symbol):
            entered.set()
            assert released.wait(5)
            return super().__contains__(symbol)

    assembly.stack.packer.symbol_ids = PausedSymbols(assembly.stack.packer.symbol_ids)
    results = []
    thread = threading.Thread(target=lambda: results.append(assembly.ingest_callback((_tick(),), {}, read_tsc())))
    with assembly._ingress_lock:
        thread.start()
        assert entered.wait(5)
        released.set()
        replacement = SimpleNamespace(packer=SimpleNamespace(symbol_ids={"TMFA7": 0}))
        assembly.stack = replacement
    thread.join(5)
    assert not thread.is_alive() and results == [False] and old.events.head() == 0
    assembly.stack = None
    assembly._teardown_parts(
        SimpleNamespace(engine=old, consumer=calls.consumers[0], ingress=None, publisher=None, comparator=None)
    )
    assembly.stop()


def _journal_file(path, epoch):
    from hft_platform.hotpath.journal import HEADER_WORDS, REC_BYTES, RING_MAGIC, VERSION

    header = struct.pack("<4q", RING_MAGIC, VERSION, 1, epoch)
    path.write_bytes(header + bytes(HEADER_WORDS * 8 + REC_BYTES - len(header)))


def test_cleanup_removes_only_older_rings_of_same_engine(tmp_path):
    names = [
        "hft-hotpath-journal-alpha-e000001.ring",
        "hft-hotpath-journal-alpha-e000010.ring",
        "hft-hotpath-journal-alpha-e000011.ring",
        "hft-hotpath-journal-beta-e000001.ring",
        "hft-hotpath-journal-alpha-e01.ring",
        "hft-hotpath-journal-alpha-e000000.ring",
        "hft-hotpath-journal-alpha-e٠٠٠٠٠١.ring",
        "ring-1.jnl",
        "hft-hotpath-journal-alpha-e000004.ring",
    ]
    for name in names:
        (tmp_path / name).write_bytes(b"synthetic")
    for index, epoch in ((0, 1), (1, 10), (2, 11), (3, 1)):
        _journal_file(tmp_path / names[index], epoch)
    directory = tmp_path / "hft-hotpath-journal-alpha-e000002.ring"
    directory.mkdir()
    link = tmp_path / "hft-hotpath-journal-alpha-e000003.ring"
    link.symlink_to(tmp_path / names[1])
    assert A.cleanup_stale_journal_rings(str(tmp_path), "alpha", 10) == 1
    assert sorted(path.name for path in tmp_path.iterdir()) == sorted(names[1:] + [directory.name, link.name])
    assert link.is_symlink() and (tmp_path / names[1]).read_bytes()[:8] != b"synthetic"


@pytest.mark.parametrize("name", ["", ".alpha", "../alpha", "alpha/beta", "alpha\\beta", "alpha e1", "α"])
def test_engine_name_refuses_unsafe_config(tmp_path, name):
    import yaml

    path = tmp_path / "hotpath.yaml"
    path.write_text(yaml.safe_dump({"mode": "shadow", "engine_name": name}))
    with pytest.raises(A.HotpathConfigError, match="engine_name"):
        A.load_hotpath_config(path, env={})
    assert path.exists()


def test_journal_cleanup_runs_boot_and_stop_preserves_current_epoch(tmp_path):
    calls = Calls()
    assembly, _ = _fake_assembly(tmp_path, calls)
    assembly.config = replace(assembly.config, engine_name="alpha")
    ring_dir = tmp_path / "ring"
    ring_dir.mkdir()
    old = ring_dir / "hft-hotpath-journal-alpha-e000001.ring"
    other = ring_dir / "hft-hotpath-journal-beta-e000001.ring"
    current = ring_dir / "hft-hotpath-journal-alpha-e000007.ring"
    _journal_file(old, 1)
    other.write_bytes(b"other")
    assembly.request_symbols(("TMFL6",))
    assembly.reconcile()
    assert not old.exists() and other.exists()
    assert assembly.journal.ring_path == str(current)
    current.write_bytes(b"current")
    _journal_file(old, 1)
    assembly.stop()
    assert not old.exists() and current.read_bytes() == b"current" and other.exists()


@pytest.mark.parametrize(
    "payload",
    [
        SimpleNamespace(code="TMFL6", close=float("nan"), volume=1),
        SimpleNamespace(code="TMFL6", bid_price=[100], bid_volume=[], ask_price=[], ask_volume=[]),
        SimpleNamespace(code="TMFL6", bid_price=[100] * 6, bid_volume=[1] * 6, ask_price=[], ask_volume=[]),
    ],
)
def test_malformed_known_quote_latches_new_admission_fault(payload):
    rig = _Rig()
    packer = QuotePacker(SpscRing(2, L.EVENT_WIDTH), {"TMFL6": 0}, [10000], control=rig.ctl)
    assert not packer.push_payload(payload)
    acknowledge_fault(rig.ctl, rig.g)
    row = rig.emit(IBK_NEW)
    assert rig.ctl[R.K_INGRESS_FAULT] == 1
    assert row[L.CMD_KIND] == L.OP_REJECT and row[L.CMD_REASON] == R.R_FAULTED


@pytest.mark.parametrize("raw", ["invalid", 1, None])
def test_drive_rejects_unknown_config_value(tmp_path, raw):
    import yaml

    path = tmp_path / "hotpath.yaml"
    path.write_text(yaml.safe_dump({"mode": "shadow", "drive": raw}))
    with pytest.raises(A.HotpathConfigError, match="drive"):
        A.load_hotpath_config(path, env={})
    assert path.exists()


@pytest.mark.parametrize(
    "payload", [{"Code": "TMFL6", "close": 100.15, "volume": 2}, SimpleNamespace(Code="TMFL6", close=100.15, volume=2)]
)
def test_payload_extracts_capitalized_symbol_and_preserves_scaled_int(payload):
    ring = SpscRing(2, L.EVENT_WIDTH)
    packer = QuotePacker(ring, {"TMFL6": 0}, [10000])
    assert extract_quote_payload(("FUT", payload), {}) is payload
    assert packer.push_payload(payload, cb_tsc=123)
    assert ring.slots[0, L.EV_LAST_PX] == 1001500 and ring.slots[0, L.EV_CB_TSC] == 123


def test_real_inline_kernel_processes_book_and_feedback_without_quotes(tmp_path, monkeypatch):
    from hft_platform.hotpath.engine import HotPathEngine
    from hft_platform.hotpath.r47 import ST_CTX_POS
    from tests.unit.hotpath._r47_lockstep import clear_engine_env
    from tests.unit.hotpath.test_hotpath_assembly import LIVE_PARAMS

    clear_engine_env(monkeypatch)
    assembly, _, old = _inline(tmp_path)
    engine = HotPathEngine(["TMFL6"], [10000], LIVE_PARAMS, manual_clock=True)
    assembly.stack.engine = engine
    assembly.stack.packer = QuotePacker(engine.events, engine.symbol_ids, engine.scales, control=engine.ctl)
    payload = SimpleNamespace(
        code="TMFL6", ts=0, bid_price=[100.15], bid_volume=[2], ask_price=[100.25], ask_volume=[3]
    )
    assert assembly.ingest_callback((payload,), {}, read_tsc())
    assert engine.total_events == 1 and engine.events.depth() == 0 and engine._thread is None
    assert engine.books[0, L.BOOK_BEST_BID] == 1001500
    assert engine.push_feedback(L.FBK_CTX_POS, 0, v0=2)
    assembly._drain_idle()
    assert engine.feedback.depth() == 0 and engine.state["st"][0, ST_CTX_POS] == 2
    assert old.events.head() == 0
    assembly.stop()


def test_inline_feedback_budget_keeps_quote_behind_pending_feedback(tmp_path, monkeypatch):
    from hft_platform.hotpath.engine import HotPathEngine
    from hft_platform.hotpath.r47 import ST_CTX_POS
    from tests.unit.hotpath._r47_lockstep import clear_engine_env
    from tests.unit.hotpath.test_hotpath_assembly import LIVE_PARAMS

    clear_engine_env(monkeypatch)
    engine = HotPathEngine(["TMFL6"], [10000], LIVE_PARAMS, manual_clock=True)
    for qty in range(300):
        assert engine.push_feedback(L.FBK_CTX_POS, 0, v0=qty)
    packer = QuotePacker(engine.events, engine.symbol_ids, engine.scales, control=engine.ctl)
    assert packer.push_payload(_tick())
    assert engine.drain(1, 256) == 0
    assert engine.feedback.depth() == 44 and engine.events.depth() == 1
    assert engine.state["st"][0, ST_CTX_POS] == 255
    assert engine.drain(1, 256) == 1
    assert engine.feedback.depth() == 0 and engine.events.depth() == 0
    assert engine.state["st"][0, ST_CTX_POS] == 299


def test_callback_stamp_failure_latches_fault_and_keeps_legacy(tmp_path):
    assembly, _, engine = _inline(tmp_path)
    legacy = MagicMock()
    dispatcher = TickDispatcher(legacy, None, quote_dispatch_async=False)
    dispatcher.set_hotpath_ingress(assembly.ingest_callback)
    dispatcher._hotpath_read_tsc = MagicMock(side_effect=ValueError("synthetic"))
    payload = _tick()
    dispatcher.enqueue_tick(payload)
    legacy.assert_called_once_with(payload)
    assert engine.ctl[R.K_INGRESS_FAULT] == 1 and dispatcher.hotpath_errors == 1
    assert engine.events.head() == 0
    assembly.stop()


def test_callback_packer_exception_latches_fault(tmp_path, monkeypatch):
    assembly, _, engine = _inline(tmp_path)
    monkeypatch.setattr(QuotePacker, "push_payload", MagicMock(side_effect=ValueError("synthetic")))
    assert not assembly.ingest_callback((_tick(),), {}, read_tsc())
    assert engine.ctl[R.K_INGRESS_FAULT] == 1 and assembly.ingress_errors == 1
    assembly.stop()


def test_cleanup_preserves_mismatched_header_epoch_and_hardlinks(tmp_path):
    path = tmp_path / "hft-hotpath-journal-alpha-e000001.ring"
    _journal_file(path, 2)
    hardlink = tmp_path / "hft-hotpath-journal-alpha-e000003.ring"
    _journal_file(hardlink, 3)
    alias = tmp_path / "unrelated"
    alias.hardlink_to(hardlink)
    assert A.cleanup_stale_journal_rings(str(tmp_path), "alpha", 10) == 0
    assert path.exists() and hardlink.exists() and alias.exists()


@pytest.mark.parametrize("broker", ["fubon", "FUBON", " FUBON "])
def test_enforce_builder_refuses_fubon_before_engine_import(monkeypatch, broker):
    importer = MagicMock(side_effect=AssertionError("engine configuration touched"))
    monkeypatch.setattr(A, "r47_registry_params", importer)
    with pytest.raises(A.HotpathBootRefused, match="Fubon.*not ported"):
        A.build_hotpath_assembly(
            settings={"broker": broker},
            strategies=[],
            family_resolver=None,
            price_scale=lambda symbol: 10000,
            config=A.HotpathConfig(mode="enforce"),
            env={},
        )
    importer.assert_not_called()


def test_inline_idle_progresses_last_quote_without_another_callback(tmp_path, monkeypatch):
    from hft_platform.hotpath.engine import HotPathEngine
    from tests.unit.hotpath._r47_lockstep import clear_engine_env
    from tests.unit.hotpath.test_hotpath_assembly import LIVE_PARAMS

    clear_engine_env(monkeypatch)
    assembly, _, _ = _inline(tmp_path)
    engine = HotPathEngine(["TMFL6"], [10000], LIVE_PARAMS, manual_clock=True)
    assembly.stack.engine = engine
    assembly.stack.packer = QuotePacker(engine.events, engine.symbol_ids, engine.scales, control=engine.ctl)
    for qty in range(300):
        assert engine.push_feedback(L.FBK_CTX_POS, 0, v0=qty)
    assert assembly.ingest_callback((_tick(),), {}, read_tsc())
    assert engine.events.depth() == 1 and engine.feedback.depth() == 44
    progressed = threading.Event()
    drain = engine.drain

    def observe(*args):
        result = drain(*args)
        if engine.events.depth() == 0 and engine.feedback.depth() == 0:
            progressed.set()
        return result

    monkeypatch.setattr(engine, "drain", observe)
    assembly.start()
    assert progressed.wait(5)
    assembly.stop()
    assert engine.total_events == 1 and engine._thread is None and not assembly.alive_threads


@pytest.mark.parametrize("prefix", [(), ("FUT",)])
def test_payload_extracts_nested_quote_before_outer_wrapper_symbol(prefix):
    payload = {"code": "TMFL6", "close": 100, "volume": 1}
    wrapped = {"code": "wrapper", "tick": payload}
    assert extract_quote_payload((*prefix, wrapped), {}) is payload


@pytest.mark.parametrize("broker", ["unknown", 1, None])
def test_enforce_builder_refuses_unknown_broker_before_guards(broker):
    with pytest.raises(A.HotpathBootRefused, match="recognized broker"):
        A.build_hotpath_assembly(
            settings={"broker": broker},
            strategies=[],
            family_resolver=None,
            price_scale=lambda symbol: 10000,
            config=A.HotpathConfig(mode="enforce"),
            env={},
        )
    assert broker not in ("shioaji", "fubon")
